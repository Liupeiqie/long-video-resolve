"""Plan short-shot cleanup from visible runs, then classify the actual SDK output."""
from bisect import bisect_right
from fractions import Fraction

from course_plan import merge_ranges, overlaps, require


TRIM = 'automatic_short_shot'
PICTURE_POLICY = 'retain-source-short-picture-v1'
IMPORTANT = {'speech', 'question', 'response', 'interaction', 'laughter', 'applause', 'meaningful_action'}
GAP = 'pre_speech_gap'


def source_end(row):
    return row['src'] + row['end'] - row['start']


def picture_join_issues(rows, *, ignore=()):
    """Detect source overlap or backward motion from the timeline's video metadata."""
    previous = {}
    issues = []
    for row in rows:
        path = row.get('path')
        if not path or path in ignore:
            continue
        left = previous.get(path)
        if left and row['src'] < source_end(left):
            issues.append({'frame':row['start'],
                           'before':[left['start'],left['end']], 'after':[row['start'],row['end']],
                           'source_before':[left['src'],source_end(left)],
                           'source_after':[row['src'],source_end(row)],
                           'kind':'repeat' if left['src'] < source_end(row) else 'backjump'})
        previous[path] = row
    return issues


def visible_runs(rows, shots):
    """An A/V split within one camera shot does not introduce a new visible shot."""
    starts = [shot['start'] for shot in shots]
    runs = []
    for row in rows:
        a, b = row['start'], row['end']
        source, length = row['src'], b-a
        shot = bisect_right(starts, source) - 1
        require(shot >= 0 and source + length <= shots[shot]['end'],
                f'画面源帧跨越未登记镜头边界：{source}+{length}')
        if runs and runs[-1]['shot'] == shot and runs[-1]['output_range'][1] == a:
            runs[-1]['output_range'][1] = b
            runs[-1]['rows'].append(row)
        else:
            runs.append({'shot':shot,'output_range':[a,b],'rows':[row]})
    return runs


def from_retained(retained):
    return [{'start':out,'end':out+b-a,'src':a,'track':track} for a,b,out,track in retained]


def source_spans(run):
    return [[r['src'],r['src']+r['end']-r['start']] for r in run['rows']]


def covering_turns(spans, turns):
    return [r for r in turns if any(overlaps(a,b,r['start'],r['end']) for a,b in spans)]


def incidental(shot):
    return shot['class'] == 'audience' or (shot['class'] == 'other'
            and shot.get('picture_role') in ('distant', 'incidental'))


def silent(turn):
    return (turn['action']=='keep' and turn.get('actual_speakers')==['none']
            and turn.get('role_confirmed') is True and turn.get('purpose') not in IMPORTANT | {GAP,'intra_sentence_pause'}
            and not any(turn.get(k) for k in ('protected','visual_protected','interaction','overlap','conflict','meaningful')))


def confirmed_content(turn):
    return (turn['action']=='keep' and turn.get('role_confirmed') is True and not turn.get('conflict')
            and (turn.get('meaningful') is True or turn.get('purpose') in IMPORTANT or turn.get('interaction'))
            and bool(turn.get('reason','').strip()))


def confirmed_silence(spans, turns):
    if not all(silent(turn) for turn in turns):
        return False
    coverage = merge_ranges([[turn['start'], turn['end']] for turn in turns])
    return all(any(start <= a < b <= end for start, end in coverage) for a, b in spans)


def short_evidence(turn, a, b, bundle):
    """Reuse current source audio and consecutive-picture evidence for the wider V1 rule."""
    from speech_junctions import artifact
    if not (isinstance(bundle, dict) and all(turn.get(k) is False for k in
            ('protected','interaction','overlap','conflict'))):
        return False
    for key, kind in (('audio','raw_audio_analysis'), ('picture','continuous_picture_review')):
        try:
            proof = artifact(bundle, turn.get('evidence',{}).get(key),kind)
        except (KeyError, OSError, TypeError, ValueError):
            return False
        checked = proof.get('reviewed_range', [])
        if not (proof.get('confirmed') is True and proof.get('evidence_ref') and len(checked)==2
                and all(type(f) is int for f in checked) and checked[0]<=a<b<=checked[1]):
            return False
    return True


def full_v1_evidence(spans, turns, bundle):
    return all(short_evidence(turn,max(a,turn['start']),min(b,turn['end']),bundle)
               for a,b in spans for turn in covering_turns([[a,b]],turns))


