"""Production-shaped, synthetic RC16 regressions; no live SDK or course media."""
import argparse
import copy
import io
import json
from contextlib import redirect_stdout, ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import test_evidence_preparation as fixtures
import test_timeline_delta as delta_fixtures
from course_plan import sha
from course_workflow import write,run_stage,layout_key
from interpretation_review import reusable_findings,role_pending,local_audio_proof,voiced_windows
from speech_evidence import record_review,audio_binding,RATE
from timeline_delta import plan,state,signature,deletion_plan


class EvidenceContracts(unittest.TestCase):
    setUp=fixtures.EvidencePreparationTests.setUp
    prepare=fixtures.EvidencePreparationTests.prepare

    def test_real_legacy_full_source_receipt_is_explained_not_silently_reused(self):
        from test_edit_finish import evidence
        proof={'confirmed':True,'evidence_ref':'full source native review', 'reviewed_range':[0,1000],
               'full_source_native_reviews':['full-review/000000.json'],'human_listening':False}
        evidence(self.bundle,self.root,'whole','raw_audio_analysis',proof)
        for f in self.bundle['findings']:f['parts'][0]['audio_ref']='whole'
        result=self.prepare([self.bundle],materialize=False)
        self.assertEqual(result['reused'],[])
        self.assertEqual(len(result['reuse_rejected']),2)
        self.assertTrue(all('方法' in x['reason'] for x in result['reuse_rejected']))

    def packet_result(self):
        audio=self.root/'original-window.wav';audio.write_bytes(b'synthetic original PCM')
        ref={'path':str(audio),'sha256':sha(audio),'source_frames':[75,175]}
        packet={'course_sha256':sha(self.course),'baseline_fingerprint':'01-fixture',
                'windows':[{'source_frames':[75,175],'audio':ref}]}
        result={'source_frames':[100,150],'audio':ref,'method':'joint_machine_review',
                'result':{'audio_observed':True,'boundary_certain':True,'actual_speaker':'lecturer',
                'repeat_interpretation':False,'independent_content':True,'evidence_ref':'actual local original audio review'}}
        write(self.root/'windows.json',packet);write(self.root/'result.json',result)
        return argparse.Namespace(course=self.course,windows=self.root/'windows.json',result=self.root/'result.json',output=self.root/'proofs')

    def test_registered_nested_result_is_reused_and_dependency_change_is_local(self):
        args=self.packet_result()
        with redirect_stdout(io.StringIO()) as out:record_review(args)
        receipt=json.loads(out.getvalue())
        for kind,entry in receipt['evidence_files'].items():self.bundle['evidence_files'][kind]=entry
        part=self.bundle['findings'][0]['parts'][0];part.update(audio_ref=receipt['audio_ref'],semantic_ref=receipt['semantic_ref'])
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('no extraction')):
            self.assertEqual(len(self.prepare([self.bundle])['reused']),2)
        args.result.write_text('{}')
        result=self.prepare([self.bundle],materialize=False)
        self.assertEqual([r['source_frames'] for r in result['requests']],[[100,150]])
        self.assertEqual(len(result['reused']),1)

    def test_content_addressed_receipts_are_stable_and_do_not_overwrite(self):
        args=self.packet_result()
        with redirect_stdout(io.StringIO()):record_review(args)
        before={p.name:p.read_bytes() for p in args.output.iterdir()}
        with redirect_stdout(io.StringIO()):record_review(args)
        self.assertEqual(before,{p.name:p.read_bytes() for p in args.output.iterdir()})
        result=json.loads(args.result.read_text());result['result']['evidence_ref']='corrected precise finding';write(args.result,result)
        with redirect_stdout(io.StringIO()):record_review(args)
        self.assertEqual(len(list(args.output.iterdir())),4)
        for name,data in before.items():self.assertEqual((args.output/name).read_bytes(),data)

    def test_coarse_or_unheard_result_cannot_be_registered_as_verified(self):
        args=self.packet_result();result=json.loads(args.result.read_text())
        for field in ('audio_observed','boundary_certain'):
            invalid=copy.deepcopy(result);invalid['result'][field]=False;write(args.result,invalid)
            with self.assertRaises(ValueError):record_review(args)
        write(args.result,{**result,'method':'asr'})
        with self.assertRaises(ValueError):record_review(args)

    def test_changed_prepared_audio_is_rejected(self):
        args=self.packet_result();(self.root/'original-window.wav').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'原声窗口已改变'):record_review(args)

    def test_subtitle_only_change_does_not_run_inventory_again(self):
        speech={'course_sha256':sha(self.course),'audio_binding':audio_binding(self.manifest),
                'source_frames':1000,'sample_rate':RATE,'channels':{k:{'samples':RATE*40,'interval_samples':[[RATE,2*RATE]]} for k in ('mix','left','right')}}
        write(self.root/'speech.json',speech)
        self.manifest.update(srt='source-aligned.srt',srt_sha256='new字幕');write(self.course,self.manifest)
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}),patch('course_workflow.check_source',return_value=[]),patch('speech_evidence.inventory',side_effect=AssertionError('must not decode/VAD')):
            run_stage(argparse.Namespace(stage='audio_analysis',run=self.root,course=self.course))
        self.assertEqual(json.loads((self.root/'speech.json').read_text()),speech)
        self.manifest['source']['identity']={'changed':True}
        with self.assertRaises(ValueError):voiced_windows(speech,self.manifest,sha(self.course))

    def test_model_or_sampling_change_invalidates_physical_cache(self):
        bound=audio_binding(self.manifest)
        for key,value in [('sample_rate',8000),('policy','old')]:
            altered=copy.deepcopy(bound);altered[key]=value
            speech={'audio_binding':altered,'source_frames':1000,'channels':{},'course_sha256':sha(self.course)}
            with self.assertRaises(ValueError):voiced_windows(speech,self.manifest,sha(self.course))

    def test_coarse_role_and_real_double_speaker_return_only_affected_cue(self):
        before={'tracks':{'subtitle':[{'start':100,'end':150},{'start':200,'end':250}]}}
        review={'turns':[{'start':100,'end':125,'action':'keep','actual_speakers':['lecturer']},
                         {'start':125,'end':150,'action':'keep','actual_speakers':['interpreter']}]}
        pending=role_pending(review,before)
        self.assertEqual([p['source_frames'] for p in pending],[[100,150]])
        review['turns'][1]['actual_speakers']=['lecturer']
        self.assertEqual(role_pending(review,before),[])
        review['turns'][1]['role_precision']='nearest'
        self.assertEqual(role_pending(review,before)[0]['source_frames'],[125,150])

    def test_production_compiler_runs_existing_gate_before_sdk(self):
        import test_course_workflow as fixture
        import course_workflow as workflow
        case=fixture.CourseWorkflowTests('test_fade_bound_to_real_caption_compiler_and_independent_readback')
        case.setUp();self.addCleanup(case.doCleanups)
        original=workflow.compile_decisions
        def production(*args,**kwargs):return original(*args,**kwargs,require_languages=True)
        with patch.object(fixture,'compile_decisions',side_effect=production), patch('resolve_course.sdk_manager',side_effect=AssertionError('no SDK')):
            case.test_fade_bound_to_real_caption_compiler_and_independent_readback()

    def test_dependency_hash_is_read_once_for_multiple_candidates(self):
        dep=self.root/'record.json';dep.write_text('{}')
        audio={**self.audio[0],'source_records':[{'path':str(dep),'sha256':sha(dep),'source_frames':[0,1000]}]}
        cache={}
        with patch('interpretation_review.sha',wraps=sha) as hash_file:
            local_audio_proof(audio,[100,120],hash_cache=cache)
            local_audio_proof(audio,[120,140],hash_cache=cache)
            self.assertEqual(hash_file.call_count,1)


class DeltaContracts(unittest.TestCase):
    def test_display_whitespace_is_not_a_subtitle_edit_but_text_change_is(self):
        before=delta_fixtures.snapshot();before['tracks']['subtitle']=[{'start':0,'end':20,'track':1,'name':'身念住  法念住'}]
        after=copy.deepcopy(before);after['tracks']['subtitle'][0]['name']='身念住\n法念住'
        self.assertEqual(plan(before,after)['operations'],[])
        self.assertEqual(state(before),state(after))
        after['tracks']['subtitle'][0]['name']='身念住 受念住'
        self.assertTrue(plan(before,after)['operations'])
        self.assertEqual(before['tracks']['subtitle'][0]['name'],'身念住  法念住')


if __name__=='__main__':unittest.main()
