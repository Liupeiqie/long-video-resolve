"""Close final short caption gaps on a bound current timeline, using local evidence."""
from copy import deepcopy
from fractions import Fraction

from course_plan import load, require
from delivery_plan import adopt, bound_file, record, frame_ms
from resolve_revision import digest, fingerprint
from subtitles import Cue, serialize
from timeline_delta import plan as delta_plan

POLICY = 'final-caption-gaps-v2-default-close'
MAX_GAP_MS = 2000
PROTECTED_EVENT_KINDS = {'laughter', 'applause', 'interaction', 'chanting', 'insert', 'no_dub', 'pause'}


def captions(snapshot, track, extent):
    start, end = extent
    rows = sorted((r for r in snapshot['tracks']['subtitle'] if r['track'] == track
                   and r['start'] < end and start < r['end']), key=lambda r: r['start'])
    require(rows and all(start <= r['start'] < r['end'] <= end for r in rows), '最终字幕超出正片范围')
    require(all(a['end'] <= b['start'] for a,b in zip(rows,rows[1:])), '最终字幕重叠')
    return rows


def build(snapshot, handoff, review):
    require(snapshot.get('provenance') == 'resolve-sdk-live' and snapshot['fingerprint'] == fingerprint(snapshot), '当前字幕快照指纹无效')
    require(snapshot['project_id'] == handoff['binding']['project_id']
            and review['handoff_id'] == handoff['handoff_id']
            and review['language'] == handoff['language']
            and review['timeline_revision'] == snapshot['fingerprint'], '字幕收尾证据串版或串语种')
    require(review.get('silence_and_inserts_complete') is True and review.get('protection_review_complete') is True and review.get('evidence'),
            '先完成静音删剪及中插，并提供当前版依据')
    rate = Fraction(snapshot['settings']['timelineFrameRate'])
    track = review['subtitle_track']
    extent = review['frames']
    require(type(track) is int and track > 0 and len(extent) == 2
            and snapshot['start'] <= extent[0] < extent[1] <= snapshot['end'], '最终字幕轨或正片范围无效')
    after, decisions, pending = plan_gaps(snapshot, track, extent, review)
    return {'policy':POLICY,'handoff_id':handoff['handoff_id'],'language':handoff['language'],
            'status':'pending-local-evidence' if pending else 'planned',
            'subtitle_track':track,'frames':extent,'rate':str(rate),'decisions':decisions,
            'pending':pending,'change':delta_plan(snapshot,after)}


def plan_gaps(snapshot, track, extent, review, *, max_gap_ms=MAX_GAP_MS):
    rate = Fraction(snapshot['settings']['timelineFrameRate'])
    groups = {}
    for kind in ('continuous','protected'):
        groups[kind] = list(review.get(kind,[]))
        require(isinstance(groups[kind],list), '字幕边界证据须为范围列表')
        for item in groups[kind]:
            a,b = item['frames']
            require(type(a) is int and type(b) is int and extent[0] <= a < b <= extent[1]
                    and item.get('reason') and item.get('evidence'), '字幕边界缺具体帧段或依据')
    extra_events = review.get('protected_events')
    if extra_events is not None:
        if isinstance(extra_events, dict):
            extra_events = load(bound_file(extra_events))
            if isinstance(extra_events, dict):
                extra_events = extra_events.get('events', [])
        require(isinstance(extra_events, list), 'protected_events 须为事件列表或绑定文件')
        for item in extra_events:
            kind_name = item.get('kind')
            if kind_name and kind_name not in PROTECTED_EVENT_KINDS:
                continue
            a, b = item['frames']
            require(type(a) is int and type(b) is int and extent[0] <= a < b <= extent[1], '保护事件帧范围无效')
            reason = item.get('reason') or kind_name
            evidence = item.get('evidence') or item.get('source') or review['evidence']
            require(reason and evidence, '保护事件缺原因或同版依据')
            groups['protected'].append({'frames': [a, b], 'reason': reason, 'evidence': evidence})
    after = deepcopy(snapshot)
    rows = captions(after,track,extent)
    decisions = []
    pending = []
    for i,(left,right) in enumerate(zip(rows,rows[1:]),1):
        a,b = left['end'],right['start']
        if a == b or (max_gap_ms is not None and Fraction((b-a)*1000,rate) >= max_gap_ms):
            continue
        protected = [r for r in groups['protected'] if r['frames'][0] < b and a < r['frames'][1]]
        continuous = [r for r in groups['continuous'] if r['frames'][0] <= a < b <= r['frames'][1]]
        row = {'gap_index':i,'frames':[a,b]}
        if protected:
            row.update(action='preserve',evidence=protected)
        else:
            left['end'] = b
            row.update(
                action='close',
                close_mode='explicit-continuous' if continuous else 'default-non-protected',
                evidence=continuous if continuous else [{'reason':'非保护区句间间隙默认闭合','evidence':review['evidence']}],
            )
        decisions.append(row)
    after['fingerprint'] = fingerprint(after)
    return after, decisions, pending


def prepare(root, handoff, review_path):
    review = load(review_path)
    snapshot = load(bound_file(review['snapshot']))
    process = load(root/'process.json')
    require(process['handoff_id'] == handoff['handoff_id'] and snapshot['timeline_id'] == process['timeline_id']
            and snapshot['timeline_id'] not in (handoff['binding'].get('timeline_id'),handoff.get('axis03',{}).get('timeline_id')),
            '字幕收尾仅处理本语种采用过程轴')
    result = build(snapshot,handoff,review)
    from fine_integrity import require_audit
    result['integrity_before']=require_audit(root,handoff,snapshot,track=result['subtitle_track'])
    result['integrity_predicted']=require_audit(root,handoff,result['change']['after'],track=result['subtitle_track'])
    result['review'] = record(review_path)
    path = root/'subtitle-cache'/f'{POLICY}-{digest(result)}.json'
    adopt(path,result)
    return path