def trim_kind(run, shot, rate):
    a,b = run['output_range']
    if shot['class'] == 'insert' or shot.get('keep_picture'):
        return None
    # Audience now lives on V1 too; retain its existing incidental-shot rule.
    if b-a < rate and shot['class'] != 'audience' and all(row['track']==1 for row in run['rows']):
        return 'v1_subsecond'
    if b-a < 3*rate and incidental(shot):
        return 'incidental_under_three_seconds'
    return None


def trim_plan(edit, shots, turns, subtitles, baseline, *, previous=(), protected=(), authorized=None, evidence=None):
    """Ripple only verified empty spans; inspect the derived 02, never modify 01."""
    from resolve_revision import remaining
    rate = Fraction(baseline['settings']['timelineFrameRate'])
    markers = [[int(f),int(f)+r['duration']] for f,r in baseline['markers'].items()]
    protected = [*subtitles,*markers,*protected]
    allowed = [[0,baseline['end']]] if authorized is None else merge_ranges(authorized)
    applied = list(previous)
    while True:
        removed = merge_ranges([s for row in applied for s in row['source_ranges']])
        rows, out = [], 0
        for a,b,_,track in edit['retained']:
            for x,y in remaining(a,b,removed):
                rows.append({'start':out,'end':out+y-x,'src':x,'track':track})
                out += y-x
        require(rows, '自动短镜头删区不能剪空二号')
        additions = []
        for run in visible_runs(rows, shots):
            a,b = run['output_range']
            shot = shots[run['shot']]
            kind = trim_kind(run,shot,rate)
            if not kind or (a==0 and b==out):
                continue
            spans = source_spans(run)
            if (any(overlaps(x,y,p,q) for x,y in spans for p,q in protected)
                    or not all(any(p<=x<y<=q for p,q in allowed) for x,y in spans)
                    or not confirmed_silence(spans, covering_turns(spans, turns))):
                continue
            if kind=='v1_subsecond' and not full_v1_evidence(spans,turns,evidence):
                continue
            joined = merge_ranges([*edit['deleted'],*removed,*spans])
            touching = [r for r in joined if any(overlaps(*r,*span) for span in spans)]
            clips_join = any(sum(overlaps(x,y,p,q) for p,q in edit['deleted']) > 1
                             or any(x < j['audio_end_frame'] and overlaps(x,y,*j['delete_range'])
                                    for j in edit['speech_junctions_verified'])
                             for x,y in touching)
            if clips_join:
                continue
            additions.append({'source_ranges':spans,'shot_range':[shot['start'],shot['end']],
                              'output_frames':b-a,'kind':kind,'reason':'二号短片段已核定无有效音画，且不触及字幕、保护范围或已有接头。'})
            removed = merge_ranges([*removed,*spans])
        if not additions or sum(x['output_frames'] for x in additions) == out:
            return applied
        applied.extend(additions)


def apply_trims(turns, trims):
    from resolve_revision import remaining
    masks = merge_ranges([span for row in trims for span in row['source_ranges']])
    result = []
    for row in turns:
        a,b = row['start'],row['end']
        pieces = [{**row,'start':x,'end':y} for x,y in remaining(a,b,masks)]
        for x,y in masks:
            if overlaps(a,b,x,y):
                require(silent(row), '短镜头波纹删除涉及受保护、有声或未核清的范围')
                pieces.append({**row,'start':max(a,x),'end':min(b,y),'action':'delete',
                               'purpose':TRIM,'reason':'直接删除二号内已核实无有效音画的短片段。'})
        result.extend(sorted(pieces,key=lambda r:r['start']))
    return result


def allowed_trim(turn, scope, captions):
    if turn.get('purpose') != TRIM:
        return False
    a,b = turn['start'],turn['end']
    require(silent({**turn,'action':'keep'}) and not any(overlaps(a,b,x,y) for x,y in captions)
            and any(x<=a<b<=y for trim in scope.get('automatic_short_trims',[])
                    for x,y in trim['source_ranges']), '短镜头波纹删区缺少无有效音画和原字幕保护')
    return True


