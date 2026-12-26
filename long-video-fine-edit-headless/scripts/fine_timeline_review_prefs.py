"""Apply course-scoped human timeline review edits across languages during Resolve import.

Stores language-independent edits in ``silence-preferences.json`` under
``shared_timeline_review_edits`` (e.g. replacing dubbed chanting segments with
original bottom-plate V1+A1 and realigning that language's translated subtitles
to the original chanting timestamps, trimming or deleting shared inserts, and
snapping the opening subtitle to frame 0).
"""
from copy import deepcopy
from pathlib import Path
import re

from fine_runtime import bound_file, fingerprint, load, require

TIMELINE_REVIEW_EDITS_POLICY = 'course-timeline-review-edits-v1'


def validate_timeline_review_edits(edits):
    """Validate optional ``shared_timeline_review_edits`` section of silence-preferences.json."""
    if edits is None:
        return None
    require(isinstance(edits, dict) and edits.get('policy') == TIMELINE_REVIEW_EDITS_POLICY,
            f'跨语种时间线审阅偏好版本不符（应为 {TIMELINE_REVIEW_EDITS_POLICY}）')
    if edits.get('approved_by_human') is not True:
        # Unconfirmed draft is allowed to exist in file without crashing, but will NEVER be auto-applied.
        return edits
    replacements = edits.get('replace_dub_with_original') or []
    require(isinstance(replacements, list), 'replace_dub_with_original 须为列表')
    for row in replacements:
        require(isinstance(row, dict) and row.get('edit_id') and isinstance(row.get('ordinal'), int),
                f'原声替换规则缺少 edit_id 或 ordinal：{row!r}')
        sf = row.get('original_source_frames')
        require(isinstance(sf, list) and len(sf) == 2 and all(type(x) is int for x in sf) and 0 <= sf[0] < sf[1],
                f"原声替换规则 {row.get('edit_id')} 源帧范围无效：{sf!r}")
        cues = row.get('cue_offsets') or []
        require(isinstance(cues, list), f"原声替换规则 {row.get('edit_id')} cue_offsets 须为列表")
        dur = sf[1] - sf[0]
        prev_e = 0
        for c in cues:
            require(isinstance(c, dict) and c.get('cue_id') and isinstance(c.get('offset_frames'), list)
                    and len(c['offset_frames']) == 2,
                    f"原声替换规则 {row.get('edit_id')} 字幕偏置条目无效：{c!r}")
            oa, ob = int(c['offset_frames'][0]), int(c['offset_frames'][1])
            require(0 <= prev_e <= oa < ob <= dur,
                    f"原声替换规则 {row.get('edit_id')} 字幕 {c['cue_id']} 偏置越界或乱序：[{oa},{ob}) / {dur}")
            prev_e = ob
    overrides = edits.get('insert_overrides') or []
    require(isinstance(overrides, list), 'insert_overrides 须为列表')
    for ov in overrides:
        require(isinstance(ov, dict) and ov.get('action') in ('trim_head', 'trim_tail', 'delete')
                and (ov.get('event_id') or ov.get('asset_id')),
                f'中插覆写规则无效：{ov!r}')
        if ov['action'] in ('trim_head', 'trim_tail'):
            frames = ov.get('frames')
            require(type(frames) is int and frames > 0, f'中插修剪帧数须为正整数：{ov!r}')
    return edits


def _interp_kf(kfs, f_target):
    prev_f, prev_v = kfs[0]
    for cur_f, cur_v in kfs[1:]:
        if cur_f >= f_target:
            if cur_f == prev_f:
                return round(cur_v, 3)
            t = (f_target - prev_f) / (cur_f - prev_f)
            return round(prev_v + (cur_v - prev_v) * t, 3)
        prev_f, prev_v = cur_f, cur_v
    return round(prev_v, 3)


def _trim_keyframes(kfs, trim_front, new_dur):
    """Slice and re-anchor clip-relative gain_keyframes after trimming front/tail."""
    if not kfs:
        return None
    end_f = trim_front + new_dur - 1
    out = [[0, _interp_kf(kfs, trim_front)]]
    for f, v in kfs:
        if trim_front < f < end_f:
            out.append([f - trim_front, v])
    if new_dur > 1:
        out.append([new_dur - 1, _interp_kf(kfs, end_f)])
    return out


