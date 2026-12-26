import json, os, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
import observability as obs
from performance_report import generate, interval_union, pair_hooks
from codex_trace import install_hooks, import_jsonl, import_antigravity_transcript
from benchmark import quality_metrics, compare, register, capture

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.run=self.base/'run';self.run.mkdir()
        self.env=patch.dict(os.environ,{'LV_OBSERVABILITY_REGISTRY':str(self.base/'registry'),'CODEX_THREAD_ID':''},clear=False);self.env.start();self.addCleanup(self.env.stop)
        self.report=self.run/'interpretation-candidates.json';obs.atomic(self.report,{'candidates':[{'id':'c1','source_frames':[0,25]},{'id':'c2','source_frames':[30,50]}]})
        self.out=self.run/'reviews/decisions.json'
        self.req={'stage':'decisions','outputs_needed_from_agent':[str(self.out)],'frame_locations':[{'report':str(self.report),'field':'candidates','coordinates':'source-frames','count':2}]}
        obs.atomic(self.run/'state.json',{'received_at_epoch':100,'stages':{},'invocations':[],'status':'needs-agent'})
    def register(self):return obs.register_request(self.run,self.req,'inv1','needs-agent')
    def test_request_items_stable_and_submission(self):
        a=self.register();b=self.register();self.assertNotEqual(a['observability']['request_id'],b['observability']['request_id'])
        r1=obs.load(a['observability']['items_path']);r2=obs.load(b['observability']['items_path']);self.assertEqual(r1['items'],r2['items']);self.assertEqual(len(r1['items']),2)
        obs.atomic(self.out,{'turns':[]});obs.observe_resume(self.run,[a],'inv2');ev=obs.events(self.run)[-1];self.assertEqual(ev['changed_outputs'],1);self.assertEqual(ev['missing_outputs'],0)
    def test_gap_items(self):
        p=self.run/'01.sdk.json';obs.atomic(p,{'end':100,'tracks':{'subtitle':[{'start':20,'end':40},{'start':35,'end':60}]}})
        req={'stage':'decisions','frame_locations':[{'report':str(p),'field':'subtitle_gaps','coordinates':'source-frames'}]}
        self.assertEqual([x['range'] for x in obs.request_items(self.run,req)],[[0,20],[60,100]])
    def test_batch_and_hooks(self):
        a=self.register();rid=a['observability']['request_id'];items=obs.load(a['observability']['items_path'])['items'];b=obs.agent_begin(self.run,rid,[items[0]['item_id']],session='s1');bid=b['batch_id']
        for hook in ('PreModelRequest','PostModelRequest','PreToolUse','PostToolUse'):
            obs.hook({'hook_event_name':hook,'session_id':'s1','turn_id':'t','model':'test-model','tool_use_id':'tool1','tool_input':{'command':'PRIVATE_COMMAND'},'tool_response':'PRIVATE_RESPONSE','token_usage':{'input_tokens':12,'output_tokens':3,'unsafe':'secret'},'status':'completed'})
        obs.hook({'hook_event_name':'PostModelRequest','session_id':'unrelated','token_usage':{'input_tokens':999}})
        obs.agent_end(self.run,bid,'submitted');obs.hook({'hook_event_name':'PostModelRequest','session_id':'s1','token_usage':{'input_tokens':999}})
        generate(self.run);r=obs.load(self.run/'observability/performance.json');self.assertEqual(r['agent_batches'][0]['token_usage'],{'input_tokens':12,'output_tokens':3});self.assertEqual(r['agent_batches'][0]['model_timing']['paired_count'],1)
        raw=(self.run/'observability/trace.jsonl').read_text();self.assertNotIn('PRIVATE_COMMAND',raw);self.assertNotIn('PRIVATE_RESPONSE',raw);self.assertNotIn('unsafe',raw)
    def test_hook_bind_nonce_and_interrupt(self):
        a=self.register();b=obs.agent_begin(self.run,a['observability']['request_id']);bid=b['batch_id']
        obs.hook({'hook_event_name':'PostToolUse','session_id':'new','tool_input':{'command':'python observability.py agent-begin'},'tool_response':b['bind_marker']})
        obs.hook({'hook_event_name':'PostModelRequest','session_id':'new','token_usage':{'input_tokens':5}})
        obs.hook({'hook_event_name':'Interrupt','session_id':'new'});self.assertEqual(obs.load(obs.batch_path(self.run,bid))['status'],'interrupted')
        old=len(obs.events(self.run));obs.hook({'hook_event_name':'PostModelRequest','session_id':'new','token_usage':{'input_tokens':500}});self.assertEqual(len(obs.events(self.run)),old)
    def test_unobserved_tokens_not_zero(self):
        a=self.register();b=obs.agent_begin(self.run,a['observability']['request_id']);obs.agent_end(self.run,b['batch_id'],'submitted');generate(self.run)
        x=obs.load(self.run/'observability/performance.json')['agent_batches'][0];self.assertIsNone(x['token_usage']);self.assertIsNone(x['model_requests_observed']);self.assertFalse(x['token_coverage_complete'])
    def test_import_no_double_count(self):
        a=self.register();b=obs.agent_begin(self.run,a['observability']['request_id']);obs.agent_end(self.run,b['batch_id'],'submitted');p=self.base/'trace.jsonl';p.write_text(json.dumps({'type':'turn.completed','usage':{'input_tokens':4,'output_tokens':2}})+'\n',encoding='utf-8');import_jsonl(self.run,b['batch_id'],p);import_jsonl(self.run,b['batch_id'],p);generate(self.run);x=obs.load(self.run/'observability/performance.json')['agent_batches'][0];self.assertEqual(x['token_usage'],{'input_tokens':4,'output_tokens':2});self.assertEqual(x['token_source'],'explicit-codex-exec-turn-usage')
    def test_parallel_wall_and_validation(self):
        a=self.register();obs.observe_resume(self.run,[a],'i2');inv={'trace_id':'i2','status':'passed','start_epoch':105,'end_epoch':120,'machine_wall_seconds':15};state={'received_at_epoch':100,'invocations':[{'start_epoch':100,'end_epoch':110},inv],'stages':{'decisions':{'status':'passed','attempts':[{'invocation_id':'i2','status':'passed','start_epoch':105,'seconds':4,'process_seconds':2,'subprocess_attempts':[{'exit_code':0}]}]}},'status':'delivered'};obs.atomic(self.run/'state.json',state);obs.invocation_finished(self.run,state,inv);s=obs.load(self.run/'observability/performance.json');self.assertEqual(s['runner_busy_union_seconds'],20);self.assertEqual(s['measured_wall_seconds'],20);self.assertEqual(s['agent_requests'][0]['validation'],'passed');self.assertEqual(s['stage_metrics'][0]['process_seconds'],2);self.assertTrue((self.run/'observability/performance.html').is_file())
    def test_ambiguous_hook_pairing(self):
        rows=[{'hook':'PreModelRequest','epoch':1,'turn_id':'t'},{'hook':'PreModelRequest','epoch':2,'turn_id':'t'},{'hook':'PostModelRequest','epoch':3,'turn_id':'t'}];x=pair_hooks(rows,'PreModelRequest','PostModelRequest',('turn_id',));self.assertIsNone(x['paired_seconds']);self.assertEqual(x['unpaired_events'],3);self.assertEqual(interval_union([(0,5),(3,7),(10,12),(None,2)]),9)
    def test_hook_install_preserves_and_idempotent(self):
        p=self.base/'.codex/hooks.json';obs.atomic(p,{'hooks':{'Stop':[{'hooks':[{'type':'command','command':'existing'}]}]}});install_hooks(self.base);a=p.read_bytes();install_hooks(self.base);self.assertEqual(a,p.read_bytes());self.assertEqual(obs.load(p)['hooks']['Stop'][0]['hooks'][0]['command'],'existing')
    def test_invalid_hook_file_untouched(self):
        p=self.base/'.codex/hooks.json';p.parent.mkdir();p.write_text('INVALID');
        with self.assertRaises(ValueError):install_hooks(self.base)
        self.assertEqual(p.read_text(),'INVALID')
    def test_downstream_wait_and_cli(self):
        req=obs.task_open(self.run,'merge_judge','subtitle');self.assertTrue(req['request_id']);w=obs.wait_event(self.run,'begin','platform');obs.wait_event(self.run,'end',wait_id=w['wait_id']);self.assertEqual(obs.traced_cli(lambda:7,'media_engine.py',['export','--run',str(self.run)]),7)
        with self.assertRaises(RuntimeError):obs.traced_cli(lambda:(_ for _ in ()).throw(RuntimeError('hidden')),'media_engine.py',['export','--run',str(self.run)])
        generate(self.run);r=obs.load(self.run/'observability/performance.json');self.assertEqual([e['status'] for e in r['external_commands']],['passed','failed']);self.assertEqual(r['explicit_waits'][0]['status'],'ended');self.assertNotIn('hidden',(self.run/'observability/trace.jsonl').read_text())
    def test_benchmark_quality_compare(self):
        q=quality_metrics({'deleted':[[10,20],[30,40]]},[[12,20],[28,36]],50);self.assertEqual(q['false_deleted_frames'],2);self.assertEqual(q['missed_deleted_frames'],6)
        a={'case':'c','run_version_metadata_complete':True,'conditions':{'source_sha256':'s','cache_policy':'cold'},'machine_quality_pass':True,'state_status':'delivered','metrics':{'wall':10},'quality_reference_result':q};b={**a,'metrics':{'wall':8}};r=compare(a,b);self.assertTrue(r['performance_comparison_valid']);self.assertEqual(r['deltas_new_minus_old']['wall'],-2);self.assertFalse(compare(a,{**b,'conditions':{'source_sha256':'s','cache_policy':'warm'}})['comparable_conditions']);self.assertIsNone(compare(a,{**b,'quality_reference_result':None})['cut_quality_no_regression'])
    def test_benchmark_freeze(self):
        src=self.base/'source';srt=self.base/'srt';src.write_text('video');srt.write_text('caption');suite=self.base/'suite.json';register(suite,'a',src,srt,'present');src.write_text('changed');
        with self.assertRaises(ValueError):register(suite,'a',src,srt,'present')
    def test_benchmark_capture_binds_actual_inputs_and_runtime_version(self):
        src=self.base/'source';srt=self.base/'srt';src.write_text('video');srt.write_text('caption')
        course=self.base/'course.json';obs.atomic(course,{'source':{'path':str(src),'frames':100},'srt':str(srt)})
        reference=self.base/'reference.json';obs.atomic(reference,{'source_sha256':obs.sha(src),'subtitle_sha256':obs.sha(srt),'human_verified':True,'deleted':[[10,20]]})
        suite=self.base/'suite.json';register(suite,'a',src,srt,'present',reference)
        obs.atomic(self.run/'state.json',{'course_path':str(course),'binding':{'source_sha256':obs.sha(src),'subtitle_sha256':obs.sha(srt)},'received_at_epoch':10,'invocations':[{'start_epoch':10,'end_epoch':20,'runtime_metadata':{'code_signature':'runtime-signature','version':'v1','platform':'actual'}}],'stages':{},'status':'delivered','final_pass':True})
        obs.atomic(self.run/'finish-report.json',{'final_pass':True});obs.atomic(self.run/'edit.json',{'deleted':[[12,20]]})
        x=capture(suite,'a',self.run,course,'label','cold','model','machine',self.base/'result.json')
        self.assertEqual(x['code_signature'],'runtime-signature');self.assertEqual(x['quality_reference_result']['missed_deleted_frames'],2);self.assertTrue(x['run_version_metadata_complete'])
        src.write_text('changed')
        with self.assertRaises(ValueError):capture(suite,'a',self.run,course,'label','cold','model','machine',self.base/'bad.json')
    def test_batch_item_validation(self):
        a=self.register();
        with self.assertRaises(ValueError):obs.agent_begin(self.run,a['observability']['request_id'],['fake'])
    def test_audio_capability_and_whole_clip_evidence_audit(self):
        course=self.base/'course.json';obs.atomic(course,{'source':{'frames':10000}})
        obs.atomic(self.run/'state.json',{'course_path':str(course),'received_at_epoch':100,'stages':{},'invocations':[],'status':'needs-agent'})
        pic_full=self.run/'evidence/pic-full.json';obs.atomic(pic_full,{'reviewed_range':[0,10000]})
        align_stub=self.run/'evidence/align-stub.json';obs.atomic(align_stub,{'reviewed_range':[0,10000],'subtitle_audio_matched':True})
        align_real=self.run/'evidence/align-real.json';obs.atomic(align_real,{'reviewed_range':[0,10000],'alignment_computed':True,'cue_alignments':[{'cue_id':'1','overlap_ratio':1.0}]})
        voice_all=self.run/'evidence/voice.json';obs.atomic(voice_all,{'reviewed_range':[0,10000]})
        local_aud=self.run/'evidence/aud-01.json';obs.atomic(local_aud,{'reviewed_range':[100,400]})
        obs.atomic(self.out,{'evidence_files':{
            'pic-full':{'kind':'continuous_picture_review','path':str(pic_full)},
            'align-stub':{'kind':'subtitle_audio_alignment','path':str(align_stub)},
            'align-real':{'kind':'subtitle_audio_alignment','path':str(align_real)},
            'voice-all':{'kind':'same_course_voice_scores','path':str(voice_all)},
            'aud-01':{'kind':'raw_audio_analysis','path':str(local_aud)}}})
        a=self.register();b=obs.agent_begin(self.run,a['observability']['request_id'],audio_capability='native_audio',model='gemini-4',prompt_version='decisions-v1')
        end=obs.agent_end(self.run,b['batch_id'],'submitted')
        self.assertEqual({w['ref'] for w in end['evidence_audit_warnings']},{'pic-full','align-stub'})
        generate(self.run);perf=obs.load(self.run/'observability/performance.json')
        self.assertEqual(perf['agent_batches'][0]['audio_capability'],'native_audio')
        self.assertEqual(len(perf['evidence_audit_warnings']),2)
    def test_antigravity_transcript_import_tokens_and_gap_breakdown(self):
        a=self.register();b=obs.agent_begin(self.run,a['observability']['request_id'],audio_capability='text_only')
        bid=b['batch_id'];rec=obs.load(obs.batch_path(self.run,bid))
        t0=rec['start_epoch']
        obs.emit(self.run,'external_command_begin',command_id='c1',script='media_engine.py',operation='evidence',batch_id=bid)
        obs.emit(self.run,'external_command_end',command_id='c1',script='media_engine.py',operation='evidence',batch_id=bid,status='passed',seconds=1.0)
        obs.agent_end(self.run,bid,'submitted')
        from datetime import datetime, timezone
        iso=lambda ep: datetime.fromtimestamp(ep,timezone.utc).isoformat().replace('+00:00','Z')
        tr=self.base/'transcript.jsonl'
        tr.write_text('\n'.join(json.dumps(x) for x in [
            {'type':'PLANNER_RESPONSE','created_at':iso(t0),'model':'gemini-pro','input_tokens':1000,'cache_read_tokens':600,'output_tokens':120,'tool_calls':[{'name':'read_file','args':{'Path':'/a/foo.py'}},{'name':'run_command','args':{'CommandLine':'python SECRET_PROMPT'}}]},
            {'type':'GENERIC','created_at':iso(t0+0.2)},
            {'type':'PLANNER_RESPONSE','created_at':iso(t0+0.3),'model':'gemini-pro','input_tokens':1500,'cache_read_tokens':1000,'output_tokens':80,'tool_calls':[{'name':'read_file','args':{'Path':'/a/clip.wav'}}]},
            {'type':'GENERIC','created_at':iso(t0+0.9)},
        ])+'\n',encoding='utf-8')
        imp=import_antigravity_transcript(self.run,bid,tr)
        self.assertEqual(imp['planner_turns'],2);self.assertEqual(imp['read_file_counts'],{'py':1,'audio':1})
        self.assertEqual(imp['token_usage'],{'input_tokens':2500,'cache_read_tokens':1600,'output_tokens':200,'total_tokens':2700})
        self.assertEqual(imp['models'],['gemini-pro'])
        self.assertNotIn('SECRET_PROMPT',json.dumps(imp))
        generate(self.run);perf=obs.load(self.run/'observability/performance.json')
        self.assertEqual(perf['agent_batches'][0]['model_requests_observed'],2)
        self.assertEqual(perf['agent_batches'][0]['token_source'],'antigravity-transcript')
        self.assertEqual(perf['agent_batches'][0]['token_usage']['input_tokens'],2500)
        self.assertTrue(perf['agent_batches'][0]['token_coverage_complete'])
        self.assertIn('intake_prep_gap_seconds',perf['gap_breakdown'])
    def test_antigravity_partial_token_coverage_not_marked_complete(self):
        a=self.register();b=obs.agent_begin(self.run,a['observability']['request_id'],audio_capability='native_audio')
        bid=b['batch_id'];rec=obs.load(obs.batch_path(self.run,bid))
        t0=rec['start_epoch']
        obs.agent_end(self.run,bid,'submitted')
        from datetime import datetime, timezone
        iso=lambda ep: datetime.fromtimestamp(ep,timezone.utc).isoformat().replace('+00:00','Z')
        tr=self.base/'partial-transcript.jsonl'
        # Two PLANNER_RESPONSE entries (ending directly on PLANNER_RESPONSE with no trailing row); only 1 carries tokens!
        tr.write_text('\n'.join(json.dumps(x) for x in [
            {'type':'PLANNER_RESPONSE','created_at':iso(t0),'model':'gemini-pro','input_tokens':900,'output_tokens':100,'tool_calls':[{'name':'read_file','args':{'Path':'/a/foo.py'}}]},
            {'type':'PLANNER_RESPONSE','created_at':iso(t0+0.4),'model':'gemini-pro','tool_calls':[{'name':'read_file','args':{'Path':'/a/bar.wav'}}]},
        ])+'\n',encoding='utf-8')
        imp=import_antigravity_transcript(self.run,bid,tr)
        self.assertEqual(imp['planner_turns'],2)
        self.assertEqual(imp['timed_turns'],1)
        self.assertEqual(imp['token_observations'],1)
        self.assertEqual(imp['missing_token_responses'],1)
        self.assertFalse(imp['token_coverage_complete'])
        generate(self.run);perf=obs.load(self.run/'observability/performance.json')
        bm=perf['agent_batches'][0]
        self.assertEqual(bm['model_requests_observed'],2)
        self.assertEqual(bm['token_observations'],1)
        self.assertFalse(bm['token_coverage_complete'])
    def test_antigravity_failed_read_file_excluded_from_successful_reads(self):
        a=self.register();b=obs.agent_begin(self.run,a['observability']['request_id'],audio_capability='native_audio')
        bid=b['batch_id'];rec=obs.load(obs.batch_path(self.run,bid));t0=rec['start_epoch']
        obs.agent_end(self.run,bid,'submitted')
        from datetime import datetime, timezone
        iso=lambda ep: datetime.fromtimestamp(ep,timezone.utc).isoformat().replace('+00:00','Z')
        tr=self.base/'failed-read.jsonl'
        tr.write_text('\n'.join(json.dumps(x) for x in [
            {'type':'PLANNER_RESPONSE','created_at':iso(t0),'model':'flash','input_tokens':100,'output_tokens':20,
             'tool_calls':[{'name':'read_file','args':{'Path':'"/a/missing.wav"'}},{'name':'read_file','args':{'Path':'"/a/ok.wav"'}}]},
            {'type':'GENERIC','status':'ERROR','created_at':iso(t0+0.1),'content':'file does not exist'},
            {'type':'GENERIC','status':'DONE','created_at':iso(t0+0.2),'content':'Showing binary file of type audio/wav'},
        ])+'\n',encoding='utf-8')
        imp=import_antigravity_transcript(self.run,bid,tr)
        self.assertEqual(imp['read_file_counts'],{'audio':1})
        self.assertEqual(imp['failed_read_file_counts'],{'audio':1})
        self.assertEqual(imp['error_steps'],1)
    def test_external_work_input_tamper_guard_and_rc18_downstream_summary(self):
        rec=obs.receive_task(self.run);self.assertEqual(rec['task_id'],obs.task_id(self.run))
        inp=self.base/'input.json';inp.write_text('{"v":1}',encoding='utf-8')
        with obs.external_work(self.run,'shared-padding',script='delivery_plan.py',input_paths=[inp]):
            pass
        with self.assertRaisesRegex(ValueError,'changed during execution'):
            with obs.external_work(self.run,'merge-jobs-record',script='delivery_plan.py',input_paths=[inp]):
                inp.write_text('{"v":2}',encoding='utf-8')
        generate(self.run);perf=obs.load(self.run/'observability/performance.json')
        self.assertEqual(perf['task_id'],obs.task_id(self.run))
        self.assertEqual(perf['downstream_summary']['delivery_plan.py:shared-padding']['passed'],1)
        self.assertEqual(perf['downstream_summary']['delivery_plan.py:merge-jobs-record']['failed'],1)
        self.assertIn('多语种合并 / 分级补时 / 导出与交接',(self.run/'observability/performance.html').read_text(encoding='utf-8'))

    def test_t17_normalize_tokens_ext_spans_combined_and_plan_traced_cli(self):
        import subprocess, sys
        self.assertIsNone(obs.normalize_token_usage(None))
        self.assertIsNone(obs.normalize_token_usage({}))
        self.assertIsNone(obs.normalize_token_usage({'input_tokens': -5, 'output_tokens': 'bad', 'flag': True}))
        norm = obs.normalize_token_usage({'input_tokens': 100, 'cache_read_tokens': 50, 'output_tokens': 25, 'negative': -1})
        self.assertEqual(norm, {'input_tokens': 100, 'cache_read_tokens': 50, 'output_tokens': 25, 'total_tokens': 175})

        # ext_spans included in combined -> reduces unattributed_wall_seconds
        obs.atomic(self.run / 'state.json', {
            'received_at_epoch': 100.0,
            'invocations': [
                {'trace_id': 'i1', 'status': 'needs-agent', 'start_epoch': 100.0, 'end_epoch': 104.0},
                {'trace_id': 'i2', 'status': 'passed', 'start_epoch': 109.0, 'end_epoch': 110.0},
            ],
            'stages': {},
            'status': 'delivered',
        })
        obs.atomic(self.run / 'observability/events/ext1begin.json', {
            'schema': 1, 'event_id': 'ext1begin', 'epoch': 105.0, 'monotonic_ns': 1,
            'kind': 'external_command_begin', 'command_id': 'ext1', 'task_id': obs.task_id(self.run),
            'operation': 'finish', 'script': 'deterministic_compiler.py', 'segment': None, 'batch_id': None,
        })
        obs.atomic(self.run / 'observability/events/ext1end.json', {
            'schema': 1, 'event_id': 'ext1end', 'epoch': 108.0, 'monotonic_ns': 2,
            'kind': 'external_command_end', 'command_id': 'ext1', 'task_id': obs.task_id(self.run),
            'operation': 'finish', 'script': 'deterministic_compiler.py', 'segment': None, 'batch_id': None,
            'start_epoch': 105.0, 'inputs': [], 'status': 'passed', 'error_type': None, 'seconds': 3.0,
        })
        generate(self.run)
        perf = obs.load(self.run / 'observability/performance.json')
        self.assertAlmostEqual(perf['measured_wall_seconds'], 10.0, places=2)
        self.assertAlmostEqual(perf['runner_busy_union_seconds'], 5.0, places=2)
        self.assertAlmostEqual(perf['external_command_union_seconds'], 3.0, places=2)
        self.assertAlmostEqual(perf['unattributed_wall_seconds'], 2.0, places=2)

        # Subprocess test: subscription_runner.py record/verify --plan ... resolves run with empty LV_OBSERVABILITY_RUN and no CODEX_THREAD_ID
        sub_run = self.base / 'sub_run'
        sub_run.mkdir()
        obs.atomic(sub_run / 'state.json', {
            'received_at_epoch': 100.0,
            'invocations': [{'trace_id': 'i1', 'status': 'needs-agent', 'start_epoch': 100.0, 'end_epoch': 105.0}],
            'stages': {}, 'status': 'needs-agent',
        })
        media = sub_run / 'sample_01.wav'
        media.write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00')
        out_p = sub_run / 'obs-sample_01.json'
        plan_p = sub_run / 'evidence' / 'subscription-plan' / 'intake.json'
        import subscription_runner as sr
        with patch.object(sr, '_finalize_stage_if_complete', return_value=None):
            live = sr._capture_live_tasks('intake', probe_dir=sub_run)
        t0 = live[0]
        obs.atomic(plan_p, {
            'schema': 'subscription-plan-v1', 'status': 'prepared', 'stage': 'intake',
            'run': str(sub_run), 'probe_dir': str(sub_run), 'round': 0,
            'tasks': [{
                'task_id': t0['task_id'], 'version_key': t0['version_key'], 'schema_version': t0['schema_version'],
                'normalizer_version': t0['normalizer_version'], 'output_path': str(out_p),
                'validator_name': 'validate_intake_obs',
                'expected_media': [{'path': str(media.resolve()), 'sha256': obs.sha(media)}],
                'meta': t0.get('meta') or {},
            }],
        })
        res_p = self.base / 'res.json'
        obs.atomic(res_p, [{'task_id': t0['task_id'], 'payload': {
            'audio_observed': True,
            'speakers': [{'role': 'lecturer', 'language': 'zh', 'repeat_interpretation': False, 'summary': 'ok'}],
            'has_interpretation': False, 'summary': 'ok',
        }}])
        scripts_dir = Path(__file__).resolve().parent
        clean_env = {k: v for k, v in os.environ.items() if k not in ('LV_OBSERVABILITY_RUN', 'CODEX_THREAD_ID')}
        clean_env['LV_OBSERVABILITY_REGISTRY'] = str(self.base / 'registry-sub')
        p_ver = subprocess.run(
            [sys.executable, '-B', str(scripts_dir / 'subscription_runner.py'), 'verify', '--plan', str(plan_p)],
            env=clean_env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(p_ver.returncode, 1)  # missing obs initially
        p_ver_eq = subprocess.run(
            [sys.executable, '-B', str(scripts_dir / 'subscription_runner.py'), 'verify', f'--plan={plan_p}'],
            env=clean_env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(p_ver_eq.returncode, 1)
        p_rec = subprocess.run(
            [sys.executable, '-B', str(scripts_dir / 'subscription_runner.py'), 'record', '--plan', str(plan_p), '--input', str(res_p), '--no-finalize'],
            env=clean_env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(p_rec.returncode, 0, p_rec.stderr)
        evs = obs.events(sub_run)
        ext_cmds = [e for e in evs if e.get('kind') in ('external_command_begin', 'external_command_end') and e.get('script') == 'subscription_runner.py']
        self.assertEqual(sum(1 for e in ext_cmds if e.get('operation') == 'verify' and e.get('kind') == 'external_command_end'), 2, ext_cmds)
        self.assertTrue(any(e.get('operation') == 'record' and e.get('kind') == 'external_command_end' for e in ext_cmds), ext_cmds)


if __name__=='__main__':unittest.main()
