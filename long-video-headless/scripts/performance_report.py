"""Generate local JSON, JSONL and human-readable HTML without extra dependencies."""
import argparse, html, json, os, platform, sys, tempfile, time
from collections import Counter, defaultdict
from pathlib import Path
from observability import load, root, events, atomic, audit_review_outputs, task_id

def interval_union(spans):
    total=0.; end=None
    for a,b in sorted((a,b) for a,b in spans if isinstance(a,(int,float)) and isinstance(b,(int,float)) and b>=a):
        if end is None or a>=end:total+=b-a;end=b
        elif b>end:total+=b-end;end=b
    return total

def summed(rows,k):
    values=[r[k] for r in rows if isinstance(r.get(k),(int,float))]
    return round(sum(values),3) if values else None

def stage_metrics(state):
    out=[]
    for name,stage in state.get('stages',{}).items():
        attempts=stage.get('attempts',[]); statuses=Counter(a.get('status','unknown') for a in attempts)
        subs=[s for a in attempts for s in a.get('subprocess_attempts',[])]
        out.append({'stage':name,'status':stage.get('status'),'attempts':len(attempts),'cache_hits':statuses['cache-hit'],
                    'failed':statuses['failed'],'needs_evidence':statuses['needs-evidence'],'attempt_wall_seconds':summed(attempts,'seconds'),
                    'process_seconds':summed(attempts,'process_seconds'),'hash_seconds':summed(attempts,'hash_seconds'),
                    'cache_check_seconds':summed(attempts,'cache_check_seconds'),'output_check_seconds':summed(attempts,'output_check_seconds'),
                    'executor_queue_seconds':summed(attempts,'executor_queue_seconds'),'scene_queue_seconds':summed([a.get('scene_scheduling',{}) for a in attempts],'queue_seconds'),
                    'retry_wait_seconds':summed(attempts,'retry_wait_seconds'),'subprocess_calls':len(subs) if any('subprocess_attempts' in a for a in attempts) else None,
                    'subprocess_failures':sum(s.get('exit_code') not in (0,None) or s.get('error') is not None for s in subs) if any('subprocess_attempts' in a for a in attempts) else None})
    return sorted(out,key=lambda x:-(x['attempt_wall_seconds'] or 0))

def pair_hooks(rows, before, after, key):
    pending=defaultdict(list); durations=[]; unmatched=0
    for e in rows:
        if e['hook'] not in (before,after):continue
        k=tuple(e.get(x) for x in key)
        if key[-1]=='tool_use_id' and not k[-1]:unmatched+=1;continue
        if e['hook']==before:pending[k].append(e['epoch'])
        elif len(pending[k])==1:durations.append(max(0,e['epoch']-pending.pop(k)[0]))
        else:
            unmatched+=1+len(pending.pop(k,[]))
    return {'paired_seconds':round(sum(durations),3) if durations else None,'paired_count':len(durations),'unpaired_events':unmatched+sum(map(len,pending.values()))}

def external_command_spans(rows):
    begins={e['command_id']:e for e in rows if e.get('kind')=='external_command_begin' and e.get('command_id')}
    by_batch=defaultdict(list); all_spans=[]
    for e in rows:
        if e.get('kind')!='external_command_end': continue
        b=begins.get(e.get('command_id'))
        a_ep=b['epoch'] if b else (e['epoch']-e['seconds'] if isinstance(e.get('seconds'),(int,float)) else None)
        b_ep=e.get('epoch')
        if isinstance(a_ep,(int,float)) and isinstance(b_ep,(int,float)) and b_ep>=a_ep:
            all_spans.append((a_ep,b_ep))
            by_batch[e.get('batch_id')].append((a_ep,b_ep))
    return all_spans, by_batch

