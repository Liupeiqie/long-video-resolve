"""Independent content checks embedded in existing stages; no Resolve writes.

The semantic truth is the approved handoff, never a current timeline snapshot.
Source intervals, not total durations, must survive exactly once and in order.
Unknown provenance is not silently treated as speech or as a native event.
"""
from bisect import bisect_left
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import math

from course_plan import load, require, sha
from frame_rates import STANDARD_NTSC_RATES, frame_sample_boundary
from delivery_plan import adopt, bound_file, record
from resolve_revision import digest, fingerprint, hit
from subtitles import parse, partition, serialize

POLICY = 'fine-content-integrity-v1'
UNMERGED_CUE_GUARD_THRESHOLD = 10
_BOUND_CACHE = {}
_PROVENANCE_CACHE = {}
_SEG_RMS_CACHE = {}
_LEDGER_CACHE = {}
LEDGER_EDGE_DEAD_SILENCE_MIN_MS = 1000


def _segment_rms_dbfs(root, segment):
    """Return cached per-frame dBFS RMS array for a return segment, or None if unavailable."""
    video = segment.get('video') or {}
    path_str = video.get('path')
    sha_val = video.get('sha256') or ''
    frames = segment.get('video_frames')
    rate_str = segment.get('video_rate')
    if not (path_str and frames and rate_str):
        return None
    cache_key = (str(Path(root).resolve()), int(segment['ordinal']), sha_val, int(frames), str(rate_str))
    if cache_key in _SEG_RMS_CACHE:
        return _SEG_RMS_CACHE[cache_key]
    import shutil
    import subprocess
    from tempfile import TemporaryDirectory
    import numpy as np
    from fine_speech_silence import frame_rms_dbfs

    cache_file = Path(root) / 'integrity' / f"seg-rms-{int(segment['ordinal']):02d}-{sha_val[:16]}.npy"
    if cache_file.is_file():
        try:
            arr = np.load(cache_file)
            if len(arr) == int(frames):
                _SEG_RMS_CACHE[cache_key] = arr
                return arr
        except (OSError, ValueError):
            pass
    try:
        from fine_runtime import media_subprocess_env, resolve_media_binary
        ffmpeg = resolve_media_binary('ffmpeg')
        run_env = media_subprocess_env(bin_path=ffmpeg)
    except Exception:
        ffmpeg = shutil.which('ffmpeg')
        run_env = None
    media = Path(path_str)
    if not ffmpeg or not media.is_file():
        return None
    try:
        with TemporaryDirectory() as tmp:
            wav = Path(tmp) / 'seg.wav'
            proc = subprocess.run(
                [ffmpeg, '-nostdin', '-v', 'error', '-y', '-i', str(media),
                 '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', str(wav)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300, env=run_env,
            )
            if proc.returncode != 0 or not wav.is_file():
                return None
            arr = frame_rms_dbfs(wav, Fraction(rate_str), int(frames))
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_npy = cache_file.with_suffix('.tmp.npy')
        np.save(tmp_npy, arr)
        tmp_npy.replace(cache_file)
        _SEG_RMS_CACHE[cache_key] = arr
        return arr
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _segment_cue_id_maps(segment):
    """Return (expected_input_ids, source_id_to_input_id) from a handoff segment."""
    source_map = segment.get('source_ids_by_cue')
    counts = segment.get('target_line_counts')
    if isinstance(source_map, dict) and source_map:
        input_ids = [str(k) for k in source_map]
    elif isinstance(counts, dict) and counts:
        input_ids = [str(k) for k in counts]
    else:
        return [], {}
    src_to_input = {}
    if isinstance(source_map, dict):
        for cid, src_ids in source_map.items():
            if isinstance(src_ids, list) and len(src_ids) == 1:
                sid = str(src_ids[0])
                if sid not in src_to_input:
                    src_to_input[sid] = str(cid)
    return input_ids, src_to_input


def segment_merged_group_lookup(handoff):
    """Validate optional segment merged_groups and return {(ordinal, input_cue_id): 's{ord}-m{gid}'}."""
    lookup = {}
    for segment in handoff.get('segments') or ():
        ordinal = segment['ordinal']
        raw_groups = segment.get('merged_groups')
        if raw_groups is None:
            continue
        require(isinstance(raw_groups, dict) and raw_groups,
                f'第 {ordinal} 段 merged_groups 须为非空分组字典')
        expected_ids, src_to_input = _segment_cue_id_maps(segment)
        expected_set = set(expected_ids)
        seen = set()
        for gid, members in raw_groups.items():
            gid_str = str(gid).strip()
            require(gid_str and isinstance(members, list) and members,
                    f'第 {ordinal} 段 merged_groups 分组 {gid!r} 须包含非空字幕 ID 列表')
            for member in members:
                mid = str(member).strip()
                require(mid, f'第 {ordinal} 段 merged_groups 分组 {gid_str} 含空字幕 ID')
                if expected_set and mid not in expected_set and mid in src_to_input:
                    mid = src_to_input[mid]
                require(mid not in seen, f'第 {ordinal} 段字幕 {mid} 重复出现在多个 merged_groups 分组中')
                if expected_set:
                    require(mid in expected_set, f'第 {ordinal} 段 merged_groups 引用了未知字幕 ID：{mid}')
                seen.add(mid)
                lookup[(ordinal, mid)] = f's{ordinal}-m{gid_str}'
        if expected_set:
            missing = sorted(expected_set - seen)
            require(not missing,
                    f'第 {ordinal} 段 merged_groups 未完整覆盖全部字幕（缺失 {len(missing)} 条，如 {missing[:5]}）')
    return lookup


def require_merged_cue_protection(handoff):
    """Block pre-split per-sentence handoffs that omit rough-cut merged_groups."""
    lookup = segment_merged_group_lookup(handoff)
    if handoff.get('allow_unmerged_cue_silence') is True:
        return lookup
    for segment in handoff.get('segments') or ():
        ordinal = segment['ordinal']
        source_map = segment.get('source_ids_by_cue')
        counts = segment.get('target_line_counts')
        cue_count = len(source_map) if isinstance(source_map, dict) else (len(counts) if isinstance(counts, dict) else 0)
        if cue_count <= UNMERGED_CUE_GUARD_THRESHOLD:
            continue
        has_merged_source = isinstance(source_map, dict) and any(
            isinstance(ids, list) and len(ids) > 1 for ids in source_map.values()
        )
        raw_groups = segment.get('merged_groups')
        has_merged_groups = isinstance(raw_groups, dict) and any(
            isinstance(ids, list) and len(ids) > 1 for ids in raw_groups.values()
        )
        require(
            has_merged_source or has_merged_groups,
            f'第 {ordinal} 段字幕为逐条单句稿（共 {cue_count} 条，source_ids_by_cue 全为 1:1）且缺少粗剪合并分组 '
            'merged_groups，会导致合并字幕段落内部停顿被 5.6 误删。请使用粗剪合并 SRT，或在 --local-intake 时通过 '
            '--merged-groups 传入粗剪合并回执 / 分组 JSON / .drp 工程（如确系无合并单句特例，须显式声明 '
            'allow_unmerged_cue_silence: true）',
        )
    return lookup


def verified_media(reference):
    """Hash once per command/file identity; any stat change invalidates the cache."""
    path=Path(reference['path']).resolve(strict=True)
    def identity():
        s=path.stat()
        return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
    before=identity();key=(str(path),reference['sha256'],before)
    if key not in _BOUND_CACHE:
        require(sha(path)==reference['sha256'],'完整性媒体全文件哈希不符：'+str(path))
        require(identity()==before,'完整性取证期间媒体发生变化')
        _BOUND_CACHE[key]=path
    return path


def text(value):
    """Normalize display newline encodings on BOTH sides; no NFKC/strip/split."""
    return value.replace('\r\n', '\n').replace('\r', '\n').replace('\u2028', '\n').replace('\u2029', '\n')


def merge(ranges):
    out = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def subtract(base, holes):
    pieces = [list(base)]
    for x, y in merge(holes):
        pieces = [p for a, b in pieces for p in ([a, min(b, x)], [max(a, y), b]) if p[0] < p[1]]
    return pieces


def check_source_conservation(spans, placements):
    issues = {k: [] for k in ('unsupported_speed', 'rate_mismatch', 'missing', 'duplicated', 'split_or_shifted', 'reordered')}
    rates = {}
    for row in spans:
        key, rate = tuple(row['key']), Fraction(row['rate'])
        require(rate > 0 and row['src'][0] < row['src'][1], '声学源区间或时间基无效')
        require(rates.setdefault(key, rate) == rate, '同一回片源时间基不一致')
    by_key = {}
    for i, row in enumerate(placements):
        key, sr, ar = tuple(row['key']), Fraction(row['rate']), Fraction(row['axis_rate'])
        (a, b), (s, e) = row['src'], row['axis']
        require(sr > 0 and ar > 0 and a < b and s < e, '实际音源映射范围无效')
        if key in rates and sr != rates[key]:
            issues['rate_mismatch'].append(i)
            continue
        if Fraction(b-a)/sr != Fraction(e-s)/ar:
            issues['unsupported_speed'].append(i)
            continue
        by_key.setdefault(key, []).append((a, b, Fraction(s)/ar - Fraction(a)/sr))
    indexed = {}
    for key, plist in by_key.items():
        plist.sort(key=lambda item: (item[0], item[1]))
        starts_a = [item[0] for item in plist]
        prefix_max_b = []
        cur_max = -1
        for item in plist:
            if item[1] > cur_max:
                cur_max = item[1]
            prefix_max_b.append(cur_max)
        indexed[key] = (plist, starts_a, prefix_max_b)
    starts = []
    for row in spans:
        key, (x, y) = tuple(row['key']), row['src']
        pieces, offsets = [], set()
        entry = indexed.get(key)
        if entry is not None:
            plist, starts_a, prefix_max_b = entry
            lo_idx = bisect_left(prefix_max_b, x + 1)
            hi_idx = bisect_left(starts_a, y)
            for a, b, offset in plist[lo_idx:hi_idx]:
                lo, hi = max(a, x), min(b, y)
                if lo < hi:
                    pieces.append([lo, hi])
                    offsets.add(offset)
        union = merge(pieces)
        missing = subtract([x, y], union)
        duplicate = sum(b-a for a, b in pieces)-sum(b-a for a, b in union)
        if missing:
            issues['missing'].append({'span_id': row['span_id'], 'src': missing})
        if duplicate:
            issues['duplicated'].append({'span_id': row['span_id'], 'units': duplicate})
        if len(offsets) > 1:
            issues['split_or_shifted'].append(row['span_id'])
        if not missing and not duplicate and len(offsets) == 1:
            starts.append((row['span_id'], Fraction(x)/rates[key]+next(iter(offsets))))
    for (_, before), (sid, after) in zip(starts, starts[1:]):
        if after <= before:
            issues['reordered'].append(sid)
    issues['status'] = 'fail' if any(issues.values()) else 'pass'
    return issues


def display_matches(source, shown, language):
    """Only display line breaks may change, never arbitrary spaces or punctuation."""
    source, shown = text(source), text(shown)
    # Source line breaks are display boundaries too. An inserted foreign newline
    # may replace one original ASCII space; Chinese wrapping may insert LF.
    # Splitting a multi-line merged cue into per-sentence rows places the
    # inter-sentence LF separator at the start of rows 2..N.
    states = {0}
    i0 = 0
    while i0 < len(source) and source[i0] == '\n':
        i0 += 1
        states.add(i0)
    for char in shown:
        if language == 'zh':
            expanded=set(states)
            for i in states:
                while i<len(source) and source[i]=='\n':
                    i+=1;expanded.add(i)
            states=expanded
        nxt = set()
        for i in states:
            if i < len(source) and source[i] == char:
                nxt.add(i+1)
            if char == '\n':
                if language == 'zh':
                    nxt.add(i)
                if i < len(source) and source[i] == ' ':
                    nxt.add(i+1)
            if char == ' ' and i < len(source) and source[i] == '\n':
                nxt.add(i+1)
        states = nxt
        if not states:
            return False
    return any(i == len(source) or language == 'zh' and source[i:] and set(source[i:]) == {'\n'} for i in states)


def verify_caption_lineage(cues, rows, approved_structural=()):
    """Independent character cursors for BOTH languages; duplicate text keeps IDs."""
    index = {c['cue_id']: i for i, c in enumerate(cues)}
    if len(index) != len(cues):
        return [('duplicate-cue-id',)]
    errors, cursors, seen = [], {'zh': [0, 0], 'tgt': [0, 0]}, set()
    previous = None
    for row in sorted(rows, key=lambda r: (r['start'], r['end'], r['row_id'])):
        rid = row['row_id']
        if rid in seen:
            errors.append(('duplicate-row-id', rid))
        seen.add(rid)
        if row['start'] >= row['end'] or previous is not None and row['start'] < previous:
            errors.append(('bad-time', rid))
        previous = max(previous or row['end'], row['end'])
        sequences, whole = {}, True
        for language in ('zh', 'tgt'):
            chunks, seq = [], []
            for part in row.get(language+'_parts', []):
                if not (isinstance(part, (list, tuple)) and len(part) == 3 and part[0] in index):
                    errors.append(('bad-part', rid, language))
                    continue
                cid, a, b = part
                n, source = index[cid], cues[index[cid]][language]
                if not (type(a) is int and type(b) is int and 0 <= a < b <= len(source)):
                    errors.append(('bad-part', rid, language))
                    continue
                k, offset = cursors[language]
                while k < len(cues) and offset == len(cues[k][language]):
                    k, offset = k+1, 0
                if [n, a] != [k, offset]:
                    errors.append(('order', rid, language, cid, a))
                cursors[language] = [n, b]
                if not seq or seq[-1] != n:
                    seq.append(n)
                    if chunks and language == 'tgt':
                        chunks.append(' ')
                chunks.append(source[a:b])
                whole = whole and a == 0 and b == len(source)
            if not seq:
                errors.append(('empty-lang', rid, language))
            sequences[language] = seq
            if not display_matches(''.join(chunks), row[language+'_display'], language):
                errors.append(('text', rid, language))
        if sequences['zh'] != sequences['tgt']:
            errors.append(('bilingual-mismatch', rid))
        pair = {'zh_first': ('zh', 'tgt'), 'tgt_first': ('tgt', 'zh')}.get(row['layout'])
        if pair is None or text(row['text']) != text(row[pair[0]+'_display']+'\n'+row[pair[1]+'_display']):
            errors.append(('display-order', rid))
        if (not whole or len(sequences['zh']) > 1) and row.get('approval') not in approved_structural:
            errors.append(('structural-unapproved', rid))
    for lang in cursors:
        k, offset = cursors[lang]
        while k < len(cues) and offset == len(cues[k][lang]):
            k, offset = k+1, 0
        if k != len(cues):
            errors.append(('coverage', lang, k, offset))
    return errors


def compare_caption_readback(rows, readback, track):
    want = [(track, r['start'], r['end'], text(r['text']))
            for r in sorted(rows, key=lambda r: (r['start'], r['end'], r['row_id']))]
    got = sorted((r['track'], r['start'], r['end'], text(r.get('text', r.get('name', ''))))
                 for r in readback if r['track'] == track)
    if len(want) != len(got):
        return [('count', len(want), len(got))]
    return [('mismatch', i, a, b) for i, (a, b) in enumerate(zip(want, got)) if a != b]


def freeze_baseline(root, handoff):
    cues, sources = [], []
    for segment in handoff['segments']:
        require(all(k in segment for k in ('srt','target_line_counts','video','ordinal')),
                '完整性基准缺原始审定SRT/双语分区；不从当前字幕重建')
        source = segment['srt']
        layout = {'mode': 'bilingual', 'target_line_counts': segment['target_line_counts']}
        for cue in parse(bound_file(source).read_bytes()).cues:
            target, chinese = partition(cue, layout)
            cues.append({'cue_id': f"s{segment['ordinal']}-c{cue.id}", 'ordinal': segment['ordinal'],
                         'input_cue_id': cue.id, 'zh': '\n'.join(chinese), 'tgt': '\n'.join(target)})
        sources.append({'ordinal': segment['ordinal'], 'srt': source, 'video': segment['video']})
    value = {'policy': POLICY, 'handoff_id': handoff['handoff_id'], 'language': handoff['language'],
             'origin': 'approved-handoff-not-timeline', 'sources': sources, 'cues': cues}
    path = Path(root)/'integrity/transcript-baseline.json'
    adopt(path, value)  # immutable: a changed handoff cannot overwrite the truth
    return path


def _path_identity(path):
    try:
        s = Path(path).stat()
        return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    except OSError:
        return None


def build_speech_ledger(root, handoff, alignment_root=None):
    """Called after 5.1 and lazily for legacy input; never guesses raw boundaries."""
    root = Path(root)
    if alignment_root is None:
        from fine_edit import adopted_subtitle_dir
        alignment_root = adopted_subtitle_dir(root, handoff)
    alignment_path = Path(alignment_root)/'alignment.json'
    baseline_path = root/'integrity/transcript-baseline.json'
    lineage = root/'integrity/approved-lineage.json'
    sentence_adoption = root/'sentence-adoption.json'
    if baseline_path.is_file() and alignment_path.is_file():
        seg_identities = tuple(
            (s.get('ordinal'), _path_identity(s['video']['path']), _path_identity(s['srt']['path']))
            for s in handoff.get('segments', [])
            if isinstance(s.get('video'), dict) and isinstance(s.get('srt'), dict)
        )
        cache_key = (
            str(root.resolve()), handoff.get('handoff_id'),
            digest(handoff.get('segments', [])),
            str(alignment_path.resolve()), _path_identity(alignment_path),
            _path_identity(baseline_path), _path_identity(lineage),
            _path_identity(sentence_adoption), seg_identities,
        )
        cached = _LEDGER_CACHE.get(cache_key)
        if cached is not None and cached[0].is_file() and _path_identity(cached[0]) == cached[1]:
            return cached[0]
    baseline_path = freeze_baseline(root, handoff)
    alignment = load(alignment_path)
    require(alignment.get('handoff_id') == handoff['handoff_id'], '完整性声学稿串交接')
    require(len(alignment['segments']) == len(handoff['segments']), '完整性声学稿漏段')
    baseline = load(baseline_path)
    spans, templates, inputs, approvals = [], [], [], []
    for segment, aligned in zip(handoff['segments'], alignment['segments']):
        require(aligned['basis']['ordinal'] == segment['ordinal']
                and aligned['basis']['video'] == segment['video']
                and aligned['basis']['srt'] == segment['srt'], '声学台账未对应原回片/审定正文')
        evidence = aligned.get('evidence', {})
        require(evidence.get('output_timing') == 'raw-acoustic'
                and evidence.get('display_policy_applied') is False and evidence.get('report'),
                '原始声学边界缺可核验raw_start/raw_end；不能把显示版字幕冻结成讲话基准')
        from fine_alignment_sample import validate_raw_contract
        raw = bound_file(aligned['aligned'])
        report = load(bound_file(evidence['report']))
        verified_media(segment['video'])
        raw_cues = parse(raw.read_bytes()).cues
        original = [c for c in baseline['cues'] if c['ordinal'] == segment['ordinal']]
        # Whole-group input maps mechanically. Approved split/merge lineage is
        # accepted only through a separately bound character map below.
        counts = aligned.get('target_line_counts', segment['target_line_counts'])
        sentence_review=aligned.get('sentence_review')
        if sentence_review is None and aligned['basis'].get('sentence_review_sha256') and (root/'sentence-adoption.json').exists():
            sentence_review=load(root/'sentence-adoption.json').get('review')
        sentence_groups=None
        if sentence_review:
            proof_path=bound_file(sentence_review);proof=load(proof_path)
            require(sentence_review['sha256']==aligned['basis'].get('sentence_review_sha256')
                    and proof.get('handoff_id')==handoff['handoff_id'], '逐句正文映射未绑定原采用依据')
            from fine_sentence_alignment import sentence_input
            _,counts,_,_=sentence_input(bound_file(segment['srt']).read_bytes(),segment,proof['segments'][str(segment['ordinal'])])
            sentence_groups=proof['segments'][str(segment['ordinal'])]['groups']
            approvals.append(sentence_review['sha256'])
        require(all(c.id in counts for c in raw_cues), '既有声学回执缺逐句双语分区；须从原采用审定拆句依据补证，不猜语言边界')
        layout = {'mode': 'bilingual', 'target_line_counts': counts}
        target_raw = serialize([replace(c, lines=partition(c, layout)[0]) for c in raw_cues])
        validate_raw_contract({'output_timing': 'raw-acoustic'}, report, target_raw)
        first_template=len(templates)
        seg_rms = _segment_rms_dbfs(root, segment)
        trimmed_edges = []
        if seg_rms is not None:
            from fine_speech_silence import trim_dead_silence_edges
        for i, cue in enumerate(raw_cues):
            target, chinese = partition(cue, layout)
            sid = f"s{segment['ordinal']}-r{cue.id}"
            rate = Fraction(segment['video_rate'])
            a, b = math.floor(Fraction(cue.start, 1000)*rate), math.ceil(Fraction(cue.end, 1000)*rate)
            require(0 <= a < b <= segment['video_frames'], '原始声学边界越过回片')
            raw_a, raw_b = a, b
            if seg_rms is not None and len(seg_rms) >= b:
                a, b, trim_info = trim_dead_silence_edges(
                    a, b, seg_rms, rate, min_edge_silence_ms=LEDGER_EDGE_DEAD_SILENCE_MIN_MS,
                )
                if trim_info['trimmed_start'] or trim_info['trimmed_end']:
                    trimmed_edges.append({
                        'span_id': sid, 'ordinal': segment['ordinal'],
                        'raw_src': [raw_a, raw_b], 'trimmed_src': [a, b],
                        'removed_head_frames': trim_info['removed_head_frames'],
                        'removed_tail_frames': trim_info['removed_tail_frames'],
                    })
            spans.append({'span_id': sid, 'ordinal': segment['ordinal'], 'key': [segment['ordinal'], segment['video']['sha256']],
                          'rate': str(rate), 'src': [a, b], 'raw_ms': [cue.start, cue.end]})
            row = {'row_id': sid, 'layout': 'tgt_first', 'tgt_display': '\n'.join(target),
                   'zh_display': '\n'.join(chinese), 'text': '\n'.join((*target, *chinese)),
                   'start': len(templates)*2, 'end': len(templates)*2+1, 'approval': None}
            if len(raw_cues) == len(original):
                for lang in ('zh', 'tgt'):
                    row[lang+'_parts'] = [[original[i]['cue_id'], 0, len(original[i][lang])]]
            templates.append(row)
        if sentence_groups:
            pos=first_template
            for original_cue in original:
                offsets={'zh':0,'tgt':0}
                for sentence in sentence_groups[original_cue['input_cue_id']]:
                    require(pos<len(templates), '逐句正文映射多出条目')
                    row=templates[pos];row['approval']=sentence_review['sha256']
                    for lang in ('zh','tgt'):
                        value=original_cue[lang];offset=offsets[lang];shown=row[lang+'_display']
                        # Exact text/display mapping; no whitespace folding, NFC,
                        # punctuation deletion or ratio-based bilingual splitting.
                        lead = 0
                        while offset + lead < len(value) and value[offset + lead] == '\n':
                            lead += 1
                        hi = min(len(value), offset + lead + len(shown) + value[offset + lead:offset + lead + len(shown) + 8].count('\n'))
                        matches=[j for j in range(offset + lead + 1, hi + 1)
                                 if (j == len(value) or value[j - 1] != '\n')
                                 and display_matches(value[offset:j],shown,lang)]
                        require(len(matches)==1, '原审定拆句文字不能逐字唯一对应：'+row['row_id']+'/'+lang)
                        stop=matches[0];row[lang+'_parts']=[[original_cue['cue_id'],offset,stop]];offsets[lang]=stop
                    pos+=1
                require(all(offsets[lang]==len(original_cue[lang]) for lang in offsets), '审定拆句仍有正文未覆盖，不据当前字幕重建')
            require(pos==len(templates), '逐句声学稿与原采用拆句数量不符')
        inputs.append({'ordinal': segment['ordinal'], 'raw': aligned['aligned'], 'report': evidence['report'],
                       **({'trimmed_dead_silence_edges': trimmed_edges} if trimmed_edges else {})})
    lineage = root/'integrity/approved-lineage.json'
    if lineage.exists():
        declared = load(lineage)
        require(declared.get('baseline') == record(baseline_path), '拆合正文映射未绑定原始审定稿')
        proof = load(bound_file(declared['approval_source']))
        require(proof.get('handoff_id') == handoff['handoff_id'] and proof.get('segments'), '拆合映射缺原有逐句审定依据')
        approvals = [declared['approval_source']['sha256']]
        maps = declared['rows']
        require(set(maps) == {r['row_id'] for r in templates}, '拆合映射遗漏/多出条目')
        for row in templates:
            row.update({k: maps[row['row_id']][k] for k in ('zh_parts', 'tgt_parts')})
            row['approval'] = approvals[0]
    errors = verify_caption_lineage(baseline['cues'], templates, approvals)
    require(not errors, '声学稿与原始审定正文的逐字/双语顺序映射未通过：'+str(errors[:6]))
    value = {'policy': POLICY, 'handoff_id': handoff['handoff_id'], 'language': handoff['language'],
             'baseline': record(baseline_path), 'alignment': record(alignment_path),
             'lineage': record(lineage) if lineage.exists() else None, 'approved_structural': approvals,
             'inputs': inputs, 'spans': spans, 'caption_templates': templates}
    path = root/'integrity'/('speech-ledger-'+digest(value)+'.json')
    adopt(path, value)
    seg_identities = tuple(
        (s.get('ordinal'), _path_identity(s['video']['path']), _path_identity(s['srt']['path']))
        for s in handoff.get('segments', [])
        if isinstance(s.get('video'), dict) and isinstance(s.get('srt'), dict)
    )
    final_key = (
        str(root.resolve()), handoff.get('handoff_id'),
        digest(handoff.get('segments', [])),
        str(alignment_path.resolve()), _path_identity(alignment_path),
        _path_identity(baseline_path), _path_identity(lineage),
        _path_identity(sentence_adoption), seg_identities,
    )
    _LEDGER_CACHE[final_key] = (path, _path_identity(path))
    return path


def resolve_placements(handoff, snapshot, ledger, provenance=()):
    """Resolve real A1 source frames; original events have independent ownership."""
    rate = Fraction(str(snapshot['settings']['timelineFrameRate']).split()[0])
    sources = {str(Path(s['video']['path']).resolve()): s for s in handoff['segments']}
    resolved, unknown = [], []
    for clip in snapshot['tracks']['audio']:
        if clip['track'] != 1:
            continue
        path = str(Path(clip.get('path') or '').resolve())
        segment = sources.get(path)
        if segment:
            sr = Fraction(segment['video_rate'])
            require(sr == rate, '原回片/时间线时间基不同，须核定源范围；不猜变速')
            resolved.append({'key': [segment['ordinal'], segment['video']['sha256']], 'rate': str(sr),
                             'src': [clip['src'], clip.get('source_end', clip['src']+clip['end']-clip['start'])],
                             'axis': [clip['start'], clip['end']], 'axis_rate': str(rate)})
        else:
            candidates = [p for p in provenance if str(verified_media(p['derived'])) == path]
            if len(candidates) == 1:
                p = candidates[0]
                verified = verify_audio_provenance(p, handoff)
                offset = Fraction(clip['src'], rate)
                length = Fraction(clip['end']-clip['start'], rate)
                sr = Fraction(verified['source_rate'])
                a = verified['source_frames'][0]+offset*sr
                b = a+length*sr
                require(a.denominator == b.denominator == 1 and b <= verified['source_frames'][1], '派生音频映射须精确覆盖，不能四舍五入')
                resolved.append({'key': verified['source_key'], 'rate': str(sr), 'src': [int(a), int(b)],
                                 'axis': [clip['start'], clip['end']], 'axis_rate': str(rate)})
            else:
                unknown.append({'path': clip.get('path'), 'axis': [clip['start'], clip['end']],
                                'reason': '音源不是原回片，且没有唯一可重放的来源映射'})
    return resolved, unknown


def _clip_covered_by_restored_audio(snapshot, unknown_row, restored_audio):
    if not restored_audio:
        return False
    items = restored_audio.values() if isinstance(restored_audio, dict) else restored_audio
    a, b = unknown_row['axis']
    clips = [r for r in snapshot['tracks']['audio']
             if r['track'] == 1 and r['start'] == a and r['end'] == b]
    if len(clips) != 1:
        return False
    clip = clips[0]
    clip_path = str(Path(clip.get('path') or '').resolve())
    clip_src = clip['src']
    clip_end_src = clip_src + (b - a)
    for row in items:
        if not isinstance(row, dict) or not row.get('path'):
            continue
        r_path = str(Path(row['path']).resolve())
        r_src = row['src']
        r_len = row['end'] - row['start']
        if clip_path == r_path and r_src <= clip_src and clip_end_src <= r_src + r_len:
            return True
    return False


def load_human_deleted_groups(root, handoff):
    """Return human-authorized deleted rough-cut cue_ids bound to a signed course silence-preferences.json."""
    path = Path(root) / 'integrity' / 'human-content-deletions.json'
    if not path.is_file():
        return set()
    data = load(path)
    require(isinstance(data, dict) and data.get('handoff_id') == handoff['handoff_id']
            and data.get('approved_by_human') is True,
            '人工内容删除登记未绑定当前交接或未经人工批准')
    from fine_silence_preferences import course_preference_binding, deleted_rough_group_ids, validate_preferences
    pref_ref = data.get('preferences_ref')
    require(isinstance(pref_ref, dict) and pref_ref.get('path') and pref_ref.get('sha256'),
            '人工内容删除登记缺少偏好文件绑定')
    pref_data = load(bound_file(pref_ref))
    validate_preferences(pref_data, expected_binding=course_preference_binding(handoff))
    allowed = deleted_rough_group_ids(pref_data)
    declared = set(data.get('deleted_rough_groups') or ())
    require(declared and declared <= allowed, '人工内容删除登记与课程偏好文件不一致')
    return declared


def rough_cue_audio(ledger, handoff, snapshot, *, restored_audio=None, deleted_rough_groups=()):
    """Project each approved rough-cut (merged) cue group's full acoustic span onto unretimed A1."""
    # build_speech_ledger has verified the bilingual character map. A split
    # repeats the original ID, while a joined sentence can own multiple IDs.
    # For local-intake per-sentence SRTs, segment.merged_groups maps individual
    # sentence IDs back onto their rough-cut merged paragraph group so pauses
    # inside a merged subtitle block are never cut.
    deleted_set = set(deleted_rough_groups or ())
    group_map = require_merged_cue_protection(handoff)
    groups = {}
    for span, row in zip(ledger['spans'], ledger['caption_templates'], strict=True):
        require(span['span_id'] == row['row_id'] and row.get('tgt_parts'),
                '粗剪字幕与 5.1 声学台账不匹配')
        a, b = span['src']
        prefix = f"s{span['ordinal']}-c"
        for cue_id, _, _ in row['tgt_parts']:
            require(cue_id.startswith(prefix),
                    f'粗剪字幕 {cue_id} 跨回片，须核对 5.1 来源')
            raw_id = cue_id[len(prefix):]
            group_id = group_map.get((span['ordinal'], raw_id), cue_id)
            if group_id in deleted_set or cue_id in deleted_set:
                continue
            group = groups.setdefault(group_id, {'cue_id': group_id, 'key': span['key'], 'src': [a, b]})
            require(group['key'] == span['key'],
                    f'粗剪字幕 {group_id} 跨回片，须核对 5.1 来源')
            group['src'][0] = min(group['src'][0], a)
            group['src'][1] = max(group['src'][1], b)
    require(groups, '缺少粗剪字幕音频映射，须核对 5.1')

    # Scene cuts may divide an intact cue. Coalesce only consecutive source
    # AND timeline frames from the same return, never bridge a ripple cut.
    placements, unknown = resolve_placements(handoff, snapshot, ledger)
    unexplained = [row for row in unknown if not _clip_covered_by_restored_audio(snapshot, row, restored_audio)]
    require(not unexplained, '静音删剪前后 A1 须完整对应 5.2 回片或已核准的原声中插')
    runs = {}
    for part in sorted(placements, key=lambda p: p['axis'][0]):
        segments = runs.setdefault(tuple(part['key']), [])
        a, b = part['src']
        start, end = part['axis']
        require(b - a == end - start and 0 <= start < end <= snapshot['main_frames'],
                '粗剪字幕音频不支持变速或越界映射')
        if segments and segments[-1][1] == a and segments[-1][2] == start - a:
            segments[-1][1] = b
        else:
            segments.append([a, b, start - a])
    for group in groups.values():
        a, b = group['src']
        hits = [run for run in runs.get(tuple(group['key']), []) if run[0] < b and a < run[1]]
        require(len(hits) == 1 and hits[0][0] <= a < b <= hits[0][1],
                f"粗剪字幕 {group['cue_id']} 的 A1 源帧 {a}:{b} 缺失、重复或不连续")
        offset = hits[0][2]
        group['frames'] = [a + offset, b + offset]
    return list(groups.values())


def verify_audio_provenance(row, handoff):
    """Only a restricted, replayed PCM transform proves derived source ownership.

    No arbitrary command from a JSON file is ever executed. Hashes alone or
    manually setting a verified flag do not establish source correspondence.
    """
    import shutil
    import subprocess
    from tempfile import TemporaryDirectory
    import wave
    source = next((s for s in handoff['segments'] if s['video'] == row.get('source')), None)
    require(source and row.get('recipe', {}).get('kind') == 'pcm-trim-gain-v1', '派生音频缺受限可重放处理链')
    original, derived = verified_media(row['source']), verified_media(row['derived'])
    a, b = row['source_frames']; rate = Fraction(source['video_rate'])
    recipe = row['recipe']; gain = recipe.get('gain_db', 0)
    require(type(a) is int and type(b) is int and 0 <= a < b <= source['video_frames']
            and type(gain) in (int, float) and math.isfinite(gain)
            and recipe.get('sample_rate') in (16000, 24000, 44100, 48000)
            and recipe.get('channels') in (1, 2), '派生音频处理链参数无效')
    try:
        from fine_runtime import media_subprocess_env, resolve_media_binary
        ffmpeg = resolve_media_binary('ffmpeg')
        run_env = media_subprocess_env(bin_path=ffmpeg)
    except Exception:
        ffmpeg = shutil.which('ffmpeg')
        run_env = None
    require(ffmpeg and record(Path(ffmpeg).resolve()) == row.get('tool'), '派生处理工具版本不符或未登记')
    cache_key=digest({'source':row['source'],'derived':row['derived'],'range':[a,b],
                      'source_rate':str(rate),'source_extent':source['video_frames'],
                      'recipe':recipe,'tool':row['tool']})
    if cache_key in _PROVENANCE_CACHE:
        return deepcopy(_PROVENANCE_CACHE[cache_key])
    sr = recipe['sample_rate']
    samples = [Fraction(x*sr, rate) for x in (a, b)]
    require(rate in STANDARD_NTSC_RATES or all(x.denominator == 1 for x in samples),
            '派生源边界不在样本网格，须独立核验')
    samples = [frame_sample_boundary(x, rate, sr) for x in (a, b)]
    def pcm(path):
        with wave.open(str(path), 'rb') as stream:
            require(stream.getcomptype() == 'NONE' and stream.getsampwidth() == 2
                    and stream.getframerate() == sr and stream.getnchannels() == recipe['channels'], '派生PCM格式不符')
            return stream.getnframes(), stream.readframes(stream.getnframes())
    with TemporaryDirectory() as tmp:
        replay = Path(tmp)/'replay.wav'
        command = [ffmpeg, '-nostdin', '-v', 'error', '-i', str(original), '-map', '0:a:0', '-vn',
                   '-ar', str(sr), '-ac', str(recipe['channels']), '-af',
                   f"aresample={sr},atrim=start_sample={int(samples[0])}:end_sample={int(samples[1])},asetpts=PTS-STARTPTS,volume={gain}dB",
                   '-c:a', 'pcm_s16le', str(replay)]
        completed = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300, env=run_env)
        require(completed.returncode == 0, '派生处理链重放失败；原始音频留在本机')
        expected, actual = pcm(replay), pcm(derived)
        require(expected == actual and actual[0] == int(samples[1]-samples[0]), '派生PCM与受限处理链不一致；不采信手填来源')
    result={'source_key': [source['ordinal'], source['video']['sha256']], 'source_rate': str(rate),
            'source_frames': [a, b], 'verification': 'restricted-transform-replayed'}
    _PROVENANCE_CACHE[cache_key]=result
    return deepcopy(result)


