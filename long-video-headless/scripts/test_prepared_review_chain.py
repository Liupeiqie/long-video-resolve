"""Default rough-cut chain with synthetic media; no network or live Resolve."""
import argparse
import copy
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave
from course_plan import sha
from course_workflow import profile,run_stage,compile_decisions,write
from course_runner import Runner,review_request
from speech_evidence import prepare_windows,prepare_pictures,ingest_reviews,register_review,audio_binding
from interpretation_review import local_audio_proof,reusable_findings,dispositions
import test_evidence_preparation as evidence_fixtures
import test_rc16_regressions as contract_fixtures


class PreparedChainTests(unittest.TestCase):
    setUp=evidence_fixtures.EvidencePreparationTests.setUp
    packet_result=contract_fixtures.EvidenceContracts.packet_result

    def fake_media(self,*args,timeout):
        out=Path(args[-1])
        if out.suffix=='.wav':
            with wave.open(str(out),'wb') as wav:
                wav.setnchannels(2);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b'\0\0\0\0'*16000)
        else:
            for i in range(args[args.index('-frames:v')+1]):
                Path(str(out).replace('%03d',f'{i:03d}')).write_bytes(b'\xff\xd8synthetic-jpeg-'+str(i).encode()+b'\xff\xd9')

    def test_default_profile_prepares_scene_then_audio_picture_for_decisions_and_residual(self):
        cfg=profile(self.course,'present',2);stages={s['id']:s for s in cfg['stages']}
        self.assertEqual(stages['audio_analysis']['binding_scope'],'source-audio')
        self.assertIn('scene_evidence',stages['scenes']['needs'])
        for name in ('scene_evidence','interpretation_evidence','residual_evidence'):self.assertTrue(stages[name]['prepared_media'])
        self.assertEqual(cfg['scene_process_budget'],4);self.assertEqual(cfg['workers'],2)
        self.assertEqual(stages['scene_scan']['argv'][stages['scene_scan']['argv'].index('--workers')+1],'2')

    def test_same_prepared_audio_and_picture_are_not_extracted_again(self):
        with patch('speech_evidence.ffmpeg',side_effect=self.fake_media) as decode:
            first=prepare_windows(self.course,self.root,self.index,self.baseline,self.context,with_picture=True)
        self.assertTrue(first['windows'][0]['audio']);self.assertTrue(first['windows'][0]['picture'])
        self.assertLessEqual(decode.call_count,4)
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('no repeat seek/decode')):
            again=prepare_windows(self.course,self.root,self.index,self.baseline,self.context,with_picture=True)
        self.assertEqual(first['windows'],again['windows'])
        self.assertEqual(again['picture_preparation']['extracted'],0)
        self.assertFalse(again['picture_preparation']['full_source_scan'])

    def test_neighboring_candidate_frames_share_seek_and_only_damaged_frame_is_repaired(self):
        with patch('speech_evidence.ffmpeg',side_effect=self.fake_media) as decode:
            rows,stats=prepare_pictures(self.manifest['source'],self.root,[10,11,12,10,90])
        self.assertEqual(decode.call_count,2);self.assertEqual(stats['extracted'],4)
        Path(rows[11]['path']).write_bytes(b'broken')
        with patch('speech_evidence.ffmpeg',side_effect=self.fake_media) as decode:
            fixed,stats=prepare_pictures(self.manifest['source'],self.root,[10,11,12,90])
        self.assertEqual(decode.call_count,1);self.assertEqual(stats['cache_hits'],3);self.assertEqual(stats['extracted'],1)
        self.assertEqual(fixed[10],rows[10])

    def test_frame_cache_is_shared_between_different_evidence_consumers(self):
        with patch('speech_evidence.ffmpeg',side_effect=self.fake_media):
            rows,_=prepare_pictures(self.manifest['source'],self.root,[25,26])
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('already scene cached')):
            reused,stats=prepare_pictures(self.manifest['source'],self.root,[26,25])
        self.assertEqual(rows,reused);self.assertEqual(stats['cache_hits'],2)

    def test_default_evidence_stage_really_adds_picture_and_reuses_it_on_resume(self):
        write(self.root/'01.sdk.json',self.baseline)
        args=argparse.Namespace(stage='interpretation_evidence',run=self.root,course=self.course)
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}),patch('speech_evidence.ffmpeg',side_effect=self.fake_media):run_stage(args)
        first=json.loads((self.root/'evidence-windows.json').read_text())
        self.assertTrue(first['windows'][0]['picture'])
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}),patch('speech_evidence.ffmpeg',side_effect=AssertionError('no repeat')):run_stage(args)
        self.assertEqual(json.loads((self.root/'evidence-windows.json').read_text())['windows'],first['windows'])

    def test_runner_request_points_agent_to_existing_media_and_registration(self):
        packet=self.root/'evidence-windows.json';write(packet,{'windows':[{'source_frames':[100,150],'audio':{'path':'prepared.wav'},'picture':[{'path':'prepared.jpg'}]}]})
        result=review_request(self.root,'decisions',[],[str(packet)])
        self.assertEqual(result['prepared_review']['packet'],str(packet))
        self.assertEqual(result['prepared_review']['result_field'],'local_review_results')
        row=result['frame_locations'][0]['preview'][0];self.assertIn('picture',row);self.assertIn('audio',row)
        self.assertFalse(result['terminal'])

    def test_pending_report_uses_its_own_prepared_packet_not_all_source_candidates(self):
        packet=self.root/'decision-evidence-windows.json';write(packet,{'windows':[]})
        report=self.root/'gap-pending.json';write(report,{'candidates':[{'source_frames':[100,150]}],'prepared_evidence':str(packet)})
        result=review_request(self.root,'decisions',[],[str(report)],report=report)
        self.assertEqual(result['prepared_review']['packet'],str(packet))
        self.assertEqual(result['frame_locations'][0]['count'],1)

    def test_prepared_media_tamper_cannot_be_stage_cache_hit(self):
        from test_course_runner import RunnerTests
        course,config=RunnerTests().fixture(self.root);job=Runner(course,config,self.root/'run',offline=True)
        media=self.root/'picture.jpg';media.write_bytes(b'original')
        output=self.root/'prepared.json';write(output,{'windows':[{'picture':[{'path':str(media),'sha256':sha(media)}]}]})
        step={'outputs':[str(output)],'prepared_media':True};previous={'outputs':job.outputs(step)}
        self.assertTrue(job.cached_outputs_match(step,previous))
        media.write_bytes(b'changed');self.assertFalse(job.cached_outputs_match(step,previous))

    def test_outer_runner_audio_key_ignores_subtitle_but_not_source_or_audio_policy(self):
        cfg=profile(self.course,'present');job=Runner(self.course,cfg,self.root/'run',offline=True);job.load_state()
        job.binding={'source':self.manifest['source'],'course_sha256':'old','subtitle_sha256':'old','python':'fixture','offline':True}
        step=next(s for s in cfg['stages'] if s['id']=='audio_analysis');first=job.key(step)
        job.binding.update(course_sha256='new',subtitle_sha256='new');self.manifest['srt']='new.srt';write(self.course,self.manifest)
        self.assertEqual(job.key(step),first)
        self.manifest['source']['identity']={'new':True};write(self.course,self.manifest)
        self.assertNotEqual(job.key(step),first)

    def test_nested_original_audio_changes_decision_cache_key(self):
        from test_course_runner import RunnerTests
        args=self.packet_result();refs=register_review(self.course,json.loads(args.windows.read_text()),args.result,args.output)
        bundle={**self.bundle,'evidence_files':refs['evidence_files']};write(self.root/'review.json',bundle)
        course,cfg=RunnerTests().fixture(self.root);job=Runner(course,cfg,self.root/'run',offline=True);job.load_state();job.binding={}
        step={'id':'decisions','argv':['{python}','-c','pass'],'evidence_inputs':[str(self.root/'review.json')]}
        first=job.key(step);(self.root/'original-window.wav').write_bytes(b'changed PCM')
        self.assertNotEqual(first,job.key(step))

    def test_producer_and_reuse_reject_incomplete_canonical_result_with_same_check(self):
        proof={**self.audio[0],'contract':'prepared-local-review-v1','audio_observed':False}
        with self.assertRaisesRegex(ValueError,'未完成'):local_audio_proof(proof,[100,150])
        from test_edit_finish import evidence
        evidence(self.bundle,self.root,'audio0','raw_audio_analysis',proof)
        rejected=[];reused=reusable_findings(self.index,self.bundle,'01-fixture',self.context,rejected=rejected)
        self.assertEqual(len(reused),1);self.assertIn('未完成',rejected[0]['reason'])

    def test_declared_results_are_ingested_without_editing_actions_or_other_ranges(self):
        args=self.packet_result();bundle=copy.deepcopy(self.bundle)
        bundle['local_review_results']=[{'path':str(args.result),'sha256':sha(args.result),'source_frames':[100,150]}]
        prepared=self.root/'evidence-windows.json';prepared.write_bytes(args.windows.read_bytes())
        adopted,pending=ingest_reviews(self.course,self.root,bundle,prepared)
        self.assertFalse(pending);self.assertEqual(adopted['turns'],bundle['turns'])
        self.assertEqual(adopted['findings'][1],bundle['findings'][1])
        self.assertNotEqual(adopted['findings'][0]['parts'][0]['audio_ref'],'audio0')
        self.assertEqual(len(reusable_findings(self.index,adopted,'01-fixture',self.context)),2)
        self.assertEqual(bundle['findings'][0]['parts'][0]['audio_ref'],'audio0')

    def test_prepared_picture_must_be_consumed_and_does_not_imply_continuous_picture_approval(self):
        args=self.packet_result();packet=json.loads(args.windows.read_text());record=json.loads(args.result.read_text())
        image=self.root/'frame.jpg';image.write_bytes(b'synthetic picture')
        picture=[{'frame':100,'path':str(image),'sha256':sha(image)}];packet['windows'][0]['picture']=picture
        with self.assertRaisesRegex(ValueError,'未引用'):register_review(self.course,packet,args.result,args.output)
        record['picture']=picture;record['result']['picture_observed']=True;write(args.result,record)
        refs=register_review(self.course,packet,args.result,args.output)
        self.assertEqual({r['kind'] for r in refs['evidence_files'].values()},{'raw_audio_analysis','semantic_review'})
        adopted={**self.bundle,'evidence_files':{**self.bundle['evidence_files'],**refs['evidence_files']}}
        adopted['findings']=copy.deepcopy(self.bundle['findings']);adopted['findings'][0]['parts'][0].update(audio_ref=refs['audio_ref'],semantic_ref=refs['semantic_ref'])
        image.write_bytes(b'changed');rejected=[]
        self.assertEqual(len(reusable_findings(self.index,adopted,'01-fixture',self.context,rejected=rejected)),1)

    def test_aggregate_reports_language_role_audio_and_onset_in_one_call_before_sdk(self):
        manifest=copy.deepcopy(self.manifest);manifest.pop('source_languages');write(self.course,manifest)
        bundle=copy.deepcopy(self.bundle);bundle['turns']=[{'start':0,'end':200,'action':'delete','role_precision':'coarse'},
            {'start':200,'end':1000,'action':'keep','actual_speakers':['lecturer'],'speaker':'lecturer','role_precision':'coarse'}]
        bundle['local_boundary_reviews']=[{'evidence_ref':'missing-a','source_frames':[100,120]},
                                          {'evidence_ref':'missing-b','source_frames':[300,320]}]
        self.audio[0].pop('method')
        from test_edit_finish import evidence
        evidence(bundle,self.root,'audio0','raw_audio_analysis',self.audio[0])
        write(self.root/'reviews/decisions.json',bundle)
        before={**self.baseline,'end':1000,'settings':{'timelineFrameRate':'25'},'tracks':{'subtitle':[{'start':0,'end':1000}]}}
        write(self.root/'01.sdk.json',before)
        with patch('course_workflow.check_source',return_value=[]),patch('resolve_course.sdk',side_effect=AssertionError('no SDK')),patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}):
            with self.assertRaises(SystemExit) as stop:compile_decisions(self.course,self.root,False,require_languages=True)
        self.assertEqual(stop.exception.code,76);pending=json.loads((self.root/'gap-pending.json').read_text())
        kinds={r.get('kind') for r in pending['candidates']}
        self.assertTrue({'source_language','local_audio','actual_onset','local_boundary'}<=kinds)
        self.assertTrue(any('粗角色' in r['reason'] for r in pending['candidates']))
        packet=json.loads(Path(pending['prepared_evidence']).read_text());self.assertFalse(packet['preparation']['full_source_scan'])

    def test_residual_default_entry_ingests_the_same_declared_result_protocol(self):
        args=self.packet_result();bundle=copy.deepcopy(self.bundle)
        bundle['local_review_results']=[{'path':str(args.result),'sha256':sha(args.result),'source_frames':[100,150]}]
        write(self.root/'reviews/residual.json',bundle);write(self.root/'01.sdk.json',self.baseline)
        (self.root/'residual-evidence-windows.json').write_bytes(args.windows.read_bytes());write(self.root/'residual-candidates.json',{})
        write(self.root/'scope.json',{'turns':[]})
        reply={'repeat':[],'uncertain':[],'findings':[]}
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}),patch('interpretation_review.read_residual',return_value=reply) as check:
            run_stage(argparse.Namespace(stage='residual_review',run=self.root,course=self.course))
        adopted=check.call_args.kwargs['decision_bundle']
        self.assertNotEqual(adopted['findings'][0]['parts'][0]['audio_ref'],'audio0')

    def test_source_language_only_pending_does_not_request_full_media(self):
        from course_workflow import decision_pending
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('language facts require no full scan')):
            with self.assertRaises(SystemExit):decision_pending(self.course,self.root,{'fingerprint':'fixture','end':1000},[{'kind':'source_language','role':'lecturer','reason':'check short sample'}])
        self.assertNotIn('prepared_evidence',json.loads((self.root/'gap-pending.json').read_text()))

    def test_actual_production_compiler_consumes_declared_local_result(self):
        import test_course_workflow as fixtures
        import course_workflow as workflow
        case=fixtures.CourseWorkflowTests('test_fade_bound_to_real_caption_compiler_and_independent_readback')
        case.setUp();self.addCleanup(case.doCleanups)
        original=workflow.compile_decisions
        def production(course,run,no_interpretation):
            review=json.loads((run/'reviews/decisions.json').read_text())
            audio=run/'prepared-original.wav';audio.write_bytes(b'synthetic original audio')
            ref={'source_frames':[25,40],'path':str(audio),'sha256':sha(audio)}
            packet={'course_sha256':sha(course),'baseline_fingerprint':review['baseline_fingerprint'],
                    'windows':[{'source_frames':[25,40],'audio':ref}]}
            result=run/'local-result.json'
            write(result,{'source_frames':[25,40],'audio':ref,'method':'joint_machine_review',
                'result':{'audio_observed':True,'boundary_certain':True,'actual_speaker':'lecturer',
                    'repeat_interpretation':False,'independent_content':True,'evidence_ref':'synthetic original audio fixture'}})
            write(run/'evidence-windows.json',packet)
            review['local_review_results']=[{'source_frames':[25,40],'path':str(result),'sha256':sha(result)}]
            review['findings']=[{'id':'local:25:40','parts':[{'source_frames':[25,40],'outcome':'non_repeat',
                'reason':'fixture independent original content','audio_ref':'unregistered'}]}]
            write(run/'reviews/decisions.json',review)
            original(course,run,no_interpretation,require_languages=True)
            scope=json.loads((run/'scope.json').read_text());part=scope['findings'][0]['parts'][0]
            self.assertIn(part['audio_ref'],scope['evidence_files'])
            self.assertTrue(Path(scope['evidence_files'][part['audio_ref']]['path']).is_file())
        with patch.object(fixtures,'compile_decisions',side_effect=production),patch('resolve_course.sdk_manager',side_effect=AssertionError('no SDK')):
            case.test_fade_bound_to_real_caption_compiler_and_independent_readback()

    def test_ingestion_reports_semantic_conflict_instead_of_changing_the_decision(self):
        args=self.packet_result();record=json.loads(args.result.read_text());record['result']['repeat_interpretation']=True;write(args.result,record)
        bundle=copy.deepcopy(self.bundle);bundle['local_review_results']=[{'path':str(args.result),'sha256':sha(args.result),'source_frames':[100,150]}]
        adopted,pending=ingest_reviews(self.course,self.root,bundle,args.windows)
        self.assertEqual(pending[0]['source_frames'],[100,150]);self.assertIn('语义',pending[0]['reason'])
        self.assertEqual(adopted['turns'],self.bundle['turns'])

    def test_broken_nested_json_changes_key_and_is_left_for_range_validation(self):
        from test_course_runner import RunnerTests
        from test_edit_finish import evidence
        course,cfg=RunnerTests().fixture(self.root);job=Runner(course,cfg,self.root/'run',offline=True);job.load_state();job.binding={}
        bundle={'baseline_fingerprint':'fixture'}
        evidence(bundle,self.root,'raw','raw_audio_analysis',{'confirmed':True})
        review=self.root/'review-input.json';write(review,bundle)
        step={'id':'decisions','argv':['{python}','-c','pass'],'evidence_inputs':[str(review)]}
        first=job.key(step)
        Path(bundle['evidence_files']['raw']['path']).write_text('{broken')
        self.assertNotEqual(first,job.key(step))

    def test_new_pending_packet_does_not_invalidate_completed_original_window(self):
        args=self.packet_result();initial=self.root/'evidence-windows.json';initial.write_bytes(args.windows.read_bytes())
        later=self.root/'decision-evidence-windows.json'
        write(later,{'course_sha256':sha(self.course),'baseline_fingerprint':'01-fixture',
                     'windows':[{'source_frames':[200,250],'audio':{'path':'different.wav'}}]})
        bundle=copy.deepcopy(self.bundle)
        bundle['local_review_results']=[{'path':str(args.result),'sha256':sha(args.result),'source_frames':[100,150]}]
        adopted,pending=ingest_reviews(self.course,self.root,bundle,later)
        self.assertEqual(pending,[])
        self.assertNotEqual(adopted['findings'][0]['parts'][0]['audio_ref'],'audio0')