def _apply_ripple_edit_tracks(model, overlays, cues, video_fades, *,
                              old_start, old_end, new_dur,
                              replacement_v1, replacement_a1,
                              replacement_v2, replacement_a2,
                              cue_overrides=None):
    """Replace [old_start, old_end) across all tracks with [old_start, old_start + new_dur) and ripple downstream."""
    require(0 <= old_start <= old_end <= model['main_frames'],
            f'替换区间越界：[{old_start}, {old_end}) / {model["main_frames"]}')
    require(new_dur >= 0, '新片段时长不能为负')
    delta = new_dur - (old_end - old_start)
    new_end = old_start + new_dur
    old_main = model['main_frames']
    new_main = old_main + delta

    def shift_pos(f):
        if f >= old_end:
            return f + delta
        if f > old_start:
            return min(new_end, max(old_start, f))
        return f

    # 1. Video tracks (V1 & V2; preserve V3 reserve shifted by delta if present)
    new_video = []
    for track_idx in sorted({r['track'] for r in model['tracks']['video']}):
        rows = [r for r in model['tracks']['video'] if r['track'] == track_idx]
        if track_idx not in (1, 2):
            for r in rows:
                sh = deepcopy(r)
                sh['start'] += delta
                sh['end'] += delta
                new_video.append(sh)
            continue
        rep = replacement_v1 if track_idx == 1 else replacement_v2
        inserted = False
        for r in rows:
            s, e = r['start'], r['end']
            if e <= old_start:
                new_video.append(deepcopy(r))
            elif s >= old_end:
                if not inserted:
                    if rep is not None:
                        new_video.append(deepcopy(rep))
                    inserted = True
                sh = deepcopy(r)
                sh['start'] += delta
                sh['end'] += delta
                if 'audio_links' in sh:
                    sh['audio_links'] = [[a + delta, b + delta] for a, b in sh['audio_links']]
                new_video.append(sh)
            else:
                # Clip overlaps [old_start, old_end)
                if s < old_start:
                    left = deepcopy(r)
                    left['end'] = old_start
                    left['audio_links'] = [[s, old_start]]
                    new_video.append(left)
                if not inserted:
                    if rep is not None:
                        new_video.append(deepcopy(rep))
                    inserted = True
                if e > old_end:
                    right = deepcopy(r)
                    trim_front = old_end - s
                    right['start'] = new_end
                    right['end'] = e + delta
                    right['src'] = r['src'] + trim_front
                    right['audio_links'] = [[right['start'], right['end']]]
                    new_video.append(right)
        if not inserted and rep is not None:
            new_video.append(deepcopy(rep))

    # 2. Audio tracks (A1 & A2)
    new_audio = []
    for track_idx in sorted({r['track'] for r in model['tracks']['audio']}):
        rows = [r for r in model['tracks']['audio'] if r['track'] == track_idx]
        rep = replacement_a1 if track_idx == 1 else replacement_a2
        inserted = False
        for r in rows:
            s, e = r['start'], r['end']
            if e <= old_start:
                new_audio.append(deepcopy(r))
            elif s >= old_end:
                if not inserted:
                    if rep is not None:
                        new_audio.append(deepcopy(rep))
                    inserted = True
                sh = deepcopy(r)
                sh['start'] += delta
                sh['end'] += delta
                new_audio.append(sh)
            else:
                if s < old_start:
                    left = deepcopy(r)
                    left['end'] = old_start
                    if left.get('gain_keyframes'):
                        left['gain_keyframes'] = _trim_keyframes(left['gain_keyframes'], 0, old_start - s)
                    new_audio.append(left)
                if not inserted:
                    if rep is not None:
                        new_audio.append(deepcopy(rep))
                    inserted = True
                if e > old_end:
                    right = deepcopy(r)
                    trim_front = old_end - s
                    right['start'] = new_end
                    right['end'] = e + delta
                    right['src'] = r['src'] + trim_front
                    if right.get('gain_keyframes'):
                        right['gain_keyframes'] = _trim_keyframes(
                            right['gain_keyframes'], trim_front, right['end'] - right['start'],
                        )
                    new_audio.append(right)
        if not inserted and rep is not None:
            new_audio.append(deepcopy(rep))

    # 3. Subtitles (snapshot['tracks']['subtitle'] and native display cues in lockstep)
    cue_overrides = cue_overrides or {}
    new_subs = []
    new_cues = []
    for s_row, cue in zip(model['tracks']['subtitle'], cues, strict=True):
        cid = str(s_row['cue_id'])
        ns = deepcopy(s_row)
        nc = deepcopy(cue)
        if cid in cue_overrides:
            a, b = cue_overrides[cid]
        elif s_row['end'] <= old_start:
            a, b = s_row['start'], s_row['end']
        elif s_row['start'] >= old_end:
            a, b = s_row['start'] + delta, s_row['end'] + delta
        else:
            a, b = shift_pos(s_row['start']), shift_pos(s_row['end'])
        if a < b:
            ns['start'], ns['end'] = a, b
            nc['start'], nc['end'] = a, b
            new_subs.append(ns)
            new_cues.append(nc)

    # 4. Markers
    new_markers = {}
    for k, m in (model.get('markers') or {}).items():
        f = int(k)
        dur = int(m.get('duration', 1))
        if f >= old_end:
            nf = f + delta
        elif f + dur <= old_start:
            nf = f
        elif new_dur == 0 and f >= old_start and f < old_end:
            continue
        else:
            nf = shift_pos(f)
        if 0 <= nf < new_main:
            new_markers[str(nf)] = deepcopy(m)

    # 5. V4 Overlays
    new_overlays = {}
    for track_idx, rows in overlays.items():
        updated = []
        for idx, (a, b, path) in enumerate(rows):
            is_last = (idx == len(rows) - 1) and (b == old_main)
            if b <= old_start:
                na, nb = a, b
            elif a >= old_end:
                na, nb = a + delta, b + delta
            elif a <= old_start and b >= old_end:
                na, nb = a, b + delta
            else:
                na, nb = shift_pos(a), shift_pos(b)
            if is_last:
                nb = new_main
            if na < nb:
                updated.append((na, nb, path))
        new_overlays[track_idx] = updated

    # 6. Video fades
    new_fades = []
    for item in video_fades:
        vf = deepcopy(item)
        a, b = vf['frames']
        if vf['track'] == 1:
            is_head = (a == 0)
            is_tail = (b == old_main)
            if b <= old_start:
                new_fades.append(vf)
            elif a >= old_end:
                vf['frames'] = [a + delta, b + delta]
                new_fades.append(vf)
            elif a == old_start and b == old_end and new_dur == 0:
                # Tail fade on a deleted clip (e.g. deleted ending 念咒006)
                continue
            elif is_tail and replacement_v1 is not None and replacement_v1['end'] == new_main:
                vf['frames'] = [replacement_v1['start'], replacement_v1['end']]
                new_fades.append(vf)
            elif is_head and replacement_v1 is not None and replacement_v1['start'] == 0:
                vf['frames'] = [replacement_v1['start'], replacement_v1['end']]
                new_fades.append(vf)
            else:
                na, nb = shift_pos(a), shift_pos(b)
                if na < nb:
                    vf['frames'] = [na, nb]
                    new_fades.append(vf)
        else:
            is_last = (b == old_main)
            if b <= old_start:
                na, nb = a, b
            elif a >= old_end:
                na, nb = a + delta, b + delta
            elif a <= old_start and b >= old_end:
                na, nb = a, b + delta
            else:
                na, nb = shift_pos(a), shift_pos(b)
            if is_last:
                nb = new_main
            if na < nb:
                vf['frames'] = [na, nb]
                new_fades.append(vf)

    model['tracks'] = {'video': new_video, 'audio': new_audio, 'subtitle': new_subs}
    model['markers'] = new_markers
    model['main_frames'] = new_main
    model['end'] = model['end'] + delta
    return model, new_overlays, new_cues, new_fades


