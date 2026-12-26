"""Freeze a fine-edit handoff, then compare actual fine-edit runs."""
from argparse import ArgumentParser
from pathlib import Path
from collections import Counter
import json
import time

from fine_runtime import obs, require, bound_file, wait_for_lock
from fine_edit import read_handoff
from benchmark import file_record, quality_metrics, compare as compare_delivery
from performance_report import generate


def input_case(handoff_path):
    handoff,_=read_handoff(Path(handoff_path))
    sources=[{'ordinal':r['ordinal'],'video':file_record(bound_file(r['video'])),
              'srt':file_record(bound_file(r['srt'])),'frames':r['video_frames'],'rate':r['video_rate']}
             for r in handoff['segments']]
    assets=[file_record(bound_file(r['media'])) for r in handoff['inserts']+handoff['audience']]
    return {'handoff_id':handoff['handoff_id'],'handoff_sha256':obs.sha(handoff_path),
            'segments':sources,'assets':assets,'frames':sum(r['frames'] for r in sources)}


def register(suite,case,handoff,scenario,reference=None):
    data={'input':input_case(handoff),'scenario':scenario,'reference':file_record(reference) if reference else None}
    suite = obs.io_path(suite.resolve())
    suite.parent.mkdir(parents=True, exist_ok=True)
    with wait_for_lock(suite.with_name(suite.name + '.lock')):
        try:
            cases = json.loads(suite.read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            cases = {'schema': 1, 'cases': {}}
        except ValueError as exc:
            raise ValueError(f'Invalid benchmark suite {suite}: {exc}') from exc
        require(isinstance(cases, dict) and cases.get('schema') == 1 and isinstance(cases.get('cases'), dict),
                f'Invalid benchmark suite structure: {suite}')
        known = cases['cases']
        require(all(isinstance(row, dict) and isinstance(row.get('input'), dict)
                    and isinstance(row.get('scenario'), str) and 'reference' in row
                    and (row['reference'] is None or isinstance(row['reference'], dict)) for row in known.values()),
                f'Invalid benchmark case structure: {suite}')
        if case in known:
            require(known[case] == data, 'Case changed; use a new ID')
        else:
            known[case] = data
            obs.atomic(suite,cases)
    return data


def capture(suite,case,run,label,cache,model,machine,output):
    fixed=obs.load(suite)['cases'][case]
    state=obs.load(run/'state.json')
    current=input_case(Path(state['binding']['handoff']))
    require(current==fixed['input'],'Actual run differs from frozen inputs')
    require(state['binding']['handoff_id']==current['handoff_id'],'Run input identity differs')
    generate(run)
    perf=obs.load(run/'observability'/'performance.json')
    last_invocation = state['invocations'][-1]
    deletion=state['stages'].get('5.5_5.6_silence',{}).get('result',{}).get('blue_plan')
    quality=None
    ground=fixed['reference']
    if ground and deletion:
        reference=obs.load(bound_file(ground))
        require(reference.get('human_verified') is True and reference.get('handoff_id')==current['handoff_id']
                and reference.get('coordinate_system')=='assembled-return-frames',
                'Ground-truth deletion reference must be independently verified for these original return frames')
        plan=obs.load(bound_file(deletion))
        require(plan['applied'] is True,'Deletion not applied')
        quality=quality_metrics(reference,plan['remove_frames'],current['frames'])
    versions=[i.get('runtime_metadata') or {} for i in state['invocations']]
    signatures=sorted({v['code_signature'] for v in versions if v.get('code_signature')})
    signature=signatures[0] if len(signatures)==1 and all(v.get('code_signature') for v in versions) else None
    runtime=versions[-1]
    tokens=Counter()
    for b in perf['agent_batches']:
        if b.get('token_usage'):
            tokens.update(b['token_usage'])
    stages=state['stages']
    preflight = stages.get('handoff_check', {})
    preflight_attempt = next((attempt for attempt in reversed(preflight.get('attempts', []))
                              if attempt.get('invocation_id') == last_invocation['trace_id']), {})
    probes = preflight_attempt.get('media_probes', [])
    aligned=stages.get('5.1_alignment',{}).get('result',{}).get('alignment')
    alignment=obs.load(aligned) if aligned else None
    adapter_configurations=sorted({r['basis']['configuration_sha256'] for r in alignment['segments']}) if alignment else None
    overlays=stages.get('5.11_5.12_overlays',{}).get('result',{})
    title_plan=obs.load(overlays['plan']['path']) if overlays.get('plan') else None
    status = state['status']
    ready = status == 'pre-render-ready' and stages.get('pre_render_index', {}).get('status') == 'passed'
    delivered = status == 'delivered' and stages.get('6.3_acceptance', {}).get('status') == 'passed'
    row={'schema':1,'case':case,'label':label,'captured_at':time.time(),
         'code_signature':signature,'code_signatures_observed':signatures,'run_version_metadata_complete':signature is not None,
         'conditions':{'handoff_id':current['handoff_id'],'source_sha256':obs.digest(current['segments']),
             'reference_sha256':ground['sha256'] if ground else None,'scenario':fixed['scenario'],'cache_policy':cache,
             'model_label':model,'machine_label':machine,'platform':runtime.get('platform'),'processor':runtime.get('processor'),
             'logical_cpu_count':runtime.get('logical_cpu_count'),'python':runtime.get('python'),'ffmpeg':runtime.get('ffmpeg'),
             'adapter_configurations':adapter_configurations,'scene_workers':state.get('scene_workers'),
             'resource_limits':state.get('resource_limits'),
             'scene_workers_observed':sorted({a['scene_scheduling']['workers'] for a in
                 stages.get('5.2_scene_scan',{}).get('attempts',[]) if 'scene_scheduling' in a}),
             'title_profile':title_plan.get('profile_version') if title_plan else None,
             'font_sha256':sorted(r['sha256'] for r in overlays.get('files',[]) if Path(r['path']).suffix.lower() in ('.ttf','.otf','.ttc'))},
         'observed_cache_hits':sum(s['cache_hits'] for s in perf['stage_metrics']),
         'observed_token_usage':dict(tokens) if tokens else None,
         'all_batch_observed_tokens_complete':bool(perf['agent_batches'] and all(b['token_coverage_complete'] for b in perf['agent_batches'])),
         'state_status':status,'machine_quality_pass':ready or delivered,
         'frame_count':current['frames'],'quality_reference_result':quality,
         'preflight':{'status':preflight_attempt.get('status'),
                      'grid':preflight.get('result', {}).get('media_grid'),
                      'seconds':preflight_attempt.get('seconds'), 'cache_hits':sum(p['cache_hit'] for p in probes),
                      'media_checked':len(probes), 'decode_calls':sum(
                          event.get('probe') == 'video-frames' for event in preflight_attempt.get('subprocess_attempts', [])),
                      'workers':last_invocation.get('probe_workers')},
         'metrics':{k:perf[k] for k in ('measured_wall_seconds','runner_busy_union_seconds','agent_batch_union_seconds',
                   'unattributed_wall_seconds','work_items_unique','work_items_requested_again')},
         'stage_metrics':perf['stage_metrics'],'agent_batches':perf['agent_batches'],
         'notes':'Frozen handoff and original assembled-return coordinates; missing human truth remains unmeasured.'}
    require(not output.exists(),'Benchmark captures are immutable')
    obs.atomic(output,row)
    return row


def compare(baseline, candidate):
    if baseline['state_status'] != 'checked' or candidate['state_status'] != 'checked':
        return compare_delivery(baseline, candidate)
    a, b = baseline.get('preflight', {}), candidate.get('preflight', {})
    keys = (baseline['conditions'].keys() | candidate['conditions'].keys()) - {'cache_policy'}
    differences = {key: [baseline['conditions'].get(key), candidate['conditions'].get(key)]
                   for key in sorted(keys) if baseline['conditions'].get(key) != candidate['conditions'].get(key)}
    if a.get('workers') != b.get('workers'):
        differences['probe_workers'] = [a.get('workers'), b.get('workers')]
    same_grid = bool(a.get('grid')) and a['grid'] == b.get('grid')
    cold_to_warm = (baseline['conditions']['cache_policy'], candidate['conditions']['cache_policy']) == ('cold', 'warm')
    observed = bool(a.get('media_checked')) and a.get('media_checked') == b.get('media_checked')
    cache_verified = (observed and a['decode_calls'] == a['media_checked'] and a['cache_hits'] == 0
                      and b['cache_hits'] == b['media_checked'] and b['decode_calls'] == 0)
    comparable = baseline['case'] == candidate['case'] and not differences
    valid = (comparable and same_grid and cold_to_warm and cache_verified
             and a['status'] == b['status'] == 'passed' and a.get('workers') is not None
             and baseline.get('code_signature') is not None
             and baseline['code_signature'] == candidate.get('code_signature'))
    return {'scope':'preflight','comparable_conditions':comparable,'condition_differences':differences,
            'same_media_grid':same_grid,'observed_cold_to_warm_cache':cache_verified,
            'performance_comparison_valid':valid,
            'preflight_seconds_new_minus_old':round(b['seconds']-a['seconds'],3) if valid else None}


def main():
    p=ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='action',required=True)
    a=sub.add_parser('register')
    a.add_argument('--suite',type=Path,required=True); a.add_argument('--case',required=True)
    a.add_argument('--handoff',type=Path,required=True); a.add_argument('--scenario',required=True)
    a.add_argument('--reference',type=Path)
    a=sub.add_parser('capture')
    a.add_argument('--suite',type=Path,required=True); a.add_argument('--case',required=True)
    a.add_argument('--run',type=Path,required=True); a.add_argument('--label',required=True)
    a.add_argument('--cache',choices=('cold','warm'),required=True); a.add_argument('--model',required=True)
    a.add_argument('--machine',required=True); a.add_argument('--output',type=Path,required=True)
    a=sub.add_parser('compare')
    a.add_argument('--baseline',type=Path,required=True); a.add_argument('--candidate',type=Path,required=True)
    a.add_argument('--output',type=Path)
    args=p.parse_args()
    if args.action=='register':
        result=register(args.suite,args.case,args.handoff,args.scenario,args.reference)
    elif args.action=='capture':
        result=capture(args.suite,args.case,args.run,args.label,args.cache,args.model,args.machine,args.output)
    else:
        result=compare(obs.load(args.baseline),obs.load(args.candidate))
        if args.output:
            obs.atomic(args.output,result)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
