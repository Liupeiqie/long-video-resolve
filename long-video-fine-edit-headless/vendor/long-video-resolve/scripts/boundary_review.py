"""Local evidence refinement. Pure metadata/files only; never decode or contact SDK."""
from copy import deepcopy
from fractions import Fraction
from course_plan import require, merge_ranges, overlaps, frame_cues
from speech_junctions import artifact

POLICY='local-boundary-v1'


class BoundaryPending(ValueError):
    def __init__(self,candidates):
        self.candidates=candidates
        super().__init__('局部边界待 Agent 补证；不把整段保护当成局部保留依据')


def _covers(proof,a,b):
    scope=proof.get('reviewed_range',[])
    return (proof.get('confirmed') is True and proof.get('evidence_ref') and len(scope)==2
            and scope[0]<=a<b<=scope[1])


def measured_onset(proof,frame):
    """ASR/VAD hints cannot certify the onset, even with an estimated frame."""
    scope=proof.get('reviewed_range',[])
    return (proof.get('confirmed') is True and proof.get('evidence_ref') and len(scope)==2 and scope[0]<=frame<scope[1]
            and proof.get('onset_speaker')=='lecturer' and proof.get('onset_verified') is True and proof.get('onset_is_estimate') is False
            and proof.get('lecturer_onset_frame')==frame
            and proof.get('method') in ('joint_machine_review','local_audio_picture_review','human_listening','user_confirmed_local_audio')
            and any(a<=frame<b for a,b in proof.get('audible_speech_ranges',[])))


def onset_requests(bundle, rate):
    cache={}; pending=[]; turns=bundle['turns']
    width=max(1,round(Fraction(rate)));limit=max(r['end'] for r in turns)
    for i,turn in enumerate(turns):
        gap=turn.get('purpose')=='pre_speech_gap'
        resumed=(i and turns[i-1]['action']=='delete' and turn['action']=='keep'
                 and turn.get('actual_speakers')==['lecturer'])
        if not gap and not resumed:continue
        ref=turn.get('onset_ref') or turn.get('evidence',{}).get('audio')
        if ref not in cache:
            try:cache[ref]=artifact(bundle,ref,'raw_audio_analysis')
            except (KeyError,OSError,ValueError,TypeError):cache[ref]={}
        proof=cache[ref];point=turn['end'] if gap else turn['start']
        valid=measured_onset(proof,point)
        # Source-fade edits explicitly prioritize the first stable image over
        # speech inside the fade. They cannot truthfully claim a new word onset.
        # Accept only the already verified fade boundary, never an ordinary cut.
        if not gap and resumed and turns[i-1].get('purpose')=='source_fade':
            fade_ref=turns[i-1].get('source_fade_ref')
            try:fade=artifact(bundle,fade_ref,'source_fade_review')
            except (KeyError,OSError,ValueError,TypeError):fade={}
            fade_range=fade.get('source_fade_range',[])
            scope=fade.get('reviewed_range',[])
            valid=valid or (fade.get('confirmed') is True and fade.get('frame_accurate') is True
                and fade.get('stable_picture_verified') is True
                and fade.get('first_stable_bright_frame')==point
                and fade_range==[turns[i-1]['start'],point]
                and len(scope)==2 and scope[0]<=fade_range[0]<point<scope[1])
        if gap:
            valid=valid and proof.get('no_dub_source_range')==[turn['start'],point]
        if not valid:
            pending.append({'kind':'actual_onset','source_frames':[max(0,point-width),min(limit,point+width)],
                'boundary_frame':point,'audio_ref':ref,'next_action':'核定实际字头；起声前无效空档删除，确要保留则单列不配音区间',
                'reason':'缺少实测起声或现有位置只是估计；不从字幕首帧或预计起声反推保护'})
    return pending


