"""Bounded regrouping of failed target-language windows. No media/SDK/network."""
from bisect import bisect_right
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import heapq
from subtitles import parse, partition, count_units, recitation_windows
from merge_policy import (expected_duration, boundary_errors, fixed_boundaries,
                          validate_sentence_groups, interaction_segment_errors,
                          resolve_acoustic_anchor_bindings)
from course_plan import require


def _next_fixed_after(fixed_sorted, value, default):
    idx = bisect_right(fixed_sorted, value)
    return fixed_sorted[idx] if idx < len(fixed_sorted) else default


def _regroup_fixed(data, common, policy, seams, end_limit, *, max_window_cues=128, _return_ctx=False):
    doc = parse(data)
    if common.get('recitation_trims'):
        doc = replace(doc, cues=recitation_windows(doc.cues, common['recitation_trims'],
                                                   common['frame_rate'], common['fixed_anchor_points_ms']))
    lookup={c.id:c for c in doc.cues};ids=list(lookup);position={c:i for i,c in enumerate(ids)}
    groups=common['groups'];constraints=common['merge_constraints'];speakers=constraints['speakers_by_cue']
    require([cid for g in groups for cid in g['cue_ids']]==ids and all(g.get('sentence_reviewed') is True for g in groups),
            '重分组输入必须完整覆盖且已有语义分组审查')
    acoustic=resolve_acoustic_anchor_bindings(doc.cues,common.get('acoustic_anchor_bindings',[]),common.get('frame_rate'))
    require(not acoustic['errors'],'声学锚点绑定无效：'+';'.join(acoustic['errors']))
    onset_by_cue=acoustic['onset_by_cue'];tail_clamps=acoustic['tail_clamps']
    units={c.id:count_units(partition(c,common['layout'])[0],policy['counter']) for c in doc.cues}
    prefix=[0]
    for cid in ids:prefix.append(prefix[-1]+units[cid])
    protected=constraints.get('protected_ranges_ms',[])
    fixed=set(common.get('fixed_anchor_points_ms',[]))|fixed_boundaries(doc.cues,speakers,list(common.get('anchors_ms',{}).values()),protected,acoustic=acoustic)
    fixed_sorted=sorted(fixed)
    def cue_start(cid):return common.get('anchors_ms',{}).get(cid,onset_by_cue.get(cid,lookup[cid].start))
    def cue_end(cid):return tail_clamps.get(cid,lookup[cid].end)
    ranges=[(position[g['cue_ids'][0]],position[g['cue_ids'][-1]]+1) for g in groups]
    starts=[cue_start(g['cue_ids'][0]) for g in groups]
    failures=[]
    for i,(a,b) in enumerate(ranges):
        need=expected_duration(prefix[b]-prefix[a],policy['rate'])
        ceiling=min(end_limit,_next_fixed_after(fixed_sorted,starts[i],end_limit),starts[i+1] if i+1<len(starts) else end_limit)
        gap=seams.get(ids[b-1],{}).get('minimum_gap_ms',0)
        exception=bool(groups[i].get('duration_exception_reason'))
        if (starts[i]+need>ceiling-gap or (need>policy['check_duration_ms'] and not exception) or
            (cue_end(ids[b-1])-starts[i]>policy['check_duration_ms'] and not exception) or
            b-a>policy.get('max_group_cues',b-a) or prefix[b]-prefix[a]>policy.get('max_group_units',prefix[b]-prefix[a])):
            failures.append(i)
    ctx={'doc':doc,'lookup':lookup,'ids':ids,'position':position,'acoustic':acoustic,'units':units,'prefix':prefix,'fixed':fixed}
    if not failures:
        res=(deepcopy(groups),{'changed':False,'failed_groups':[],'windows':[],'unresolved':[]})
        return (*res,ctx) if _return_ctx else res
    # Union only failing groups and their immediate neighbours. Bound the search,
    # while retaining all original boundaries outside these windows.
    windows=[]
    for index in failures:
        a,b=max(0,index-1),min(len(groups),index+2)
        if windows and a<=windows[-1][1]:windows[-1][1]=max(b,windows[-1][1])
        else:windows.append([a,b])
    approved={r['cue_id'] for r in common.get('regroup_boundaries',[]) if r.get('sentence_reviewed') is True and r.get('evidence')}
    sentence=constraints.get('sentence_ids_by_cue',{})
    approved.update(ids[i] for i in range(len(ids)-1) if sentence.get(ids[i]) and sentence.get(ids[i+1]) and sentence[ids[i]]!=sentence[ids[i+1]])
    original_ends={g['cue_ids'][-1] for g in groups};safe_ends=approved|original_ends
    required_ends=set(seams)
    replacements={};audits=[];unresolved=[]
    for first,last in windows:
        lo,hi=ranges[first][0],ranges[last-1][1]
        if hi-lo>max_window_cues:
            unresolved.append({'group':str(first+1),'source_cue_ids':ids[lo:hi],'code':'regroup_window_bound',
                               'reason':'命中窗口超过有界重分组范围；Agent 只补该窗口的语义句尾，不扫描媒体'})
            continue
        outside=starts[last] if last<len(groups) else end_limit
        edges=[lo]+[k for k in range(lo+1,hi+1) if ids[k-1] in safe_ends or k==hi]
        best={lo:(0,[])}
        for right in edges[1:]:
            for left in edges:
                if left>=right or left not in best:continue
                chosen=ids[left:right];start=cue_start(chosen[0])
                need=expected_duration(prefix[right]-prefix[left],policy['rate']);end=start+need
                ceiling=cue_start(ids[right]) if right<hi else outside
                gap=seams.get(chosen[-1],{}).get('minimum_gap_ms',0)
                exception=any(g['cue_ids']==chosen and g.get('duration_exception_reason') for g in groups[first:last])
                if (not need or end>ceiling-gap or (need>policy['check_duration_ms'] and not exception) or
                    (cue_end(chosen[-1])-start>policy['check_duration_ms'] and not exception) or
                    len(chosen)>policy.get('max_group_cues',len(chosen)) or
                    prefix[right]-prefix[left]>policy.get('max_group_units',prefix[right]-prefix[left]) or
                    any(cid in required_ends for cid in chosen[:-1]) or
                    boundary_errors(chosen,start,end,lookup,speakers,fixed,protected,acoustic=acoustic)):
                    continue
                owners=[i for i,(a,b) in enumerate(ranges) if a<right and left<b]
                bindings={(groups[i].get('voice_track'),groups[i].get('lip_sync_subject')) for i in owners}
                if len(bindings)>1:continue
                candidate={**groups[owners[0]],'cue_ids':chosen}
                if chosen!=groups[owners[0]]['cue_ids']:candidate.pop('duration_exception_reason',None)
                try:validate_sentence_groups([candidate],lookup,constraints.get('single_sentence_cue_ids',[]),sentence)
                except ValueError:continue
                role=speakers[chosen[0]]
                if interaction_segment_errors(role,start,end,candidate.get('voice_track'),candidate.get('lip_sync_subject'),constraints):continue
                cost=best[left][0]+(0 if any(chosen==g['cue_ids'] for g in groups[first:last]) else len(chosen))
                proposal=(cost,best[left][1]+[candidate])
                if right not in best or (cost,len(proposal[1]))<(best[right][0],len(best[right][1])):best[right]=proposal
        if hi not in best:
            unresolved.append({'group':str(first+1),'source_cue_ids':ids[lo:hi],'code':'regroup_no_safe_path',
                               'reason':'已核准句尾和安全时窗内无法重分组；不删译文、不提速、不改共用底板'})
            continue
        replacements[first]=(last,best[hi][1]);audits.append({'source_cue_ids':ids[lo:hi],
            'old_groups':[g['cue_ids'] for g in groups[first:last]],'new_groups':[g['cue_ids'] for g in best[hi][1]]})
    result=[];i=0
    while i<len(groups):
        if i in replacements:
            end,local=replacements[i];result.extend(local);i=end
        else:result.append(deepcopy(groups[i]));i+=1
    require([cid for g in result for cid in g['cue_ids']]==ids,'自动重分组改变了正文来源、顺序或覆盖')
    audit_out={'changed':result!=groups,'failed_groups':[str(i+1) for i in failures],'windows':audits,'unresolved':unresolved,
               'media_decoded':False,'sdk_calls':0}
    return (result,audit_out,ctx) if _return_ctx else (result,audit_out)


