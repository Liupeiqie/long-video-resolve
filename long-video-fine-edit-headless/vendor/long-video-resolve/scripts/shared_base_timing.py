"""Native SDK materialisation of a signed v2 map inside the existing export gate.

Uses documented TimelineItem.SetSpeed/GetSpeed. Does not render, use UI, decode a
course, or write original 02. Called only by shared_base after authorisation.
"""
from fractions import Fraction
import json
from pathlib import Path

from course_plan import require
from shared_timing import source_spans,range_markers,validate_context


def _base():
    import shared_base
    return shared_base


def preflight(source, plan, manifest, snapshot):
    validate_context(plan,manifest,snapshot)
    from shared_picture_review import validate as validate_picture_review
    validate_picture_review(plan)
    b=_base()
    for kind in ('video','audio'):
        items=list(b.all_items(source,kind))
        require(items,'采用二号缺少实际音画片段，不构造补时底板')
        for name in ('GetSourceStartFrame','GetSourceEndFrame','GetSpeed','SetSpeed'):
            require(all(callable(getattr(item,name,None)) for _,item in items),
                    '本机官方SDK缺少TimelineItem.'+name+'；保留计划，不改原轴或换路线')
    require(all(callable(getattr(source,n,None)) for n in ('AddMarker','GetMarkers','DeleteClips')),
            '本机SDK缺少范围标记或局部恢复接口，不构造补时底板')


def _row(track,item):
    media=item.GetMediaPoolItem();require(media,'共用补时片段缺少媒体身份')
    speed=item.GetSpeed();require(isinstance(speed,dict) and 'Percentage' in speed,'SDK未返回实际变速参数')
    path=media.GetClipProperty('File Path') or ''
    return {'track':track,'frames':[round(item.GetStart()),round(item.GetEnd())],
            'source_frames':[item.GetSourceStartFrame(),item.GetSourceEndFrame()],
            'media_id':media.GetUniqueId(),'path':str(Path(path).resolve()) if path else '',
            'speed_percent':float(speed['Percentage']),'pitch_correction':speed.get('PitchCorrection')}


def _matches(actual,wanted,raw=False):
    if any(actual[k]!=wanted[k] for k in ('track','source_frames','media_id','path')):return False
    a,b=wanted['frames'];duration=wanted['source_frames'][1]-wanted['source_frames'][0]
    if raw:
        return actual['frames']==[a,a+duration] and abs(actual['speed_percent']-100)<0.00001
    return (actual['frames']==[a,b] and abs(actual['speed_percent']-wanted['speed_percent'])<0.00001
            and (wanted['speed_percent']==100 or actual['pitch_correction'] is True))


def _items(timeline,kind):
    return sorted(_base().all_items(timeline,kind),key=lambda x:(round(x[1].GetStart()),x[0]))


def expected(plan,copy_media,assets,movie):
    wanted={'video':[],'audio':[]};objects={copy_media.GetUniqueId():copy_media}
    for media in [*assets.values(),*([movie] if movie else [])]:objects[media.GetUniqueId()]=media
    for op in source_spans(plan):
        width=op['frames'][1]-op['frames'][0]
        if op['kind']=='source':v=a=copy_media;vr=ar=op['source_frames']
        elif op['kind']=='picture':v=movie;a=assets[width];vr=op['source_frames'];ar=[0,width]
        else:v=a=assets[width];vr=ar=[0,width]
        for kind,media,span in (('video',v,vr),('audio',a,ar)):
            require(media,'补画未定位已核原片媒体')
            path=media.GetClipProperty('File Path') or ''
            wanted[kind].append({'track':1,'frames':op['frames'],'source_frames':span,
                'media_id':media.GetUniqueId(),'path':str(Path(path).resolve()) if path else '',
                'speed_percent':float(Fraction(op['speed'])*100)})
    return wanted,objects


def verify(timeline,wanted,manifest,plan):
    b=_base();b._display(timeline,manifest)
    require(timeline.GetStartFrame()==0 and timeline.GetEndFrame()==plan['frames'],'共用补时底板实际总长不符')
    require(timeline.GetTrackCount('video')==timeline.GetTrackCount('audio')==1
            and timeline.GetTrackCount('subtitle')==0 and timeline.GetTrackSubType('audio',1)=='stereo',
            '共用补时底板须为单视频/双声道且无字幕轨')
    require(b._track_states(timeline,('video','audio'))=={'video':[True],'audio':[True]},'共用补时底板关轨或静音')
    observed={}
    for kind in ('video','audio'):
        observed[kind]=[_row(n,item) for n,item in _items(timeline,kind)]
        require(len(observed[kind])==len(wanted[kind]) and all(_matches(a,c) for a,c in zip(observed[kind],wanted[kind])),
                '共用补时实际源帧、回跳/重放、速度或音高修正回读不符：'+kind)
    audio={round(item.GetStart()):item for _,item in _items(timeline,'audio')}
    for _,item in _items(timeline,'video'):
        linked=[r for r in item.GetLinkedItems() or [] if r.GetTrackTypeAndIndex()[0]=='audio']
        require(len(linked)==1 and linked[0].GetStart()==item.GetStart() and linked[0].GetEnd()==item.GetEnd(),
                '减速/补画的音画链接或边界不符')
        partner=audio[round(item.GetStart())]
        route=json.loads(partner.GetSourceAudioChannelMapping())['track_mapping']['1']
        require(route['channel_idx']==[1,2] and route['mute'] is False,'补时原声L/R路由不符')
    markers=_marker_rows(plan)
    current=timeline.GetMarkers() or {}
    for frame,row in markers.items():
        actual=current.get(frame,current.get(str(frame)))
        require(actual is not None and all(actual.get(k)==v for k,v in row.items()),'共用补时范围标记未实际读回')
    return {'tracks':observed,'expected':wanted,'markers':{str(k):v for k,v in markers.items()},'frames':plan['frames'],
            'rate':manifest['source']['rate'],'resolution':manifest['resolution'],'audio_channels':2,'subtitle_tracks':0,
            'track_enable':{'video':[True],'audio':[True]}}


