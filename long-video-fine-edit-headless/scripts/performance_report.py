"""Generate local JSON, JSONL and human-readable HTML without extra dependencies."""
import argparse, html, json, os, platform, sys, tempfile, time
from collections import Counter, defaultdict
from pathlib import Path
from observability import load, root, events, atomic, task_id

def interval_union(spans):
    total=0.; end=None
    for a,b in sorted((a,b) for a,b in spans if isinstance(a,(int,float)) and isinstance(b,(int,float)) and b>=a):
        if end is None or a>=end:total+=b-a;end=b
        elif b>end:total+=b-end;end=b
    return total

def runner_gaps(invocations, attributed):
    gaps = []
    previous_end = None
    for start, end in sorted((a, b) for a, b in invocations if a is not None and b is not None):
        if previous_end is not None and start > previous_end:
            duration = start - previous_end
            covered = interval_union([(max(previous_end, a), min(start, b))
                                      for a, b in attributed if a is not None and b is not None])
            gaps.append({'start_epoch': previous_end, 'end_epoch': start, 'seconds': round(duration, 3),
                         'attributed_seconds': round(covered, 3),
                         'unattributed_seconds': round(max(0, duration-covered), 3)})
        previous_end = max(previous_end, end) if previous_end is not None else end
    return gaps


def summed(rows,k):
    values=[r[k] for r in rows if isinstance(r.get(k),(int,float))]
    return round(sum(values),3) if values else None

