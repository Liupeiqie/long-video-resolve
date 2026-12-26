# coding: utf-8
"""Validate raw-audio cut boundaries; do not infer semantics or claim hearing."""
import hashlib
import json
from fractions import Fraction
from pathlib import Path

POLICY = 'subtitle-audio-junction-v1'
TAIL = 'post_lecture_tail'
EXCHANGE = 'interpretation_coordination'


def require(ok, message):
    if not ok:
        raise ValueError(message)


def artifact(bundle, ref, kind):
    entry = bundle.get('evidence_files', {}).get(ref, {})
    require(entry.get('kind') == kind and entry.get('baseline_fingerprint') == bundle.get('baseline_fingerprint')
            and bool(bundle.get('baseline_fingerprint')), 'junction_evidence_missing_or_stale:'+kind)
    raw = Path(entry['path']).read_bytes()
    require(hashlib.sha256(raw).hexdigest() == entry.get('sha256'), 'junction_evidence_hash_changed:'+kind)
    data = json.loads(raw)
    require(data.get('baseline_fingerprint') == bundle['baseline_fingerprint'], 'junction_artifact_wrong_baseline')
    return data


def intersects(a,b,c,d):return a<d and c<b


def verified_exchange(turn, bundle):
    """Allow a complete translation-only exchange with both speakers identified."""
    if turn.get('purpose') != EXCHANGE or turn.get('action') != 'delete':
        return False
    require(set(turn.get('actual_speakers', [])) == {'lecturer', 'interpreter'}
            and turn.get('role_confirmed') is True and turn.get('interaction') is True
            and type(turn.get('overlap')) is bool and turn.get('protected') is False
            and turn.get('conflict') is False and turn.get('meaningful') is False,
            'coordination_roles_or_protection_unresolved')
    start, end = turn['start'], turn['end']
    for key, kind in (('audio', 'raw_audio_analysis'), ('subtitle', 'subtitle_audio_alignment'),
                      ('picture', 'continuous_picture_review'), ('role_match', 'role_match_review'),
                      ('semantic', 'semantic_review')):
        review = artifact(bundle, turn.get('evidence', {}).get(key), kind)
        scope = review.get('reviewed_range', [])
        require(review.get('confirmed') is True and review.get('evidence_ref')
                and len(scope) == 2 and scope[0] <= start < end <= scope[1],
                'coordination_evidence_does_not_cover_exchange:' + key)
        if key == 'semantic':
            require(review.get('exchange_range') == [start, end]
                    and review.get('translation_only') is True
                    and review.get('independent_lecturer_content') is False
                    and review.get('meaningful_event_lost') is False
                    and isinstance(review.get('context_summary'), str) and review['context_summary'].strip(),
                    'coordination_needs_specific_context_and_retained_meaning')
    return True


def covered(a,b,cues):
    cursor=a
    for x,y in sorted(cues):
        if x>cursor:break
        cursor=max(cursor,y)
        if cursor>=b:return True
    return False