def speech_axis(ledger, snapshot, handoff):
    """Use V1 for a conservative write interlock even when A1 is already damaged."""
    by_path = {str(Path(s['video']['path']).resolve()): s for s in handoff['segments']}
    by_ordinal = {}
    for span in ledger['spans']:
        by_ordinal.setdefault(span['ordinal'], []).append((span['src'][0], span['src'][1]))
    indexed = {}
    for ordinal, items in by_ordinal.items():
        items.sort()
        starts = [item[0] for item in items]
        prefix_max_end = []
        cur_max = -1
        for item in items:
            if item[1] > cur_max:
                cur_max = item[1]
            prefix_max_end.append(cur_max)
        indexed[ordinal] = (items, starts, prefix_max_end)
    out = []
    for clip in snapshot['tracks']['video']:
        segment = by_path.get(str(Path(clip.get('path') or '').resolve()))
        if clip['track'] != 1 or segment is None:
            continue
        entry = indexed.get(segment['ordinal'])
        if entry is None:
            continue
        items, starts, prefix_max_end = entry
        clip_src = clip['src']
        clip_end = clip_src + clip['end'] - clip['start']
        lo_idx = bisect_left(prefix_max_end, clip_src + 1)
        hi_idx = bisect_left(starts, clip_end)
        for s0, s1 in items[lo_idx:hi_idx]:
            a = max(s0, clip_src)
            b = min(s1, clip_end)
            if a < b:
                out.append([clip['start'] + a - clip_src, clip['start'] + b - clip_src])
    return merge(out)