def validate_trims(before, scope):
    trims = scope.get('automatic_short_trims', [])
    if not trims:
        require(not any(r.get('purpose') == TRIM for r in scope.get('turns', [])), '自动短镜头删区缺少登记')
        return
    rate = Fraction(before['settings']['timelineFrameRate'])
    shots = {(r['start'],r['end']):r['track'] for r in before['tracks']['video']}
    all_spans = []
    authorized = scope.get('authorized_ranges', [[before.get('start',0),before['end']]])
    protected = [*scope.get('protected_ranges',[]), *scope.get('protected_visual_ranges',[]),
                 *[[int(f),int(f)+m['duration']] for f,m in before['markers'].items()],
                 *[[r['start'],r['end']] for r in before['tracks'].get('subtitle',[])],
                 *[r['source_frames'] for r in scope.get('laughter_events',[])]]
    for trim in trims:
        start,end = trim['shot_range']
        spans = trim['source_ranges']
        length = sum(b-a for a,b in spans)
        kind = trim.get('kind', 'incidental_under_three_seconds')
        require(kind in ('incidental_under_three_seconds','v1_subsecond')
                and (kind != 'v1_subsecond' or (shots.get((start,end))==1 and length<rate)),
                '二号V1亚秒删区必须来自一号对应V1源帧且严格不足一秒')
        require((start,end) in shots and spans and all(start<=a<b<=end for a,b in spans)
                and 0<length<3*rate and length==trim['output_frames'],
                '自动短镜头删区超过三秒或不属于一号原镜头')
        require(all(any(p<=a<b<=q for p,q in authorized)
                    and not any(overlaps(a,b,p,q) for p,q in protected) for a,b in spans),
                '短镜头删区触及字幕、锚点、保护或未经授权范围')
        if kind=='v1_subsecond':
            marked = [r for r in scope['turns'] if r.get('purpose')==TRIM]
            require(full_v1_evidence(spans,marked,scope), '二号V1亚秒删区缺少本版原声与连续画面证据')
        all_spans.extend(spans)
    marked = [[r['start'],r['end']] for r in scope['turns'] if r.get('purpose')==TRIM]
    require(merge_ranges(all_spans)==merge_ranges(marked)
            and sum(b-a for a,b in all_spans)==sum(b-a for a,b in marked), '自动短镜头删区登记不一致')


def visual_event(turn):
    return (turn.get('visual_protected') or turn.get('interaction')
            or turn.get('purpose') == 'meaningful_action'
            or (turn.get('purpose') == 'applause' and turn.get('meaningful')
                and 'audience' in turn.get('picture_subjects', []))
            or (turn.get('purpose') in ('question', 'response', 'applause', 'laughter')
                and 'audience' in turn.get('lip_sync_subjects', [])))


def elapsed(frame, rate):
    # Relative playback time, not SMPTE/drop-frame display time; exact frames also recorded.
    ms = round(Fraction(frame*1000, rate))
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    seconds, ms = divmod(ms, 1000)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}.{ms:03d}'


def identity_record(run, shot, rate, *, output_start=0):
    a,b = run['output_range']
    spans = source_spans(run)
    return {'output_range':[a,b], 'source_ranges':spans,
            'source_shot_range':[shot['start'],shot['end']],
            'output_elapsed':[elapsed(a-output_start,rate),elapsed(b-output_start,rate)],
            'source_elapsed':[[elapsed(x,rate),elapsed(y,rate)] for x,y in spans]}