def stage_metrics(state):
    out=[]
    for name,stage in state.get('stages',{}).items():
        attempts=stage.get('attempts',[]); statuses=Counter(a.get('status','unknown') for a in attempts)
        subs=[s for a in attempts for s in a.get('subprocess_attempts',[])]
        probes = [probe for attempt in attempts for probe in attempt.get('media_probes', [])]
        queries = [row for row in subs if row.get('probe') in ('metadata', 'video-frames')]
        decodes = [row for row in queries if row['probe'] == 'video-frames']
        decode_spans = [(row.get('start_epoch'), row.get('end_epoch')) for row in decodes]
        decode_wall = interval_union(decode_spans) if decodes and all(None not in span for span in decode_spans) else None
        out.append({'stage':name,'status':stage.get('status'),'attempts':len(attempts),'cache_hits':statuses['cache-hit'],
                    'retry_count':sum(a.get('resumed_after_failure') is True for a in attempts),
                    'failed':statuses['failed'],'interrupted':statuses['interrupted'],
                    'needs_evidence':statuses['needs-evidence'],'attempt_wall_seconds':summed(attempts,'seconds'),
                    'process_seconds':summed(attempts,'process_seconds'),'hash_seconds':summed(attempts,'hash_seconds'),
                    'cache_check_seconds':summed(attempts,'cache_check_seconds'),'output_check_seconds':summed(attempts,'output_check_seconds'),
                    'cache_miss_reasons':dict(Counter(a['cache_miss_reason'] for a in attempts if a.get('cache_miss_reason'))),
                    'resource_wait_seconds':summed(attempts,'resource_queue_seconds'),
                    'executor_queue_seconds':summed(attempts,'executor_queue_seconds'),'scene_queue_seconds':summed([a.get('scene_scheduling',{}) for a in attempts],'queue_seconds'),
                    'media_probes': probes, 'media_probe_cache_hits': sum(p['cache_hit'] for p in probes),
                    'media_probe_queries': len(queries),
                    'media_probe_decode_seconds': summed(decodes, 'seconds'),
                    'media_probe_decode_wall_seconds': round(decode_wall, 3) if decode_wall is not None else None,
                    'media_probe_lock_wait_seconds': summed(probes, 'lock_wait_seconds'),
                    'volume_timings': {key: summed(attempts, f'volume_{key}_seconds')
                                       for key in ('a1_pcm', 'a1_measure', 'final_audio_report')},
                    'volume_checks': [check for attempt in attempts for check in attempt.get('volume_checks', [])],
                    'scene_runs': [row for attempt in attempts
                                   for row in attempt.get('scene_scheduling', {}).get('segment_timings', [])],
                    'silence_timings': {key: summed(attempts, f'silence_{key}_seconds')
                               for key in ('candidates', 'apply', 'verify', 'measurements')},
                    'cut_evidence_seconds': summed(attempts, 'cut_evidence_seconds'),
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

def batch_metrics(run, rows):
    result=[]
    for path in sorted((root(run)/'batches').glob('*.json')):
        b=load(path,{})
        if not b:continue
        hs=[e for e in rows if e.get('batch_id')==b['batch_id'] and e['kind']=='codex_hook']
        post=[e for e in hs if e['hook']=='PostModelRequest']; usage=Counter();known=0
        for e in post:
            if e.get('token_usage'):
                usage.update(e['token_usage']);known+=1
        sources='codex-hooks' if post else None; imports=[]
        if not post:
            for p in (root(run)/'imports').glob(b['batch_id']+'-*.json'):
                x=load(p,{})
                if x: imports.append(x)
            if len(imports)==1:
                for t in imports[0]['turns']:
                    if t.get('usage'):usage.update(t['usage']);known+=1
                sources='explicit-codex-exec-turn-usage'
            elif len(imports)>1: sources='multiple-imports-ambiguous';usage.clear();known=0
            elif isinstance(b.get('reported_token_usage'), dict) and b['reported_token_usage']:
                usage.update(b['reported_token_usage']); known+=1
                sources=b.get('reported_token_source') or 'explicit-agent-end'
        model=pair_hooks(hs,'PreModelRequest','PostModelRequest',('session_id','turn_id','agent_id','model'))
        tool=pair_hooks(hs,'PreToolUse','PostToolUse',('session_id','tool_use_id'))
        result.append({**b,'hook_events':len(hs),'models':sorted({e['model'] for e in hs if e.get('model')}),
                       'model_requests_observed':len(post) if hs else None,'token_observations':known,
                       'token_source':sources,'token_usage':dict(usage) if known else None,
                       'token_coverage_complete':bool(post and known==len(post) and not model['unpaired_events']),
                       'token_coverage_scope':'observed hook requests only; global completeness unverified',
                       'model_timing':model,'tool_timing':tool})
    return result


def program_time(active_spans, attempts, external, cutoff=None):
    """Union time spent in the runner and processing commands, excluding lock waits."""
    waits = sorted(tuple(row['resource_wait_span']) for row in attempts if 'resource_wait_span' in row)
    work = []
    for start, stop in active_spans:
        cursor = start
        for left,right in waits:
            if right <= cursor or left >= stop:
                continue
            if cursor < left:
                work.append((cursor,left))
            cursor = max(cursor,right)
        if cursor < stop:
            work.append((cursor,stop))
    work.extend((row.get('start_epoch'), row['epoch']) for row in external
                if row.get('operation') != 'resolve-review')
    work = [(a,min(b,cutoff) if cutoff is not None else b) for a,b in work
            if a is not None and b is not None and (cutoff is None or a<=cutoff)]
    return round(interval_union(work),3) if work else None


def token_report(base, batches):
    imported = load(base/'imports'/'whole-run-usage.json',{})
    if imported:
        parts = [row['usage'] for row in imported['turns'] if row.get('usage')]
        coverage = 'selected-log-complete' if len(parts)==len(imported['turns']) else 'partial'
        source = imported['source']
    else:
        parts = [row['token_usage'] for row in batches if row.get('token_usage')]
        coverage = 'observed-batches-only'
        source = '+'.join(sorted({row['token_source'] for row in batches if row.get('token_usage')})) or None
    if not parts:
        return {'coverage':'unavailable','source':source,'observations':0,'counts':None,'total_tokens':None}
    counts = Counter()
    for part in parts:
        counts.update(part)
    # Cached inputs and reasoning tokens are breakdowns, not additional totals.
    totals = [part.get('total_tokens',part['input_tokens']+part['output_tokens'])
              if 'input_tokens' in part and 'output_tokens' in part else part.get('total_tokens')
              for part in parts]
    return {'coverage':coverage,'source':source,'observations':len(parts),'counts':dict(counts),
            'total_tokens':sum(totals) if None not in totals else None}


def request_turnaround(request, batches, resume_event):
    opened = request['created_epoch']
    resumed = resume_event.get('runner_active_start_epoch') if resume_event else None
    if resumed is not None and resumed < opened:
        resumed = None
    request_batches = [b for b in batches if b['request_id'] == request['request_id']
                       and b['start_epoch'] >= opened
                       and (resumed is None or b['start_epoch'] <= resumed)]
    claimed = min((b['start_epoch'] for b in request_batches), default=None)
    closed = [b for b in request_batches if b.get('end_epoch') is not None
              and (resumed is None or b['end_epoch'] <= resumed)]
    submitted = [b for b in closed if b['status'] == 'submitted']
    submitted_at = None
    remaining = {item['item_id'] for item in request['items']}
    if remaining:
        for batch in sorted(submitted, key=lambda row: row['end_epoch']):
            remaining.difference_update(batch['item_ids'])
            if not remaining:
                submitted_at = batch['end_epoch']
                break
    return {'first_claim_epoch': claimed, 'all_items_submitted_epoch': submitted_at,
            'runner_resumed_epoch': resumed,
            'open_to_claim_seconds': round(claimed-opened, 3) if claimed is not None else None,
            'agent_work_union_seconds': round(interval_union(
                [(b['start_epoch'], b['end_epoch']) for b in closed]), 3) if closed else None,
            'submit_to_resume_seconds': round(resumed-submitted_at, 3)
            if submitted_at is not None and resumed is not None else None}


def generate(run):
    run=Path(run).resolve();base=root(run);base.mkdir(parents=True,exist_ok=True)
    state=load(run/'state.json',{}) or {}; rows=events(run); batches=batch_metrics(run,rows); stages=stage_metrics(state)
    attempts=[a for s in state.get('stages',{}).values() for a in s.get('attempts',[])]
    inv = state.get('invocations', [])
    spans = [(row.get('start_epoch'), row.get('end_epoch')) for row in inv]
    active_spans = [(row['active_start_epoch'], row.get('end_epoch')) for row in inv
                    if row.get('active_start_epoch') is not None and row.get('end_epoch') is not None]
    last = max((row.get('end_epoch', 0) for row in inv), default=0)
    first = min((row['start_epoch'] for row in inv if 'start_epoch' in row),
                default=state.get('received_at_epoch'))
    received = state.get('received_at_epoch')
    total = max(0, last-min(first, received or first)) if last and first is not None else None
    agent_spans = [(b.get('start_epoch'), b.get('end_epoch')) for b in batches]
    agent_wall = interval_union(agent_spans)
    wall = interval_union(spans)
    reqs=[]; seen=Counter(); logical=Counter(); pending_reasons=Counter()
    for p in sorted((base/'requests').glob('*.json')):
        r=load(p,{})
        if not r:continue
        e=[x for x in rows if x.get('request_id')==r['request_id']]; rr=[x for x in e if x['kind']=='request_resume']; vv=[x for x in e if x['kind']=='request_validation']
        seen.update(x['item_id'] for x in r['items']);logical.update({x.get('logical_id',x['item_id']) for x in r['items']})
        if r['reason']=='needs-evidence':
            for x in r['items']:
                diagnostics=x.get('diagnostics',{}); label=diagnostics.get('kind') or diagnostics.get('reason') or x['field'];pending_reasons[str(label)]+=1
        resume = rr[-1] if rr else None
        reqs.append({k:r[k] for k in ('request_id','stage','reason','item_count','created_epoch')}|{
            'wait_until_resume_seconds':resume['request_wall_seconds'] if resume else None,
            'changed_outputs':resume['changed_outputs'] if resume else None,
            'validation':vv[-1]['status'] if vv else 'pending',
            **request_turnaround(r, batches, resume)})
    quality={};
    for file,fields in [('finish-report.json',('final_pass','finish_pass','live_readback_verified','repairable_issues_remaining')),('residual-report.json',('repeat','uncertain','gap_cleanup','initial_pending')),('rough-delivery.json',('elapsed_seconds','completion_state')),('review-ready.json',('status','decoded_frames','visual_equivalence','human_reviewed')),('delivery.json',('status','profile','encoder')),('human-acceptance.json',('approved',))]:
        val=load(run/file)
        if isinstance(val,dict):quality[file]={k:(len(val[k]) if isinstance(val[k],list) else val[k]) for k in fields if k in val}
    extras = [e for e in rows if e['kind'] == 'external_command_end']
    waits = [r for p in (base/'waits').glob('*.json') if (r := load(p))]
    extra_spans = [(e.get('start_epoch', e['epoch'] - e.get('seconds', 0)), e['epoch']) for e in extras]
    wait_spans = [(row.get('start_epoch'), row.get('end_epoch')) for row in waits]
    starts = [received, first, *(a for a, _ in extra_spans), *(a for a, _ in agent_spans),
              *(a for a, _ in wait_spans),
              *(e['epoch'] for e in rows if e['kind'] in ('materials_received', 'external_command_begin'))]
    workflow_start = min((x for x in starts if x is not None), default=None)
    final_epoch = max([last, *[e['epoch'] for e in rows if e['kind'] not in ('codex_hook','session_bound')]])
    whole_wall = max(0, final_epoch-workflow_start) if workflow_start is not None else None
    observed = spans + agent_spans + extra_spans + wait_spans
    known = interval_union(observed)
    alignment = [sub for attempt in attempts for sub in attempt.get('subprocess_attempts', [])
                 if sub.get('operation') in ('ctc', 'audio-extract')]
    gaps = runner_gaps(spans, agent_spans + extra_spans + wait_spans)
    probe_commands = [sub for a in attempts for sub in a.get('subprocess_attempts', []) if sub.get('probe')]
    cutoff=state.get('pre_render_ready',{}).get('epoch')
    token_usage=token_report(base,batches)
    program_seconds=program_time(active_spans,attempts,extras)
    pre_render_seconds=program_time(active_spans,attempts,extras,cutoff) if cutoff is not None else None
    pre_render_elapsed = round(max(0, cutoff - workflow_start), 3) if cutoff is not None and workflow_start is not None else None
    req_turnaround_spans = [(r['created_epoch'], r['runner_resumed_epoch'])
                            for r in reqs if r.get('created_epoch') is not None and r.get('runner_resumed_epoch') is not None]
    req_turnaround_seconds = round(interval_union(req_turnaround_spans), 3)
    late_claim_batches = sum(
        1 for r in reqs
        if (r.get('open_to_claim_seconds') or 0) > 5.0
        and r.get('agent_work_union_seconds') is not None
        and r['agent_work_union_seconds'] < 2.0
    )
    summary={'schema':1,'run':str(run),'generated_epoch':time.time(),'state_status':state.get('status','unknown'),'received_epoch':received,
             'measured_wall_seconds':total,'program_seconds':program_seconds,
             'program_seconds_to_pre_render':pre_render_seconds,'elapsed_seconds_to_pre_render':pre_render_elapsed,
             'token_usage':token_usage,'runner_busy_union_seconds':round(wall,3),'agent_batch_union_seconds':round(agent_wall,3),
             'request_turnaround_union_seconds':req_turnaround_seconds,'suspected_late_claim_batches':late_claim_batches,
             'runner_active_union_seconds':round(interval_union(active_spans),3) if active_spans else None,
             'runner_active_complete_invocations':len(active_spans),
             'unattributed_wall_seconds':round(max(0,whole_wall-known),3) if whole_wall is not None else None,
             'task_id':task_id(run),'workflow_start_epoch':workflow_start,
             'external_work_union_seconds':round(interval_union(extra_spans),3),
             'explicit_wait_union_seconds':round(interval_union(wait_spans),3),
             'attributed_workflow_union_seconds':round(known,3),
             'alignment_subprocesses':alignment,'media_probe_commands':probe_commands,'runner_gaps':gaps,
             'workflow_observed_wall_seconds':whole_wall,'explicit_waits':waits,'quality':quality,'runner_invocations':inv,'stage_metrics':stages,'agent_requests':reqs,'agent_batches':batches,
             'work_items_unique':len(seen),'work_items_requested_again':sum(v>1 for v in seen.values()),
             'logical_candidate_ids_requested_again':sum(v>1 for v in logical.values()),'pending_reasons':dict(pending_reasons.most_common()),'external_commands':extras,
             'limitations':['Stage elapsed includes overhead; concurrent durations are not added to wall time.','Request wait is not pure Agent work. Unclosed batches and missing hooks/tokens remain unknown.','Work items are report references and may overlap; repeated request is not necessarily a wrong decision.','Human acceptance and machine validation are distinct; quality gates are not independent ground truth.']}
    atomic(base/'performance.json',summary)
    tmp=base/('trace-'+str(time.time_ns())+'.tmp')
    # Include legacy/new Runner state in the same exported timeline; not fabricated model events.
    trace=rows+[{'kind':'stage_attempt','stage':name,'epoch':a.get('start_epoch',0),'source':'state.json',**a} for name,s in state.get('stages',{}).items() for a in s.get('attempts',[])]
    with tmp.open('w',encoding='utf-8',newline='\n') as f:
        for e in sorted(trace,key=lambda x:x.get('epoch',0)):f.write(json.dumps(e,ensure_ascii=False)+'\n')
    os.replace(tmp,base/'trace.jsonl')
    def esc(v):return html.escape(str(v if v is not None else '未知'))
    def sec(v):
        if v is None:
            return '未知'
        if v < 60:
            return f'{v:.1f} 秒'
        total_s = int(round(v))
        h, rem = divmod(total_s, 3600)
        m, s = divmod(rem, 60)
        if h:
            return f'{h} 小时 {m} 分 {s} 秒'
        return f'{m} 分 {s} 秒' if s else f'{m} 分钟'
    def table(headers, data):return '<table><thead><tr>'+''.join('<th>'+esc(x)+'</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+esc(x)+'</td>' for x in row)+'</tr>' for row in data)+'</tbody></table>'
    body=f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Headless 性能报告</title><style>body{{font:16px/1.6 system-ui,sans-serif;color:#243343;background:#f6f8fb;margin:0}}main{{max-width:1250px;margin:auto;padding:24px}}h1{{margin:0}}h2{{margin-top:34px}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px}}.card{{padding:16px;background:white;border:1px solid #dde3eb;border-radius:8px}}.num{{font-size:25px;font-weight:650}}.scroll{{overflow:auto;background:white;border:1px solid #dde3eb;border-radius:8px}}table{{border-collapse:collapse;width:100%}}td,th{{padding:10px 12px;text-align:left;border-bottom:1px solid #e5eaf0;white-space:nowrap}}th{{background:#edf2f6}}small,p{{color:#596675}}.bar{{background:#577eac;height:8px;border-radius:3px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}</style><main><h1>长视频 Headless · 性能报告</h1><p>{esc(run)} · {esc(summary['state_status'])}</p><div class="cards">'''
    for label,val in [('Runner 首次到末次',sec(total)),('全流程已记录时间',sec(whole_wall)),('Runner 调用时间（含进程排队）',sec(wall)),('Runner 取锁后活跃时间（已记录）',sec(summary['runner_active_union_seconds'])),('Agent 批次（去重）',sec(agent_wall)),('未归因时间',sec(summary['unattributed_wall_seconds'])),('重复请求的任务引用',summary['work_items_requested_again'])]:body+=f'<div class="card"><small>{esc(label)}</small><div class="num">{esc(val)}</div></div>'
    for label,value in [('程序实际运行',sec(program_seconds)),('到渲染前的程序运行',sec(pre_render_seconds)),
                        ('已记录 Token',token_usage['total_tokens'])]:
        body+=f'<div class="card"><small>{esc(label)}</small><div class="num">{esc(value if value is not None else "未获取")}</div></div>'
    body+='</div><p>'+esc('Token 统计范围 '+token_usage['coverage']+'，来源 '+str(token_usage['source']))+'</p><div>'
    body+='</div><h2>主要耗时节点</h2>'
    maximum=max((s['attempt_wall_seconds'] or 0 for s in stages),default=0)
    if maximum:
        body+='<div class="card">'
        for s in stages[:5]:
            val=s['attempt_wall_seconds'] or 0
            body+=f'<p><strong>{esc(s["stage"])}</strong> · {sec(val)}</p><div class="bar" style="width:{100*val/maximum:.2f}%"></div>'
        body+='</div>'
    body+='<h2>程序节点耗时（按耗时排序）</h2><p>这里的耗时含缓存校验和节点开销；并行节点不可直接相加。</p><div class="scroll">'+table(['节点','累计节点耗时','子进程','排队','哈希','缓存校验','执行次数','缓存','失败','待补证'],[[s['stage'],sec(s['attempt_wall_seconds']),sec(s['process_seconds']),sec(s['executor_queue_seconds']),sec(s['hash_seconds']),sec(s['cache_check_seconds']),s['attempts'],s['cache_hits'],s['failed'],s['needs_evidence']] for s in stages])+'</div>'
    body+='<h2>Runner 调用与启动检查</h2><div class="scroll">'+table(['调用 ID','运行状态','排队耗时','进入首个节点前','调用总耗时','Skill 版本'],[[i.get('trace_id'),i.get('status'),sec(i.get('queue_seconds')),sec(i.get('preflight_seconds')),sec(i.get('machine_wall_seconds')),(i.get('runtime_metadata') or {}).get('version')] for i in inv])+'</div>'
    body+='<h2>Agent 请求与返工</h2><div class="scroll">'+table(['节点','请求原因','任务引用数','周转','发出至领取','登记的工作时间','全部提交至续跑','提交文件变化数','校验状态'],[[r['stage'],r['reason'],r['item_count'],sec(r['wait_until_resume_seconds']),sec(r['open_to_claim_seconds']),sec(r['agent_work_union_seconds']),sec(r['submit_to_resume_seconds']),r['changed_outputs'],r['validation']] for r in reqs])+'</div>'
    body+='<h2>待补证原因（按报告引用计数）</h2><div class="scroll">'+table(['原因','引用次数'],list(pending_reasons.most_common()))+'</div>'
    body+='<h2>Agent 执行批次</h2><div class="scroll">'+table(['节点','状态','任务引用数','批次耗时','模型请求','模型请求耗时（已配对）','工具耗时（已配对）','Token（实测部分）','Token 来源','观测完整性'],[[b['stage'],b['status'],len(b['item_ids']),sec(b.get('wall_seconds')),b['model_requests_observed'],sec(b['model_timing']['paired_seconds']),sec(b['tool_timing']['paired_seconds']),b['token_usage'],b['token_source'],b['token_coverage_complete']] for b in batches])+'</div>'
    body+='<h2>人工与外部等待（显式登记）</h2><div class="scroll">'+table(['类别','状态','耗时'],[[w['kind'],w['status'],sec(w.get('seconds'))] for w in waits])+'</div>'
    body+='<h2>独立命令</h2><div class="scroll">'+table(['脚本','操作','耗时','状态'],[[e.get('script'),e.get('operation'),sec(e.get('seconds')),e.get('status')] for e in extras])+'</div><h2>质量门槛</h2><pre>'+esc(json.dumps(quality,ensure_ascii=False,indent=2))+'</pre><h2>统计边界</h2><p>'+esc('；'.join(summary['limitations']))+'</p></main></html>'
    details = '<h2>媒体验帧</h2><div class="scroll">' + table(
        ['素材角色', '文件', '缓存命中', '实测帧数', '实测帧率', '等锁', '耗时'],
        [[', '.join(p['roles']), ', '.join(p['files']), p['cache_hit'], p.get('decoded_frames'),
          p.get('observed_rate'), sec(p.get('lock_wait_seconds')), sec(p['seconds'])]
         for stage in stages for p in stage['media_probes']]) + '</div>'
    details += '<h2>5.3 A1 音量</h2><div class="scroll">' + table(
        ['生成 A1 PCM', '测量 VAD 与响度', '生成最终音轨及统计', '测量次数'],
        [[*(sec(n) for n in stage['volume_timings'].values()), len(stage['volume_checks'])]
         for stage in stages if stage['volume_checks']]) + '</div>'
    details += '<h2>Runner gaps</h2><div class="scroll">' + table(
        ['Start (epoch)', 'Duration', 'Attributed', 'Unattributed'],
        [[gap['start_epoch'], sec(gap['seconds']), sec(gap['attributed_seconds']), sec(gap['unattributed_seconds'])]
         for gap in gaps]) + '</div>'
    details += '<h2>Alignment work</h2><div class="scroll">' + table(
        ['Operation', 'Segment', 'Elapsed', 'Status'],
        [[r.get('operation'), r.get('segment'), sec(r.get('seconds')), r.get('status') or r.get('error') or 'passed']
         for r in alignment + [e for e in extras if e.get('operation') in ('ctc', 'asr', 'retime')]]) + '</div>'
    details += '<h2>Scene scan and readback</h2><div class="scroll">' + table(
        ['Segment', 'Mode', 'Elapsed this run', 'Recorded initial scan', 'Recorded refinement'],
        [[row.get('segment'), row.get('mode'), sec(row.get('seconds')),
          sec((row.get('recorded_scan_timing') or row).get('initial_seconds')),
          sec((row.get('recorded_scan_timing') or row).get('refine_seconds'))]
         for stage in stages for row in stage['scene_runs']]) + '</div>'
    details += '<h2>Silence processing</h2><div class="scroll">' + table(
        ['Stage', 'Candidates', 'Apply', 'Verify', 'Measurement within candidates or apply'],
        [[stage['stage'], *(sec(n) for n in stage['silence_timings'].values())]
         for stage in stages if any(n is not None for n in stage['silence_timings'].values())]) + '</div>'
    body = body.replace('</main>', details + '</main>')
    temp=base/('report-'+str(time.time_ns())+'.tmp');temp.write_text(body,encoding='utf-8');os.replace(temp,base/'performance.html')
    return {'report':str(base/'performance.html'),'json':str(base/'performance.json'),'trace':str(base/'trace.jsonl'),'status':summary['state_status']}
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--run',type=Path,required=True);a=p.parse_args();print(json.dumps(generate(a.run),ensure_ascii=False))
