"""Register fixed real-media cases, capture actual runs, compare like with like; no background Codex."""
from __future__ import annotations
import argparse, json, platform, shutil, subprocess, sys, os, time
from pathlib import Path
from observability import sha, digest, atomic, load
from performance_report import generate

def file_record(p):
    p=Path(p).resolve(strict=True);return {'path':str(p),'sha256':sha(p),'bytes':p.stat().st_size}

def normalized_ranges(ranges,limit):
    if not isinstance(ranges,list):raise ValueError('Expected ranges list')
    out=[]
    for x in sorted(ranges):
        if not isinstance(x,list) or len(x)!=2 or any(type(f) is not int for f in x) or not 0<=x[0]<x[1]<=limit:raise ValueError('Invalid source frame range')
        if out and x[0]<=out[-1][1]:out[-1][1]=max(out[-1][1],x[1])
        else:out.append(x.copy())
    return out

def intersection(a,b):
    i=j=total=0
    while i<len(a) and j<len(b):
        total+=max(0,min(a[i][1],b[j][1])-max(a[i][0],b[j][0]))
        if a[i][1]<b[j][1]:i+=1
        else:j+=1
    return total

def quality_metrics(reference,actual,frames):
    truth=normalized_ranges(reference['deleted'],frames);pred=normalized_ranges(actual,frames);common=intersection(truth,pred)
    return {'reference_deleted_frames':sum(b-a for a,b in truth),'actual_deleted_frames':sum(b-a for a,b in pred),
            'false_deleted_frames':sum(b-a for a,b in pred)-common,'missed_deleted_frames':sum(b-a for a,b in truth)-common}

def register(suite, case, source, srt, scenario, reference=None):
    suite=Path(suite);v=load(suite,{'schema':1,'cases':{}})
    row={'source':file_record(source),'srt':file_record(srt),'scenario':scenario,'reference':file_record(reference) if reference else None}
    if case in v['cases'] and v['cases'][case]!=row:raise ValueError('Case changed; use new case ID instead of overwriting the baseline')
    v['cases'][case]=row;atomic(suite,v);return row

def capture(suite,case,run,course,label,cache,model,machine,output):
    case_data=load(suite)['cases'][case];run=Path(run).resolve(); course=Path(course).resolve(); m=load(course)
    state=load(run/'state.json',{}); source=m['source']; source_sha=sha(source['path']); srt_sha=sha(m['srt'])
    if (source_sha,srt_sha)!=(case_data['source']['sha256'],case_data['srt']['sha256']):raise ValueError('Input differs from frozen benchmark')
    if state.get('course_path') and Path(state['course_path']).resolve()!=course:raise ValueError('Wrong course for run')
    binding=state.get('binding',{})
    if binding.get('source_sha256')!=source_sha or binding.get('subtitle_sha256')!=srt_sha:raise ValueError('Actual run input binding missing or changed')
    generate(run); perf=load(run/'observability'/'performance.json'); finish=load(run/'finish-report.json',{}); edit=load(run/'edit.json',{})
    ref=case_data.get('reference'); quality=None
    if ref:
        if sha(ref['path'])!=ref['sha256']:raise ValueError('Ground truth changed')
        refdata=load(ref['path']);
        if refdata.get('source_sha256')!=source_sha or refdata.get('subtitle_sha256')!=srt_sha or refdata.get('human_verified') is not True:raise ValueError('Reference must be independently human verified and bound to input')
        if 'deleted' in edit:quality=quality_metrics(refdata,edit['deleted'],source['frames'])
    observed_caches=sum(s['cache_hits'] for s in perf['stage_metrics']);
    batches=perf['agent_batches']; from collections import Counter
    measured_tokens=Counter()
    for batch in batches:
        if batch.get('token_usage'):measured_tokens.update(batch['token_usage'])
    all_batch_tokens_observed=bool(batches and all(b.get('token_coverage_complete') for b in batches))
    scene_workers=sorted({a.get('scene_scheduling',{}).get('workers') for a in state.get('stages',{}).get('scene_scan',{}).get('attempts',[]) if a.get('scene_scheduling',{}).get('workers') is not None})
    versions=[i.get('runtime_metadata') or {} for i in state.get('invocations',[])]
    signatures=sorted({v['code_signature'] for v in versions if v.get('code_signature')})
    signature=signatures[0] if len(signatures)==1 and all(v.get('code_signature') for v in versions) else None
    runtime=versions[-1] if versions else {}
    row={'schema':1,'case':case,'label':label,'captured_at':time.time(),'code_signature':signature,'code_signatures_observed':signatures,'run_version_metadata_complete':signature is not None,
         'conditions':{'source_sha256':source_sha,'srt_sha256':srt_sha,'scenario':case_data['scenario'],'cache_policy':cache,'model_label':model,'machine_label':machine,'platform':runtime.get('platform'),'processor':runtime.get('processor'),'logical_cpu_count':runtime.get('logical_cpu_count'),'python':runtime.get('python'),'ffmpeg':runtime.get('ffmpeg'),'reference_sha256':ref['sha256'] if ref else None,'scene_workers_observed':scene_workers},
         'observed_cache_hits':observed_caches,'observed_token_usage':dict(measured_tokens) if measured_tokens else None,'all_batch_observed_tokens_complete':all_batch_tokens_observed,'cache_policy_is_declared':True,'state_status':state.get('status'),'machine_quality_pass':finish.get('final_pass') is True and state.get('final_pass') is True,
         'frame_count':source['frames'],'quality_reference_result':quality,'metrics':{k:perf[k] for k in ('measured_wall_seconds','runner_busy_union_seconds','agent_batch_union_seconds','unattributed_wall_seconds','work_items_unique','work_items_requested_again')},
         'stage_metrics':perf['stage_metrics'],'agent_batches':[{k:b.get(k) for k in ('stage','status','wall_seconds','token_usage','token_source','model_requests_observed','token_coverage_complete')} for b in perf['agent_batches']],
         'notes':'Fresh run and identical hardware/model/parallelism are user-controlled; cache policy is declared, not inferred. Quality comparison is only for exact frozen ground truth.'}
    output=Path(output); 
    if output.exists():raise FileExistsError('Benchmark capture is immutable; use a new output path')
    atomic(output,row);return row