def classify(runs, shots, scope, rate, *, review, before):
    """Record the actual unchanged 02 short picture: no donor, hold, or coverage."""
    from speech_junctions import artifact
    keeps = {tuple(r['output_range']):r for r in review.get('short_picture_keeps', [])}
    require(len(keeps)==len(review.get('short_picture_keeps', [])), '短镜头画面保留记录重复')
    retained = []
    for run in runs:
        a,b = run['output_range']
        if b-a >= 3*rate:
            continue
        shot = shots[run['shot']]
        record = identity_record(run,shot,rate,output_start=before.get('start',0))
        spans = record['source_ranges']
        intact = merge_ranges(spans)==[record['source_shot_range']]
        turns = covering_turns(spans,scope['turns'])
        content = next((t for t in turns if confirmed_content(t)
                        and t['start']<=shot['start']<shot['end']<=t['end']
                        and (visual_event(t) or
                             (not incidental(shot) and set(t.get('lip_sync_subjects', []))
                              & (set(t.get('actual_speakers', [])) - {'none', 'unknown'})))), None)
        keep = keeps.pop((a,b), None)
        if keep:
            evidence = artifact(review, keep['evidence_ref'], 'short_picture_keep_review')
            require(intact and evidence.get('confirmed') is True and evidence.get('evidence_ref')
                    and evidence.get('output_range')==[a,b] and evidence.get('source_ranges')==spans
                    and evidence.get('required_picture_reason','').strip(),
                    f'原生短镜头缺少本轮画面证据：{a}:{b}')
            retained.append({**record,'status':'native_verified','reason':evidence['required_picture_reason'],
                             'evidence_ref':keep['evidence_ref']})
            continue
        if intact and content:
            retained.append({**record,'status':'native_verified','reason':content['reason']})
            continue
        local=[v for v in scope.get('boundary_verdicts',[]) if v['decision']=='keep' and
               all(v['source_frames'][0]<=x<y<=v['source_frames'][1] for x,y in spans)]
        if len(local)==1:
            proof=artifact(scope,local[0]['evidence_ref'],'local_boundary_review')
            require(proof.get('decision')=='keep' and proof.get('confirmed') is True and proof.get('retained_content'),
                    '短残片局部保留证据不完整')
            retained.append({**record,'status':'local_verified','reason':local[0]['reason'],'evidence_ref':local[0]['evidence_ref']})
            continue
        reasons = []
        if any(overlaps(a,b,r['start'],r['end']) for r in before['tracks']['subtitle']):
            reasons.append('二号该段覆盖字幕')
        if any(overlaps(a,b,int(f),int(f)+r['duration']) for f,r in before['markers'].items()):
            reasons.append('二号该段涉及锚点')
        if (shot['class']=='insert' or shot.get('keep_picture')
                or any(visual_event(t) for t in turns)
                or any(overlaps(x,y,p,q) for x,y in spans
                       for p,q in [*scope.get('protected_visual_ranges', []),*scope.get('protected_ranges', []),
                                   *[r['source_frames'] for r in scope.get('laughter_events', [])]])):
            reasons.append('涉及主持、互动、实质动作、演示或已登记保护区')
        uncertain = any(t.get('overlap') or t.get('conflict') or t['action']=='review' for t in turns)
        if uncertain:
            reasons.append('原声角色、重叠或证据仍待核')
        elif any(confirmed_content(t) for t in turns):
            reasons.append('有已确认的实质原声或现场反应')
        elif (trim_kind(run,shot,rate)=='v1_subsecond' and not full_v1_evidence(spans,turns,scope)):
            reasons.append('不足一秒的V1缺少覆盖该段的同版原声或连续画面证据')
        elif not confirmed_silence(spans,turns):
            reasons.append('现有原声证据不足以证明该段可安全删除')
        if not reasons:
            if not trim_kind(run,shot,rate):
                reasons.append('不属于二号V1不足一秒或不足三秒的无实义观众、远景自动删段')
            else:
                reasons.append('短段未通过已核接头或本轮授权范围的直接删除门槛')
        retained.append({**record,'status':'needs_local_review' if trim_kind(run,shot,rate) else 'policy_retained',
                         'evidence_status':'unresolved_role_or_overlap' if uncertain else 'not_cleared_for_deletion',
                         'reason':'；'.join(reasons)})
    require(not keeps, f'原生短镜登记与当前轴不符：{list(keeps)}')
    return retained


def verify_short_shots(snapshot, scenes, plan, *, require_closed=True):
    """Rebuild actual 02 spans and times from source frames, never a donor projection."""
    rate = Fraction(snapshot['settings']['timelineFrameRate'])
    require(plan.get('short_picture_policy')==PICTURE_POLICY and plan.get('repairs')==[],
            '二号短镜头禁用借帧、延伸、覆盖或定格；须重建旧计划')
    runs = visible_runs(snapshot['tracks']['video'], scenes['shots'])
    actual = [r for r in runs if r['output_range'][1]-r['output_range'][0] < 3*rate]
    records = plan['retained_short_shots']
    require(len(actual)==len(records), '二号复扫与短镜头记录数量不同')
    for run, record in zip(actual, records):
        expected = identity_record(run,scenes['shots'][run['shot']],rate,output_start=snapshot.get('start',0))
        require(all(record.get(k)==v for k,v in expected.items()) and record.get('reason','').strip(),
                f"二号短镜头时码或原镜头回读不符：{run['output_range']}")
        status=record.get('status')
        if status=='local_verified':
            proof=__import__('speech_junctions').artifact(plan['source_evidence'],record['evidence_ref'],'local_boundary_review')
            require(proof.get('decision')=='keep' and proof.get('confirmed') is True and proof.get('retained_content')
                    and all(proof['source_frames'][0]<=a<b<=proof['source_frames'][1] for a,b in record['source_ranges']),
                    '局部保留证据不覆盖实际短段')
        elif status=='native_verified':
            require(merge_ranges(record['source_ranges'])==[record['source_shot_range']],'原生短镜记录不实')
        elif status=='policy_retained':
            require(trim_kind(run,scenes['shots'][run['shot']],rate) is None,'可清理短段不能用非候选理由放行')
        else:
            require(status=='needs_local_review' and not require_closed,
                    '短残片仍缺本范围自身的保留依据；由 Agent 定点补证并续跑')
    return records