def apply_reviews(bundle,cues,rate,baseline):
    """Split only explicitly reviewed source windows; preserve every other field/range."""
    result=deepcopy(bundle); verdicts=[]; revised=[]; cache={}
    def read(ref,kind):
        if (ref,kind) not in cache:cache[ref,kind]=artifact(bundle,ref,kind)
        return cache[ref,kind]
    captions=frame_cues(cues,Fraction(rate),baseline['end'])
    requests=bundle.get('local_boundary_reviews',[])
    ranges=[]
    for request in requests:
        ref=request['evidence_ref'];proof=read(ref,'local_boundary_review')
        a,b=proof['source_frames'];decision=proof.get('decision')
        require(type(a) is int and type(b) is int and 0<=a<b<=baseline['end']
                and decision in ('keep','delete') and _covers(proof,a,b)
                and proof.get('reason','').strip(),'局部边界取舍缺少精确范围与依据')
        require(not any(overlaps(a,b,x,y) for x,y in ranges),'局部边界取舍重叠');ranges.append([a,b])
        audio=read(proof['audio_ref'],'raw_audio_analysis');picture=read(proof['picture_ref'],'continuous_picture_review')
        semantic=read(proof['semantic_ref'],'semantic_review')
        require(all(_covers(p,a,b) for p in (audio,picture,semantic)), '局部证据没有覆盖命中范围')
        require(audio.get('boundary_verified') is True and audio.get('boundary_is_estimate') is False
                and audio.get('method') in ('joint_machine_review','local_audio_picture_review','human_listening','user_confirmed_local_audio'),
                'ASR/VAD或预计边界不能作为已核实的局部声画依据')
        record={'source_frames':[a,b],'decision':decision,'evidence_ref':ref,'reason':proof['reason']}
        if decision=='keep':
            require(semantic.get('required_content') and proof.get('retained_content'), '保留须说明该小范围自身的内容')
            verdicts.append(record);continue
        hard=[*bundle.get('protected_ranges',[]),*bundle.get('protected_visual_ranges',[]),
              *[r['source_frames'] for r in bundle.get('laughter_events',[])],
              *[[int(f),int(f)+r['duration']] for f,r in baseline.get('markers',{}).items()]]
        require(not any(overlaps(a,b,x,y) for x,y in hard),'局部清理不能解除明确锚点、笑声或指定保护')
        require(semantic.get('meaningful_content_lost') is False and semantic.get('effective_event_lost') is False
                and not any(overlaps(a,b,x,y) for x,y in audio.get('audible_speech_ranges',[])),
                '局部删除侵入实际发言或有效事件')
        edge=proof.get('boundary_role')
        if edge=='release':
            require(type(audio.get('measured_audio_end_frame')) is int and audio['measured_audio_end_frame']<=a,'局部删除早于真实收音')
        elif edge=='onset':
            onset=audio.get('lecturer_onset_frame')
            require(type(onset) is int and b<=onset and measured_onset(audio,onset),'局部空档没有核准后续实际起声')
        else:require(edge=='empty' and audio.get('no_effective_audio') is True,'无效片段缺独立声音确认')
        hit=[(x,y,c) for x,y,c in captions if overlaps(a,b,x,y)]
        if hit:
            require(len(hit)==1 and hit[0][0]<a and hit[0][1]==b and b-a<=2*Fraction(rate)
                    and audio.get('caption_tail_trim')==[a,b] and audio.get('preserve_source_subtitle_text') is True,
                    '局部删剪只允许核准的字幕无声尾部，不删除正文或整条字幕')
        for turn in result['turns']:
            if overlaps(a,b,turn['start'],turn['end']):
                require(turn['action']=='keep' and not any(turn.get(k) for k in ('overlap','conflict','interaction','visual_protected'))
                        and turn.get('purpose') not in ('laughter','applause','response','question','meaningful_action'),
                        '局部删除不能覆盖独立互动或未解决冲突')
        pieces=[]
        for turn in result['turns']:
            x,y=turn['start'],turn['end']
            if not overlaps(a,b,x,y):pieces.append(turn);continue
            if x<a:pieces.append({**turn,'end':a})
            pieces.append({**turn,'start':max(a,x),'end':min(b,y),'action':'delete','protected':False,
                'meaningful':False,'role_confirmed':True,'speaker':'lecturer' if hit else 'none',
                'actual_speakers':['lecturer'] if hit else ['none'],
                'purpose':'subtitle_silent_tail' if hit else 'nonsemantic_filler','user_authorized_trim':True,
                'reason':proof['reason'],'local_boundary_ref':ref,
                'evidence':{**turn.get('evidence',{}),'audio':proof['audio_ref'],'picture':proof['picture_ref'],'semantic':proof['semantic_ref']}})
            if b<y:pieces.append({**turn,'start':b})
        result['turns']=pieces;verdicts.append(record);revised.append((a,b,proof))
    # Keep candidate outcomes consistent with the exact, verified split; no semantic re-inference.
    for finding in result.get('findings',[]):
        for a,b,proof in revised:
            parts=[]
            for part in finding['parts']:
                x,y=part['source_frames']
                if not overlaps(a,b,x,y):parts.append(part);continue
                if x<a:parts.append({**part,'source_frames':[x,a]})
                parts.append({**part,'source_frames':[max(a,x),min(b,y)],'outcome':'planned_cut',
                              'reason':proof['reason'],'audio_ref':proof['audio_ref']})
                if b<y:parts.append({**part,'source_frames':[b,y]})
            finding['parts']=parts
    # The Agent supplies new joint evidence when changing a previously reviewed speech junction.
    deletes=merge_ranges([[r['start'],r['end']] for r in result['turns'] if r['action']=='delete'])
    for a,b,proof in revised:
        affected=[r for r in deletes if overlaps(a,b,*r)]
        for target in affected:
            old=[r for r in result.get('speech_junctions',[]) if overlaps(*target,*r['delete_range'])]
            if old and any(r['delete_range']!=target for r in old):
                replacement=proof.get('junction')
                require(isinstance(replacement,dict),'局部删口变化须引用覆盖新接头的联合证据')
                result['speech_junctions']=[r for r in result['speech_junctions'] if r not in old]+[{**replacement,'delete_range':target}]
    result['local_boundary_policy']=POLICY;result['boundary_verdicts']=verdicts
    return result


def short_requests(edit,scenes,bundle,baseline):
    from short_shots import visible_runs,from_retained,source_spans,trim_kind,confirmed_content,covering_turns
    pending=[];rate=Fraction(baseline['settings']['timelineFrameRate'])
    verdicts=bundle.get('boundary_verdicts',[])
    for run in visible_runs(from_retained(edit['retained']),scenes['shots']):
        shot=scenes['shots'][run['shot']]
        if not trim_kind(run,shot,rate):continue
        spans=source_spans(run)
        native=merge_ranges(spans)==[[shot['start'],shot['end']]]
        content=covering_turns(spans,bundle['turns'])
        if native and content and all(confirmed_content(t) for t in content):continue
        if all(any(v['decision']=='keep' and v['source_frames'][0]<=a<b<=v['source_frames'][1] for v in verdicts) for a,b in spans):continue
        pending.append({'kind':'short_boundary','source_ranges':spans,'timeline_frames':run['output_range'],
                        'source_shot_range':[shot['start'],shot['end']],
                        'reason':'短残片没有该范围自身的保留依据；字幕覆盖或整段 protected 不能直接放行',
                        'next_action':'复用局部原声/画面缓存，填写 local_boundary_reviews；无效则同步删除，保留则写具体内容'})
    return pending