def compare(a,b):
    keys=set(a['conditions'])|set(b['conditions']);diff={k:[a['conditions'].get(k),b['conditions'].get(k)] for k in sorted(keys) if a['conditions'].get(k)!=b['conditions'].get(k)}
    comparable=a['case']==b['case'] and not diff
    version_known=a.get('run_version_metadata_complete',False) and b.get('run_version_metadata_complete',False)
    quality_known=a.get('quality_reference_result') is not None and b.get('quality_reference_result') is not None
    both_delivered = a['state_status'] == b['state_status'] == 'delivered'
    both_pre_render = a['state_status'] == b['state_status'] == 'pre-render-ready'
    if {a['state_status'], b['state_status']} == {'pre-render-ready', 'delivered'}:
        diff['completion_point'] = [a['state_status'], b['state_status']]
        comparable = False
    both_pass = a['machine_quality_pass'] and b['machine_quality_pass'] and (both_delivered or both_pre_render)
    deltas={k:round(b['metrics'][k]-v,3) for k,v in a['metrics'].items() if isinstance(v,(int,float)) and isinstance(b['metrics'].get(k),(int,float))}
    no_regression=quality_known and all(b['quality_reference_result'][k]<=a['quality_reference_result'][k] for k in ('false_deleted_frames','missed_deleted_frames'))
    comparable_tokens=comparable and a.get('all_batch_observed_tokens_complete') and b.get('all_batch_observed_tokens_complete')
    ta=a.get('observed_token_usage') or {};tb=b.get('observed_token_usage') or {}; token_delta={k:tb[k]-ta[k] for k in ta.keys()&tb.keys()} if comparable_tokens else None
    return {'observed_token_deltas':token_delta,'comparable_conditions':comparable,'condition_differences':diff,'both_machine_delivered':both_pass and both_delivered,'both_machine_pre_render_ready':both_pass and both_pre_render,'independent_cut_quality_known':quality_known,'cut_quality_no_regression':bool(no_regression) if quality_known else None,'deltas_new_minus_old':deltas if comparable else None,'run_version_metadata_complete':bool(version_known),'performance_comparison_valid':bool(comparable and both_pass and version_known),'optimization_claim_supported_for_cut_quality':bool(comparable and both_pass and version_known and no_regression),'limitations':'Cut reference does not independently validate anchors, subtitles or audiovisual continuity; record separate human checks.'}

def main():
    p=argparse.ArgumentParser(description=__doc__);s=p.add_subparsers(dest='command',required=True)
    a=s.add_parser('register');a.add_argument('--suite',type=Path,required=True);a.add_argument('--case',required=True);a.add_argument('--source',type=Path,required=True);a.add_argument('--srt',type=Path,required=True);a.add_argument('--scenario',required=True);a.add_argument('--reference',type=Path)
    a=s.add_parser('register-run');a.add_argument('--suite',type=Path,required=True);a.add_argument('--case',required=True);a.add_argument('--run',type=Path,required=True);a.add_argument('--scenario',required=True);a.add_argument('--reference',type=Path)
    a=s.add_parser('capture');a.add_argument('--suite',type=Path,required=True);a.add_argument('--case',required=True);a.add_argument('--run',type=Path,required=True);a.add_argument('--course',type=Path);a.add_argument('--label',required=True);a.add_argument('--cache',choices=['cold','warm'],required=True);a.add_argument('--model',required=True);a.add_argument('--machine',required=True);a.add_argument('--output',type=Path,required=True)
    a=s.add_parser('compare');a.add_argument('--baseline',type=Path,required=True);a.add_argument('--candidate',type=Path,required=True);a.add_argument('--output',type=Path)
    a=p.parse_args()
    if a.command=='register':r=register(a.suite,a.case,a.source,a.srt,a.scenario,a.reference)
    elif a.command=='register-run':
        m=load(load(a.run/'state.json')['course_path']);r=register(a.suite,a.case,m['source']['path'],m['srt'],a.scenario,a.reference)
    elif a.command=='capture':r=capture(a.suite,a.case,a.run,a.course or Path(load(a.run/'state.json')['course_path']),a.label,a.cache,a.model,a.machine,a.output)
    else:
        r=compare(load(a.baseline),load(a.candidate))
        if a.output:atomic(a.output,r)
    print(json.dumps(r,ensure_ascii=False,indent=2))
if __name__=='__main__':main()