def _sync_audio_links(model):
    """Preserve all V1/V2/A1/A2 clip & scene-cut boundaries and sync V1/V2 audio_links."""
    for track_idx in (1, 2):
        a_spans = [(r['start'], r['end']) for r in model['tracks']['audio'] if r['track'] == track_idx]
        for v in model['tracks']['video']:
            if v['track'] != track_idx:
                continue
            contained = [[a, b] for a, b in a_spans if v['start'] <= a < b <= v['end']]
            v['audio_links'] = contained


def _norm_media_path(path):
    if not path:
        return ''
    try:
        return str(Path(path).resolve()).casefold()
    except OSError:
        return str(path).casefold()


def _mark_duplicate_source_overlaps(model, *, handoff, source_reference):
    """Emit Sky (sky-blue) range markers when adjacent V1 clips repeat source frames."""
    path_info = {}
    for seg in (handoff or {}).get('segments') or []:
        ord_val = seg.get('ordinal')
        p = (seg.get('video') or {}).get('path')
        if ord_val is not None and p:
            path_info[_norm_media_path(p)] = (int(ord_val), 'dub')
    orig_segs = ((source_reference or {}).get('original') or {}).get('segments') or {}
    for ord_key, entry in orig_segs.items():
        if isinstance(entry, dict) and entry.get('path'):
            try:
                path_info[_norm_media_path(entry['path'])] = (int(ord_key), 'original')
            except (TypeError, ValueError):
                pass
    fps_raw = (model.get('settings') or {}).get('timelineFrameRate', '50')
    try:
        fps = float(fps_raw)
    except (TypeError, ValueError):
        fps = 50.0
    v1 = sorted((r for r in model['tracks']['video'] if r['track'] == 1), key=lambda r: r['start'])
    markers = model.setdefault('markers', {})
    main_frames = int(model.get('main_frames', 0))
    for a, b in zip(v1, v1[1:]):
        pa, pb = _norm_media_path(a.get('path')), _norm_media_path(b.get('path'))
        ia, ib = path_info.get(pa), path_info.get(pb)
        same_segment = (pa and pa == pb) or (ia is not None and ib is not None and ia[0] == ib[0])
        if not same_segment:
            continue
        a_src_end = a['src'] + (a['end'] - a['start'])
        b_src_start = b['src']
        b_src_end = b['src'] + (b['end'] - b['start'])
        if b_src_start >= a_src_end:
            continue
        ov_src_lo = max(a['src'], b_src_start)
        ov_src_hi = min(a_src_end, b_src_end)
        ov = ov_src_hi - ov_src_lo
        if ov <= 0:
            continue
        # When dub overruns before an original-chanting splice, mark the dub overhang before the join;
        # otherwise mark the repeated span starting at the join.
        if ia and ib and ia[1] == 'dub' and ib[1] == 'original':
            mark_start = max(a['start'], a['end'] - ov)
            mark_end = a['end']
        else:
            mark_start = b['start']
            mark_end = min(b['end'], b['start'] + ov)
        mark_start = max(0, min(mark_start, max(0, main_frames - 1)))
        mark_end = max(mark_start + 1, min(mark_end, main_frames))
        dur = mark_end - mark_start
        if str(mark_start) not in markers:
            markers[str(mark_start)] = {
                'color': 'Sky',
                'name': 'duplicate',
                'duration': dur,
                'note': (
                    f'重复片段：接缝第 {b["start"]} 帧处源帧回跳重叠 {ov} 帧（{ov / fps:.2f}s），'
                    f'重复源帧 [{ov_src_lo}, {ov_src_hi})，请人工核对画面重复并决定补镜或调整。'
                ),
                'customData': '',
            }