def check(cues, turns, deleted, bundle):
    require(bundle.get('speech_boundary_policy') == POLICY, 'speech_boundary_policy_missing_rebuild_plan')
    result=[]
    # Validate/hash each evidence file once per check, never reuse across live checks.
    cache={}
    def get_artifact(ref,kind):
        key=(ref,kind)
        if key not in cache:cache[key]=artifact(bundle,ref,kind)
        return cache[key]
    from short_shots import GAP, TRIM
    for event in bundle.get('laughter_events', []):
        a,b = event['source_frames']
        audio = get_artifact(event['audio_ref'],'raw_audio_analysis')
        require(audio.get('confirmed') is True and audio.get('audible_laughter_frames')==[a,b]
                and 0<=a<b<=turns[-1]['end'], '笑声须记录原声的起止')
        require(not any(intersects(a,b,x,y) for x,y in deleted), '不能把刀口落到应保留的完整笑声内')
    for index,r in enumerate(turns):
        a,b=r['start'],r['end'];cross=any(intersects(a,b,c,d) for c,d in deleted)
        if r.get('purpose') in ('laughter', 'applause', GAP):
            require(not cross, '完整笑声、掌声与保留的开口前空档不得切断')
        if cross and r.get('purpose') == 'source_fade':
            from course_plan import verified_source_fade
            require(verified_source_fade(r, bundle), 'source_fade_not_verified')
            continue
        if cross and r.get('purpose') == 'extract_insert':
            from course_plan import verified_insert_extraction
            require(verified_insert_extraction(r, bundle, cues), 'insert_extraction_not_verified')
            continue
        is_pause=(r.get('purpose')=='intra_sentence_pause' or
                  (r.get('actual_speakers')==['none'] and covered(a,b,cues) and index>0 and index+1<len(turns)
                   and turns[index-1].get('actual_speakers')==turns[index+1].get('actual_speakers')==['lecturer']))
        meaningful=r.get('purpose') in ('response','question','interaction','speech') or r.get('meaningful') is True
        if is_pause:
            require(not cross and r.get('action') in ('keep','review'), 'intra_sentence_pause_must_be_retained')
        if cross and meaningful and r.get('actual_speakers')!=['interpreter']:
            require(False,'meaningful_speech_or_short_response_must_be_retained')
        if cross and r.get('purpose')=='nonsemantic_filler' and 'lecturer' in r.get('actual_speakers',[]):
            require(False,'lecturer_tail_requires_explicit_post_lecture_tail_rule')
    for cut_start,cut_end in deleted:
        hit=[r for r in turns if intersects(cut_start,cut_end,r['start'],r['end']) and r.get('purpose')!=TRIM]
        interpretation=[r for r in hit if r.get('purpose')=='repeat_interpretation' and r.get('actual_speakers')==['interpreter']]
        tails=[r for r in hit if r.get('purpose')==TAIL]
        exchanges = [r for r in hit if r.get('purpose') == EXCHANGE]
        if not interpretation and not exchanges:
            require(not tails,'tail_requires_following_confirmed_interpretation')
            continue
        start,end=hit[0]['start'],hit[-1]['end']
        require(all(x['end']==y['start'] for x,y in zip(hit,hit[1:])),
                '自动短镜头不得并接两条已有口译删口')
        require(all(r.get('action')=='delete' and r.get('role_confirmed') is True and
                    all(r.get(k) is False for k in ('overlap','protected','conflict','interaction')) for r in interpretation),
                'following_interpretation_not_confirmed_deletable')
        rows=[x for x in bundle.get('speech_junctions',[]) if x.get('delete_range')==[start,end]]
        require(len(rows)==1,'one_audio_boundary_record_required_per_merged_delete')
        record=rows[0]
        audio_end = record.get('actual_substantive_end_frame')
        require(type(audio_end) is int and audio_end <= cut_start,
                'cut_must_not_precede_actual_substantive_audio_end')
        if audio_end < start:
            # Retained post-roll is optional and distinct from the measured audio end. Nothing
            # between the measured release and the later cut is deleted. Keep the
            # measured audio boundary distinct from the edit point; never label
            # a subtitle endpoint as the observed speech end.
            pad = get_artifact(record.get('retained_postroll_ref'), 'raw_audio_analysis')
            require(record.get('retained_postroll_range') == [audio_end, start]
                    and pad.get('confirmed') is True and pad.get('evidence_ref')
                    and pad.get('measured_audio_end_frame') == audio_end
                    and pad.get('retained_postroll_range') == [audio_end, start]
                    and (pad.get('preserve_source_subtitle_timing') is True
                         or pad.get('preserve_source_subtitle_text') is True)
                    and 0 <= audio_end < start and start-audio_end <= 2*Fraction(bundle.get("source_frame_rate",50)),
                    'actual_substantive_audio_end_retained_postroll_not_explicit_or_exceeds_two_seconds')
        align=get_artifact(record.get('alignment_ref'),'subtitle_audio_alignment')
        machine=bundle.get('review_mode')=='machine'
        listen=get_artifact(record.get('listening_ref'),'machine_audio_review' if machine else 'human_audio_review')
        require(align.get('subtitle_audio_matched') is True and align.get('evidence_ref'), 'subtitle_audio_alignment_unverified')
        require((machine and listen.get('method')=='joint_machine_review' and
                 all(listen.get(k) for k in ('model','subtitle_ref','raw_audio_ref','voiceprint_ref','continuous_picture_ref','semantic_ref'))
                 and all(get_artifact(listen[k],kind).get('evidence_ref') and
                         get_artifact(listen[k],kind).get('confirmed') is True and
                         len(get_artifact(listen[k],kind).get('reviewed_range',[]))==2 and
                         get_artifact(listen[k],kind)['reviewed_range'][0]<start and
                         end<=get_artifact(listen[k],kind)['reviewed_range'][1] for k,kind in
                     (('subtitle_ref','subtitle_audio_alignment'),('raw_audio_ref','raw_audio_analysis'),
                      ('voiceprint_ref','role_match_review'),('continuous_picture_ref','continuous_picture_review'),
                      ('semantic_ref','semantic_review'))))
                or (not machine and listen.get('method')=='human_listening' and listen.get('reviewer')),
                'joint_machine_evidence_or_actual_listening_required')
        require(listen.get('observed_at')
                and listen.get('evidence_ref') and listen.get('boundary_certain') is True
                and listen.get('last_word_and_release_preserved') is True
                and listen.get('actual_substantive_end_frame')==audio_end,'raw_audio_boundary_needs_actual_listening')
        for evidence in (align,listen):
            scope=evidence.get('reviewed_range',[])
            require(len(scope)==2 and scope[0]<start and end<=scope[1],'junction_evidence_does_not_cover_context')
        if tails:
            require(interpretation, 'tail_requires_following_confirmed_interpretation')
            first=interpretation[0]
            require(start==tails[0]['start'] and tails[-1]['end']==first['start'] and
                    all(a['end']==b['start'] for a,b in zip(tails,tails[1:])) and
                    all(r['end']<=first['start'] for r in tails) and end==interpretation[-1]['end'],
                    'tail_and_interpretation_must_form_one_contiguous_delete')
            for t in tails:
                require(t['start']>=start and t['end']<=end and t.get('actual_speakers') in (['lecturer'],['none'])
                        and t.get('role_confirmed') is True and t.get('meaningful') is False
                        and t.get('substantive_lecture_complete') is True
                        and t.get('tail_event') in ('nonsemantic_words','filler','cough','silence')
                        and not any(intersects(t['start'],t['end'],a,b) for a,b in cues)
                        and all(t.get(k) is False for k in ('overlap','protected','conflict','interaction')),
                        'tail_not_proven_nonsubtitled_nonsemantic_or_safe')
                if t.get('tail_event')=='nonsemantic_words':
                    text=t.get('actual_transcript','')
                    require(isinstance(text,str) and 1<=len(''.join(text.split()))<=2,'tail_words_need_review_not_length_guess')
                require(listen.get('tail_nonsemantic_confirmed') is True,'tail_semantics_not_actually_reviewed')
                for key,kind in (('role_match_ref','role_match_review'),('picture_ref','continuous_picture_review'),('semantic_ref','semantic_review')):
                    item=get_artifact(record.get(key),kind)
                    scope=item.get('reviewed_range',[])
                    require(item.get('confirmed') is True and item.get('evidence_ref') and len(scope)==2
                            and scope[0]<=t['start'] and t['end']<=scope[1],'tail_joint_evidence_missing:'+kind)
        result.append({'delete_range':[cut_start,cut_end], 'audio_end_frame':audio_end, 'cut_start_frame':cut_start,
                       'tail_ranges':[[t['start'],t['end']] for t in tails],
                       'subtitle_end_not_used_as_cut':True, 'review_mode':'machine' if machine else 'human',
                       'human_review_pending':machine})
    return result


