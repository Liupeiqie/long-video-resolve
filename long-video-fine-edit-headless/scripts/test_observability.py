import json, os, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
import observability as obs
from performance_report import generate, interval_union, pair_hooks, request_turnaround
from codex_trace import install_hooks, import_jsonl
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
    def test_program_time_excludes_pauses_and_counted_overlap(self):
        state=obs.load(self.run/'state.json')
        state['invocations']=[
            {'start_epoch':100,'active_start_epoch':103,'end_epoch':113},
            {'start_epoch':198,'active_start_epoch':200,'end_epoch':212}]
        state['stages']={'alignment':{'attempts':[{'resource_wait_span':[106,109]}]}}
        state['pre_render_ready']={'epoch':206}
        obs.atomic(self.run/'state.json',state)
        obs.emit(self.run,'external_command_end',start_epoch=101,epoch=105,operation='handoff')
        obs.emit(self.run,'external_command_end',start_epoch=220,epoch=240,operation='resolve-review')
        generate(self.run)
        report=obs.load(self.run/'observability/performance.json')
        self.assertEqual(report['program_seconds_to_pre_render'],15)
        self.assertEqual(report['program_seconds'],21)

    def test_whole_run_usage_supersedes_overlapping_batch_tokens(self):
        batch=obs.agent_begin(self.run,self.register()['observability']['request_id'],session='s')
        obs.hook({'hook_event_name':'PostModelRequest','session_id':'s','token_usage':{'input_tokens':12,'output_tokens':3}})
        obs.agent_end(self.run,batch['batch_id'],'submitted')
        trace=self.base/'whole.jsonl'
        trace.write_text(json.dumps({'type':'turn.completed','usage':
            {'input_tokens':50,'cached_input_tokens':20,'output_tokens':7,'reasoning_output_tokens':3}})+'\n',
            encoding='utf-8')
        import_jsonl(self.run,None,trace)
        import_jsonl(self.run,None,trace)
        generate(self.run)
        report=obs.load(self.run/'observability/performance.json')
        self.assertEqual(report['token_usage']['total_tokens'],57)
        self.assertEqual(report['token_usage']['counts']['cached_input_tokens'],20)
        self.assertEqual(report['token_usage']['coverage'],'selected-log-complete')

    def test_parallel_wall_and_validation(self):
        a=self.register();obs.observe_resume(self.run,[a],'i2');inv={'trace_id':'i2','status':'passed','start_epoch':105,'end_epoch':120,'machine_wall_seconds':15};state={'received_at_epoch':100,'invocations':[{'start_epoch':100,'end_epoch':110},inv],'stages':{'decisions':{'status':'passed','attempts':[{'invocation_id':'i2','status':'passed','start_epoch':105,'seconds':4,'process_seconds':2,'subprocess_attempts':[{'exit_code':0}]}]}},'status':'delivered'};obs.atomic(self.run/'state.json',state);obs.invocation_finished(self.run,state,inv);s=obs.load(self.run/'observability/performance.json');self.assertEqual(s['runner_busy_union_seconds'],20);self.assertEqual(s['measured_wall_seconds'],20);self.assertEqual(s['agent_requests'][0]['validation'],'passed');self.assertEqual(s['stage_metrics'][0]['process_seconds'],2);self.assertTrue((self.run/'observability/performance.html').is_file())
    def test_request_phase_timing_uses_submitted_items_and_observed_resume(self):
        request={'request_id':'r', 'created_epoch':100, 'items':[{'item_id':'1'},{'item_id':'2'}]}
        batches=[{'request_id':'r', 'start_epoch':a, 'end_epoch':b, 'item_ids':[item], 'status':status}
                 for a,b,item,status in [(102,111,'1','submitted'), (108,113,'2','blocked'),
                                         (114,118,'2','submitted'), (121,123,'2','submitted')]]
        resume={'runner_active_start_epoch':120}
        result=request_turnaround(request,batches,resume)
        self.assertEqual(result['open_to_claim_seconds'],2)
        self.assertEqual(result['agent_work_union_seconds'],15)
        self.assertEqual(result['all_items_submitted_epoch'],118)
        self.assertEqual(result['submit_to_resume_seconds'],2)
        self.assertIsNone(request_turnaround(request,batches[:2],resume)['submit_to_resume_seconds'])
        self.assertIsNone(request_turnaround(request,batches,{})['runner_resumed_epoch'])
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

if __name__=='__main__':unittest.main()