def _resolve_original_segment_path(ordinal, handoff, source_reference):
    orig_segs = (source_reference.get('original') or {}).get('segments') or {}
    oseg = orig_segs.get(str(ordinal)) or {}
    path = oseg.get('path') or (oseg.get('media') or {}).get('path')
    require(path and Path(path).is_file(), f'找不到第 {ordinal} 段底板原片素材：{path}')
    return str(Path(path).resolve())


def _segment_v1_bounds(model, ordinal, handoff, source_reference):
    """Return (first_start, last_end) on V1 belonging to segment `ordinal` (dub or original)."""
    seg = next((s for s in handoff.get('segments') or () if int(s['ordinal']) == int(ordinal)), None)
    require(seg is not None, f'handoff 缺少第 {ordinal} 段')
    paths = {str(Path(seg['video']['path']).resolve()).casefold()}
    orig_segs = (source_reference.get('original') or {}).get('segments') or {}
    oseg = orig_segs.get(str(ordinal)) or {}
    opath = oseg.get('path') or (oseg.get('media') or {}).get('path')
    if opath:
        paths.add(str(Path(opath).resolve()).casefold())
    hits = [r for r in model['tracks']['video']
            if r['track'] == 1 and r.get('path') and str(Path(r['path']).resolve()).casefold() in paths]
    require(hits, f'时间线 V1 找不到第 {ordinal} 段素材')
    return hits[0]['start'], hits[-1]['end']