class NativePictureTests(unittest.TestCase):
    def test_scene_evidence_decodes_only_requested_native_frames_and_reuses_cache(self):
        import subprocess
        from scene_detection import identity
        with TemporaryDirectory() as tmp:
            root=Path(tmp);video=root/'synthetic.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=96x64:rate=10','-t','1','-c:v','libx264',str(video)],check=True,timeout=30)
            course=root/'course.json';write(course,{'source':{'path':str(video),'identity':identity(video),'frames':10,'rate':'10'}})
            write(root/'scan.json',{'candidates':[{'frame':5}]})
            args=argparse.Namespace(stage='scene_evidence',course=course,run=root)
            with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}):run_stage(args)
            report=json.loads((root/'scene-evidence.json').read_text());self.assertFalse(report['preparation']['full_source_scan'])
            self.assertTrue(all(Path(pic['path']).is_file() for row in report['windows'] for pic in row['picture']))
            with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}),patch('speech_evidence.ffmpeg',side_effect=AssertionError('no repeated source decode')):run_stage(args)
            self.assertEqual(json.loads((root/'scene-evidence.json').read_text())['windows'],report['windows'])

    def test_fractional_rate_picture_seek_matches_independently_selected_source_frame(self):
        import subprocess
        from scene_detection import identity
        with TemporaryDirectory() as tmp:
            root=Path(tmp);video=root/'fractional.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=96x64:rate=30000/1001',
                            '-frames:v','10','-c:v','libx264',str(video)],check=True,timeout=30)
            source={'path':str(video),'identity':identity(video),'frames':10,'rate':'30000/1001'}
            for frame in (2,5):
                rows,_=prepare_pictures(source,root,[frame])
                reference=subprocess.run(['ffmpeg','-v','error','-i',str(video),'-an','-sn','-frames:v','1',
                    '-vf',f'select=eq(n\\,{frame}),scale=480:-2','-fps_mode','passthrough','-f','image2pipe',
                    '-vcodec','mjpeg','-'],capture_output=True,check=True,timeout=30).stdout
                self.assertEqual(Path(rows[frame]['path']).read_bytes(),reference)

if __name__=='__main__':unittest.main()