def _marker_rows(plan):
    result={};colors={'slowdown':'Yellow','picture':'Cyan','black':'Red'}
    for index,row in enumerate(range_markers(plan)):
        a,b=row['frames'];require(a not in result,'补时范围标记起点冲突')
        result[a]={'color':colors[row['kind']],'name':{'slowdown':'补时·减速','picture':'补时·同镜头','black':'补时·黑屏'}[row['kind']],
                   'note':row['note'],'duration':b-a,'customData':f"long-video-resolve:timing:{plan['plan_sha256']}:{index}"}
    return result


def assemble(pool,target,plan,manifest,copy_media,assets,movie,progress,checkpoint):
    b=_base();wanted,objects=expected(plan,copy_media,assets,movie)
    for index in range(len(wanted['video'])):
        current={k:_items(target,k) for k in ('video','audio')}
        require(all(len(rows)<=index+1 or len(rows)==len(wanted[k]) for k,rows in current.items()),
                '补时现场不是已登记前缀，不覆盖未知片段')
        for kind,rows in current.items():
            require(all(_matches(_row(n,item),wanted[kind][i]) for i,(n,item) in enumerate(rows[:index])),
                    '共用补时前缀变化，保留现场并定点续跑')
        if all(len(current[k])>index and _matches(_row(*current[k][index]),wanted[k][index]) for k in current):
            continue
        cursor=progress.get('timing_cursor')
        require(not any(len(rows)>index for rows in current.values()) or
                cursor=={'index':index,'plan_sha256':plan['plan_sha256']},'未登记的补时中间片段，不接管')
        require(all(len(rows)<=index+1 for rows in current.values()),'未知后续补时内容，不回写前部')
        progress['timing_cursor']={'index':index,'plan_sha256':plan['plan_sha256']};checkpoint()
        for attempt in range(2):
            fresh=[]
            try:
                pair=[]
                for kind,media_type in (('video',1),('audio',2)):
                    rows=_items(target,kind);row=wanted[kind][index]
                    if len(rows)>index:
                        item=rows[index][1]
                        require(_matches(_row(1,item),row) or _matches(_row(1,item),row,raw=True),
                                '已登记中间片段的源帧或媒体被修改，不覆盖')
                    else:
                        appended=b._call(pool,'AppendToTimeline',[{'mediaPoolItem':objects[row['media_id']],
                            'mediaType':media_type,'trackIndex':1,'startFrame':row['source_frames'][0],
                            'endFrame':row['source_frames'][1],'recordFrame':row['frames'][0]}],write_operation=True)
                        require(isinstance(appended,list) and len(appended)==1,'共用补时原生片段写入失败')
                        item=appended[0];fresh.append(item)
                    pair.append(item)
                require(b._call(target,'SetClipsLinked',pair,True,write_operation=True),'不能链接补时音画')
                percentage=wanted['video'][index]['speed_percent']
                if percentage!=100:
                    options={'Percentage':percentage,'PitchCorrection':True,'RippleTimeline':False,'StretchKeyframesToFit':False}
                    for item in pair:
                        if abs(item.GetSpeed()['Percentage']-percentage)>0.00001 or item.GetSpeed().get('PitchCorrection') is not True:
                            require(b._call(item,'SetSpeed',options,write_operation=True),'SDK未设置已核局部速度')
                require(all(_matches(_row(1,item),wanted[kind][index]) for kind,item in zip(('video','audio'),pair)),
                        '新写补时片段出现重复源帧、错误速度或音画错位')
                break
            except ValueError as exc:
                # Only this invocation's two fresh trailing clips can be repaired.
                # A resumed/unknown scene is never deleted to force a pass.
                safe=(attempt==0 and len(fresh)==2 and all(round(item.GetStart())==wanted['video'][index]['frames'][0] for item in fresh)
                      and all(len(_items(target,k))==index+1 for k in ('video','audio')))
                if not safe:raise
                progress.setdefault('timing_repairs',[]).append({'index':index,'frames':wanted['video'][index]['frames'],
                    'action':'recreate-only-own-fresh-trailing-pair','reason':str(exc)})
                checkpoint()
                require(b._call(target,'DeleteClips',fresh,False,write_operation=True),'不能恢复本次新写的补时接头')
                require(all(len(_items(target,k))==index for k in ('video','audio')),'局部补时恢复未读回')
        checkpoint()
    for frame,row in _marker_rows(plan).items():
        current=target.GetMarkers() or {};present=current.get(frame,current.get(str(frame)))
        if present:
            require(all(present.get(k)==v for k,v in row.items()),'既有补时范围标记冲突，不覆盖')
        else:
            require(b._call(target,'AddMarker',frame,row['color'],row['name'],row['note'],row['duration'],row['customData'],
                            write_operation=True),'不能写入补时范围标记')
    return verify(target,wanted,manifest,plan)
