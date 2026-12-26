"""Shared, version-bound A1 VAD contract; no RMS/peak/picture silence classifier."""
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve/scripts'))
from course_plan import require,load,merge_ranges
from delivery_plan import bound_file
from resolve_revision import fingerprint

VAD_POLICY='fine-a1-vad-v2'
MARKER_POLICY='fine-rbg-v1-a1-vad60'
PADDING_MS=json.loads((Path(__file__).resolve().parents[1]/'assets/fine-audio-policy.json').read_text())['markers']['speech_padding_ms_each_side']

def span(x,start,end):
    require(isinstance(x,list) and len(x)==2 and all(type(v) is int for v in x)
            and start<=x[0]<x[1]<=end,'A1/保护/标记区间须为正片内半开整数帧')
    return x

def binding(handoff,snapshot):
    require(snapshot.get('provenance')=='resolve-sdk-live' and snapshot.get('fingerprint')==fingerprint(snapshot)
            and snapshot['project_id']==handoff['binding']['project_id'],'须为同版过程轴SDK快照')
    return {'handoff_id':handoff['handoff_id'],'language':handoff['language'],
            'project_id':snapshot['project_id'],'timeline_id':snapshot['timeline_id'],
            'timeline_revision':snapshot['fingerprint']}

def audio_signature(snapshot,frames):
    # Adding a marker must not force another VAD pass. Changing any A1 source,
    # gain/routing metadata or time range invalidates the acoustic cache.
    value={'project_id':snapshot['project_id'],'timeline_id':snapshot['timeline_id'],
           'frames':frames,'rate':snapshot['settings']['timelineFrameRate'],
           'A1':[r for r in snapshot['tracks']['audio'] if r['track']==1],
           'A1_meta':[r for r in snapshot.get('track_meta',{}).get('audio',[]) if r.get('index')==1]}
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

def checked_vad(handoff,snapshot,review):
    actual=binding(handoff,snapshot);require(review.get('binding')==actual,'审查与当前过程轴修订不符')
    frames=review.get('main_frames');require(isinstance(frames,list) and len(frames)==2,'缺完整A1范围')
    start,end=frames;span(frames,snapshot['start'],snapshot['end'])
    track=review.get('tracks',{}).get('A1',{})
    require(track.get('source')=='current-timeline-isolated-track' and track.get('frames')==frames
            and track.get('evidence'),'仅使用当前时间线独立A1实音，不能拿源片或A2代替')
    bound_file(track['pcm'])
    require(review.get('vad_report'),'缺共用的同一次A1 VAD回执；不回退峰值/RMS静音阈值')
    report=load(bound_file(review['vad_report']))
    require(report.get('policy')==VAD_POLICY and report.get('analysis_complete') is True
            and all(report.get('binding',{}).get(k)==v for k,v in actual.items() if k!='timeline_revision')
            and report.get('audio_signature')==audio_signature(snapshot,frames)
            and report.get('frames')==frames and report.get('pcm')==track['pcm'],
            'A1 VAD不是当前音源/音量/路由/帧范围；标记变化可复用，音频变化必须重测')
    require(report.get('speech_padding_ms') in (0,PADDING_MS),'VAD保护量不明，不能重复或猜测留量')
    for key in ('speech','short_sounds','uncertain_edges'):
        require(isinstance(report.get(key),list),'VAD缺'+key+'明细（可为空）')
    for x in report['speech']:span(x,start,end)
    for row in report['short_sounds']:
        span(row['frames'],start,end);require(row.get('evidence'),'短声缺同版A1依据')
    for row in report['uncertain_edges']:
        span(row['frames'],start,end)
        require(row.get('side') in ('previous_tail','next_onset') and row.get('evidence'),
                '红标疑点须说明前句尾音或后句起音及实际几帧')
    return report

def subtract(ranges,holes):
    result=[]
    for a,b in merge_ranges(ranges):
        pieces=[[a,b]]
        for c,d in merge_ranges(holes):
            pieces=[q for x,y in pieces for q in ([x,min(y,c)],[max(x,d),y]) if q[0]<q[1]]
        result.extend(pieces)
    return merge_ranges(result)