def batch_metrics(run, rows):
    result=[]; _, ext_by_batch=external_command_spans(rows)
    for path in sorted(p for p in (root(run)/'batches').glob('*.json') if not p.name.startswith('._')):
        b=load(path,{})
        if not b:continue
        hs=[e for e in rows if e.get('batch_id')==b['batch_id'] and e['kind']=='codex_hook']
        post=[e for e in hs if e['hook']=='PostModelRequest']; usage=Counter();known=0
        for e in post:
            if e.get('token_usage'):
                usage.update(e['token_usage']);known+=1
        sources='codex-hooks' if post else None; imports=[]; ag_imports=[]
        for p in sorted(x for x in (root(run)/'imports').glob(b['batch_id']+'-*.json') if not x.name.startswith('._')):
            x=load(p,{})
            if not x: continue
            if x.get('source')=='antigravity-transcript-metadata': ag_imports.append(x)
            else: imports.append(x)
        if not post:
            if len(imports)==1:
                for t in imports[0]['turns']:
                    if t.get('usage'):usage.update(t['usage']);known+=1
                sources='explicit-codex-exec-turn-usage'
            elif len(imports)>1 or len(ag_imports)>1:
                sources='multiple-imports-ambiguous';usage.clear();known=0
            elif len(ag_imports)==1:
                ag_one=ag_imports[0]
                if ag_one.get('token_usage') and ag_one.get('token_observations',0)>0:
                    usage.update(ag_one['token_usage'])
                    known=int(ag_one.get('token_observations',0))
                    sources='antigravity-transcript'
            elif isinstance(b.get('reported_token_usage'), dict) and b['reported_token_usage']:
                for tk, tv in b['reported_token_usage'].items():
                    if isinstance(tk, str) and type(tv) is int and tv >= 0:
                        usage[tk] += tv
                if usage:
                    known = int(b.get('reported_token_observations') or 1)
                    sources = b.get('reported_token_source') or 'subscription-reported'
        model=pair_hooks(hs,'PreModelRequest','PostModelRequest',('session_id','turn_id','agent_id','model'))
        tool=pair_hooks(hs,'PreToolUse','PostToolUse',('session_id','tool_use_id'))
        ext_spans=ext_by_batch.get(b['batch_id'],[])
        ext_union=round(interval_union(ext_spans),3) if ext_spans else 0.0
        ag=ag_imports[0] if len(ag_imports)==1 else None
        declared_m = b.get('declared_model').strip() if isinstance(b.get('declared_model'), str) and b.get('declared_model').strip() else None
        obs_models=sorted({e['model'] for e in hs if e.get('model')} | set((ag or {}).get('models') or []) | ({declared_m} if declared_m else set()))
        ag_turns=ag.get('planner_turns') if ag is not None else None
        ag_complete=bool(sources=='antigravity-transcript' and ag is not None
                         and isinstance(ag_turns,int) and ag_turns>0
                         and known==ag_turns and ag.get('missing_token_responses',0)==0)
        rep_complete=bool(sources=='subscription-reported' and b.get('reported_token_coverage_complete'))
        obs_requests = len(post) if hs else (ag_turns if ag_turns is not None else (known if sources == 'subscription-reported' else None))
        result.append({**b,'hook_events':len(hs),'models':obs_models,
                       'audio_capability':b.get('audio_capability','unknown'),
                       'external_command_count':len(ext_spans),'external_command_union_seconds':ext_union,
                       'antigravity_transcript':ag,
                       'model_requests_observed':obs_requests,
                       'token_observations':known,
                       'token_source':sources,'token_usage':dict(usage) if known else None,
                       'token_coverage_complete':bool((post and known==len(post) and not model['unpaired_events']) or ag_complete or rep_complete),
                       'token_coverage_scope':'observed hook/transcript requests only; global completeness unverified',
                       'model_timing':model,'tool_timing':tool})
    return result

