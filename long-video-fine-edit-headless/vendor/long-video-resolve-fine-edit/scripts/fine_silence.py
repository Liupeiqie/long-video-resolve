"""5.6 Blue-only analysis and synchronized ripple plan; never mutates Resolve."""
from argparse import ArgumentParser
from fractions import Fraction
from pathlib import Path
from copy import deepcopy
import json
import math
import sys
import wave

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import load, require
from delivery_plan import adopt, bound_file, frame_ms, record
from resolve_revision import expected_media, fingerprint, hit, mapped, remaining
from subtitles import stamp
from fine_finishing import EXTRA_TAIL_FRAMES, silence_bounds

POLICY='fine-blue-ripple-v4-empty-content'


def measure(pcm, timeline_rate, a, b, *, allow_short=False):
    """For each actual channel, verify whole-candidate peak and every frame-stepped 600 ms RMS."""
    sr=pcm.getframerate(); channels=pcm.getnchannels(); size=pcm.getsampwidth()
    def sample(frame):
        return round(Fraction(frame*sr,timeline_rate))
    lo,hi=sample(a),sample(b)
    require(0<=lo<hi<=pcm.getnframes(),'轨道 PCM 没覆盖候选全部帧')
    pcm.setpos(lo)
    raw=pcm.readframes(hi-lo)
    require(len(raw)==(hi-lo)*size*channels,'轨道 PCM 实际采样不完整')
    fullscale=1<<(8*size-1)
    peak_limit=fullscale*10**(-78/20)
    mean_limit=(fullscale*10**(-95/20))**2
    window=(sr*3+4)//5
    require(allow_short or hi-lo>=window,'蓝标候选覆盖不足 600 ms 实际音频')
    window=min(window,hi-lo)
    starts=sorted(set(sample(f)-lo for f in range(a,b) if sample(f)+window<=hi) | {hi-lo-window})
    # Retain cumulative energies only at window endpoints (not per PCM sample).
    points=set(starts)|{i+window for i in starts}
    peak=0; worst=0
    for ch in range(channels):
        prefix={0:0}; energy=0
        for index, offset in enumerate(range(ch*size,len(raw),channels*size),1):
            s=int.from_bytes(raw[offset:offset+size],'little',signed=True)
            peak=max(peak,abs(s)); energy+=s*s
            if index in points:
                prefix[index]=energy
        worst=max(worst,max((prefix[i+window]-prefix[i])/window for i in starts))
    def db(level):
        return 20*math.log10(level/fullscale) if level else None
    return {'peak_dbfs':db(peak),'max_600ms_rms_dbfs':db(math.sqrt(worst)),
            'channels':channels,'rms_window_ms':window*1000/sr,'passed':peak<=peak_limit and worst<=mean_limit}


def frame_markers(snapshot):
    for key,value in snapshot['markers'].items():
        a=int(key)+snapshot['start']
        count=value.get('duration',1)
        require(type(count) in (int,float) and count>=1 and int(count)==count,'扫描时码有无效标记')
        yield a,a+int(count),value


def predict(snapshot, cuts, removed_blue, *, preserve_cut_marker_collision=False, processed_color="Blue"):
    """Map tracks and markers. A None processed color skips cut annotations entirely."""
    tracks={kind:expected_media(snapshot['tracks'][kind],cuts) for kind in ('video','audio')}
    # Preserve each link by matching the retained source-piece interval.
    for new in tracks['video']:
        old=[r for r in snapshot['tracks']['video'] if r['track']==new['track'] and r['path']==new['path']
             and any(mapped(a,cuts)==new['start'] and mapped(b,cuts)==new['end'] and
                     r['src']+a-r['start']==new['src'] for a,b in remaining(r['start'],r['end'],cuts))]
        require(len(old)==1,'音画映射有歧义，不能预估同步合拢')
        links=[]
        for a,b in old[0].get('audio_links',[]):
            for x,y in remaining(a,b,cuts):
                lo,hi=max(new['start'],mapped(x,cuts)),min(new['end'],mapped(y,cuts))
                if lo<hi:
                    links.append([lo,hi])
        new['audio_links']=sorted(links)
    tracks['subtitle']=[{**cue,'start':mapped(cue['start'],cuts),'end':mapped(cue['end'],cuts)}
                        for cue in snapshot['tracks']['subtitle']
                        if mapped(cue['start'],cuts) < mapped(cue['end'],cuts)]
    markers={}
    for a,b,row in frame_markers(snapshot):
        if a in removed_blue:
            continue
        if mapped(b,cuts)<=mapped(a,cuts):
            continue
        key=str(mapped(a,cuts)-snapshot['start'])
        require(key not in markers and mapped(b,cuts)>mapped(a,cuts),'合拢导致保留标记冲突')
        markers[key]={**row,'duration':mapped(b,cuts)-mapped(a,cuts)}
    for left,right in (cuts if processed_color is not None else ()):
        key=str(mapped(left,cuts)-snapshot['start'])
        note = f'原过程轴半开帧 {left}–{right}'
        if preserve_cut_marker_collision and key in markers:
            # Resolve stores only one marker per frame. Keep the event or review color.
            markers[key]['note'] = '；'.join(filter(None, [markers[key].get('note'), '[已处理] 静音已删：'+note]))
            continue
        require(key not in markers,'已处理静音标记位置冲突')
        markers[key]={'name':'[已处理] 静音已删','color':processed_color,'duration':1,
                      'note':note, 'customData':POLICY}
    return {'tracks':tracks,'track_meta':deepcopy(snapshot['track_meta']),'markers':markers,
            'start':snapshot['start'],'end':mapped(snapshot['end'],cuts)}