def apply_timeline_review_edits(snapshot, overlays, cues, video_fades, *,
                                handoff, source_reference, preferences):
    """Deterministically apply ONLY human-confirmed course timeline review edits to any language's timeline.

    Unconfirmed files, unconfirmed blocks, and unconfirmed individual rules are skipped and fall back to standard rules.
    """
    if not isinstance(preferences, dict) or preferences.get('approved_by_human') is not True:
        return snapshot, overlays, cues, video_fades, []
    edits = preferences.get('shared_timeline_review_edits')
    if not edits or edits.get('approved_by_human') is not True:
        return snapshot, overlays, cues, video_fades, []
    validate_timeline_review_edits(edits)

    model = deepcopy(snapshot)
    cur_overlays = deepcopy(overlays)
    cur_cues = deepcopy(cues)
    cur_fades = deepcopy(video_fades)
    applied = []

    # 1. Replace dubbed segments with original bottom-plate V1+A1 & realign subtitles (per-item confirmation required!)
    for row in edits.get('replace_dub_with_original') or ():
        if row.get('approved_by_human') is not True:
            continue
        ordinal = int(row['ordinal'])
        orig_path = _resolve_original_segment_path(ordinal, handoff, source_reference)
        sa, sb = int(row['original_source_frames'][0]), int(row['original_source_frames'][1])
        orig_dur = sb - sa
        sub_by_id = {str(s['cue_id']): s for s in model['tracks']['subtitle']}
        seg_start, seg_end = _segment_v1_bounds(model, ordinal, handoff, source_reference)

        # Determine exact [old_start, old_end) on THIS language's timeline
        if row.get('starts_at_segment_start'):
            old_start = seg_start
        elif row.get('anchor_after_cue_id') and str(row['anchor_after_cue_id']) in sub_by_id:
            old_start = int(sub_by_id[str(row['anchor_after_cue_id'])]['end'])
        else:
            first_cid = str(row['cue_offsets'][0]['cue_id'])
            require(first_cid in sub_by_id, f"时间线缺少字幕 {first_cid}")
            old_start = int(sub_by_id[first_cid]['start'])

        if row.get('extend_to_segment_end'):
            old_end = seg_end
        elif row.get('anchor_before_cue_id') and str(row['anchor_before_cue_id']) in sub_by_id:
            old_end = int(sub_by_id[str(row['anchor_before_cue_id'])]['start'])
        else:
            last_cid = str(row['cue_offsets'][-1]['cue_id'])
            require(last_cid in sub_by_id, f"时间线缺少字幕 {last_cid}")
            old_end = int(sub_by_id[last_cid]['end'])

        require(0 <= old_start < old_end <= model['main_frames'],
                f"原声替换 {row['edit_id']} 边界无效：[{old_start}, {old_end})")

        new_end = old_start + orig_dur
        rep_v1 = {
            'path': orig_path, 'name': Path(orig_path).name,
            'start': old_start, 'end': new_end, 'src': sa, 'track': 1,
            'audio_links': [[old_start, new_end]],
        }
        rep_v2 = {
            'path': orig_path, 'name': Path(orig_path).name,
            'start': old_start, 'end': new_end, 'src': sa, 'track': 2,
            'audio_links': [[old_start, new_end]],
        }
        rep_a1 = {
            'path': orig_path, 'name': Path(orig_path).name,
            'start': old_start, 'end': new_end, 'src': sa, 'track': 1,
            'gain_db': float(row.get('gain_db', -8.0)),
            'fade_in_frames': int(row.get('fade_in_frames', 0)),
            'fade_out_frames': int(row.get('fade_out_frames', 0)),
            'channel_mapping': {'track_mapping': {'1': {'channel_idx': [1, 2], 'mute': False}}},
        }
        if row.get('gain_keyframes'):
            rep_a1['gain_db'] = 0
            rep_a1['gain_keyframes'] = deepcopy(row['gain_keyframes'])
        rep_a2 = {
            'path': orig_path, 'name': Path(orig_path).name,
            'start': old_start, 'end': new_end, 'src': sa, 'track': 2,
            'gain_db': 0,
        }
        cue_overrides = {}
        for c in row.get('cue_offsets') or ():
            cid = str(c['cue_id'])
            if cid in sub_by_id:
                oa, ob = int(c['offset_frames'][0]), int(c['offset_frames'][1])
                cue_overrides[cid] = (old_start + oa, old_start + ob)

        model, cur_overlays, cur_cues, cur_fades = _apply_ripple_edit_tracks(
            model, cur_overlays, cur_cues, cur_fades,
            old_start=old_start, old_end=old_end, new_dur=orig_dur,
            replacement_v1=rep_v1, replacement_a1=rep_a1,
            replacement_v2=rep_v2, replacement_a2=rep_a2,
            cue_overrides=cue_overrides,
        )
        applied.append({
            'kind': 'replace_dub_with_original',
            'edit_id': row['edit_id'],
            'old_frames': [old_start, old_end],
            'new_frames': [old_start, new_end],
            'delta_frames': orig_dur - (old_end - old_start),
            'realigned_cues': len(cue_overrides),
        })

    # 2. Insert overrides (trim_head / trim_tail / delete on shared course inserts)
    inserts_by_event = {str(ins.get('event_id')): ins for ins in (handoff.get('inserts') or ())}
    inserts_by_asset = {str(ins.get('asset_id')): ins for ins in (handoff.get('inserts') or ()) if ins.get('asset_id')}
    for ov in edits.get('insert_overrides') or ():
        if ov.get('approved_by_human') is not True:
            continue
        ins = inserts_by_event.get(str(ov.get('event_id'))) or inserts_by_asset.get(str(ov.get('asset_id')))
        if ins is None or not (ins.get('media') or {}).get('path'):
            continue
        target_path = str(Path(ins['media']['path']).resolve()).casefold()
        v1_hits = [r for r in model['tracks']['video']
                   if r['track'] == 1 and r.get('path') and str(Path(r['path']).resolve()).casefold() == target_path]
        if not v1_hits:
            continue
        clip = v1_hits[0]
        cs, ce = clip['start'], clip['end']
        action = ov['action']
        if action == 'delete':
            model, cur_overlays, cur_cues, cur_fades = _apply_ripple_edit_tracks(
                model, cur_overlays, cur_cues, cur_fades,
                old_start=cs, old_end=ce, new_dur=0,
                replacement_v1=None, replacement_a1=None,
                replacement_v2=None, replacement_a2=None,
            )
            applied.append({
                'kind': 'insert_delete',
                'event_id': ov.get('event_id'), 'asset_id': ov.get('asset_id'),
                'removed_frames': [cs, ce], 'delta_frames': -(ce - cs),
            })
        elif action == 'trim_head':
            trim = int(ov['frames'])
            require(trim < (ce - cs), f"中插 {ov.get('asset_id') or ov.get('event_id')} 头部修剪超过片段总长")
            model, cur_overlays, cur_cues, cur_fades = _apply_ripple_edit_tracks(
                model, cur_overlays, cur_cues, cur_fades,
                old_start=cs, old_end=cs + trim, new_dur=0,
                replacement_v1=None, replacement_a1=None,
                replacement_v2=None, replacement_a2=None,
            )
            applied.append({
                'kind': 'insert_trim_head',
                'event_id': ov.get('event_id'), 'asset_id': ov.get('asset_id'),
                'removed_frames': [cs, cs + trim], 'delta_frames': -trim,
            })
        elif action == 'trim_tail':
            trim = int(ov['frames'])
            require(trim < (ce - cs), f"中插 {ov.get('asset_id') or ov.get('event_id')} 尾部修剪超过片段总长")
            model, cur_overlays, cur_cues, cur_fades = _apply_ripple_edit_tracks(
                model, cur_overlays, cur_cues, cur_fades,
                old_start=ce - trim, old_end=ce, new_dur=0,
                replacement_v1=None, replacement_a1=None,
                replacement_v2=None, replacement_a2=None,
            )
            applied.append({
                'kind': 'insert_trim_tail',
                'event_id': ov.get('event_id'), 'asset_id': ov.get('asset_id'),
                'removed_frames': [ce - trim, ce], 'delta_frames': -trim,
            })

    # 3. Snap first subtitle start to 0 if explicitly confirmed by human & within tolerance
    snap_cfg = edits.get('first_cue_snap_to_zero')
    if (isinstance(snap_cfg, dict) and snap_cfg.get('enabled') is True
            and snap_cfg.get('approved_by_human') is True and model['tracks']['subtitle']):
        max_f = int(snap_cfg.get('max_start_frames', 10))
        first_s = model['tracks']['subtitle'][0]
        first_c = cur_cues[0]
        if 0 < first_s['start'] <= max_f:
            old_s = first_s['start']
            first_s['start'] = 0
            first_c['start'] = 0
            applied.append({'kind': 'first_cue_snap_to_zero', 'old_start': old_s, 'new_start': 0})

    if not applied:
        return snapshot, overlays, cues, video_fades, []

    # Preserve all V1/V2/A1/A2 scene-cut & clip boundaries; only sync audio_links and flag duplicate overlaps.
    _sync_audio_links(model)
    _mark_duplicate_source_overlaps(model, handoff=handoff, source_reference=source_reference)
    # Re-snap V1 head/tail fades to actual V1 clip spans so Resolve resolve_fades matches exact items.
    v1_clips = [r for r in model['tracks']['video'] if r['track'] == 1]
    if v1_clips:
        first_v1, last_v1 = v1_clips[0], v1_clips[-1]
        snapped_fades = []
        for vf in cur_fades:
            if vf.get('track') == 1:
                a, b = vf['frames']
                if a == 0 and 'FadeIn' in (vf.get('fades') or {}):
                    vf = {**vf, 'frames': [first_v1['start'], first_v1['end']]}
                elif b == model['main_frames'] and 'FadeOut' in (vf.get('fades') or {}):
                    vf = {**vf, 'frames': [last_v1['start'], last_v1['end']]}
            snapped_fades.append(vf)
        cur_fades = snapped_fades
    for kind in ('video', 'audio'):
        for ti in (1, 2):
            tr = [r for r in model['tracks'][kind] if r['track'] == ti]
            prev = 0
            for r in tr:
                require(r['start'] == prev and r['end'] > prev,
                        f'套用跨语种审阅修改后 {kind}{ti} 出现间隙或重叠：{prev} -> {r["start"]}..{r["end"]}')
                prev = r['end']
            require(prev == model['main_frames'],
                    f'套用跨语种审阅修改后 {kind}{ti} 尾帧 {prev} != {model["main_frames"]}')
    prev_sub = 0
    for s_row, cue in zip(model['tracks']['subtitle'], cur_cues, strict=True):
        require(prev_sub <= s_row['start'] < s_row['end'] <= model['main_frames']
                and (s_row['start'], s_row['end']) == (cue['start'], cue['end']),
                f"套用跨语种审阅修改后字幕 {s_row['cue_id']} 时码乱序或越界")
        prev_sub = s_row['end']

    model['fingerprint'] = fingerprint(model)
    return model, cur_overlays, cur_cues, cur_fades, applied
