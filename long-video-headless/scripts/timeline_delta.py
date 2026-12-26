"""Deterministic local timeline changes; no SDK connection on import.

An immutable plan and an operation cursor allow readback-before-replay after an
interrupted SDK call. Unchanged clips are moved, never reimported or rebuilt.
"""
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from course_plan import require, load
from resolve_revision import digest, fingerprint, expected_media, mapped, remaining

KINDS = ('video', 'audio', 'subtitle')
FINE_ENGINEERING_API = 1  # default rough-cut behavior is unchanged


def signature(kind, row):
    return (row['start'], row['end'], row['track'],
            ' '.join(row.get('name', '').split()) if kind == 'subtitle' else row['src'],
            None if kind == 'subtitle' else row['path'])


def state(snapshot):
    return {**{k: sorted([list(signature(k, r)) for r in snapshot['tracks'][k]]) for k in KINDS},
            'markers': snapshot['markers']}


def plan(before, after):
    require(before['project_id'] == after['project_id'] and before['timeline_id'] == after['timeline_id'],
            '局部修改不得更换工程或轴身份')
    operations = []; removed = []
    moved = []; added = []
    for kind in KINDS:
        old = {signature(kind,r):r for r in before['tracks'][kind]}
        new = {signature(kind,r):r for r in after['tracks'][kind]}
        require(len(old)==len(before['tracks'][kind]) and len(new)==len(after['tracks'][kind]), '局部计划含重复片段')
        old_only = {s:r for s,r in old.items() if s not in new}
        new_only = {s:r for s,r in new.items() if s not in old}
        # Exact source interval (or unchanged subtitle text and width) identifies a move.
        def key(r):
            return (r['track'], r['end']-r['start'], ' '.join(r.get('name','').split()) if kind=='subtitle' else (r['path'],r['src']))
        for s,r in sorted(old_only.items()):
            matches = [(t,q) for t,q in new_only.items() if key(q)==key(r)]
            require(len(matches)<=1, '局部移动来源不唯一')
            if matches:
                t,q = matches[0]
                moved.append({'op':'move','kind':kind,'old':list(s),'row':q})
                del new_only[t]
            else:
                removed.append({'kind':kind,'old':list(s)})
        added.extend({'op':'add','kind':kind,'row':r} for r in new_only.values())
    if removed: operations.append({'op':'delete','items':removed})
    # Move leftmost first for left shifts, rightmost first for right shifts.
    moved.sort(key=lambda o:(0 if o['row']['start']<o['old'][0] else 1,
                            o['row']['start'] if o['row']['start']<o['old'][0] else -o['row']['start']))
    operations += moved + sorted(added,key=lambda o:(o['row']['start'],o['kind']))
    if before['markers'] != after['markers']:
        for f in before['markers']:
            if after['markers'].get(f) != before['markers'][f]: operations.append({'op':'unmark','frame':f})
        for f,row in after['markers'].items():
            if before['markers'].get(f) != row: operations.append({'op':'mark','frame':f,'row':row})
    return {'schema':1,'before':before,'after':after,'operations':operations}


def progress_states(change):
    current = deepcopy(state(change['before'])); result=[deepcopy(current)]
    for op in change['operations']:
        kind = op.get('kind')
        if op['op']=='delete':
            for item in op['items']: current[item['kind']].remove(item['old'])
        elif op['op']=='move':
            current[kind].remove(op['old']); current[kind].append(list(signature(kind,op['row'])))
        elif op['op']=='add': current[kind].append(list(signature(kind,op['row'])))
        elif op['op']=='unmark': current['markers'].pop(op['frame'])
        elif op['op']=='mark': current['markers'][op['frame']]=op['row']
        for k in KINDS: current[k].sort()
        result.append(deepcopy(current))
    require(result[-1]==state(change['after']), '局部操作计划与目标不一致')
    return result


def reconcile(change, actual, cursor):
    before=change['before']
    require(actual['project_id']==before['project_id'] and actual['timeline_id']==before['timeline_id']
            and actual['name']==before['name'] and actual['settings']==before['settings'] and actual['track_meta']==before['track_meta'],
            '局部续跑工程、轨道或参数变化')
    require(all(actual['sources'][path]==identity for path,identity in before.get('sources',{}).items()
                if path in actual.get('sources',{})), '局部续跑依赖文件变化')
    states=progress_states(change); observed=state(actual)
    require(type(cursor) is int and 0<=cursor<len(states), '局部操作检查点无效')
    # Only the last unacknowledged SDK call may have completed.
    if observed==states[cursor]: return cursor
    if cursor+1<len(states) and observed==states[cursor+1]: return cursor+1
    raise ValueError('局部写入现场不符：保留现场，仅处理该操作涉及的帧段，不重建整轴')


