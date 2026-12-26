"""Local synthetic evidence regressions; no real audio, course, SDK or decode."""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from fractions import Fraction
import unittest
from unittest.mock import patch
from boundary_review import apply_reviews, onset_requests, measured_onset, short_requests
from course_plan import make_edit
from resolve_revision import fingerprint
from short_shots import classify,verify_short_shots
from test_edit_finish import evidence
from subtitles import Cue


class LocalBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.baseline={'end':1000,'markers':{},'settings':{'timelineFrameRate':'50'}}
        self.bundle={'baseline_fingerprint':'fixture','turns':[{'start':0,'end':200,'action':'keep','protected':True,
          'actual_speakers':['lecturer'],'speaker':'lecturer','purpose':'speech','role_confirmed':True,
          'picture_subjects':['lecturer'],'voice_tracks':['original'],'lip_sync_subjects':['lecturer'],
          'meaningful':True,'overlap':False,'conflict':False,'interaction':False,'reason':'whole caption protected','evidence':{}},
          {'start':200,'end':1000,'action':'keep','actual_speakers':['none'],'speaker':'none','purpose':'silence',
           'role_confirmed':True,'protected':False,'overlap':False,'conflict':False,'interaction':False,
           'picture_subjects':['lecturer'],'voice_tracks':['original'],'lip_sync_subjects':['lecturer'],'reason':'fixture'}]}
        self.cues=[Cue('1',0,4000,('保留全部原文',))]
        self.proof={'confirmed':True,'evidence_ref':'specific fixture local review','reviewed_range':[180,220],
          'source_frames':[190,200],'decision':'delete','boundary_role':'release','reason':'local empty release tail',
          'audio_ref':'audio','picture_ref':'picture','semantic_ref':'semantic'}
        self.audio={'confirmed':True,'evidence_ref':'cached local audio fixture','reviewed_range':[180,220],
          'method':'joint_machine_review','boundary_verified':True,'boundary_is_estimate':False,
          'measured_audio_end_frame':190,'audible_speech_ranges':[[180,190]],'caption_tail_trim':[190,200],
          'preserve_source_subtitle_text':True}
        self.picture={'confirmed':True,'evidence_ref':'cached continuous picture fixture','reviewed_range':[180,220]}
        self.semantic={'confirmed':True,'evidence_ref':'cached semantic fixture','reviewed_range':[180,220],
                       'meaningful_content_lost':False,'effective_event_lost':False}
    def register(self):
        for ref,kind,value in [('audio','raw_audio_analysis',self.audio),('picture','continuous_picture_review',self.picture),
                               ('semantic','semantic_review',self.semantic),('local','local_boundary_review',self.proof)]:
            evidence(self.bundle,self.root,ref,kind,value)
        self.bundle['local_boundary_reviews']=[{'evidence_ref':'local'}]
    def test_caption_tail_coarse_protection_is_split_only_in_verified_window(self):
        self.register();original=copy.deepcopy(self.bundle)
        normalized=apply_reviews(self.bundle,self.cues,50,self.baseline)
        self.assertEqual([(r['start'],r['end'],r['action']) for r in normalized['turns']],[(0,190,'keep'),(190,200,'delete'),(200,1000,'keep')])
        self.assertTrue(normalized['turns'][0]['protected']);self.assertFalse(normalized['turns'][1]['protected'])
        self.assertEqual(normalized['turns'][1]['purpose'],'subtitle_silent_tail')
        self.assertEqual(self.bundle,original)
    def test_two_frame_variant_and_previous_caption_text_are_preserved(self):
        self.proof['source_frames']=[198,200];self.audio.update(measured_audio_end_frame=198,caption_tail_trim=[198,200])
        self.register();normalized=apply_reviews(self.bundle,self.cues,50,self.baseline)
        m={'source':{'frames':1000,'rate':'50'}}
        normalized['speech_boundary_policy']='subtitle-audio-junction-v1';normalized['speech_junctions']=[]
        result,captions=make_edit(m,[{'start':0,'end':1000,'class':'lecturer'}],normalized,self.cues)
        self.assertEqual(result['deleted'],[[198,200]])
        self.assertEqual(captions[0].lines,self.cues[0].lines);self.assertEqual(captions[0].end,3960)
    def test_vad_asr_or_estimated_boundaries_never_release_protection(self):
        for method in ('asr','vad','transcription','estimate'):
            self.audio['method']=method;self.register()
            with self.assertRaisesRegex(ValueError,'ASR/VAD'):apply_reviews(self.bundle,self.cues,50,self.baseline)
        self.audio.update(method='joint_machine_review',boundary_is_estimate=True);self.register()
        with self.assertRaisesRegex(ValueError,'ASR/VAD'):apply_reviews(self.bundle,self.cues,50,self.baseline)
    def test_speech_laughter_and_explicit_markers_remain_protected(self):
        self.audio['audible_speech_ranges']=[[180,195]];self.register()
        with self.assertRaisesRegex(ValueError,'实际发言'):apply_reviews(self.bundle,self.cues,50,self.baseline)
        self.audio['audible_speech_ranges']=[[180,190]];self.bundle['laughter_events']=[{'source_frames':[195,200]}];self.register()
        with self.assertRaisesRegex(ValueError,'笑声'):apply_reviews(self.bundle,self.cues,50,self.baseline)
        self.bundle['laughter_events']=[];self.baseline['markers']={'195':{'duration':1}};self.register()
        with self.assertRaisesRegex(ValueError,'锚点'):apply_reviews(self.bundle,self.cues,50,self.baseline)
    def test_whole_caption_cannot_be_removed_as_tail(self):
        self.proof['source_frames']=[0,200];self.audio['caption_tail_trim']=[0,200]
        for value in (self.proof,self.audio,self.picture,self.semantic):value['reviewed_range']=[0,220]
        self.audio.update(measured_audio_end_frame=0,audible_speech_ranges=[]);self.register()
        with self.assertRaisesRegex(ValueError,'字幕无声尾部'):apply_reviews(self.bundle,self.cues,50,self.baseline)
    def test_short_original_fragment_requires_local_evidence_not_blanket_protection(self):
        edit={'retained':[[0,190,0,1],[190,200,190,1],[200,1000,200,1]]}
        scenes={'shots':[{'start':0,'end':190,'class':'lecturer'},{'start':190,'end':300,'class':'audience'},{'start':300,'end':1000,'class':'lecturer'}]}
        # Only the retained 10-frame fragment of the second shot remains.
        edit['retained']=[[0,190,0,1],[190,200,190,1],[300,1000,200,1]]
        requests=short_requests(edit,scenes,self.bundle,self.baseline)
        self.assertEqual(requests[0]['source_ranges'],[[190,200]])
    def test_measured_onset_is_role_bound_and_context_bound(self):
        proof=dict(self.audio,onset_speaker='lecturer',onset_verified=True,onset_is_estimate=False,
                   lecturer_onset_frame=210,audible_speech_ranges=[[210,220]])
        self.assertTrue(measured_onset(proof,210))
        for field,value in [('onset_is_estimate',True),('onset_speaker','interpreter'),('method','vad'),('reviewed_range',[180,210])]:
            self.assertFalse(measured_onset({**proof,field:value},210))
    def test_actual_onset_audit_reuses_same_evidence_once_and_does_not_decode(self):
        proof=dict(self.audio,onset_speaker='lecturer',onset_verified=True,onset_is_estimate=False,
                   lecturer_onset_frame=200,audible_speech_ranges=[[200,220]])
        evidence(self.bundle,self.root,'onset','raw_audio_analysis',proof)
        self.bundle['turns']=[{'start':0,'end':200,'action':'delete'},
          {'start':200,'end':220,'action':'keep','actual_speakers':['lecturer'],'onset_ref':'onset'}]
        with patch('subprocess.run',side_effect=AssertionError('no decoder')):
            self.assertEqual(onset_requests(self.bundle,50),[])
        proof['lecturer_onset_frame']=210;evidence(self.bundle,self.root,'onset','raw_audio_analysis',proof)
        request=onset_requests(self.bundle,50)[0]
        self.assertEqual(request['boundary_frame'],200)
        self.assertEqual(request['source_frames'],[150,220])
    def test_keep_needs_content_of_this_range_not_a_generic_reason(self):
        self.proof.update(decision='keep',retained_content='specific genuine release');self.semantic['required_content']='release'
        self.register();normalized=apply_reviews(self.bundle,self.cues,50,self.baseline)
        self.assertEqual(normalized['turns'],self.bundle['turns']);self.assertEqual(normalized['boundary_verdicts'][0]['decision'],'keep')
        self.proof.pop('retained_content');self.register()
        with self.assertRaisesRegex(ValueError,'小范围'):apply_reviews(self.bundle,self.cues,50,self.baseline)
    def test_boundary_checks_cannot_touch_network_sdk_or_media(self):
        self.register()
        with patch('subprocess.run',side_effect=AssertionError('no media')),patch('resolve_course.sdk',side_effect=AssertionError('no SDK')):
            apply_reviews(self.bundle,self.cues,50,self.baseline)
    def test_final_readback_accepts_bound_local_keep_but_rejects_changed_proof(self):
        from picture_cleanup import make_plan
        self.proof.update(decision='keep',retained_content='actual local release')
        self.semantic['required_content']='release'
        before={'project_id':'fixture-project','timeline_id':'fixture-02','start':0,'end':900,'settings':{'timelineFrameRate':'50'},'markers':{},
            'tracks':{'video':[{'start':0,'end':190,'src':0,'track':1},
                              {'start':190,'end':200,'src':190,'track':1},
                              {'start':200,'end':900,'src':300,'track':1}],
                      'audio':[],'subtitle':[]}}
        scenes={'shots':[{'start':0,'end':190,'class':'lecturer'},
                         {'start':190,'end':300,'class':'audience'},
                         {'start':300,'end':1000,'class':'lecturer'}]}
        before['fingerprint']=fingerprint(before)
        self.bundle['baseline_fingerprint']=before['fingerprint'];self.register()
        scope=apply_reviews(self.bundle,self.cues,50,self.baseline)
        plan=make_plan(before,{'baseline_fingerprint':before['fingerprint']},scenes=scenes,scope=scope)
        self.assertEqual(verify_short_shots(before,scenes,plan)[0]['status'],'local_verified')
        path=Path(scope['evidence_files']['local']['path']);path.write_text('{}')
        with self.assertRaises(ValueError):verify_short_shots(before,scenes,plan)
    def test_default_decision_entry_returns_precise_onset_pending_before_any_sdk(self):
        from course_workflow import compile_decisions,write
        self.bundle['turns']=[{'start':0,'end':200,'action':'delete'},
            {'start':200,'end':1000,'action':'keep','actual_speakers':['lecturer']}]
        (self.root/'reviews').mkdir()
        write(self.root/'reviews/decisions.json',self.bundle)
        write(self.root/'01.sdk.json',{**self.baseline,'fingerprint':'fixture'})
        course=self.root/'course.json';write(course,{})
        with patch('course_workflow.check_source',return_value=[]),patch('resolve_course.sdk',side_effect=AssertionError('no SDK')):
            with self.assertRaises(SystemExit) as ctx:compile_decisions(course,self.root,True)
        self.assertEqual(ctx.exception.code,76)
        row=json.loads((self.root/'gap-pending.json').read_text())['candidates'][0]
        self.assertEqual(row['source_frames'],[150,250]);self.assertEqual(row['boundary_frame'],200)

if __name__=='__main__':unittest.main()