def generate(run):
    run=Path(run).resolve();base=root(run);base.mkdir(parents=True,exist_ok=True)
    state=load(run/'state.json',{}) or {}; rows=events(run); batches=batch_metrics(run,rows); stages=stage_metrics(state)
    attempts=[a for s in state.get('stages',{}).values() for a in s.get('attempts',[])]
    inv=state.get('invocations',[]); spans=[(r.get('start_epoch'),r.get('end_epoch')) for r in inv]; wall=interval_union(spans)
    last=max((r.get('end_epoch',0) for r in inv),default=0); received=state.get('received_at_epoch')
    total=max(0,last-received) if last and isinstance(received,(int,float)) else None
    batch_spans=[(b.get('start_epoch'),b.get('end_epoch')) for b in batches]
    agent_wall=interval_union(batch_spans)
    ext_spans, _=external_command_spans(rows); ext_union=round(interval_union(ext_spans),3)
    combined=interval_union(spans+batch_spans+ext_spans)
    active_all=[s for s in (spans+batch_spans+ext_spans) if isinstance(s[0],(int,float)) and isinstance(s[1],(int,float)) and s[1]>=s[0]]
    first_active=min((s[0] for s in active_all),default=None)
    intake_prep_gap=round(max(0,first_active-received),3) if (first_active is not None and isinstance(received,(int,float))) else None
    unattributed=round(max(0,total-combined),3) if total is not None else None
    inter_step_gap=round(max(0,(unattributed or 0)-(intake_prep_gap or 0)),3) if (unattributed is not None and intake_prep_gap is not None) else None
    gap_breakdown={'intake_prep_gap_seconds':intake_prep_gap,'inter_step_gap_seconds':inter_step_gap,'unattributed_wall_seconds':unattributed}
    reqs=[]; seen=Counter(); logical=Counter(); pending_reasons=Counter(); rework_counts=Counter(); rework_seconds=0.0
    for p in sorted(x for x in (base/'requests').glob('*.json') if not x.name.startswith('._')):
        r=load(p,{})
        if not r:continue
        e=[x for x in rows if x.get('request_id')==r['request_id']]; rr=[x for x in e if x['kind']=='request_resume']; vv=[x for x in e if x['kind']=='request_validation']
        seen.update(x['item_id'] for x in r['items']);logical.update({x.get('logical_id',x['item_id']) for x in r['items']})
        if r['reason']=='needs-evidence':
            rework_counts['needs_evidence_requests']+=1
            for x in r['items']:
                diagnostics=x.get('diagnostics',{}); label=diagnostics.get('kind') or diagnostics.get('reason') or x['field'];pending_reasons[str(label)]+=1
        v_status=vv[-1]['status'] if vv else 'pending'
        if v_status=='failed': rework_counts['validation_failed_requests']+=1
        elif v_status=='needs-evidence': rework_counts['validation_needs_evidence']+=1
        reqs.append({k:r[k] for k in ('request_id','stage','reason','item_count','created_epoch')}|{'wait_until_resume_seconds':rr[-1]['request_wall_seconds'] if rr else None,'changed_outputs':rr[-1]['changed_outputs'] if rr else None,'validation':v_status})
    req_by_id={r['request_id']:r for r in reqs}
    for b in batches:
        req=req_by_id.get(b.get('request_id'),{})
        if req.get('reason')=='needs-evidence' and isinstance(b.get('wall_seconds'),(int,float)):
            rework_seconds+=b['wall_seconds']
    rework_counts['stage_failed_attempts']=sum(s['failed'] for s in stages)
    rework_breakdown={'counts':dict(rework_counts),'needs_evidence_batch_seconds':round(rework_seconds,3),'pending_reasons':dict(pending_reasons.most_common())}
    # Phase 4 five-bucket breakdown: 取证 / 排队 / 模型处理 / 重试 / 复编译
    _EVIDENCE_STAGES={'scene_scan','scene_evidence','speech_evidence','decisions_evidence','residual_evidence','joins_evidence','cleanup_scan','source_cleanup','local_acoustics','plan_perception','stage1_cut_screen'}
    _RECOMPILE_STAGES={'scenes','decisions','resolve_02','residual','anchors','picture','picture_cleanup','readback','finish_check','resolve_03','recut_reconcile','review_preview'}
    ev_sec=round(sum((s['attempt_wall_seconds'] or 0.0) for s in stages if s['stage'] in _EVIDENCE_STAGES),3)
    rec_sec=round(sum((s['attempt_wall_seconds'] or 0.0) for s in stages if s['stage'] in _RECOMPILE_STAGES),3)
    q_sec=round(sum((s['executor_queue_seconds'] or 0.0)+(s['scene_queue_seconds'] or 0.0) for s in stages)+(inter_step_gap or 0.0),3)
    retry_sec=round(sum((s['retry_wait_seconds'] or 0.0) for s in stages)+rework_seconds,3)
    model_sec=round(max(0.0,agent_wall-rework_seconds),3)
    five_bucket_breakdown={
        'evidence_extraction_seconds':ev_sec,
        'queue_wait_seconds':q_sec,
        'model_processing_seconds':model_sec,
        'retry_rework_seconds':retry_sec,
        'recompile_seconds':rec_sec,
    }
    audit_warnings=[]
    review_files=sorted(x for x in (run/'reviews').glob('*.json') if not x.name.startswith('._')) if (run/'reviews').is_dir() else []
    if review_files:
        audit_warnings=audit_review_outputs(run,review_files)
    quality={};
    for file,fields in [('finish-report.json',('final_pass','finish_pass','live_readback_verified','repairable_issues_remaining')),('residual-report.json',('repeat','uncertain','gap_cleanup','initial_pending')),('rough-delivery.json',('elapsed_seconds','completion_state')),('review-ready.json',('status',)),('human-acceptance.json',('approved',))]:
        val=load(run/file)
        if isinstance(val,dict):quality[file]={k:(len(val[k]) if isinstance(val[k],list) else val[k]) for k in fields if k in val}
    extras=[e for e in rows if e['kind']=='external_command_end']
    downstream_ops={'merge','source-merge','segments','shared-padding','merge-jobs-init','merge-jobs-claim','merge-jobs-record','merge-jobs-status','merge-jobs-base','export','upload-packet','register-proofread','handoff'}
    downstream_cmds=[e for e in extras if e.get('operation') in downstream_ops or e.get('script') in ('delivery_plan.py','heygen_return.py','media_engine.py','headless_shared_base.py')]
    downstream_by_op={}
    for e in downstream_cmds:
        key=f"{e.get('script') or 'external'}:{e.get('operation') or 'run'}"
        bucket=downstream_by_op.setdefault(key,{'calls':0,'passed':0,'failed':0,'seconds':0.0})
        bucket['calls']+=1
        bucket['passed' if e.get('status')=='passed' else 'failed']+=1
        if isinstance(e.get('seconds'),(int,float)): bucket['seconds']=round(bucket['seconds']+e['seconds'],3)
    waits=[r for p in (base/'waits').glob('*.json') if not p.name.startswith('._') and (r:=load(p))]
    final_epoch=max([last,*[e['epoch'] for e in rows if e['kind'] not in ('codex_hook','session_bound')]],default=0)
    whole_wall=max(0,final_epoch-received) if final_epoch and isinstance(received,(int,float)) else None
    # Source media duration & efficiency ratio (vs source video length)
    source_duration_s=None
    try:
        course_p=Path(state['course_path']) if state.get('course_path') else None
        if course_p and course_p.is_file():
            cmeta=load(course_p,{}) or {}
            src=cmeta.get('source') or {}
            fr=src.get('frames'); rt=src.get('rate')
            if fr and rt:
                from fractions import Fraction
                source_duration_s=round(float(fr)/float(Fraction(str(rt))),3)
    except Exception:
        source_duration_s=None
    active_exec_wall=round(interval_union(spans+batch_spans+ext_spans),3) if active_all else None
    speed_ratio=round(active_exec_wall/source_duration_s,3) if (active_exec_wall is not None and source_duration_s and source_duration_s>0) else None
    wall_speed_ratio=round(total/source_duration_s,3) if (total is not None and source_duration_s and source_duration_s>0) else None
    total_tokens_agg=Counter()
    for b in batches:
        tu=b.get('token_usage') or ((b.get('antigravity_transcript') or {}).get('token_usage'))
        if isinstance(tu,dict):
            for tk in ('input_tokens','cache_read_tokens','output_tokens','total_tokens'):
                if isinstance(tu.get(tk),int): total_tokens_agg[tk]+=tu[tk]
    if total_tokens_agg and not total_tokens_agg.get('total_tokens'):
        total_tokens_agg['total_tokens']=total_tokens_agg['input_tokens']+total_tokens_agg['cache_read_tokens']+total_tokens_agg['output_tokens']
    summary={'schema':1,'task_id':task_id(run),'run':str(run),'generated_epoch':time.time(),'state_status':state.get('status','unknown'),'received_epoch':received,
             'source_duration_seconds':source_duration_s,'active_execution_seconds':active_exec_wall,
             'active_speed_ratio':speed_ratio,'wall_speed_ratio':wall_speed_ratio,
             'total_tokens_observed':dict(total_tokens_agg) if total_tokens_agg else None,
             'measured_wall_seconds':total,'runner_busy_union_seconds':round(wall,3),'agent_batch_union_seconds':round(agent_wall,3),
             'external_command_union_seconds':ext_union,
             'unattributed_wall_seconds':unattributed,'gap_breakdown':gap_breakdown,'rework_breakdown':rework_breakdown,
             'five_bucket_breakdown':five_bucket_breakdown,
             'evidence_audit_warnings':audit_warnings,
             'downstream_summary':downstream_by_op,
             'workflow_observed_wall_seconds':whole_wall,'explicit_waits':waits,'quality':quality,'runner_invocations':inv,'stage_metrics':stages,'agent_requests':reqs,'agent_batches':batches,
             'work_items_unique':len(seen),'work_items_requested_again':sum(v>1 for v in seen.values()),
             'logical_candidate_ids_requested_again':sum(v>1 for v in logical.values()),'pending_reasons':dict(pending_reasons.most_common()),'external_commands':extras,
             'limitations':['Stage elapsed includes overhead; concurrent durations are not added to wall time.','Agent batch wall time minus external commands still includes network wait, client scheduling and unlisted tools — never equate it to pure model inference or infer tokens from latency.','Unclosed batches and missing hooks/tokens remain unknown.','Work items are report references and may overlap; repeated request is not necessarily a wrong decision.','Human acceptance and machine validation are distinct; quality gates are not independent ground truth.']}
    atomic(base/'performance.json',summary)
    tmp=base/('trace-'+str(time.time_ns())+'.tmp')
    # Include legacy/new Runner state in the same exported timeline; not fabricated model events.
    trace=rows+[{'kind':'stage_attempt','stage':name,'epoch':a.get('start_epoch',0),'source':'state.json',**a} for name,s in state.get('stages',{}).items() for a in s.get('attempts',[])]
    with tmp.open('w',encoding='utf-8',newline='\n') as f:
        for e in sorted(trace,key=lambda x:x.get('epoch',0)):f.write(json.dumps(e,ensure_ascii=False)+'\n')
    os.replace(tmp,base/'trace.jsonl')
    def esc(v):return html.escape(str(v if v is not None else '—'))
    def dur(v):
        if v is None: return '—'
        v=float(v)
        if v<60: return f'{v:.1f} 秒'
        m,s=divmod(v,60)
        if m<60: return f'{int(m)} 分 {s:04.1f} 秒'
        h,m=divmod(int(m),60)
        return f'{h} 小时 {m} 分 {int(s):02d} 秒'
    def tok_fmt(tu):
        if not isinstance(tu,dict) or not tu: return '—'
        in_t=int(tu.get('input_tokens') or 0); ca_t=int(tu.get('cache_read_tokens') or 0); out_t=int(tu.get('output_tokens') or 0)
        tot=in_t+ca_t+out_t
        def _w(n): return f'{n/10000:.2f}万' if n>=10000 else f'{n:,}'
        return f'{_w(tot)}（入{_w(in_t)} / 缓{_w(ca_t)} / 出{_w(out_t)}）'
    def ratio_badge(r):
        if r is None: return '—'
        cls='ok' if r<=0.5 else ('warn' if r<=1.0 else 'bad')
        tag='≤0.5× 达标' if r<=0.5 else ('≤1.0× 持平' if r<=1.0 else '>1.0× 偏慢')
        return f'<span class="badge {cls}">{r:.2f}× 片长 · {tag}</span>'
    def table(headers, data):return '<table><thead><tr>'+''.join('<th>'+esc(x)+'</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+esc(x)+'</td>' for x in row)+'</tr>' for row in data)+'</tbody></table>'
    tot_tok_all=total_tokens_agg.get('input_tokens',0)+total_tokens_agg.get('cache_read_tokens',0)+total_tokens_agg.get('output_tokens',0)
    tok_per_min=f'{(tot_tok_all/(source_duration_s/60.0))/10000:.2f} 万/分' if (tot_tok_all and source_duration_s) else '—'
    body=f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Headless 性能报告</title><style>body{{font:15px/1.6 system-ui,-apple-system,sans-serif;color:#1f2d3d;background:#f5f7fa;margin:0}}main{{max-width:1280px;margin:auto;padding:24px}}h1{{margin:0 0 6px}}h2{{margin-top:32px;font-size:18px}}.sub{{color:#5b6b7c;font-size:13px;word-break:break-all}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-top:16px}}.card{{padding:14px 16px;background:#fff;border:1px solid #dce3ec;border-radius:10px}}.card small{{color:#637385;display:block;margin-bottom:4px}}.num{{font-size:22px;font-weight:700;color:#162230}}.badge{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:13px;font-weight:600}}.badge.ok{{background:#e6f6ec;color:#137333}}.badge.warn{{background:#fef3d6;color:#9a6700}}.badge.bad{{background:#fde8e8;color:#b42318}}.scroll{{overflow:auto;background:#fff;border:1px solid #dce3ec;border-radius:10px}}table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{padding:9px 12px;text-align:left;border-bottom:1px solid #e7edf4;white-space:nowrap}}th{{background:#f0f4f8;font-weight:600}}p{{color:#5b6b7c}}.bar{{background:#3b76b8;height:8px;border-radius:4px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;background:#fff;padding:12px;border:1px solid #dce3ec;border-radius:8px;font-size:13px}}</style><main><h1>长视频 Headless · 粗剪性能与成本报告</h1><p class="sub">{esc(run)} · 状态：<strong>{esc(summary['state_status'])}</strong></p><div class="cards">'''
    body+=f'<div class="card"><small>原片时长</small><div class="num">{esc(dur(source_duration_s))}</div></div>'
    body+=f'<div class="card"><small>有效执行总耗时（程序+模型并集）</small><div class="num">{esc(dur(active_exec_wall))}</div><div>{ratio_badge(speed_ratio)}</div></div>'
    body+=f'<div class="card"><small>端到端挂钟跨度（含人工等待）</small><div class="num">{esc(dur(total))}</div><div>{ratio_badge(wall_speed_ratio)}</div></div>'
    body+=f'<div class="card"><small>程序本地处理（去重）</small><div class="num">{esc(dur(wall))}</div></div>'
    body+=f'<div class="card"><small>模型审片耗时（去重）</small><div class="num">{esc(dur(agent_wall))}</div></div>'
    body+=f'<div class="card"><small>实测总 Token（每分钟原片）</small><div class="num">{esc(f"{tot_tok_all/10000:.2f} 万" if tot_tok_all else "—")}</div><small>{esc(tok_per_min)}</small></div>'
    body+=f'<div class="card"><small>防造假/通配证据告警</small><div class="num">{len(audit_warnings)}</div></div>'
    body+=f'<div class="card"><small>阶段返工 / 补证请求数</small><div class="num">{rework_counts["needs_evidence_requests"] + rework_counts["stage_failed_attempts"]}</div></div>'
    body+='</div><h2>耗时 Top 5 程序阶段</h2>'
    maximum=max((s['attempt_wall_seconds'] or 0 for s in stages),default=0)
    if maximum:
        body+='<div class="card">'
        for s in stages[:5]:
            val=s['attempt_wall_seconds'] or 0
            body+=f'<p style="margin:8px 0 4px"><strong>{esc(s["stage"])}</strong> · {esc(dur(val))}</p><div class="bar" style="width:{100*val/maximum:.2f}%"></div>'
        body+='</div>'
    body+='<h2>五分项实测耗时拆解（取证 / 排队 / 模型处理 / 重试 / 复编译）</h2><div class="scroll">'+table(
        ['分项','实测耗时','口径说明'],
        [
            ['取证',dur(five_bucket_breakdown['evidence_extraction_seconds']),'镜头扫描、声学提取、切点图/接头图/清理扫描等本地取证阶段累计'],
            ['排队',dur(five_bucket_breakdown['queue_wait_seconds']),'执行器队列 + 场景调度排队 + 阶段间调度间隙'],
            ['模型处理',dur(five_bucket_breakdown['model_processing_seconds']),'首轮模型审片批次去重耗时（不含补证返工批次）'],
            ['重试',dur(five_bucket_breakdown['retry_rework_seconds']),'重试等待 + 待补证返工批次累计耗时'],
            ['复编译',dur(five_bucket_breakdown['recompile_seconds']),'decisions / 02 / residual / anchors / picture / finish / 03 编译与重建'],
        ],
    )+'</div>'
    body+='<h2>程序节点明细（按耗时排序）</h2><p>各阶段均为独立统计，并行节点不可直接相加。</p><div class="scroll">'+table(['节点','累计耗时','子进程','排队','哈希','缓存校验','执行次数','缓存命中','失败','待补证'],[[s['stage'],dur(s['attempt_wall_seconds']),dur(s['process_seconds']),dur(s['executor_queue_seconds']),dur(s['hash_seconds']),dur(s['cache_check_seconds']),s['attempts'],s['cache_hits'],s['failed'],s['needs_evidence']] for s in stages])+'</div>'
    body+='<h2>模型审片批次明细（订阅 / API）</h2><div class="scroll">'+table(['节点','标签','状态','音频能力','模型','Prompt版本','耗时','请求/轮次','Token 消耗','Token 来源'],[[b['stage'],b.get('label') or '—',b['status'],b.get('audio_capability'),b.get('declared_model'),b.get('prompt_version'),dur(b.get('wall_seconds')),b['model_requests_observed'],tok_fmt(b.get('token_usage')),b['token_source']] for b in batches])+'</div>'
    body+='<h2>Runner 调用记录</h2><div class="scroll">'+table(['调用 ID','状态','预检耗时','本次机器耗时','版本'],[[i.get('trace_id'),i.get('status'),dur(i.get('preflight_seconds')),dur(i.get('machine_wall_seconds')),(i.get('runtime_metadata') or {}).get('version')] for i in inv])+'</div>'
    body+='<h2>阶段请求与返工周转</h2><div class="scroll">'+table(['节点','请求原因','候选数','周转耗时','产物变更数','校验结果'],[[r['stage'],r['reason'],r['item_count'],dur(r['wait_until_resume_seconds']),r['changed_outputs'],r['validation']] for r in reqs])+'</div>'
    if pending_reasons:
        body+='<h2>待补证原因分布</h2><div class="scroll">'+table(['原因','次数'],list(pending_reasons.most_common()))+'</div>'
    if audit_warnings:
        body+='<h2>证据质量告警（全片通配判断类证据）</h2><div class="scroll">'+table(['文件','引用名','证据类型','覆盖帧数','原片总帧数','占比','原因'],[[w['file'],w['ref'],w['kind'],w['span_frames'],w['total_frames'],w['coverage_ratio'],w['reason']] for w in audit_warnings])+'</div>'
    if downstream_by_op:
        body+='<h2>粗剪后段：多语种合并 / 分级补时 / 导出与交接</h2><div class="scroll">'+table(['脚本与操作','调用次数','成功','失败','累计耗时'],[[k,v['calls'],v['passed'],v['failed'],dur(v['seconds'])] for k,v in sorted(downstream_by_op.items())])+'</div>'
    if waits:
        body+='<h2>显式登记的人工/外部等待</h2><div class="scroll">'+table(['类别','状态','耗时'],[[w['kind'],w['status'],dur(w.get('seconds'))] for w in waits])+'</div>'
    body+='<h2>质量门禁回执</h2><pre>'+esc(json.dumps(quality,ensure_ascii=False,indent=2))+'</pre><h2>统计口径说明</h2><p>'+esc('；'.join(summary['limitations']))+'</p></main></html>'
    temp=base/('report-'+str(time.time_ns())+'.tmp');temp.write_text(body,encoding='utf-8');os.replace(temp,base/'performance.html')
    return {'report':str(base/'performance.html'),'json':str(base/'performance.json'),'trace':str(base/'trace.jsonl'),'status':summary['state_status']}
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--run',type=Path,required=True);a=p.parse_args();print(json.dumps(generate(a.run),ensure_ascii=False))