def verify(plan, actual):
    expected = plan['change']['after']
    require(actual.get('provenance') == 'resolve-sdk-live'
            and actual['project_id'] == expected['project_id'] and actual['timeline_id'] == expected['timeline_id']
            and actual['fingerprint'] == fingerprint(actual) == expected['fingerprint'],
            '最终字幕未对应实际写后回读')
    require(plan['status'] == 'planned' and not plan['pending'], '仍有无依据的短缝待处理')
    before = plan['change']['before']
    require(all(expected['tracks'][k] == before['tracks'][k] for k in ('video','audio'))
            and expected['markers'] == before['markers'] and expected['end'] == before['end'],
            '字幕收尾不得改变音画或锚点')
    old = captions(before,plan['subtitle_track'],plan['frames'])
    new = captions(actual,plan['subtitle_track'],plan['frames'])
    require([(r['start'],r['name']) for r in old] == [(r['start'],r['name']) for r in new]
            and all(a['end'] <= b['end'] for a,b in zip(old,new,strict=True)), '字幕开口、正文或条数变化')
    return new


def apply(root, handoff, course, plan_path):
    from fine_edit import activate, box, sdk_lock, collect
    from fine_work_media import DEPENDENCIES_BIN
    from course_workflow import write
    from timeline_delta import apply as apply_delta
    plan = load(plan_path)
    review = load(bound_file(plan['review']))
    require(load(bound_file(review['snapshot'])) == plan['change']['before'], '字幕收尾快照来源变化')
    rebuilt = build(plan['change']['before'],handoff,review)
    require({k:v for k,v in plan.items() if k not in ('review','integrity_before','integrity_predicted')} == rebuilt, '字幕收尾计划或证据变化')
    require(plan['status'] == 'planned', '先处理具体待补证帧段，再继续字幕收尾')
    receipt_path = plan_path.with_suffix('.readback.json')
    with sdk_lock(wait=True):
        manager,project = activate(course)
        matches = [project.GetTimelineByIndex(i) for i in range(1,project.GetTimelineCount()+1)]
        matches = [t for t in matches if t and t.GetUniqueId() == plan['change']['before']['timeline_id']]
        require(project.GetUniqueId() == handoff['binding']['project_id'] and len(matches) == 1,
                '字幕收尾工程或时间线身份不符')
        timeline = matches[0]
        if receipt_path.exists() or not plan['change']['operations']:
            actual = collect(project,timeline)
        else:
            pool = project.GetMediaPool()
            folder = box(pool,box(pool,box(pool,pool.GetRootFolder(),course['course']),'口型翻译'),handoff['language'])
            folder = box(pool,folder,DEPENDENCIES_BIN)
            from fine_integrity import guarded_delta
            actual = guarded_delta(root,handoff,plan['change'],timeline,project,folder,
                                   plan_path.with_suffix('.progress.json'),root/'subtitle-cache')
        rows = verify(plan,actual)
        from fine_integrity import require_audit,saved_delta
        integrity_receipt=require_audit(root,handoff,actual,track=plan['subtitle_track'])
        require(manager.SaveProject(), '最终字幕保存失败，保留局部续跑记录')
        if plan_path.with_suffix('.progress.json').exists():
            saved_delta(plan_path.with_suffix('.progress.json'))
        srt = final_srt(plan,rows)
        subtitle = root/'subtitle-cache'/f'final-display-{digest(srt.hex())}.srt'
        adopt(subtitle,srt)
        snapshot_path = plan_path.with_suffix('.snapshot.json')
        adopt(snapshot_path,actual)
        result = {'policy':POLICY,'handoff_id':handoff['handoff_id'],'language':handoff['language'],
                  'timeline_id':actual['timeline_id'],'timeline_revision':actual['fingerprint'],
                  'plan':record(plan_path),'snapshot':record(snapshot_path),'subtitle':record(subtitle),
                  'status':'final-caption-readback-passed','integrity_receipt':integrity_receipt}
        adopt(receipt_path,result)
        write(root/'final-caption.json',result)
        return result


def final_srt(plan, rows):
    from fine_integrity import text
    origin = plan['frames'][0]
    rate = Fraction(plan['rate'])
    return serialize([Cue(str(i),frame_ms(r['start']-origin,rate),frame_ms(r['end']-origin,rate),
                          tuple(text(r['name']).split('\n'))) for i,r in enumerate(rows,1)])


def check_receipt(reference, handoff, timeline, revision):
    receipt = load(bound_file(reference))
    require(receipt.get('status') == 'final-caption-readback-passed'
            and receipt.get('handoff_id') == handoff['handoff_id'] and receipt.get('language') == handoff['language']
            and receipt.get('timeline_id') == timeline and receipt.get('timeline_revision') == revision,
            '缺当前最终字幕收尾回读，须完成普通短缝处理')
    plan = load(bound_file(receipt['plan']))
    rebuilt = build(plan['change']['before'],handoff,load(bound_file(plan['review'])))
    require({k:v for k,v in plan.items() if k not in ('review','integrity_before','integrity_predicted')} == rebuilt, '最终字幕收尾计划变化')
    rows = verify(plan,load(bound_file(receipt['snapshot'])))
    require(bound_file(receipt['subtitle']).read_bytes() == final_srt(plan,rows), '最终字幕文件不符实际回读')
    return receipt
