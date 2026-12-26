"""Targeted original-audio reuse with synthetic receipts; no codecs, SDK or API."""
import argparse
import copy
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import unittest
from unittest.mock import patch

from course_plan import sha
from course_workflow import decision_pending,profile,run_stage,write
from speech_evidence import ingest_reviews,prepare_windows,register_review
import test_evidence_preparation as fixtures
import test_rc16_regressions as contracts


class TargetedEvidenceReuseTests(unittest.TestCase):
    setUp=fixtures.EvidencePreparationTests.setUp
    prepare=fixtures.EvidencePreparationTests.prepare
    packet_result=contracts.EvidenceContracts.packet_result

    def stage(self,name):
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}), \
             patch('speech_evidence.ffmpeg',side_effect=AssertionError('offline: no extraction')), \
             redirect_stdout(io.StringIO()):
            run_stage(argparse.Namespace(stage=name,run=self.root,course=self.course))

    def declared_result(self,*,span=None):
        args=self.packet_result()
        if span is not None:
            record=json.loads(args.result.read_text());record['source_frames']=span
            write(args.result,record)
        receipt=register_review(self.course,json.loads(args.windows.read_text()),args.result,args.output)
        bundle=copy.deepcopy(self.bundle)
        # A declared actual result replaces an unregistered reference, not an action.
        bundle['findings'][0]['parts'][0]['audio_ref']='not-registered-yet'
        bundle['local_review_results']=[receipt['local_review_result']]
        write(self.root/'evidence-windows.json',json.loads(args.windows.read_text()))
        write(self.root/'01.sdk.json',self.baseline)
        return args,bundle,receipt

    def test_index_partition_hash_change_does_not_discard_valid_source_proof(self):
        self.bundle['index_sha256']='old-partition-hash'
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('do not decode verified ranges')):
            result=self.prepare([self.bundle])
        self.assertEqual(result['requests'],[])
        self.assertEqual([r['source_frames'] for r in result['reused']],[[100,150],[200,250]])

    def test_conflict_invalidates_only_intersection_of_verified_ranges(self):
        self.index['candidates']=[{'id':'wide','source_frames':[100,300],'reasons':['speaker_change']}]
        rows=[{'source_frames':[100,300],'outcome':'non_repeat','verified_speaker':'lecturer','timeline_frames':[80,280]},
              {'source_frames':[175,225],'outcome':'non_repeat','verified_speaker':'interpreter','timeline_frames':[155,205]}]
        with patch('interpretation_review.reusable_findings',return_value=rows):
            result=self.prepare([{}],materialize=False)
        self.assertEqual([r['source_frames'] for r in result['requests']],[[175,225]])
        self.assertEqual([r['source_frames'] for r in result['reused']],[[100,175],[225,300]])
        self.assertEqual([r['timeline_frames'] for r in result['reused']],[[80,155],[205,280]])
        self.assertIn('evidence_conflict',result['requests'][0]['reasons'])

    def test_preparation_uses_real_lead_and_separates_context_from_review(self):
        self.index['candidates'][0]['reasons']=['picture_speaker_change']
        self.index['candidates'][1]['review_reasons']=['necessary_cut_boundary']
        result=self.prepare(materialize=False)
        self.assertEqual(result['requests'][0]['reasons'],['picture_speaker_change'])
        self.assertEqual(result['requests'][1]['reasons'],['necessary_cut_boundary'])
        self.assertEqual(result['windows'][0]['source_frames'],[75,275])
        self.assertEqual(result['windows'][0]['review_source_ranges'],[[100,150],[200,250]])
        self.assertEqual(result['windows'][0]['context_only_ranges'],[[75,100],[150,200],[250,275]])
        self.assertNotIn('speaker_unclear',result['windows'][0]['reasons'])
        self.assertNotIn('subtitle_audio_mismatch',result['windows'][0]['reasons'])

    def test_registered_receipt_returns_copyable_declaration_without_approving_action(self):
        args,bundle,receipt=self.declared_result()
        self.assertEqual(receipt['local_review_result'],{
            'path':str(args.result.resolve()),'sha256':sha(args.result),'source_frames':[100,150]})
        before=copy.deepcopy(bundle['turns'])
        adopted,pending=ingest_reviews(self.course,self.root,bundle,self.root/'evidence-windows.json')
        self.assertEqual(pending,[]);self.assertEqual(adopted['turns'],before)
        self.assertEqual(adopted['findings'][0]['parts'][0]['outcome'],'non_repeat')
        self.assertNotEqual(adopted['findings'][0]['parts'][0]['audio_ref'],'not-registered-yet')

    def test_initial_preparation_ingests_declared_result_before_extracting(self):
        args,bundle,_=self.declared_result()
        write(self.root/'reviews/decisions.json',bundle)
        original=args.result.read_bytes()
        self.stage('interpretation_evidence')
        packet=json.loads((self.root/'evidence-windows.json').read_text())
        self.assertEqual(packet['requests'],[]);self.assertEqual(packet['windows'],[])
        self.assertEqual(len(packet['reused']),2)
        self.assertEqual(args.result.read_bytes(),original)

    def test_failed_declared_result_only_reopens_its_range_even_with_old_scope(self):
        args,bundle,_=self.declared_result()
        args.result.write_text('{}')
        write(self.root/'scope.json',self.bundle)
        write(self.root/'reviews/decisions.json',bundle)
        # Run the real preparation logic without materializing its expected local repair.
        from speech_evidence import prepare_windows
        def offline(*a,**kw):
            return prepare_windows(*a,**{**kw,'materialize':False,'with_picture':False})
        with patch('speech_evidence.prepare_windows',side_effect=offline):self.stage('interpretation_evidence')
        packet=json.loads((self.root/'evidence-windows.json').read_text())
        self.assertEqual([r['source_frames'] for r in packet['requests']],[[100,150]])
        self.assertEqual([r['source_frames'] for r in packet['reused']],[[200,250]])
        self.assertEqual(packet['local_review_pending'][0]['source_frames'],[100,150])
        self.assertIn('local_result_pending',packet['requests'][0]['reasons'])

    def test_residual_preparation_consumes_only_explicit_local_declaration(self):
        _,bundle,_=self.declared_result()
        from test_edit_finish import evidence
        self.index['policy']='residual-interpretation-v1'
        self.index['candidate_fingerprint']='02-current'
        bundle['candidate_fingerprint']='02-current'
        for i,candidate in enumerate(self.index['candidates']):
            candidate['timeline_frames']=candidate['source_frames']
            speaker='lecturer' if i==0 else 'interpreter'
            evidence(bundle,self.root,'voice'+str(i),'same_course_voice_scores',{
                'course_sha256':sha(self.course),'model':'synthetic-voice-model',
                'references':{'lecturer':[[0,20]],'interpreter':[[950,1000]]},
                'voice_matches':[{'start':candidate['source_frames'][0],'end':candidate['source_frames'][1],
                                  'scores':[[speaker,.99]]}]})
            evidence(bundle,self.root,'role'+str(i),'role_match_review',{
                'confirmed':True,'evidence_ref':'synthetic local role match',
                'reviewed_range':candidate['source_frames'],'actual_speaker':speaker,
                'voice_evidence_ref':'voice'+str(i)})
            bundle['findings'][i]['parts'][0]['role_ref']='role'+str(i)
        bundle.pop('turns')
        write(self.root/'residual-candidates.json',self.index)
        bundle['index_sha256']=sha(self.root/'residual-candidates.json')
        write(self.root/'reviews/residual.json',bundle)
        self.stage('residual_evidence')
        packet=json.loads((self.root/'residual-evidence-windows.json').read_text())
        self.assertEqual(packet['requests'],[]);self.assertEqual(len(packet['reused']),2)
        cfg={s['id']:s for s in profile(self.course,'present')['stages']}
        for field in ('optional_inputs','optional_evidence_inputs'):
            self.assertIn('{run}/reviews/residual.json',cfg['residual_evidence'][field])
        # Source listening from the previous 02 cannot approve a newly made join.
        changed=copy.deepcopy(self.index);changed['candidate_fingerprint']='02-next'
        changed['candidates'][1]['reasons']=['edit_join']
        write(self.root/'residual-candidates.json',changed)
        def offline(*a,**kw):return prepare_windows(*a,**{**kw,'materialize':False,'with_picture':False})
        with patch('speech_evidence.prepare_windows',side_effect=offline):self.stage('residual_evidence')
        packet=json.loads((self.root/'residual-evidence-windows.json').read_text())
        self.assertEqual([r['source_frames'] for r in packet['requests']],[[200,250]])
        self.assertEqual([r['source_frames'] for r in packet['reused']],[[100,150]])
        write(self.root/'residual-candidates.json',self.index)
        # A changed same-course role proof reopens only its own retained source range.
        Path(bundle['evidence_files']['role1']['path']).write_text('{}')
        with patch('speech_evidence.prepare_windows',side_effect=offline):self.stage('residual_evidence')
        packet=json.loads((self.root/'residual-evidence-windows.json').read_text())
        self.assertEqual([r['source_frames'] for r in packet['requests']],[[200,250]])
        self.assertEqual([r['source_frames'] for r in packet['reused']],[[100,150]])

    def test_registered_input_history_survives_two_preparations_and_reingestion(self):
        _,bundle,_=self.declared_result()
        write(self.root/'reviews/decisions.json',bundle)
        for _ in range(2):
            self.stage('interpretation_evidence')
            packet=json.loads((self.root/'evidence-windows.json').read_text())
            self.assertEqual(packet['windows'],[])
            self.assertEqual(packet['registered_review_windows'][0]['course_sha256'],sha(self.course))
            self.assertEqual(packet['registered_review_windows'][0]['baseline_fingerprint'],'01-fixture')
            adopted,pending=ingest_reviews(self.course,self.root,bundle,self.root/'evidence-windows.json')
            self.assertEqual(pending,[])
            self.assertNotEqual(adopted['findings'][0]['parts'][0]['audio_ref'],'not-registered-yet')

    def test_history_keeps_original_binding_and_never_launders_old_inputs(self):
        args,bundle,_=self.declared_result()
        adopted,pending=ingest_reviews(self.course,self.root,bundle,self.root/'evidence-windows.json')
        self.assertEqual(pending,[])
        history=adopted['registered_review_windows']
        for changes in ({'baseline_fingerprint':'other-baseline'}, {'course_sha256':'other-course'},
                        {'baseline_fingerprint':None,'course_sha256':None}):
            altered=copy.deepcopy(adopted)
            altered['registered_review_windows']=[{**row,**changes} for row in history]
            prepared=self.prepare([altered],materialize=False)
            self.assertEqual(prepared['registered_review_windows'],[])
            packet={'course_sha256':sha(self.course),'baseline_fingerprint':'01-fixture','windows':[],
                    'registered_review_windows':altered['registered_review_windows']}
            with self.assertRaisesRegex(ValueError,'本轮准备'):
                register_review(self.course,packet,args.result,self.root/'rejected')
        other=copy.deepcopy(adopted);other['baseline_fingerprint']='other-baseline'
        self.assertEqual(self.prepare([other],materialize=False)['registered_review_windows'],[])

    def test_registered_history_does_not_hide_changed_result_audio_or_picture(self):
        args,bundle,receipt=self.declared_result()
        packet=json.loads(args.windows.read_text());record=json.loads(args.result.read_text())
        image=self.root/'picture.jpg';image.write_bytes(b'synthetic original image')
        descriptor={'path':str(image),'sha256':sha(image),'frame':100}
        packet['windows'][0]['picture']=[descriptor]
        record['picture']=[descriptor];record['result']['picture_observed']=True
        write(args.result,record);write(self.root/'evidence-windows.json',packet)
        bundle['local_review_results']=[{**receipt['local_review_result'],'sha256':sha(args.result)}]
        write(self.root/'reviews/decisions.json',bundle);self.stage('interpretation_evidence')
        from course_runner import Runner
        runner=Runner(self.course,{'workflow':'rough-cut'},self.root,offline=True)
        runner.load_state();runner.binding={}
        step={'id':'interpretation_evidence','argv':['{python}','-c','pass'],
              'optional_evidence_inputs':['{run}/reviews/decisions.json']}
        for path in (args.result,Path(record['audio']['path']),image):
            original=path.read_bytes();key=runner.key(step);path.write_bytes(original+b' changed')
            self.assertNotEqual(runner.key(step),key)
            _,pending=ingest_reviews(self.course,self.root,bundle,self.root/'evidence-windows.json')
            self.assertEqual(pending[0]['source_frames'],[100,150]);path.write_bytes(original)

    def test_prepared_history_reaches_actual_compiler_and_repeat_resume(self):
        import test_course_workflow as workflow_fixtures
        import course_workflow as workflow
        case=workflow_fixtures.CourseWorkflowTests('test_fade_bound_to_real_caption_compiler_and_independent_readback')
        case.setUp();self.addCleanup(case.doCleanups)
        original=workflow.compile_decisions
        def production(course,run,no_interpretation):
            review=json.loads((run/'reviews/decisions.json').read_text())
            before=json.loads((run/'01.sdk.json').read_text())
            audio=run/'prepared-original.wav';audio.write_bytes(b'synthetic original audio')
            ref={'source_frames':[25,40],'path':str(audio),'sha256':sha(audio)}
            packet={'course_sha256':sha(course),'baseline_fingerprint':review['baseline_fingerprint'],
                    'windows':[{'source_frames':[25,40],'audio':ref}]}
            result=run/'local-result.json'
            write(result,{'source_frames':[25,40],'audio':ref,'method':'joint_machine_review',
                'result':{'audio_observed':True,'boundary_certain':True,'actual_speaker':'lecturer',
                    'repeat_interpretation':False,'independent_content':True,'evidence_ref':'actual fixture original audio'}})
            receipt=register_review(course,packet,result,run/'proofs')
            review['local_review_results']=[receipt['local_review_result']]
            review['findings']=[{'id':'local:25:40','parts':[{'source_frames':[25,40],'outcome':'non_repeat',
                'reason':'fixture independent original content','audio_ref':'unregistered'}]}]
            index={'course_sha256':sha(course),'candidates':[{'id':'local:25:40','source_frames':[25,40],
                'reasons':['independent_speech_hint']} ]}
            write(run/'reviews/decisions.json',review);write(run/'evidence-windows.json',packet)
            for _ in range(2):
                adopted,pending=ingest_reviews(course,run,review,run/'evidence-windows.json')
                self.assertEqual(pending,[])
                prepared=prepare_windows(course,run,index,before,self.context,[adopted],materialize=False)
                self.assertEqual(prepared['windows'],[]);write(run/'evidence-windows.json',prepared)
                original(course,run,no_interpretation,require_languages=True)
                scope=json.loads((run/'scope.json').read_text())
                self.assertIn(scope['findings'][0]['parts'][0]['audio_ref'],scope['evidence_files'])
        with patch.object(workflow_fixtures,'compile_decisions',side_effect=production), \
             patch('resolve_course.sdk_manager',side_effect=AssertionError('offline: no SDK')), \
             patch('speech_evidence.ffmpeg',side_effect=AssertionError('offline: no extraction')):
            case.test_fade_bound_to_real_caption_compiler_and_independent_readback()

    def test_decision_pending_reuses_current_review_instead_of_repreparing_it(self):
        before={**self.baseline,'end':1000}
        pending=[{'source_frames':[100,150],'kind':'candidate_evidence','reason':'other gate still pending'}]
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}), \
             patch('speech_evidence.ffmpeg',side_effect=AssertionError('already heard')):
            with self.assertRaises(SystemExit) as exit_code:
                decision_pending(self.course,self.root,before,pending,self.bundle)
        self.assertEqual(exit_code.exception.code,76)
        packet=json.loads((self.root/'decision-evidence-windows.json').read_text())
        self.assertEqual(packet['requests'],[]);self.assertEqual(packet['windows'],[])
        self.assertEqual(packet['reused'][0]['source_frames'],[100,150])


if __name__=='__main__':unittest.main()