def build_manifest(ledger, snapshot, track):
    actual = sorted((c for c in snapshot['tracks']['subtitle'] if c['track'] == track), key=lambda c: (c['start'], c['end']))
    require(len(actual) == len(ledger['caption_templates']), '实际字幕条数不符原始正文映射；不能以当前缺句状态重建基准')
    rows = []
    for template, cue in zip(ledger['caption_templates'], actual):
        row = {**deepcopy(template), 'start': cue['start'], 'end': cue['end']}
        # Determine the bilingual boundary by the original languages, not Unicode
        # heuristics or row count. Ambiguous matches must be resolved explicitly.
        lines = text(cue['name']).split('\n')
        pairs = []
        for n in range(1, len(lines)):
            first, second = '\n'.join(lines[:n]), '\n'.join(lines[n:])
            zh, tgt = (first, second) if row['layout'] == 'zh_first' else (second, first)
            if display_matches(template['zh_display'], zh, 'zh') and display_matches(template['tgt_display'], tgt, 'tgt'):
                pairs.append((zh, tgt))
        require(len(pairs) == 1, '实际字幕与原始双语映射不符/边界有歧义：'+row['row_id'])
        row.update(zh_display=pairs[0][0], tgt_display=pairs[0][1], text=text(cue['name']))
        rows.append(row)
    return {'policy': POLICY, 'snapshot_revision': snapshot['fingerprint'], 'subtitle_track': track, 'rows': rows}