def regroup_failed(data, common, policy, seams, end_limit, *, max_window_cues=128,
                   safety_check=None, movable=None):
    """Keep the fast path; expand only unresolved local windows inside hard boundaries.

    The fallback searches approved sentence partitions backwards. Every start is
    either unchanged or moved earlier by the minimum amount required by its
    chosen successor. Earlier starts require the same audiovisual guard used by
    the ordinary borrowing entry; no callback means no borrowing. A bounded
    search failure is not a proof that the translation must be shortened.
    """
    groups,audit,ctx=_regroup_fixed(data,common,policy,seams,end_limit,max_window_cues=max_window_cues,_return_ctx=True)
    if not audit['unresolved']:
        return groups,audit
    doc=ctx['doc'];lookup=ctx['lookup'];ids=ctx['ids'];pos=ctx['position']
    constraints=common['merge_constraints'];speakers=constraints['speakers_by_cue']
    anchors=common.get('anchors_ms',{});protected=constraints.get('protected_ranges_ms',[])
    acoustic=ctx['acoustic']
    onset_by_cue=acoustic['onset_by_cue'];tail_clamps=acoustic['tail_clamps']
    fixed=set(ctx['fixed'])|{end_limit}
    fixed.update(x for pair in protected for x in pair)
    fixed_sorted=sorted(fixed)
    sentence=constraints.get('sentence_ids_by_cue',{})
    approved={r['cue_id'] for r in common.get('regroup_boundaries',[])
              if r.get('sentence_reviewed') is True and r.get('evidence')}
    approved.update(ids[i] for i in range(len(ids)-1)
                    if sentence.get(ids[i]) and sentence.get(ids[i+1]) and sentence[ids[i]]!=sentence[ids[i+1]])
    approved.update(g['cue_ids'][-1] for g in common['groups'])
    units=ctx['units'];prefix=ctx['prefix']
    movable=movable or {};guard_cache={};borrowed=[];repairs=[];remaining=[];budget={};resolved=set()
    targets=[common['groups'][int(i)-1]['cue_ids'] for i in audit['failed_groups']
             if any(set(common['groups'][int(i)-1]['cue_ids']) & set(r['source_cue_ids']) for r in audit['unresolved'])]

    def cue_start(cid):return anchors.get(cid,onset_by_cue.get(cid,lookup[cid].start))
    def cue_end(cid):return tail_clamps.get(cid,lookup[cid].end)
    def nominal(g):return cue_start(g['cue_ids'][0])
    def actual(g):return g.get('start_ms',nominal(g))
    def width(g):return expected_duration(sum(units[c] for c in g['cue_ids']),policy['rate'])

    def solve(first,last):
        local=groups[first:last];lo=pos[local[0]['cue_ids'][0]];hi=pos[local[-1]['cue_ids'][-1]]+1
        outside=actual(groups[last]) if last<len(groups) else end_limit
        before=actual(groups[first-1])+width(groups[first-1])+seams.get(groups[first-1]['cue_ids'][-1],{}).get('minimum_gap_ms',0) if first else 0
        edges=[lo]+[k for k in range(lo+1,hi+1) if ids[k-1] in approved or k==hi]
        local_starts=[pos[g['cue_ids'][0]] for g in local]
        local_ends=[pos[g['cue_ids'][-1]] for g in local]
        # start, (changed partitions, moved blocks, total shift, block count), path
        states={hi:[(outside,(0,0,0,0),[])]};limited=False;rejections=[]
        for right in reversed(edges[1:]):
            if right not in states:continue
            owner_hi=bisect_right(local_starts,right-1)
            for left in reversed([e for e in edges if e<right]):
                budget['candidates']+=1
                if budget['candidates']>50000:return None,True,rejections
                chosen=ids[left:right]
                owner_lo=bisect_right(local_ends,left-1)
                owners=local[owner_lo:owner_hi]
                if len({(g.get('voice_track'),g.get('lip_sync_subject')) for g in owners})!=1:continue
                candidate={**owners[0],'cue_ids':chosen};candidate.pop('start_ms',None)
                if chosen!=owners[0]['cue_ids']:candidate.pop('duration_exception_reason',None)
                need=expected_duration(prefix[right]-prefix[left],policy['rate']);old=nominal(candidate)
                exception=bool(candidate.get('duration_exception_reason'))
                if (not need or any(cid in seams for cid in chosen[:-1]) or
                    (need>policy['check_duration_ms'] and not exception) or
                    (cue_end(chosen[-1])-old>policy['check_duration_ms'] and not exception) or
                    len(chosen)>policy.get('max_group_cues',len(chosen)) or
                    prefix[right]-prefix[left]>policy.get('max_group_units',prefix[right]-prefix[left])):continue
                try:validate_sentence_groups([candidate],lookup,constraints.get('single_sentence_cue_ids',[]),sentence)
                except ValueError:continue
                gap=seams.get(chosen[-1],{}).get('minimum_gap_ms',0)
                fixed_ceiling=_next_fixed_after(fixed_sorted,old,end_limit)
                for next_start,cost,path in states[right]:
                    budget['attempts']+=1
                    if budget['attempts']>50000:return None,True,rejections
                    ceiling=min(next_start-gap,fixed_ceiling)
                    start=min(old,ceiling-need);proposal=None
                    if start<old:
                        if safety_check is None:continue
                        proposal=movable.get(tuple(chosen))
                        if proposal is not None:
                            if not isinstance(proposal,dict) or type(proposal.get('start_ms')) is not int:continue
                            start=proposal['start_ms']
                        else:
                            proposal={'start_ms':start,'available_picture_ms':[start,old],
                                      'evidence':'局部联合分组仅向前借所需时间；沿用同版原声、画面、角色及二号映射核验。'}
                        avail=proposal.get('available_picture_ms')
                        if (not 0<=start<old or start+need>ceiling or not isinstance(avail,list) or len(avail)!=2 or
                            any(type(x) is not int for x in avail) or not 0<=avail[0]<=start<old<=avail[1]<=end_limit or
                            not isinstance(proposal.get('evidence'),str) or not proposal['evidence'].strip()):continue
                    end=start+need
                    if (start<before or end>ceiling or
                        boundary_errors(chosen,start,end,lookup,speakers,fixed,protected,acoustic=acoustic) or
                        interaction_segment_errors(speakers[chosen[0]],start,end,candidate.get('voice_track'),candidate.get('lip_sync_subject'),constraints)):continue
                    if start<old:
                        key=(tuple(chosen),start,old,json_key(proposal))
                        if key not in guard_cache:guard_cache[key]=safety_check(candidate,start,old,proposal)
                        if guard_cache[key]:
                            if len(rejections)<8:rejections.append(str(guard_cache[key]))
                            continue
                        candidate_out=dict(candidate,start_ms=start)
                    else:candidate_out=dict(candidate)
                    score=tuple(a+b for a,b in zip(cost,(0 if any(chosen==g['cue_ids'] for g in local) else len(chosen),int(start<old),old-start,1)))
                    state=(start,score,[candidate_out]+path);front=states.setdefault(left,[])
                    # A later suffix with no larger lexicographic edit cost dominates.
                    if any(s>=start and c<=score for s,c,_ in front):continue
                    front[:]=[(s,c,p) for s,c,p in front if not(start>=s and score<=c)]
                    front.append(state)
                    if len(front)>32:
                        front.sort(key=lambda x:(x[1],-x[0]));del front[32:];limited=True
        best=min(states.get(lo,[]),key=lambda x:(x[1],-x[0]),default=None)
        return best[2] if best else None,limited,rejections

    for target in targets:
        if set(target)<=resolved:continue
        indexes=[i for i,g in enumerate(groups) if set(g['cue_ids']) & set(target)]
        if not indexes:continue
        first,last=min(indexes),max(indexes)+1
        target_start=cue_start(target[0])
        hr_idx=bisect_right(fixed_sorted,target_start)
        hard_left=fixed_sorted[hr_idx-1] if hr_idx>0 else 0
        hard_right=fixed_sorted[hr_idx] if hr_idx<len(fixed_sorted) else end_limit
        solution=None;limited=False;rejections=[];visited=set();budget={'attempts':0,'candidates':0}
        def _win_key(f_i,l_i):
            return (sum(len(g['cue_ids']) for g in groups[f_i:l_i]),l_i-f_i,f_i)
        heap=[(_win_key(first,last),first,last)]
        while heap:
            _,first,last=heapq.heappop(heap)
            if (first,last) in visited:continue
            visited.add((first,last))
            covered=[cid for g in groups[first:last] for cid in g['cue_ids']]
            if len(covered)>max_window_cues:limited=True;continue
            solution,pruned,rejections=solve(first,last);limited|=pruned
            if solution is not None:break
            if budget['attempts']>50000 or budget['candidates']>50000:break
            left=first>0 and cue_start(groups[first-1]['cue_ids'][0])>=hard_left
            right=last<len(groups) and cue_end(groups[last]['cue_ids'][-1])<=hard_right
            if left and len(covered)+len(groups[first-1]['cue_ids'])>max_window_cues:left=False;limited=True
            if right and len(covered)+len(groups[last]['cue_ids'])>max_window_cues:right=False;limited=True
            # Try the two one-sided windows separately before their union.
            if left and (first-1,last) not in visited:heapq.heappush(heap,(_win_key(first-1,last),first-1,last))
            if right and (first,last+1) not in visited:heapq.heappush(heap,(_win_key(first,last+1),first,last+1))
        covered=[cid for g in groups[first:last] for cid in g['cue_ids']]
        if solution is None:
            whole=[cid for cid in ids if hard_left<=cue_start(cid) and cue_end(cid)<=hard_right]
            full=covered==whole and all(cue_end(cid)<=hard_right for cid in covered)
            # Sum unrounded demand once; per-cue ceil must not invent a deficit.
            required=expected_duration(sum(units[cid] for cid in covered),policy['rate'])
            merged=[]
            for a,b in sorted((max(hard_left,a),min(hard_right,b)) for a,b in protected if a<hard_right and hard_left<b):
                if merged and a<=merged[-1][1]:merged[-1][1]=max(b,merged[-1][1])
                else:merged.append([a,b])
            available=hard_right-hard_left-sum(b-a for a,b in merged)
            capacity=full and not limited and required>available
            code='regroup_window_bound' if limited else 'fixed_rate_interval_capacity' if capacity else 'regroup_evidence_required' if rejections else 'regroup_no_safe_path'
            reason=('有界局部搜索尚未覆盖可用范围；由Agent继续该范围，不据此要求精简译文。' if limited else
                    '按当前固定参考速度的完整硬边界区间容量不足；这不是不限速度下的物理无解，不自动提速或删译文。' if capacity else
                    '候选前移未通过同版声画证据检查；只补列出的局部证据。' if rejections else
                    '已有合法句尾及安全时窗尚未找到可行分组；由Agent补该范围依据，不据此要求精简译文。')
            row={'group':str(first+1),'source_cue_ids':covered,'code':code,'reason':reason,'boundary_ms':[hard_left,hard_right],
                 'search':dict(budget,windows=len(visited))}
            if capacity:row.update(required_ms=required,available_ms=available,deficit_ms=required-available,units=sum(units[cid] for cid in covered),reference_rate=policy['rate'])
            if rejections:row['evidence_rejections']=list(dict.fromkeys(rejections))
            remaining.append(row);continue
        old_groups=groups[first:last];groups[first:last]=solution
        resolved.update(covered)
        repairs.append({'source_cue_ids':covered,'old_groups':[g['cue_ids'] for g in old_groups],
                        'new_groups':[g['cue_ids'] for g in solution],'expanded_local':True,
                        'search':dict(budget,windows=len(visited))})
    require([cid for g in groups for cid in g['cue_ids']]==ids,'局部联合求解改变了正文来源、顺序或覆盖')
    for i,g in enumerate(groups):
        if actual(g)<nominal(g):borrowed.append({'group':str(i+1),'source_cue_ids':g['cue_ids'],
            'from_ms':nominal(g),'to_ms':actual(g),'evidence':'已通过同版局部借时声画检查'})
    return groups,{**audit,'changed':groups!=common['groups'],'windows':audit['windows']+repairs,
                   'unresolved':remaining,'borrow_applied':borrowed,'media_decoded':False,'sdk_calls':0}


def json_key(value):
    import json
    return json.dumps(value,sort_keys=True,ensure_ascii=False)
