"""Index cached interpretation leads and validate source-bound semantic dispositions."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from fractions import Fraction
import math
from pathlib import Path

from course_plan import check_source, frame_cues, load, merge_ranges, require, sha
from resolve_revision import fingerprint, remaining
from speech_junctions import artifact


GAP_POLICY = 'subtitle-gap-cleanup-v1'
GAP_PURPOSE = 'subtitle_gap_cleanup'
CANDIDATE_SCOPE_POLICY = 'targeted-audio-candidates-v2'
GAP_EXCEPTIONS = {'substantive_speech', 'interaction', 'laughter', 'applause', 'award',
                  'host', 'meaningful_visual', 'speech_release', 'next_onset', 'pre_speech_gap'}


def caption_gaps(captions, frames):
    return [list(span) for span in remaining(0, frames, merge_ranges(captions))]


def gap_evidence(bundle, ref, span, decision, *, read=None):
    read = read or (lambda ref, kind: artifact(bundle, ref, kind))
    proof = read(ref, 'subtitle_gap_review')
    require(proof.get('confirmed') is True and proof.get('evidence_ref')
            and proof.get('decision') == decision and covers(proof.get('source_frames', []), span)
            and covers(proof.get('reviewed_range', []), span)
            and proof.get('subtitle_audio_matched') is True,
            '字幕空段须绑定对齐后的具体范围及逐段取舍')
    if decision == 'review':
        require(all(isinstance(proof.get(k), str) and proof[k].strip()
                    for k in ('conflict', 'missing_evidence', 'next_action')),
                '空段待核须列具体冲突、缺项和下一步')
        return proof
    require(proof.get('method') in ('joint_machine_review', 'human_listening', 'user_feedback')
            and proof.get('boundaries_verified') is True, '空段取舍须核准边界')
    for key, kind in (('audio_ref', 'raw_audio_analysis'), ('picture_ref', 'continuous_picture_review'),
                      ('semantic_ref', 'semantic_review')):
        data = read(proof.get(key), kind)
        require(data.get('confirmed') is True and data.get('evidence_ref')
                and covers(data.get('reviewed_range', []), span), '空段声画及内容证据不完整')
    if decision == 'keep':
        require(proof.get('exception_type') in GAP_EXCEPTIONS
                and isinstance(proof.get('retained_content'), str) and proof['retained_content'].strip(),
                '保留字幕空段须写清例外及实际内容')
    else:
        checks = proof.get('exception_checks', {})
        require(decision == 'delete' and all(checks.get(k) is False for k in GAP_EXCEPTIONS),
                '删除空段须先核清全部保留例外')
    return proof


def verified_gap_cleanup(turn, bundle, captions):
    if turn.get('purpose') != GAP_PURPOSE:
        return False
    span = [turn['start'], turn['end']]
    require(turn['action'] == 'delete'
            and all(turn.get(k) is False for k in ('protected', 'interaction', 'overlap', 'conflict'))
            and not any(span[0] < b and a < span[1] for a, b in captions),
            '空段清理侵入字幕或受保护内容')
    gap_evidence(bundle, turn.get('gap_review_ref'), span, 'delete')
    return True


def _build_interval_index(items, start_fn, end_fn):
    """Build a (starts, prefix_max_ends, ordered) index for O(log N + K) overlap/cover queries."""
    ordered = sorted(
        ((start_fn(item), end_fn(item), idx, item) for idx, item in enumerate(items)),
        key=lambda row: (row[0], row[1], row[2]),
    )
    starts = []
    max_ends = []
    cur_max = -1
    for s, e, _, _ in ordered:
        starts.append(s)
        if e > cur_max:
            cur_max = e
        max_ends.append(cur_max)
    return starts, max_ends, ordered


def _query_overlapping(index_tuple, a, b, *, preserve_order=False):
    starts, max_ends, ordered = index_tuple
    if not ordered or a >= b:
        return []
    hi = bisect_left(starts, b)
    lo = bisect_right(max_ends, a, 0, hi)
    if preserve_order:
        hits = [(ordered[i][2], ordered[i][3]) for i in range(lo, hi) if ordered[i][1] > a]
        if len(hits) > 1:
            hits.sort(key=lambda kv: kv[0])
        return [item for _, item in hits]
    return [ordered[i][3] for i in range(lo, hi) if ordered[i][1] > a]


def _query_covering(index_tuple, span, *, preserve_order=False):
    starts, max_ends, ordered = index_tuple
    if not ordered or len(span) != 2 or span[0] >= span[1]:
        return []
    s0, s1 = span
    hi = bisect_right(starts, s0)
    lo = bisect_left(max_ends, s1, 0, hi)
    if preserve_order:
        hits = [(ordered[i][2], ordered[i][3]) for i in range(lo, hi) if ordered[i][1] >= s1]
        if len(hits) > 1:
            hits.sort(key=lambda kv: kv[0])
        return [item for _, item in hits]
    return [ordered[i][3] for i in range(lo, hi) if ordered[i][1] >= s1]


def _merged_covers(merged, starts, span):
    if not merged or len(span) != 2 or span[0] >= span[1]:
        return False
    idx = bisect_right(starts, span[0]) - 1
    return idx >= 0 and merged[idx][1] >= span[1]


def _build_dispositions_index(bundle):
    turns = bundle.get('turns', [])
    actions = defaultdict(list)
    gap_cut_turns = []
    for turn in turns:
        actions[turn['action']].append([turn['start'], turn['end']])
        if turn.get('purpose') == GAP_PURPOSE and turn['action'] == 'delete':
            gap_cut_turns.append(turn)
    actions_idx = {}
    for action, spans in actions.items():
        merged = merge_ranges(spans)
        actions_idx[action] = (merged, [w[0] for w in merged])
    gap_cuts_idx = _build_interval_index(gap_cut_turns, lambda r: r['start'], lambda r: r['end'])
    return {'actions_idx': actions_idx, 'gap_cuts_idx': gap_cuts_idx}


def gap_retention(index, bundle, *, artifact_cache=None):
    """Audit every retained source-caption gap from existing aligned frame metadata."""
    reviewed = []
    cache = {} if artifact_cache is None else artifact_cache
    def read(ref, kind):
        key = ref, kind
        if key not in cache:
            cache[key] = artifact(bundle, ref, kind)
        return cache[key]

    turns_idx = _build_interval_index(bundle['turns'], lambda t: t['start'], lambda t: t['end'])
    for start, end in index['subtitle_gaps']:
        cursor = start
        for turn in _query_overlapping(turns_idx, start, end, preserve_order=True):
            a, b = max(start, turn['start']), min(end, turn['end'])
            if a >= b:
                continue
            require(a == cursor, '字幕空段取舍有缺口或重叠')
            cursor = b
            action = turn['action']
            require(action in ('delete', 'keep', 'review'), '字幕空段缺少取舍')
            if action != 'delete':
                ref = turn.get('gap_exception_ref') if action == 'keep' else turn.get('gap_review_ref')
                proof = gap_evidence(bundle, ref, [a,b], action, read=read)
                reviewed.append({'source_frames':[a,b], 'decision':action, 'evidence_ref':ref,
                                 'reason':proof.get('retained_content') or proof.get('conflict')})
        require(cursor == end, '字幕空段尾部尚未处理')
    return {'policy':GAP_POLICY, 'gap_count':len(index['subtitle_gaps']), 'retained':reviewed}


def covers(window, span):
    return len(window) == 2 and window[0] <= span[0] < span[1] <= window[1]


def checked_window(span, duration):
    require(isinstance(span, list) and len(span) == 2 and all(type(f) is int for f in span)
            and 0 <= span[0] < span[1] <= duration, f'无效源帧范围：{span}')
    return span


def atomize(signals, bounds=()):
    """Produce a disjoint union of all lanes, preserving the active reasons."""
    events = defaultdict(Counter, {f: Counter() for f in bounds})
    for a, b, reason in signals:
        if a < b:
            events[a][reason] += 1
            events[b][reason] -= 1
    active = Counter()
    points = sorted(events)
    for a, b in zip(points, points[1:]):
        active.update(events[a])
        reasons = sorted(k for k, count in active.items() if count > 0)
        if reasons:
            yield a, b, reasons


def caption_signals(speech, captions, *, include_continuous=True):
    covered = merge_ranges(captions)
    ends = [b for _, b in captions]
    for a, b in speech:
        for x, y in remaining(a, b, covered):
            yield x, y, 'subtitle_gap'
        for i in range(bisect_right(ends, a), len(captions)):
            x, y = captions[i]
            if x >= b:
                break
            # A new onset within the cue, or continuous speech at its trailing edge.
            if x < a < y or a < y < b:
                yield max(a, x), min(b, y), 'speech_under_caption'
            elif include_continuous:
                # A seamless speaker change may produce no VAD onset at all.
                yield max(a, x), min(b, y), 'continuous_voice_under_caption'


def gap_boundary_signals(speech, captions, frames, fps):
    """Locate voiced crossings of real caption gaps, not ordinary cue boundaries.

    These are review windows, not proposed cut limits. A review that cannot settle
    the crossing must still request the missing source context before editing.
    """
    margin = math.ceil(Fraction(fps))
    edges = sorted({f for gap in caption_gaps(captions, frames) for f in gap if 0 < f < frames})
    if not edges or not speech:
        return
    ordered_speech = sorted((a, b) for a, b in speech)
    s_starts = []
    s_max_ends = []
    cur_max = -1
    for a, b in ordered_speech:
        s_starts.append(a)
        if b > cur_max:
            cur_max = b
        s_max_ends.append(cur_max)
    for frame in edges:
        hi = bisect_left(s_starts, frame)
        lo = bisect_right(s_max_ends, frame, 0, hi)
        if any(ordered_speech[i][1] > frame for i in range(lo, hi)):
            yield max(0, frame-margin), min(frames, frame+margin), 'subtitle_gap_boundary'


def voiced_windows(speech, manifest, course_hash):
    fps = Fraction(manifest['source']['rate'])
    frames = manifest['source']['frames']
    from speech_evidence import audio_binding
    same_source = (speech.get('audio_binding') == audio_binding(manifest) if speech.get('audio_binding')
                   else speech['course_sha256'] == course_hash)
    require(same_source
            and speech['source_frames'] == frames
            and {'mix','left','right'} <= set(speech['channels']), '候选输入不属于同版全源覆盖')
    sample_rate = speech['sample_rate']
    require(type(sample_rate) is int and sample_rate > 0, '发声索引采样率无效')
    by_channel = {}
    for channel in ('mix', 'left', 'right'):
        data = speech['channels'][channel]
        require(type(data['samples']) is int and data['samples'] > 0, f'{channel} 缺少解码后的原音轨')
        by_channel[channel] = [[max(0, math.floor(Fraction(a,sample_rate)*fps)),
                                min(frames, math.ceil(Fraction(b,sample_rate)*fps))]
                               for a,b in data['interval_samples'] if 0 <= a < b <= data['samples']]
        require(len(by_channel[channel]) == len(data['interval_samples']), '发声区间无效')
        by_channel[channel] = [[a,b] for a,b in by_channel[channel] if a < b]
    return by_channel


def candidate_index(course, run):
    manifest = load(course)
    fps = Fraction(manifest['source']['rate'])
    frames = manifest['source']['frames']
    course_hash = sha(course)
    speech_path, scenes_path = run/'speech.json', run/'scenes.json'
    speech, scenes = load(speech_path), load(scenes_path)
    require(scenes['course_sha256']==course_hash, '镜头分类不属于当前课程')
    by_channel = voiced_windows(speech,manifest,course_hash)
    captions = [(a,b) for a,b,_ in frame_cues(check_source(manifest),fps,frames)]
    voiced = merge_ranges([span for spans in by_channel.values() for span in spans])
    gaps = caption_gaps(captions, frames)
    # VAD/caption continuity and camera changes remain cheap screening leads.
    # Neither alone demonstrates a speaker change or a subtitle/audio mismatch.
    leads = [(a,b,reason) for a,b,reason in caption_signals(voiced,captions)]
    signals = [(a,b,'subtitle_gap') for a,b in gaps]
    signals.extend(gap_boundary_signals(voiced,captions,frames,fps))
    # A channel onset remains useful even when the mixed signal has no intervening VAD gap.
    leads.extend(s for channel in by_channel.values() for s in caption_signals(channel,captions,include_continuous=False)
                 if s[2]=='speech_under_caption')
    for channel in by_channel.values():
        signals.extend(gap_boundary_signals(channel,captions,frames,fps))
    for hit in speech.get('voice_matches', []):
        if hit.get('scores') and hit['scores'][0][0] != 'lecturer':
            a,b = checked_window([hit['start'],hit['end']],frames)
            signals.append((a,b,'voice_role_hint'))
    hints = scenes.get('interpretation_hints', [])
    for hint in hints:
        a,b = checked_window(hint['source_frames'],frames)
        require(hint.get('reason') and hint.get('kind') in ('mouth','gesture','interaction','speaker_change'),
                '画面疑点缺少范围或依据')
        signals.append((a,b,'picture_'+hint['kind']))
    margin = math.ceil(fps)
    for shot in scenes['shots'][1:]:
        f = shot['start']
        leads.append((max(0,f-margin),min(frames,f+margin),'shot_change'))
    candidates = [{'id':f'src:{a}:{b}','source_frames':[a,b],'reasons':reasons}
                  for a,b,reasons in atomize(signals, (f for c in captions for f in c))]
    screening = [{'source_frames':[a,b],'reasons':reasons}
                 for a,b,reasons in atomize(leads, (f for c in captions for f in c))]
    return {'policy':'interpretation-candidates-v1','course_sha256':course_hash,'source_frames':frames,
            'candidate_scope_policy':CANDIDATE_SCOPE_POLICY,'screening_leads':screening,
            'speech_sha256':sha(speech_path),'scenes_sha256':sha(scenes_path),
            'scanned_source_frames':[0,frames], 'voiced_source_ranges':voiced,
            'gap_policy':GAP_POLICY, 'subtitle_gaps':gaps,
            'picture_hints':hints,'candidates':candidates}


def verify_voice(ref, span, course_hash, *, interpreter=False, read):
    role = read(ref,'role_match_review')
    report = read(role['voice_evidence_ref'],'same_course_voice_scores')
    references = report.get('references', {})
    require(role.get('confirmed') is True and role.get('evidence_ref')
            and covers(role.get('reviewed_range',[]),span)
            and report.get('course_sha256') == course_hash and report.get('model')
            and references.get('lecturer') and len(references) >= 2
            and all(rows for rows in references.values())
            and any(row.get('scores') and any(name == role.get('actual_speaker') and name in references
                                               for name,_ in row['scores'])
                    and any(row['end']<=a or b<=row['start'] for a,b in references.get(role.get('actual_speaker'), []))
                    and row['start'] < span[1] and span[0] < row['end']
                    for row in report.get('voice_matches', [])),
            '缺少覆盖本段的同课真实声纹窗口和参照')
    if interpreter:
        require(role.get('actual_speaker') == 'interpreter' and references.get('interpreter'),
                '确认重复译文须有同课译员参照及角色结论')


def dispositions(index, bundle, *, residual=False, artifact_cache=None, audit_turns=True, dependency_cache=None, _precomputed=None):
    """Validate exact per-window partitions. Semantic findings come from the Agent."""
    reviewed = bundle.get('findings', [])
    require(isinstance(reviewed, list), '候选回执须逐窗登记')
    by_id = {row['id']:row for row in reviewed}
    require(len(by_id) == len(reviewed) and set(by_id) == {c['id'] for c in index['candidates']},
            '候选有漏项、重复或引用了旧范围')
    pre = _build_dispositions_index(bundle) if _precomputed is None else _precomputed
    actions_idx = pre['actions_idx']
    gap_cuts_idx = pre['gap_cuts_idx']
    allowed = {'non_repeat','no_speech','uncertain',
               'repeat' if residual else 'planned_cut'}
    if residual and index.get('gap_policy') == GAP_POLICY:
        allowed.add('gap_cleanup')
    result = []
    evidence = {} if artifact_cache is None else artifact_cache
    dependency_hashes={} if dependency_cache is None else dependency_cache

    def cached_artifact(ref, kind):
        key = (ref, kind)
        if key not in evidence:
            evidence[key] = artifact(bundle, ref, kind)
        return evidence[key]

    for candidate in index['candidates']:
        a,b = candidate['source_frames']
        pieces = by_id[candidate['id']]['parts']
        require(pieces, f'候选无细分取舍：{candidate["id"]}')
        cursor = a
        for row in pieces:
            proof_files = {}

            def read(ref, kind):
                data = cached_artifact(ref, kind)
                entry = bundle['evidence_files'][ref]
                proof_files[entry['path']] = entry['sha256']
                return data

            span = row['source_frames']
            require(isinstance(span,list) and len(span)==2 and all(type(f) is int for f in span)
                    and span[0] == cursor and cursor < span[1] <= b, '候选细分有缺口、重叠或越界')
            cursor = span[1]
            outcome = row['outcome']
            require(outcome in allowed and row.get('reason','').strip(), '候选缺少明确判断或原因')
            audio = read(row['audio_ref'],'raw_audio_analysis')
            require(audio.get('confirmed') is True and audio.get('evidence_ref')
                    and covers(audio.get('reviewed_range',[]),span),
                    '候选原声证据不覆盖本段')
            if audio.get('contract')=='prepared-local-review-v1':
                proof_files.update(local_audio_proof(audio,span,hash_cache=dependency_hashes))
            if outcome == 'uncertain':
                require(row.get('conflict','').strip(), '待核范围须写清定点核实后仍存在的证据冲突或缺项')
            elif outcome == 'gap_cleanup':
                require('subtitle_gap' in candidate['reasons'], '空段清理不能侵入字幕覆盖')
                gap_evidence(bundle, row.get('gap_review_ref'), span, 'delete', read=read)
            elif outcome == 'no_speech':
                require(audio.get('audible_speech') is False, '无声判断缺少原声依据')
            elif outcome in ('non_repeat','repeat'):
                semantic = read(row['semantic_ref'],'semantic_review')
                require(semantic.get('confirmed') is True and semantic.get('evidence_ref')
                        and covers(semantic.get('reviewed_range',[]),span)
                        and semantic.get('repeat_interpretation') is (outcome == 'repeat'),
                        '须核对实际发言与前后句意')
                # A confirmed interaction or other plainly non-repeated speech can be protected
                # on contextual evidence when a short speaker cannot be reliably enrolled.
                if row.get('role_ref') or outcome == 'repeat' or not semantic.get('independent_content'):
                    verify_voice(row.get('role_ref'),span,index['course_sha256'],
                                 interpreter=outcome=='repeat',read=read)
            if not residual:
                has_gap_cut = bool(_query_covering(gap_cuts_idx, span)) if outcome == 'no_speech' else False
                expect = 'delete' if has_gap_cut else {
                    'non_repeat':'keep','no_speech':'keep','uncertain':'review','planned_cut':'delete'}[outcome]
                act_entry = actions_idx.get(expect)
                require(bool(act_entry) and _merged_covers(act_entry[0], act_entry[1], span),
                        f'候选取舍和底稿轮次不一致：{candidate["id"]} {span}')
            if (residual and index.get('gap_policy') == GAP_POLICY and 'subtitle_gap' in candidate['reasons']
                    and outcome in ('non_repeat', 'no_speech')):
                proof = gap_evidence(bundle, row.get('gap_exception_ref'), span, 'keep', read=read)
                row = {**row, 'gap_retained_content':proof['retained_content'],
                       'gap_exception_type':proof['exception_type']}
            result.append({**row,'candidate_id':candidate['id'],'proof_files':proof_files,
                           **({'candidate_scope_policy':index['candidate_scope_policy']}
                              if index.get('candidate_scope_policy') else {})})
        require(cursor == b, '候选尾部仍有漏核')
    if not residual and audit_turns:
        for turn in bundle['turns']:
            if turn['action'] == 'delete' and turn.get('purpose') == 'repeat_interpretation':
                verify_voice(turn['evidence']['role_match'], [turn['start'], turn['end']],
                             index['course_sha256'], interpreter=True, read=cached_artifact)
    return result


AUDIO_METHODS = ('joint_machine_review','local_audio_picture_review','human_listening','user_confirmed_local_audio')


def local_audio_proof(audio, span, *, hash_cache=None):
    """One contract for new production receipts and reuse; no inferred hearing."""
    require(audio.get('method') in AUDIO_METHODS, '原声核实方法缺失或不是实际听辨')
    require(audio.get('confirmed') is True and audio.get('evidence_ref') and
            covers(audio.get('reviewed_range',[]),span), '原声证据不覆盖本段')
    if audio.get('contract')=='prepared-local-review-v1':
        require(audio.get('audio_observed') is True and audio.get('boundary_certain') is True
                and audio.get('actual_speaker') not in (None,'unknown','multiple')
                and type(audio.get('repeat_interpretation')) is bool,'局部结果未完成实际原声和精确边界核准')
    dependencies={}
    for row in [*audio.get('source_records',[]),*audio.get('picture_inputs',[])]:
        path=Path(row['path'])
        if hash_cache is None: actual=sha(path)
        else:
            if str(path) not in hash_cache: hash_cache[str(path)]=sha(path)
            actual=hash_cache[str(path)]
        require(actual==row['sha256'],'局部底层证据已变化:'+str(path))
        if 'source_frames' in row:require(covers(row['source_frames'],span),'底层原声记录不覆盖本段')
        dependencies[str(path)]=row['sha256']
    if audio.get('source_records') is not None:
        require(bool(dependencies),'局部原声记录为空')
    return dependencies


def role_pending(review, before):
    """Coarse observations locate questions; never synthesize a speaker at a gap."""
    pending=[]
    turns = review.get('turns',[])
    keep_turns = []
    for t in turns:
        if t.get('role_precision') in ('coarse','inferred','nearest'):
            pending.append({'source_frames':[t['start'],t['end']],
                'reason':'粗角色仅供定位，须以局部原声核准实际角色及边界'})
        if t.get('action') == 'keep':
            keep_turns.append(t)
    keep_idx = _build_interval_index(keep_turns, lambda t: t['start'], lambda t: t['end'])
    reviewed_split_indices = {
        idx
        for g in review.get('caption_groups',[])
        if len(g.get('output_indices',[]))>1 and g.get('turn_mapping_reviewed')
        and g.get('turn_evidence_ref') and g.get('segments')
        for idx in g.get('source_indices',[])
    }
    # Report the actual conflicting cue, not all turns or the entire course.
    for i,cue in enumerate(before['tracks']['subtitle']):
        matched=_query_overlapping(keep_idx, cue['start'], cue['end'])
        roles={r for t in matched for r in t.get('actual_speakers',[]) if r!='none'}
        if len(roles)>1 and i not in reviewed_split_indices:
            pending.append({'source_frames':[cue['start'],cue['end']], 'cue_index':i,
                'reason':'字幕跨角色：先核准实际起收声，真实双人句须语义拆分', 'roles':sorted(roles)})
    return pending


def reusable_findings(index,bundle,baseline,languages, *, rejected=None,current_index_sha256=None):
    """Validate existing decisions per range; one bad proof never invalidates peers.

    This avoids new listening/extraction; it does not replace compiler gates.
    """
    if not bundle:return []
    if (bundle.get('baseline_fingerprint')!=baseline or languages.get('pending')
            or bundle.get('source_languages_signature',languages['signature'])!=languages['signature']):
        if rejected is not None:
            rejected.extend({'source_frames':part['source_frames'],
                'reason':'底稿或语种绑定变化：核对现有局部记录后重新登记，不能直接沿用旧绑定'}
                for finding in bundle.get('findings',[]) for part in finding.get('parts',[]))
        return []
    # Candidate IDs describe a partition, not the identity of the heard source.
    # Project only source intersections and re-run the original proof gates.
    valid_parts=[]
    for finding in bundle.get('findings',[]):
        for part in finding.get('parts',[]):
            source=part.get('source_frames',[])
            if (len(source)!=2 or any(type(f) is not int for f in source)
                    or source[0]>=source[1] or part.get('outcome')=='uncertain'):
                continue
            valid_parts.append(part)
    parts_idx = _build_interval_index(valid_parts, lambda p: p['source_frames'][0], lambda p: p['source_frames'][1])
    turns = bundle.get('turns',[])
    turn_points = sorted({f for turn in turns for f in (turn['start'],turn['end'])})
    role_confirmed_idx = _build_interval_index(
        [t for t in turns if t.get('role_confirmed') is True],
        lambda t: t['start'], lambda t: t['end'],
    )
    keep_turns_idx = _build_interval_index(
        [t for t in turns if t.get('action')=='keep'],
        lambda t: t['start'], lambda t: t['end'],
    )
    precomputed_disp = _build_dispositions_index(bundle)
    cache={};result=[];hash_cache={}
    residual=index.get('policy')=='residual-interpretation-v1'
    def read(ref,kind):
        if (ref,kind) not in cache:cache[ref,kind]=artifact(bundle,ref,kind)
        return cache[ref,kind]
    same_index=bool(current_index_sha256 and bundle.get('index_sha256')==current_index_sha256)
    for candidate in index['candidates']:
        # Hearing unchanged source is not evidence for a newly assembled join.
        # Reuse that boundary only after the actual 02 and its residual index match.
        if (residual and 'edit_join' in candidate.get('reasons',[]) and not
                (same_index and index.get('candidate_fingerprint') and
                 bundle.get('candidate_fingerprint')==index['candidate_fingerprint'])):
            if rejected is not None:
                rejected.append({'source_frames':candidate['source_frames'],'candidate_id':candidate['id'],
                                 'reason':'当前拼接边界缺少同版二号和残译索引绑定，仅补核该范围'})
            continue
        material_risk=any(reason.startswith('picture_') or reason=='voice_role_hint'
                          for reason in candidate.get('reasons',[]))
        if material_risk and not same_index:
            if rejected is not None:
                rejected.append({'source_frames':candidate['source_frames'],'candidate_id':candidate['id'],
                                 'reason':'当前角色/画面疑点缺少同索引审核绑定，仅补核该范围'})
            continue
        left,right=candidate['source_frames']
        projected=[]
        for part in _query_overlapping(parts_idx, left, right, preserve_order=True):
            source=part['source_frames']
            a,b=max(left,source[0]),min(right,source[1])
            if a>=b:continue
            mid_lo = bisect_right(turn_points, a)
            mid_hi = bisect_left(turn_points, b)
            points = [a, *turn_points[mid_lo:mid_hi], b]
            projected.extend({**part,'source_frames':[x,y]} for x,y in zip(points,points[1:]))
        for part in projected:
            span=part['source_frames']
            try:
                mini={**index,'candidates':[{**candidate,'source_frames':span}]}
                checked,=dispositions(mini,{**bundle,'findings':[{'id':candidate['id'],'parts':[part]}]},
                                      residual=residual,artifact_cache=cache,audit_turns=False,
                                      dependency_cache=hash_cache,_precomputed=precomputed_disp)
                audio=read(part['audio_ref'],'raw_audio_analysis')
                checked['proof_files'].update(local_audio_proof(audio,span,hash_cache=hash_cache))
                role=None
                if part.get('role_ref'):role=read(part['role_ref'],'role_match_review').get('actual_speaker')
                if role is None:
                    cov_roles = _query_covering(role_confirmed_idx, span, preserve_order=True)
                    role = cov_roles[0].get('speaker') if cov_roles else None
                if role is None and part.get('outcome')=='no_speech' and audio.get('actual_speaker')=='none':
                    role='none'
                require(part.get('outcome')=='no_speech' or role not in (None,'unknown','multiple'),
                        '实际说话人仍不清')
                require(audio.get('actual_speaker',role)==role,'局部原声角色与取舍记录冲突')
                checked['verified_speaker']=role
                if index.get('candidate_scope_policy'):
                    checked['candidate_scope_policy']=index['candidate_scope_policy']
                declared=audio.get('spoken_language')
                if declared:
                    from speech_evidence import language_code
                    expected=languages['languages'].get(role,{})
                    require(expected.get('confirmed') and language_code(declared)==expected['code'],'原声语种与角色清单不一致')
                require(audio.get('subtitle_audio_mismatch') is not True,'字幕与原声不一致须处理')
                if part.get('outcome') in ('non_repeat','no_speech'):
                    ref=part.get('gap_exception_ref')
                    if not ref:
                        cov_keeps = _query_covering(keep_turns_idx, span, preserve_order=True)
                        ref = cov_keeps[0].get('gap_exception_ref') if cov_keeps else None
                    if 'subtitle_gap' in candidate['reasons']:
                        proof=gap_evidence(bundle,ref,span,'keep',read=read)
                        checked.update(gap_retained_content=proof['retained_content'],gap_exception_type=proof['exception_type'])
                        for key in (ref,proof['audio_ref'],proof['picture_ref'],proof['semantic_ref']):
                            ev=bundle['evidence_files'][key];checked['proof_files'][ev['path']]=ev['sha256']
                    elif ref:
                        try:
                            proof=gap_evidence(bundle,ref,span,'keep',read=read)
                            checked.update(gap_retained_content=proof['retained_content'],gap_exception_type=proof['exception_type'])
                            for key in (ref,proof['audio_ref'],proof['picture_ref'],proof['semantic_ref']):
                                ev=bundle['evidence_files'][key];checked['proof_files'][ev['path']]=ev['sha256']
                        except (ValueError,KeyError,TypeError,OSError):
                            pass
                result.append(checked)
            except (ValueError,KeyError,TypeError,OSError) as exc:
                if rejected is not None: rejected.append({'source_frames':span,'reason':str(exc),'candidate_id':candidate['id']})
                continue
    return result


def review_scope_state(bundle):
    from resolve_revision import digest
    fields=('action','speaker','actual_speakers','role_confirmed','purpose','protected','interaction','overlap','conflict',
            'visual_protected','meaningful','gap_exception_ref','onset_ref')
    return [{'source_frames':[r['start'],r['end']], 'signature':digest({k:r.get(k) for k in fields})}
            for r in bundle['turns']]


def changed_scope_ranges(old,new):
    if old is None:return []
    old=sorted(old,key=lambda r:r['source_frames']);new=sorted(new,key=lambda r:r['source_frames'])
    points=sorted({f for row in [*old,*new] for f in row['source_frames']})
    changed=[];left=right=0
    for a,b in zip(points,points[1:]):
        while left<len(old) and old[left]['source_frames'][1]<=a:left+=1
        while right<len(new) and new[right]['source_frames'][1]<=a:right+=1
        before=old[left]['signature'] if left<len(old) and covers(old[left]['source_frames'],[a,b]) else None
        after=new[right]['signature'] if right<len(new) and covers(new[right]['source_frames'],[a,b]) else None
        if before!=after:changed.append([a,b])
    return merge_ranges(changed)


def residual_index(index, snap, edit, previous=None, *, initial_findings=(),affected_ranges=()):
    """Project cached source leads onto the actual surviving audio and caption windows."""
    require(snap['fingerprint']==fingerprint(snap) and snap['start']==0 and snap['end']==edit['frames'],
            '二号残译回查底稿已变化')
    tracks = [[r['src'],r['src']+r['end']-r['start'],r['start']] for r in snap['tracks']['audio']]
    require(tracks == [[a,b,o] for a,b,o,_ in edit['retained']], '二号实际原声映射不符')
    linear = []
    for a,b,o in tracks:
        if linear and linear[-1][1] == a and linear[-1][2]+a-linear[-1][0] == o:
            linear[-1][1] = b
        else:
            linear.append([a,b,o])
    captions = [(r['start'],r['end']) for r in snap['tracks']['subtitle']]
    gaps = caption_gaps(captions, snap['end']) if index.get('gap_policy') == GAP_POLICY else []
    old_leads = [(c['source_frames'],c['reasons']) for c in index['candidates']]
    voiced = index['voiced_source_ranges']
    reused, candidates = [], []
    prior = previous or {}
    require(not prior or prior['course_sha256']==index['course_sha256'], '旧回查来自其他课程')
    old_deletes = prior.get('deleted', [])
    added = [p for a,b in edit['deleted'] for p in remaining(a,b,old_deletes)]
    # Verify the affected neighborhoods again. Other already cleared source evidence can carry forward.
    margin = math.ceil(Fraction(snap['settings']['timelineFrameRate']))
    evidence_hashes = {}

    def evidence_unchanged(row):
        files = row.get('proof_files', {})
        for path, expected in files.items():
            if path not in evidence_hashes:
                try:
                    evidence_hashes[path] = sha(Path(path))
                except OSError:
                    evidence_hashes[path] = None
            if evidence_hashes[path] != expected:
                return False
        return bool(files)

    def unaffected(rows, changed):
        blocked=merge_ranges([[max(0,a-margin),b+margin] for a,b in changed])
        result=[]
        for row in rows:
            if row['outcome'] not in ('non_repeat','no_speech') or not evidence_unchanged(row):continue
            for a,b in remaining(*row['source_frames'],blocked):
                result.append(([a,b],{**row,'source_frames':[a,b]}))
        return result

    stable = unaffected(prior.get('findings', []),[*added,*affected_ranges])
    # First-write source decisions are reusable away from ALL cut neighborhoods.
    # Later residual findings already verified old joins; source decisions did not.
    stable.extend(unaffected(initial_findings,[*edit['deleted'],*affected_ranges]))
    stable_idx = _build_interval_index(stable, lambda sr: sr[0][0], lambda sr: sr[0][1])
    stable_points = sorted({f for span,_ in stable for f in span})
    old_leads_idx = _build_interval_index(old_leads, lambda lr: lr[0][0], lambda lr: lr[0][1])
    voiced_idx = _build_interval_index(voiced, lambda v: v[0], lambda v: v[1])
    gaps_idx = _build_interval_index(gaps, lambda g: g[0], lambda g: g[1])
    targeted=index.get('candidate_scope_policy')==CANDIDATE_SCOPE_POLICY
    for a,b,o in linear:
        delta = o-a
        signals = [(max(a,x),min(b,y),tag) for (x,y),reasons in _query_overlapping(old_leads_idx, a, b) for tag in reasons]
        out_voice = [(max(a,x)+delta,min(b,y)+delta) for x,y in _query_overlapping(voiced_idx, a, b, preserve_order=True)]
        if targeted:
            signals.extend((max(a,x-delta),min(b,y-delta),tag)
                           for x,y,tag in gap_boundary_signals(out_voice,captions,snap['end'],snap['settings']['timelineFrameRate'])
                           if x<o+b-a and o<y)
            # First-write proof did not check the newly assembled joins. Keep
            # only their source neighborhoods expensive; stable old joins reuse.
            signals.extend((max(a,f-margin),min(b,f+margin),'edit_join')
                           for cut in edit['deleted'] for f in cut if a<f+margin and f-margin<b)
        else:
            signals.extend((x-delta,y-delta,tag) for x,y,tag in caption_signals(out_voice,captions))
        signals.extend((max(o,x)-delta,min(o+b-a,y)-delta,'subtitle_gap') for x,y in _query_overlapping(gaps_idx, o, o+b-a))
        sp_lo = bisect_right(stable_points, a)
        sp_hi = bisect_left(stable_points, b)
        for x,y,reasons in atomize(signals, stable_points[sp_lo:sp_hi]):
            row = {'id':f'02:{x}:{y}','source_frames':[x,y],'timeline_frames':[x+delta,y+delta],'reasons':reasons}
            old = next((r for _,r in _query_covering(stable_idx, [x,y], preserve_order=True) if (
                'subtitle_gap' not in reasons or index.get('gap_policy') != GAP_POLICY
                or (r.get('gap_retained_content') and r.get('gap_exception_type') in GAP_EXCEPTIONS))),None)
            if old:
                reused.append({**old,**row})
            else:
                candidates.append(row)
    return {'policy':'residual-interpretation-v1','course_sha256':index['course_sha256'],
            **({'candidate_scope_policy':index['candidate_scope_policy']} if index.get('candidate_scope_policy') else {}),
            **({'gap_policy':GAP_POLICY, 'subtitle_gaps':gaps} if index.get('gap_policy') == GAP_POLICY else {}),
            'timeline_id':snap['timeline_id'],'candidate_fingerprint':snap['fingerprint'],
            'deleted':edit['deleted'],'candidates':candidates,'reused':reused}


def read_residual(index_path, review_path, baseline, *, decision_bundle=None):
    index, bundle = load(index_path), decision_bundle if decision_bundle is not None else load(review_path)
    require(bundle['index_sha256']==sha(index_path)
            and bundle['baseline_fingerprint']==baseline['fingerprint']
            and bundle['candidate_fingerprint']==index['candidate_fingerprint'],
            '残译复核基于旧版二号或原声')
    findings = dispositions(index,bundle,residual=True)
    by_id = {c['id']:c for c in index['candidates']}
    for row in findings:
        c = by_id[row['candidate_id']]
        delta = c['timeline_frames'][0]-c['source_frames'][0]
        row['timeline_frames'] = [f+delta for f in row['source_frames']]
    findings.extend(index['reused'])
    gap_retained = []
    if index.get('gap_policy') == GAP_POLICY:
        for row in findings:
            a,b = row['timeline_frames']
            if not any(a<y and x<b for x,y in index['subtitle_gaps']):
                continue
            if row['outcome'] in ('repeat', 'uncertain', 'gap_cleanup'):
                continue
            require(row.get('gap_retained_content') and row.get('gap_exception_type') in GAP_EXCEPTIONS,
                    '二号保留的字幕空段缺少具体内容依据')
            gap_retained.append({'source_frames':row['source_frames'], 'timeline_frames':[a,b],
                                 'reason':row['gap_retained_content'], 'exception_type':row['gap_exception_type']})
    return {**{k:index[k] for k in ('policy','course_sha256','source_index_sha256','timeline_id','candidate_fingerprint','deleted')},
            **({'candidate_scope_policy':index['candidate_scope_policy']} if index.get('candidate_scope_policy') else {}),
            **({'gap_policy':GAP_POLICY, 'gap_retained':gap_retained} if index.get('gap_policy') == GAP_POLICY else {}),
            'findings':findings, 'repeat': [r for r in findings if r['outcome']=='repeat'],
            'gap_cleanup': [r for r in findings if r['outcome']=='gap_cleanup'],
            'uncertain': [r for r in findings if r['outcome']=='uncertain']}