def deletion_plan(before, cuts, captions):
    from course_plan import frame_cues
    after=deepcopy(before)
    after['end']=mapped(before['end'],cuts)
    for kind in ('video','audio'):
        after['tracks'][kind]=expected_media(before['tracks'][kind],cuts)
    after['tracks']['subtitle']=[{'start':a,'end':b,'track':1,'src':None,'path':None,'name':'\n'.join(c.lines)}
        for a,b,c in frame_cues(captions,Fraction(before['settings']['timelineFrameRate']),after['end'])]
    require(not any(a<int(f)+r['duration'] and int(f)<b for a,b in cuts for f,r in before['markers'].items()),
            '新增删区碰到既有标记，须先解决保护冲突')
    after['markers']={str(mapped(int(f),cuts)):r for f,r in before['markers'].items()}
    for row in after['tracks']['video']: row['audio_links']=[[row['start'],row['end']]]
    after['fingerprint']=fingerprint(after)
    return plan(before,after)


def apply(change, timeline, project, folder, journal_path, cache):
    """Caller owns sdk_lock and course identity. One initial and one final full read."""
    from course_workflow import write
    from resolve_course import all_items, get_media, add_marker, versioned_caption
    from resolve_revision import collect
    from subtitles import Cue, serialize
    expected=digest(change)
    journal=load(journal_path) if Path(journal_path).is_file() else None
    actual=collect(project,timeline)
    if journal:
        require(journal['plan_sha256']==expected, '局部续跑计划变化')
        cursor=reconcile(change,actual,journal['cursor'])
    else:
        require(actual['fingerprint']==change['before']['fingerprint'], '局部操作现场已变')
        cursor=0
    write(Path(journal_path),{**(journal or {}),'plan_sha256':expected,'cursor':cursor})
    items={}
    for kind in KINDS:
        for track,item in all_items(timeline,kind):
            row={'start':round(item.GetStart()),'end':round(item.GetEnd()),'track':track,
                 'name':item.GetName(),'src':round(item.GetLeftOffset()) if kind!='subtitle' else None,
                 'path':str(Path(item.GetMediaPoolItem().GetClipProperty('File Path')).resolve()) if kind!='subtitle' else None}
            key=(kind,signature(kind,row)); require(key not in items,'局部操作片段不唯一'); items[key]=item
    require(project.SetCurrentTimeline(timeline),'局部写入无法选择已核准的目标轴')
    pool=project.GetMediaPool()
    require(pool.SetCurrentFolder(folder),'局部依赖箱无法选择')
    for index,op in enumerate(change['operations'][cursor:],cursor):
        kind=op.get('kind'); action=op['op']
        if action=='delete':
            clips=[items[(r['kind'],tuple(r['old']))] for r in op['items']]
            require(timeline.DeleteClips(clips,False), '局部删除失败')
            for r in op['items']: items.pop((r['kind'],tuple(r['old'])))
        elif action=='move':
            clip=items.pop((kind,tuple(op['old']))); row=op['row']
            require(timeline.MoveItems([clip],{'trackType':kind,'trackIndex':row['track'],'startFrame':row['start']},False), '局部移位失败')
            items[(kind,signature(kind,row))]=clip
        elif action=='add':
            row=op['row']
            if kind=='subtitle':
                fps=Fraction(change['before']['settings']['timelineFrameRate'])
                cue=Cue('1',round(row['start']/fps*1000),round(row['end']/fps*1000),tuple(row['name'].split('\n')))
                path=Path(cache)/'delta.srt'; path.parent.mkdir(parents=True,exist_ok=True); write(path,serialize([cue]))
                media=get_media(pool,folder,versioned_caption(path,cache))
                prior={c.GetUniqueId() for _,c in all_items(timeline,'subtitle')}
                require(pool.AppendToTimeline([{'mediaPoolItem':media,'trackIndex':row['track']}]), '局部字幕导入失败')
                clips=[c for _,c in all_items(timeline,'subtitle') if c.GetUniqueId() not in prior]
                require(len(clips)==1 and timeline.MoveItems(clips,{'trackType':'subtitle','trackIndex':row['track'],'startFrame':row['start']},False),'局部字幕定位失败')
            else:
                media=get_media(pool,folder,row['path'])
                clips=pool.AppendToTimeline([{'mediaPoolItem':media,'mediaType':1 if kind=='video' else 2,
                    'trackIndex':row['track'],'startFrame':row['src'],
                    'endFrame':row['src']+row['end']-row['start'],'recordFrame':row['start']}])
                require(len(clips or [])==1,'局部音画写入失败')
            items[(kind,signature(kind,row))]=clips[0]
        elif action=='unmark': require(timeline.DeleteMarkerAtFrame(int(op['frame'])),'局部标记更新失败')
        elif action=='mark': add_marker(timeline,int(op['frame']),op['row'])
        current_journal=load(journal_path)
        write(Path(journal_path),{**current_journal,'plan_sha256':expected,'cursor':index+1})
    # Re-link only affected/new pairs. Repeating this after a disconnect is safe.
    changed=[o['row'] for o in change['operations'] if o['op'] in ('add','move') and o['kind']=='video']
    for row in changed:
        video=items[('video',signature('video',row))]
        audio=[c for (kind,s),c in items.items() if kind=='audio' and s[:2]==(row['start'],row['end']) and s[2]==(row['track'] if row['track'] in [r['index'] for r in change['before']['track_meta']['audio']] else 1)]
        if audio: require(len(audio)==1 and timeline.SetClipsLinked([video,audio[0]],True),'局部音画链接失败')
    actual=collect(project,timeline)
    require(reconcile(change,actual,len(change['operations']))==len(change['operations'])
            and actual['end']==change['after']['end'], '局部写入最终回读失败')
    # Surrounding audio routing and links are independently checked by the caller.
    return actual