def no_dub_gaps(turns, bundle, deleted):
    from course_plan import mapped
    from short_shots import GAP
    gaps = []
    for i,turn in enumerate(turns):
        if turn.get('purpose')!=GAP:
            continue
        a,b = turn['start'],turn['end']
        sound = artifact(bundle,turn.get('onset_ref'),'raw_audio_analysis')
        scope = sound.get('reviewed_range', [])
        from boundary_review import measured_onset
        require(measured_onset(sound,b),'开口前空档的实际起声尚未核实；ASR/VAD估计不作为保护依据')
        require(turn['action']=='keep' and turn.get('actual_speakers')==['none']
                and i+1<len(turns) and turns[i+1]['action']=='keep'
                and turns[i+1]['actual_speakers']==['lecturer'] and turns[i+1]['role_confirmed'] is True
                and sound.get('confirmed') is True and sound.get('evidence_ref')
                and len(scope)==2 and scope[0]<=a<b<scope[1]
                and sound.get('no_dub_source_range')==[a,b] and sound.get('lecturer_onset_frame')==b
                and not any(intersects(a,b,x,y) for x,y in deleted), '开口前空档缺少同版原声起点或被剪断')
        left,right = mapped(a,deleted),mapped(b,deleted)
        gaps.append({'source_frames':[a,b],'timeline_frames':[left,right],'onset_ref':turn['onset_ref']})
    return gaps