def make_plan(handoff, process, snapshot, review, *, provenance='resolve-sdk-live'):
    handoff_id=handoff['handoff_id']
    require(process.get('handoff_id')==handoff_id and snapshot['provenance']==provenance
            and process['timeline_id']==snapshot['timeline_id']
            and snapshot['project_id']==process['project_id']==handoff['binding']['project_id']
            and snapshot['fingerprint']==fingerprint(snapshot),'扫描须使用本轮过程轴的 SDK 快照')
    binding={'handoff_id':handoff_id,'project_id':snapshot['project_id'],'timeline_id':snapshot['timeline_id'],
             'timeline_revision':snapshot['fingerprint'],'language':handoff['language']}
    require(review.get('binding')==binding and review.get('main_frames')==[snapshot['start'],process['main_frames']+snapshot['start']]
            and review.get('protection_scan_complete') is True and isinstance(review.get('protection_evidence'),str)
            and review['protection_evidence'].strip(),'缺同版 5.5 全正片讲话、反应声、未知声与保护区扫描')
    from fine_source_reference import checked, classify
    require(review.get('source_reference'),'删剪前须有同版原画、原声与回片对应，不能只凭回片静音')
    source_record=review['source_reference']
    source_reference=checked(bound_file(source_record),handoff)
    from fine_content_evidence import checked_decisions,source_allows
    decisions=checked_decisions(review,binding,source_record)
    start,end=review['main_frames']
    require(start<end<=snapshot['end'],'扫描正片范围不符')
    rate=Fraction(str(snapshot['settings']['timelineFrameRate']).split()[0])
    def span(block):
        require(isinstance(block,list) and len(block)==2 and all(type(x) is int for x in block)
                and start<=block[0]<block[1]<=end,'保护或候选范围越过正片')
        return block
    protection=review.get('protected')
    require(isinstance(protection,list),'缺实际保护区明细（包括空清单）')
    protected=[]
    for row in protection:
        require(row.get('reason') and row.get('evidence'),'保护区无具体理由或依据')
        protected.append((span(row['frames']),row['reason']))
    scans=review.get('tracks')
    require(isinstance(scans,dict) and set(scans)=={'A1','A2'},'必须提供当前 A1/A2 两轨而非源片或混合声')
    require(({r['track'] for r in snapshot['tracks']['audio']} |
             {m['index'] for m in snapshot['track_meta']['audio']}) >= {1,2}
            and scans['A1']['pcm']['path']!=scans['A2']['pcm']['path'],
            '缺当前独立 A1/A2 音源；不能用同一个 PCM 文件代替')
    readers=[]
    cuts=[]; removed=set(); rows=[]
    try:
        for label in ('A1','A2'):
            item=scans[label]
            require(item.get('source')=='current-timeline-isolated-track' and item.get('frames')==[start,end]
                    and isinstance(item.get('evidence'),str) and item['evidence'].strip(),
                    f'{label} 未证明来自本版时间线逐轨实音')
            pcm=wave.open(str(bound_file(item['pcm'])),'rb'); readers.append((label,pcm))
            require(pcm.getcomptype()=='NONE' and pcm.getsampwidth() in (2,3,4)
                    and 0<pcm.getnchannels()<=16 and 8000<=pcm.getframerate()<=192000
                    and abs(pcm.getnframes()-round(Fraction((end-start)*pcm.getframerate(),rate)))<=1,
                    f'{label} 不是与全正片帧边界一致的整数 PCM')
        marks=list(frame_markers(snapshot))
        candidates=list(marks)
        for (a,b),decision in decisions.items():
            span([a,b])
            if not any(x==a and y==b and r.get('color') in {'Blue','Red'} for x,y,r in marks):
                candidates.append((a,b,{'color':'Blue','name':'无效内容已核准','duration':b-a}))
        for a,b,row in sorted(candidates,key=lambda x:x[0]):
            color=row.get('color')
            if color not in {'Blue','Red'} or a>=end:
                continue
            if row.get('name','').startswith('[已处理]'):
                continue
            reasons=[];decision=decisions.get((a,b))
            measurements={};source_check=None
            if color=='Red' and not decision:
                reasons.append('红标不自动删')
            else:
                if a<start or b>end or (not decision and Fraction(b-a,rate)<Fraction(3,5)):
                    reasons.append('不在正片内或不足 600 ms')
                if not decision and any(hit(a,b,c['start'],c['end']) for c in snapshot['tracks']['subtitle']):
                    reasons.append('命中字幕覆盖')
                if decision and any(a<=c['start']<c['end']<=b for c in snapshot['tracks']['subtitle']):
                    reasons.append('完整字幕会归零，须先按实际发声修复该条对应')
                reasons.extend(reason for (x,y),reason in protected if hit(a,b,x,y))
                if any(row is not another and hit(a,b,x,y) and
                       (not decision or another.get('color') not in {'Blue','Red'}) for x,y,another in marks):
                    reasons.append('与现有标记重叠，原样保留')
                # Content decisions carry already reviewed final boundaries; do not
                # add the padding a second time or retain six frames of a useless shot.
                left,right=(a,b) if decision else silence_bounds(a,b,rate)
                if left>=right:
                    reasons.append('两侧各留 100 ms 且前段尾部再留 6 帧后无可删除区间')
                if not reasons:
                    source_check=classify(source_reference,handoff,snapshot,a,b)
                    allowed=source_allows(source_check,decision) if decision else source_check['status']=='confirmed-empty-wait'
                    if not allowed:reasons.append(source_check['reason'])
                if not reasons:
                    for label,pcm in readers:
                        measurements[label]=measure(pcm,rate,a-start,b-start,allow_short=bool(decision))
                    if not decision and not all(sample['passed'] for sample in measurements.values()):
                        reasons.append('A1 或 A2 未通过 −78 dBFS 峰值 / −95 dBFS 600 ms RMS 双阈值')
                if not reasons:
                    # Do not silently create tiny outside pieces or touch later V3/V4 overlays.
                    for kind,media in snapshot['tracks'].items():
                        for clip in media:
                            c,d=clip['start'],clip['end']
                            if not hit(left,right,c,d):
                                continue
                            if kind=='video' and clip['track']>=3:
                                reasons.append('候选跨补镜或飞标，不自动改')
                            elif kind!='subtitle' and (not clip.get('path') or clip.get('src') is None):
                                reasons.append('音画源帧无法重映射')
                            elif not decision and any(0<y-x<=5 for x,y in remaining(c,d,[(left,right)])):
                                reasons.append('可能留下 1–5 帧残片，保留待核')
                if not reasons:
                    cuts.append([left,right]); removed.add(a)
            rows.append({'color':color,'frames':[a,b],'timecodes':[stamp(frame_ms(a-start,rate)),
                         stamp(frame_ms(min(b,end)-start,rate))], 'status':'retained' if reasons else 'eligible',
                         'source_check':source_check,'content_decision':decision['record'] if decision else None,
                         'decision_route':'confirmed-empty-content' if decision else 'near-zero-energy',
                         'measurements':measurements,'reasons':list(dict.fromkeys(reasons))})
    finally:
        for _,pcm in readers:
            pcm.close()
    from course_plan import merge_ranges
    cuts=merge_ranges(cuts)
    removed.update(a for a,b,r in frame_markers(snapshot) if r.get('color') in {'Blue','Red'}
                   and any(x<=a<b<=y for x,y in cuts))
    predicted=predict(snapshot,cuts,removed) if cuts else None
    short_report=None
    if process.get('placements'):
        from fine_short_shots import scan
        target={**snapshot,**(predicted or {})};target['fingerprint']=fingerprint(target)
        short_report=scan(target,handoff,process,main_end=mapped(end,cuts),provenance=provenance)
    return {'policy':POLICY,'status':'offline-ripple-planned' if cuts else 'no-auto-eligible-blue',
            'tail_policy':{'base_margin_ms_each_side':100,'extra_outgoing_tail_frames':EXTRA_TAIL_FRAMES},
            'binding':binding,'source_reference':source_record,'restoration_required':source_reference['restoration_required'],'remove_frames':cuts,'retained':[r for r in rows if r['status']=='retained'],
            'checks':rows,'predicted':predicted,'predicted_short_shots':short_report,
            'applied':False,'must_notify_user':bool(cuts) or any(x['status']=='retained' for x in rows),
            'write_limit':'未验证可无损同步合拢动态原生字幕、对照轨与标记的 Resolve 写入；本程序只生成有源帧和字幕回读预期的计划。'}


def main():
    p=ArgumentParser(description=__doc__)
    for name in ('handoff','snapshot','review'):
        p.add_argument('--'+name,type=Path,required=True)
    a=p.parse_args()
    from fine_edit import read_handoff
    from course_plan import course_temporary_path, safe, sha
    handoff,course=read_handoff(a.handoff)
    folder=course_temporary_path(course,course['content'],'fine-edit',safe(handoff['language']),'silence')
    result=make_plan(handoff,load(a.handoff.parent/'process.json'),load(a.snapshot),load(a.review))
    result['inputs']={'snapshot':record(a.snapshot),'review':record(a.review)}
    target=folder/f'blue-plan-{POLICY}-{sha(a.snapshot)[:16]}-{sha(a.review)[:16]}.json'
    adopt(target,result)
    print(json.dumps({k:v for k,v in result.items() if k not in ('predicted','checks','inputs')}|{'path':str(target)},ensure_ascii=False))


if __name__=='__main__':
    main()