def replacement_plan(before, entries, *, allow_audio_only=False):
    """Replace certified regions using local assets; ripple every downstream track.

Only declared V1/A1 content is replaced. Non-output comparison material inside a
length-changing region retains as many original source frames as fit, without
stretching. All reference material outside that region is retained and shifted.
"""
    entries=sorted(entries,key=lambda r:r['frame'])
    require(all(a['end']<=b['frame'] for a,b in zip(entries,entries[1:])), '中插替换范围重叠')
    def width(r): return r['asset_frames'][1]-r['asset_frames'][0]
    def at(f, end_boundary=False):
        shift=0
        for r in entries:
            a,b=r['frame'],r['end']; n=width(r)
            if f<a or (f==a and (a<b or end_boundary)): break
            if f<b:
                return a+shift+min(f-a,n)
            shift+=n-(b-a)
        return f+shift
    after=deepcopy(before)
    for kind in KINDS:
        result=[]
        for row in before['tracks'][kind]:
            if kind=='subtitle':
                require(not any(r['components']==['video','audio'] and row['start']<r['end'] and r['frame']<row['end']
                                for r in entries), '原声画替换触及定稿字幕，须先核准该段字幕归属，不丢字幕')
                result.append({**row,'start':at(row['start']),'end':at(row['end'],True)}); continue
            relevant=[r for r in entries if (row['track']==1 and kind in r['components']) or width(r)!=r['end']-r['frame']]
            cuts=sorted({row['start'],row['end'],*[f for r in relevant for f in (r['frame'],r['end']) if row['start']<f<row['end']]})
            for a,b in zip(cuts,cuts[1:]):
                r=next((r for r in relevant if r['frame']<=a<b<=r['end']),None)
                if r and row['track']==1 and kind in r['components']: continue
                x=at(a); length=b-a
                if r: length=min(length,max(0,at(r['frame'])+width(r)-x))
                if length:
                    result.append({**row,'start':x,'end':x+length,'src':row['src']+a-row['start']})
        if kind!='subtitle':
            for r in entries:
                if kind in r['components']:
                    a=r['frame']+sum(width(q)-(q['end']-q['frame']) for q in entries[:entries.index(r)]); source=Path(r['media']['path']).resolve()
                    result.append({'track':1,'start':a,'end':a+width(r),'src':r['asset_frames'][0],
                                   'path':str(source),'name':source.name})
        after['tracks'][kind]=sorted(result,key=lambda r:(r['start'],r['track'],r['end']))
    for r in entries:
        require(0<=r['frame']<=r['end']<=before['end'] and width(r)>0,'中插范围无效')
        require(r['components'] in (['video'],['video','audio'])
                or allow_audio_only and r['components']==['audio'], '中插组件无效')
        require(r['components']==['video','audio'] or width(r)==r['end']-r['frame'],
                '只恢复画面须等长；不能延伸、定格、借帧或改变原声音轨')
    after['markers']={}
    for f,marker in before['markers'].items():
        start=at(int(f)); stop=at(int(f)+marker['duration'],True)
        require(stop>start,'中插替换压掉受保护标记，须定点核准边界')
        require(str(start) not in after['markers'],'中插替换造成标记重叠')
        after['markers'][str(start)]={**marker,'duration':stop-start}
    after['end']=at(before['end'])
    after['fingerprint']=fingerprint(after)
    return plan(before,after)