def padded_speech(report,rate):
    a,b=report['frames'];margin=math.ceil(Fraction(PADDING_MS,1000)*rate)
    if report['speech_padding_ms']==PADDING_MS:return merge_ranges(report['speech'])
    return merge_ranges([[max(a,x-margin),min(b,y+margin)] for x,y in report['speech']])

def green_events(handoff,snapshot,review,reference):
    from fine_source_reference import NATIVE_EVENTS
    start,end=review['main_frames'];rows=[]
    require(review.get('protection_scan_complete') is True and review.get('protection_evidence'),
            '缺独立绿标现场内容核对；不能以VAD没讲话推定没有保护事件')
    for row in review.get('protected',[]):
        span(row['frames'],start,end);require(row.get('reason') and row.get('evidence'),'绿标缺事件理由/依据')
        rows.append({'frames':row['frames'],'reason':row['reason'],'evidence':row['evidence']})
    # Native event ranges, not the old Chinese speech clock, become Green.
    segments={s['video']['path']:s['ordinal'] for s in handoff['segments']}
    for event in reference.get('events',[]):
        if event['kind'] not in NATIVE_EVENTS:continue
        x,y=event['return_frames']
        if x==y:continue # Missing events are restored via the separate restore stage.
        for clip in snapshot['tracks']['video']:
            if clip['track']!=1 or segments.get(clip.get('path'))!=event['ordinal']:continue
            lo=max(x,clip['src']);hi=min(y,clip['src']+clip['end']-clip['start'])
            if lo<hi:
                a=max(start,clip['start']+lo-clip['src']);b=min(end,clip['start']+hi-clip['src'])
                if a<b:rows.append({'frames':[a,b],'reason':event['kind'],'evidence':event['evidence']})
    for key,row in snapshot['markers'].items():
        if row.get('color')=='Green':
            a=snapshot['start']+int(key);b=a+int(row.get('duration',1));a=max(start,a);b=min(end,b)
            if a<b:rows.append({'frames':[a,b],'reason':row.get('name') or '既有绿标保护',
                               'evidence':row.get('note') or '本版SDK绿标实际范围'})
    return rows

def marker_scan(handoff,snapshot,review):
    from fine_source_reference import checked
    vad=checked_vad(handoff,snapshot,review)
    require(review.get('source_reference'),'缺上传粗剪原画原声对应，无法核对独立绿标')
    reference=checked(bound_file(review['source_reference']),handoff)
    greens=green_events(handoff,snapshot,review,reference);protected=merge_ranges([r['frames'] for r in greens])
    rate=Fraction(str(snapshot['settings']['timelineFrameRate']).split()[0]);speech=padded_speech(vad,rate)
    start,end=review['main_frames'];reds=[]
    for row in vad['uncertain_edges']:reds.append({**row,'reason':row['side']})
    margin=0 if vad['speech_padding_ms']==PADDING_MS else math.ceil(Fraction(PADDING_MS,1000)*rate)
    for row in vad['short_sounds']:
        a,b=row['frames'];previous=any(0<=a-y<=margin or a<=y<b for x,y in vad['speech'])
        following=any(0<=x-b<=margin or a<x<=b for x,y in vad['speech'])
        if previous or following:
            side='previous_tail' if previous else 'next_onset'
            reds.append({**row,'side':side,'reason':side})
        # Otherwise the entire isolated sound and surrounding silence stay Blue.
    red_frames=subtract([r['frames'] for r in reds],protected)
    blue=subtract([[start,end]],[*speech,*red_frames,*protected])
    return {'policy':MARKER_POLICY,'status':'offline-marker-plan','binding':binding(handoff,snapshot),
        'frames':[start,end],'vad_report':review['vad_report'],'audio_signature':vad['audio_signature'],
        'source_reference':review['source_reference'],'speech_padding_ms':PADDING_MS,
        'padding_already_in_vad':vad['speech_padding_ms']==PADDING_MS,'extra_cut_padding_frames':0,
        'Blue':blue,'Red':red_frames,'Green':protected,'red_details':reds,'green_details':greens,
        'speech':speech,'restoration_required':reference['restoration_required'],
        'classification_inputs':['same A1 VAD'],'peak_rms_picture_used_for_red_blue':False,'applied':False}