def removed_source_intervals(handoff, placements):
    """Compute all remaining removals from original return files, independent of batch history."""
    rows=[]
    for segment in handoff['segments']:
        key=[segment['ordinal'],segment['video']['sha256']]
        kept=[r['src'] for r in placements if r['key']==key]
        missing=subtract([0,segment['video_frames']],kept)
        rows.append({'ordinal':segment['ordinal'],'video_sha256':segment['video']['sha256'],
                     'frames':missing,'removed_frames':sum(b-a for a,b in missing)})
    return rows


def audit(root, handoff, snapshot, *, track=1, cuts=()):
    require(snapshot.get('provenance') == 'headless-file-readback' and snapshot.get('fingerprint') == fingerprint(snapshot)
            and snapshot['project_id'] == handoff['binding']['project_id'], '完整性核验须绑定同版文件时间线快照')
    root = Path(root)
    ledger_path = build_speech_ledger(root, handoff)
    ledger = load(ledger_path); baseline = load(bound_file(ledger['baseline']))
    deleted_groups = load_human_deleted_groups(root, handoff)
    effective_ledger = ledger
    effective_cues = baseline['cues']
    if deleted_groups:
        kept_templates = [
            row for row in ledger['caption_templates']
            if not any(part[0] in deleted_groups for part in (row.get('tgt_parts') or ()))
        ]
        kept_row_ids = {row['row_id'] for row in kept_templates}
        kept_spans = [s for s in ledger['spans'] if s['span_id'] in kept_row_ids]
        effective_ledger = {**ledger, 'spans': kept_spans, 'caption_templates': kept_templates}
        effective_cues = [c for c in baseline['cues'] if c['cue_id'] not in deleted_groups]
    provenance_path = root/'integrity/audio-provenance.json'
    provenance = load(provenance_path).get('rows', []) if provenance_path.exists() else []
    placements, unknown = resolve_placements(handoff, snapshot, effective_ledger, provenance)
    conservation = check_source_conservation(effective_ledger['spans'], placements)
    guard = speech_axis(effective_ledger, snapshot, handoff)
    unknown_speech = [r for r in unknown if any(hit(*r['axis'], a, b) for a, b in guard)]
    cut_hits = [[a, b] for a, b in cuts if any(hit(a, b, x, y) for x, y in guard)]
    audio_state=snapshot.get('audio_state',{})
    disabled=[]
    if any(r.get('index')==1 and r.get('enabled') is False for r in audio_state.get('tracks',[])):
        disabled.append('A1-disabled')
    for row in audio_state.get('clips',[]):
        if row.get('track')==1 and row.get('enabled') is False and any(hit(row['start'],row['end'],a,b) for a,b in guard):
            disabled.append([row['start'],row['end']])
    errors = []
    actual_track_subs = [c for c in snapshot['tracks']['subtitle'] if c['track'] == track]
    use_full_captions = bool(deleted_groups) and len(actual_track_subs) == len(ledger['caption_templates'])
    caption_ledger = ledger if use_full_captions else effective_ledger
    caption_cues = baseline['cues'] if use_full_captions else effective_cues
    try:
        manifest = build_manifest(caption_ledger, snapshot, track)
        errors += verify_caption_lineage(caption_cues, manifest['rows'], ledger['approved_structural'])
        errors += compare_caption_readback(manifest['rows'], snapshot['tracks']['subtitle'], track)
    except ValueError as exc:
        manifest = None
        errors.append(('caption-mapping', str(exc)))
    result = {'policy': POLICY, 'handoff_id': handoff['handoff_id'], 'language': handoff['language'],
              'project_id': snapshot['project_id'], 'timeline_id': snapshot['timeline_id'],
              'timeline_revision': snapshot['fingerprint'], 'baseline': ledger['baseline'], 'ledger': record(ledger_path),
              'audio_provenance': record(provenance_path) if provenance_path.exists() else None,
              'conservation': conservation, 'unknown_audio': unknown, 'unknown_speech': unknown_speech,
              'remaining_source_removals':removed_source_intervals(handoff,placements),
              'disabled_speech':disabled,
              'protected_speech_frames': guard, 'cuts': list(cuts), 'cuts_touching_speech': cut_hits,
              'caption_errors': errors, 'manifest': manifest,
              'limitation': '源映射和5.1质量决定保护范围；未证明同账户不可绕过；原生变速/音频属性适配仍待独立实测。'}
    result['status'] = 'passed' if conservation['status'] == 'pass' and not (unknown_speech or cut_hits or errors or disabled) else 'blocked'
    return result


def require_audit(root, handoff, snapshot, *, track=1, cuts=()):
    report = audit(root, handoff, snapshot, track=track, cuts=cuts)
    snapshot_path = Path(root)/'integrity'/('snapshot-'+snapshot['fingerprint']+'.json')
    if snapshot_path.exists():
        previous = load(snapshot_path)
        require({k:v for k,v in previous.items() if k != 'captured_at'} ==
                {k:v for k,v in snapshot.items() if k != 'captured_at'},
                '同修订完整性快照内容不同，不能覆盖旧证据')
    else:
        adopt(snapshot_path, snapshot)
    report['inputs'] = {'root': str(Path(root).resolve()), 'snapshot': record(snapshot_path)}
    path = Path(root)/'integrity'/('check-'+digest(report)+'.json')
    adopt(path, report)
    require(report['status'] == 'passed', '内容完整性未通过，保留现场/正文并核对原回片；报告：'+str(path))
    return record(path)
