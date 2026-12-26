"""Synthetic Tibetan lecturer / English interpretation / Chinese subtitle cases."""
import argparse
import copy
import json
import struct
import sys
import types
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

from course_plan import sha
from course_workflow import compile_decisions,run_stage,write
from interpretation_review import reusable_findings,residual_index,review_scope_state,changed_scope_ranges
from resolve_revision import fingerprint
from speech_evidence import (RATE,language_context,language_conflicts,prepare_windows,inventory)
from test_edit_finish import evidence


class EvidencePreparationTests(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        (self.root/'reviews').mkdir();self.course=self.root/'course.json'
        self.manifest={'content':'演讲','source':{'path':str(self.root/'synthetic.mp4'),'frames':1000,'rate':'25','identity':{'fixture':True}},
            'language':'蒙语','source_languages':{'lecturer':'bo','interpreter':'en','subtitle':'zh'}}
        write(self.course,self.manifest);self.context=language_context(self.course)
        self.index={'course_sha256':sha(self.course),'voiced_source_ranges':[[100,150],[200,250]],'candidates':[
            {'id':'src:100:150','source_frames':[100,150],'reasons':['continuous_voice_under_caption']},
            {'id':'src:200:250','source_frames':[200,250],'reasons':['continuous_voice_under_caption']}]}
        write(self.root/'interpretation-candidates.json',self.index)
        self.bundle={'baseline_fingerprint':'01-fixture','index_sha256':sha(self.root/'interpretation-candidates.json'),
            'turns':[{'start':0,'end':180,'action':'keep','speaker':'lecturer','role_confirmed':True,'evidence':{'audio':'audio0'}},
                     {'start':180,'end':1000,'action':'keep','speaker':'interpreter','role_confirmed':True,'evidence':{'audio':'audio1'}}],
            'findings':[]}
        self.audio=[]
        for i,candidate in enumerate(self.index['candidates']):
            proof={'confirmed':True,'evidence_ref':'synthetic local raw audio review','reviewed_range':candidate['source_frames'],
                   'method':'joint_machine_review','spoken_language':'bo' if i==0 else 'en'}
            self.audio.append(proof);evidence(self.bundle,self.root,'audio'+str(i),'raw_audio_analysis',proof)
            evidence(self.bundle,self.root,'semantic'+str(i),'semantic_review',
                {'confirmed':True,'evidence_ref':'synthetic full context','reviewed_range':candidate['source_frames'],
                 'repeat_interpretation':False,'independent_content':True})
            self.bundle['findings'].append({'id':candidate['id'],'parts':[{'source_frames':candidate['source_frames'],
                'outcome':'non_repeat','reason':'fixture verified independent utterance','audio_ref':'audio'+str(i),'semantic_ref':'semantic'+str(i)}]})
        self.baseline={'fingerprint':'01-fixture','markers':{}}

    def prepare(self,bundles=(),**kwargs):
        return prepare_windows(self.course,self.root,self.index,self.baseline,self.context,bundles,**kwargs)

    def test_source_languages_are_separate_from_target_and_subtitle(self):
        self.assertEqual({k:v['code'] for k,v in self.context['languages'].items()},
                         {'lecturer':'bo','interpreter':'en','subtitle':'zh'})
        self.assertFalse(self.context['pending'])
        del self.manifest['source_languages'];self.manifest['language']='中文';write(self.course,self.manifest)
        context=language_context(self.course)
        self.assertEqual(len(context['pending']),3)
        self.assertIsNone(context['languages']['lecturer']['code'])

    def test_existing_list_or_one_local_review_confirms_without_touching_course(self):
        original=self.course.read_bytes();review=self.root/'reviews/languages.json'
        write(review,{'source_languages':{'lecturer':{'code':'藏语','confirmed':True,'evidence':'local short sample'}}})
        self.assertEqual(language_context(self.course,review)['signature'],self.context['signature'])
        self.assertEqual(self.course.read_bytes(),original)

    def test_conflicting_source_language_is_not_silently_overwritten(self):
        review=self.root/'reviews/languages.json'
        write(review,{'lecturer':{'code':'zh','confirmed':True,'evidence':'transcript'}})
        self.assertTrue(language_context(self.course,review)['pending'])

    def test_audio_mismatch_is_local_and_does_not_poison_other_language_role(self):
        self.audio[0]['spoken_language']='zh'
        evidence(self.bundle,self.root,'audio0','raw_audio_analysis',self.audio[0])
        reused=reusable_findings(self.index,self.bundle,'01-fixture',self.context)
        self.assertEqual([r['source_frames'] for r in reused],[[200,250]])
        self.assertEqual(language_conflicts(self.bundle,self.context)[0]['source_frames'],[0,180])
        result=self.prepare([self.bundle],materialize=False)
        self.assertEqual([r['source_frames'] for r in result['requests']],[[100,150]])

    def test_qualified_windows_are_not_extracted_or_listened_again(self):
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('no repeated extraction')):
            result=self.prepare([self.bundle,self.bundle])
        self.assertEqual(result['requests'],[]);self.assertEqual(result['windows'],[])
        self.assertEqual(result['preparation']['reused_findings'],2)
        self.assertFalse(result['preparation']['full_source_scan'])

    def test_unverified_speaker_or_asr_timecodes_do_not_count_as_evidence(self):
        for method in ('vad','asr','transcription'):
            self.audio[0].update(method=method,timestamps_verified=True)
            evidence(self.bundle,self.root,'audio0','raw_audio_analysis',self.audio[0])
            self.assertEqual(len(reusable_findings(self.index,self.bundle,'01-fixture',self.context)),1)
        self.audio[0]['method']='joint_machine_review';evidence(self.bundle,self.root,'audio0','raw_audio_analysis',self.audio[0])
        self.bundle['turns'][0]['role_confirmed']=False
        self.assertEqual(len(reusable_findings(self.index,self.bundle,'01-fixture',self.context)),1)

    def test_changed_proof_invalidates_only_its_own_window(self):
        Path(self.bundle['evidence_files']['audio0']['path']).write_text('{}')
        result=self.prepare([self.bundle],materialize=False)
        self.assertEqual([r['source_frames'] for r in result['requests']],[[100,150]])
        self.assertEqual([r['source_frames'] for r in result['reused']],[[200,250]])

    def test_overlapping_requests_are_batched_and_wav_cache_is_reused(self):
        calls=[]
        def extract(*args,timeout):
            calls.append(args)
            with wave.open(str(args[-1]),'wb') as audio:
                audio.setnchannels(2);audio.setsampwidth(2);audio.setframerate(RATE);audio.writeframes(b'\0\0\0\0'*RATE)
        with patch('speech_evidence.ffmpeg',side_effect=extract):first=self.prepare()
        self.assertEqual(len(calls),1);self.assertEqual(first['windows'][0]['source_frames'],[75,275])
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('cache hit')):second=self.prepare()
        self.assertEqual(second['preparation']['cache_hits'],1)
        self.assertEqual(first['windows'],second['windows'])

    def test_cached_decoded_stereo_supplies_windows_without_new_decode(self):
        audio=self.root/'mix.wav'
        with wave.open(str(audio),'wb') as wav:
            wav.setnchannels(2);wav.setsampwidth(2);wav.setframerate(RATE);wav.writeframes(struct.pack('<hh',1000,-1000)*RATE*40)
        from scene_detection import identity
        write(self.root/'speech.json',{'review_audio':{'path':str(audio),'sha256':sha(audio),
            'identity':identity(audio),'source_identity':self.manifest['source']['identity']}})
        with patch('speech_evidence.ffmpeg',side_effect=AssertionError('reuse decoded mix')):result=self.prepare()
        self.assertTrue(result['preparation']['used_decoded_audio_cache'])
        clip=Path(result['windows'][0]['audio']['path'])
        with wave.open(str(clip),'rb') as wav:
            self.assertEqual(wav.getnframes(),RATE*8);self.assertEqual(wav.getnchannels(),2)
            self.assertEqual(struct.unpack('<hh',wav.readframes(1)),(1000,-1000))

    def test_inventory_retains_decoded_left_right_without_another_decode_or_downmix(self):
        # Import compiled extensions before patch.dict snapshots sys.modules.
        __import__('numpy')
        fake=types.ModuleType('faster_whisper.vad');fake.VadOptions=lambda **kwargs:kwargs
        fake.get_speech_timestamps=lambda *args:[];calls=[]
        def decode(*args,timeout):
            calls.append(args)
            self.assertEqual(args[args.index('-ac')+1],2)
            # Single-pass interleaved stereo s16le: left=+1000, right=-1000 (mix=0)
            Path(args[-1]).write_bytes(struct.pack('<hh',1000,-1000)*RATE*40)
        output=self.root/'speech.json';audio=self.root/'evidence-audio/source-original.wav'
        with patch.dict(sys.modules,{'faster_whisper':types.ModuleType('faster_whisper'),'faster_whisper.vad':fake}), \
             patch('speech_evidence.check_source',return_value=[]),patch('speech_evidence.ffmpeg',side_effect=decode):
            inventory(argparse.Namespace(course=self.course,channel=None,voice_windows=None,model=None,output=output,review_audio=audio))
        self.assertEqual(len(calls),1)
        with wave.open(str(audio),'rb') as wav:
            self.assertEqual(wav.getnchannels(),2);self.assertEqual(wav.getnframes(),RATE*40)
            self.assertEqual(struct.unpack('<hh',wav.readframes(1)),(1000,-1000))
        report=json.loads(output.read_text(encoding='utf-8'))['channels']
        self.assertEqual(set(report),{'mix','left','right'})
        self.assertIsNone(report['mix']['peak_dbfs'])
        self.assertIsNotNone(report['left']['peak_dbfs'])
        self.assertIsNotNone(report['right']['peak_dbfs'])

    def test_first_write_residual_reuses_source_proofs_but_rechecks_cut_neighborhood(self):
        seed=reusable_findings(self.index,self.bundle,'01-fixture',self.context)
        snap={'timeline_id':'02','start':0,'end':1000,'settings':{'timelineFrameRate':'25'},
              'tracks':{'audio':[{'src':0,'start':0,'end':1000}],
                        'subtitle':[{'start':0,'end':1000}]}}
        snap['fingerprint']=fingerprint(snap)
        edit={'frames':1000,'deleted':[],'retained':[[0,1000,0,1]]}
        result=residual_index(self.index,snap,edit,initial_findings=seed)
        self.assertFalse(result['candidates']);self.assertEqual(len(result['reused']),2)
        edit.update(frames=990,deleted=[[150,160]],retained=[[0,150,0,1],[160,1000,150,1]])
        snap['end']=990;snap['tracks']={'audio':[{'src':0,'start':0,'end':150},{'src':160,'start':150,'end':990}],
                                      'subtitle':[{'start':0,'end':990}]};snap['fingerprint']=fingerprint(snap)
        result=residual_index(self.index,snap,edit,{'course_sha256':sha(self.course),'deleted':[[150,160]],'findings':[]},initial_findings=seed)
        self.assertTrue(any(r['source_frames']==[125,150] for r in result['candidates']))
        self.assertEqual([r['source_frames'] for r in result['reused']],[[100,125],[200,250]])

    def test_default_residual_entry_actually_uses_initial_qualified_findings(self):
        snap={'timeline_id':'02','start':0,'end':1000,'settings':{'timelineFrameRate':'25'},
              'tracks':{'audio':[{'src':0,'start':0,'end':1000}],'subtitle':[{'start':0,'end':1000}]}}
        snap['fingerprint']=fingerprint(snap)
        write(self.root/'01.sdk.json',self.baseline);write(self.root/'02.sdk.json',snap);write(self.root/'scope.json',self.bundle)
        write(self.root/'edit.json',{'frames':1000,'deleted':[],'retained':[[0,1000,0,1]]})
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}),patch('resolve_course.sdk',side_effect=AssertionError('no SDK')):
            run_stage(argparse.Namespace(stage='residual_candidates',run=self.root,course=self.course))
        report=json.loads((self.root/'residual-candidates.json').read_text())
        self.assertEqual(report['candidates'],[]);self.assertEqual(len(report['reused']),2)

    def test_new_default_decision_entry_cannot_guess_language_from_chinese(self):
        del self.manifest['source_languages'];write(self.course,self.manifest)
        write(self.root/'reviews/decisions.json',{})
        write(self.root/'01.sdk.json',self.baseline)
        with self.assertRaises(SystemExit) as stopped:
            compile_decisions(self.course,self.root,False,require_languages=True)
        self.assertEqual(stopped.exception.code,76)
        pending=json.loads((self.root/'gap-pending.json').read_text())['candidates']
        self.assertEqual({r['role'] for r in pending},{'lecturer','interpreter','subtitle'})

    def test_default_initial_evidence_entry_uses_cached_proofs_without_new_media(self):
        write(self.root/'01.sdk.json',self.baseline);write(self.root/'scope.json',self.bundle)
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}), \
             patch('speech_evidence.ffmpeg',side_effect=AssertionError('do not repeat listening')):
            run_stage(argparse.Namespace(stage='interpretation_evidence',run=self.root,course=self.course))
        report=json.loads((self.root/'evidence-windows.json').read_text())
        self.assertEqual(report['windows'],[]);self.assertEqual(len(report['reused']),2)
        self.assertEqual(json.loads((self.root/'source-languages.json').read_text())['languages']['lecturer']['code'],'bo')

    def test_protection_or_role_changes_only_invalidate_changed_scope(self):
        old=review_scope_state(self.bundle);changed=copy.deepcopy(self.bundle)
        changed['turns'][0]['protected']=True
        self.assertEqual(changed_scope_ranges(old,review_scope_state(changed)),[[0,180]])
        same=copy.deepcopy(self.bundle);same['turns'][0]['reason']='new explanatory note only'
        self.assertEqual(changed_scope_ranges(old,review_scope_state(same)),[])

    def test_conflicting_qualified_role_evidence_is_returned_instead_of_silently_reused(self):
        other=copy.deepcopy(self.bundle);other['turns'][0]['speaker']='interpreter'
        alternate={**self.audio[0],'spoken_language':'en'}
        evidence(other,self.root,'alternate','raw_audio_analysis',alternate)
        other['findings'][0]['parts'][0]['audio_ref']='alternate'
        result=self.prepare([self.bundle,other],materialize=False)
        self.assertEqual([r['source_frames'] for r in result['requests']],[[100,150]])
        self.assertIn('evidence_conflict',result['requests'][0]['reasons'])
        self.assertEqual([r['source_frames'] for r in result['reused']],[[200,250]])

    def test_batched_clips_are_bounded_not_a_new_full_source_scan(self):
        self.manifest['source']['frames']=10000;write(self.course,self.manifest)
        self.index.update(course_sha256=sha(self.course),candidates=[{'id':'src:0:10000','source_frames':[0,10000],'reasons':['subtitle_gap']}])
        result=self.prepare(materialize=False)
        self.assertEqual(len(result['windows']),4)
        self.assertTrue(all(0<b-a<=3000 for a,b in (r['source_frames'] for r in result['windows'])))


if __name__=='__main__':unittest.main()
