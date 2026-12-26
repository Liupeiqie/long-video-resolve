# coding: utf-8
"""Synthetic invariants only: these tests never connect to or mutate Resolve."""
import copy
import json
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest
from resolve_revision import (digest, file_sha, fingerprint, predicted, validate, preflight,
                              assert_latest, marker_check)
from merge_policy import interaction_segment_errors, expected_duration


class ResolveRevisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.ev = self.dir/'review.json';self.ev.write_text('{}', encoding='utf-8')
        def rows(kind):
            result = []
            for a,b in [(0,200),(200,400),(400,1000)]:
                r = dict(track=1,start=a,end=b,src=a,path='source.mp4',name='source.mp4')
                if kind == 'video':r['audio_links']=[[a,b]]
                else:r['channel_mapping']={'track_mapping':{'1':{'channel_idx':[1,2],'mute':False}}}
                result.append(r)
            return result
        self.before = {'schema':2,'provenance':'resolve-sdk-live','project_id':'project','timeline_id':'base',
            'name':'baseline','start':0,'end':1000,'settings':{'timelineFrameRate':'50'},
            'sources':{'source.mp4':{'size':100}}, 'track_meta':{'video':[{'index':1,'name':'lecturer'}],
                'audio':[{'index':1,'name':'stereo','subtype':'stereo'}],'subtitle':[{'index':1,'name':'zh'}]},
            'tracks':{'video':rows('video'),'audio':rows('audio'), 'subtitle':[
                dict(track=1,start=50,end=150,src=None,path=None,name='甲。  '),
                dict(track=1,start=450,end=550,src=None,path=None,name='乙。')]},
            'markers':{'500':dict(color='Cream',duration=1,name='人工锚点',note='原文',customData='{"purpose":"user_requested"}')}}
        self.before['fingerprint']=fingerprint(self.before)
        self.path=self.dir/'snapshot.json';self.write(self.path,self.before)
        self.plan={'project_id':'project','baseline_timeline_id':'base','parent_timeline_id':'base',
            'baseline_snapshot_sha256':file_sha(self.path),'baseline_fingerprint':self.before['fingerprint'],
            'coordinate_system':'baseline_timeline_frames','authorized_ranges':[[200,400]],
            'deleted_ranges':[[200,400]],'protected_ranges':[], 'anchors':[], 'operation':'remove_interpretation',
            'evidence_files':{'e':{'path':str(self.ev),'sha256':file_sha(self.ev),
                'baseline_fingerprint':self.before['fingerprint'],'kind':'review_evidence'}},'turns':[]}
        for a,b,role,act in [(0,200,'lecturer','keep'),(200,400,'interpreter','delete'),(400,1000,'lecturer','keep')]:
            self.plan['turns'].append({'start':a,'end':b,'actual_speakers':[role], 'picture_subjects':['lecturer'],
                'voice_tracks':[role+'_voice'],'lip_sync_subjects':[role+'_face'],'action':act,
                'purpose':'repeat_interpretation' if act=='delete' else 'speech','role_confirmed':True,
                'protected':False,'overlap':False,'conflict':False,'interaction':False,'evidence':dict.fromkeys(['subtitle','audio','picture','role_match','semantic'],'e')})
        self.plan['speech_boundary_policy']='subtitle-audio-junction-v1'
        self.plan['speech_junctions']=[{'delete_range':[200,400],'actual_substantive_end_frame':200,
            'alignment_ref':'fixture-alignment','listening_ref':'fixture-listening'}]
        mocked=patch('speech_junctions.artifact',return_value={
            'subtitle_audio_matched':True,'evidence_ref':'offline-fixture-only','method':'human_listening',
            'reviewer':'mock-not-real-hearing','observed_at':'fixture','boundary_certain':True,
            'last_word_and_release_preserved':True,'actual_substantive_end_frame':200,'reviewed_range':[0,1000]})
        mocked.start();self.addCleanup(mocked.stop)
        self.after=predicted(self.before,self.plan)

    @staticmethod
    def write(path,data):path.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')
    def result(self, before=None, after=None, plan=None, **kwargs):
        return validate(before or self.before,after or self.after,plan or self.plan,**kwargs)
    def fail(self,stage,phrase,**kwargs):
        r=self.result(**kwargs);self.assertTrue(any(phrase in x for x in r['errors'][stage]),r)

    def test_exact_source_mapping_captions_stereo_and_offscreen_speech_retained(self):
        r=self.result();self.assertTrue(r['mechanical_structure_pass']);self.assertTrue(r['content_evidence_pass'])
        self.assertFalse(r['final_content_pass'])
        self.assertEqual([(x['start'],x['end'],x['src']) for x in self.after['tracks']['video']],[(0,200,0),(200,800,400)])

    def test_stale_live_snapshot_rejected_even_with_same_file(self):
        live=copy.deepcopy(self.before);live['markers']['500']['note']='human changed it'
        with self.assertRaisesRegex(ValueError,'live_changed'):assert_latest(self.before,self.plan,live)

    def test_preflight_rechecks_live_not_just_receipt_flags(self):
        plan=self.dir/'plan.json';self.write(plan,self.plan)
        self.assertTrue(preflight(self.path,plan,live=self.before)['ready_for_live_edit'])
        live=copy.deepcopy(self.before);live['tracks']['subtitle'][1]['name']='manual edit'
        with self.assertRaisesRegex(ValueError,'revision_preflight_failed'):preflight(self.path,plan,live=live)

    def test_old_plan_hash_rejected(self):
        p=copy.deepcopy(self.plan);p['baseline_fingerprint']='old'
        self.fail('binding','plan_baseline_changed',plan=p)

    def test_scope_excludes_unrelated_source_clip_and_track_edits(self):
        for field,value in [('src',1),('track',2),('path','other.mp4')]:
            a=copy.deepcopy(self.after);a['tracks']['video'][0][field]=value
            with self.subTest(field=field):self.fail('structure','video_source_frame_track_or_outside_scope_change',after=a)

    def test_delete_outside_authorized_marker_window_rejected(self):
        p=copy.deepcopy(self.plan);p['authorized_ranges']=[[200,399]]
        self.fail('structure','outside_authorized',plan=p)

    def test_delete_protected_and_review_turns_rejected(self):
        for update in [{'protected':True},{'action':'review'},{'overlap':True},{'conflict':True}]:
            p=copy.deepcopy(self.plan);p['turns'][1].update(update)
            with self.subTest(update=update):self.fail('content_evidence','protected_or_review',plan=p)
        p=copy.deepcopy(self.plan);p['protected_ranges']=[[250,300]]
        self.fail('structure','protected_range',plan=p)

    def test_picture_of_interpreter_never_overrides_actual_lecturer_speech(self):
        p=copy.deepcopy(self.plan);p['turns'][1]['actual_speakers']=['lecturer'];p['turns'][1]['picture_subjects']=['interpreter']
        self.fail('content_evidence','not_independent_repeat',plan=p)

    def test_four_role_dimensions_and_real_evidence_are_required(self):
        for change in ('dimensions','file','role','missing_overlap'):
            p=copy.deepcopy(self.plan)
            if change=='dimensions':del p['turns'][1]['lip_sync_subjects']
            elif change=='file':p['evidence_files']['e']['sha256']='fabricated'
            elif change=='missing_overlap':del p['turns'][1]['overlap']
            else:p['turns'][1]['role_confirmed']=False
            with self.subTest(change=change):self.assertFalse(self.result(plan=p)['content_evidence_pass'])

    def test_whole_evidence_coverage_is_required(self):
        p=copy.deepcopy(self.plan);p['turns'][1]['start']=201
        self.fail('content_evidence','coverage_missing',plan=p)

    def test_missing_caption_wrong_frame_and_whitespace_change_rejected(self):
        for change in ('missing','frame','space'):
            a=copy.deepcopy(self.after)
            if change=='missing':a['tracks']['subtitle'].pop()
            elif change=='frame':a['tracks']['subtitle'][1]['start']+=1
            else:a['tracks']['subtitle'][0]['name']='甲。 '
            with self.subTest(change=change):self.assertFalse(self.result(after=a)['mechanical_structure_pass'])

    def test_lr_loss_and_audio_link_mismatch_rejected(self):
        for change in ('left','right','link'):
            a=copy.deepcopy(self.after)
            if change=='link':a['tracks']['video'][0]['audio_links']=[]
            else:a['tracks']['audio'][0]['channel_mapping']['track_mapping']['1']['channel_idx']=[1] if change=='right' else [2]
            with self.subTest(change=change):self.assertFalse(self.result(after=a)['mechanical_structure_pass'])

    def test_white_anchor_text_color_position_and_duration_preserved(self):
        for field,value in [('note','changed'),('color','Blue'),('duration',2)]:
            a=copy.deepcopy(self.after);a['markers']['300'][field]=value
            with self.subTest(field=field):self.fail('structure','protected_marker',after=a)
        a=copy.deepcopy(self.after);a['markers']['301']=a['markers'].pop('300')
        self.fail('structure','protected_marker',after=a)

    def test_fixed_event_in_deleted_interval_or_wrong_map_rejected(self):
        for frame,new in [(250,200),(500,301)]:
            p=copy.deepcopy(self.plan);p['fixed_events']=[{'baseline_frame':frame,'final_frame':new}]
            with self.subTest(frame=frame):self.fail('structure','fixed_start',plan=p)

    def test_plain_shot_is_not_anchor_and_duplicate_events_rejected(self):
        mark=dict(color='Blue',duration=1,name='event',note='sync',customData='event')
        anchor={'event_id':'event','purpose':'ordinary_shot','evidence_ref':'e','baseline_frame':600,'frame':400,'marker':mark}
        p=copy.deepcopy(self.plan);p['anchors']=[anchor];a=copy.deepcopy(self.after);a['markers']['400']=mark
        self.fail('structure','no_sync_purpose',plan=p,after=a)
        p['anchors'][0]['purpose']='interaction_resume';p['anchors'].append(copy.deepcopy(p['anchors'][0]))
        self.fail('structure','duplicate_anchor_event',plan=p,after=a)

    def test_asr_flags_never_final_listening_pass(self):
        p=copy.deepcopy(self.plan);p['listening_log_ref']='e';p['heard']=True;p['actual_listening_pass']=True
        self.fail('actual_listening','ASR_is_not_listening',plan=p)
        self.assertFalse(self.result(plan=p,live_before=self.before,live_after=self.after)['final_content_pass'])

    def test_historical_and_audit_reports_never_authorize_writes(self):
        r=self.result(historical=True,live_before=self.before,live_after=self.after)
        self.assertFalse(r['final_content_pass']);self.assertFalse(r['ready_for_live_edit'])
        p=copy.deepcopy(self.plan);p['audit_only']=True;path=self.dir/'plan.json';self.write(path,p)
        with self.assertRaisesRegex(ValueError,'audit_receipt'):preflight(self.path,path,live=self.before)

    def test_feedback_closure_uses_original_ids_not_final_anchor_count(self):
        p=copy.deepcopy(self.plan);p['feedback_marker_ids']=[500];p['feedback']=[{'marker_frame':500,'status':'resolved','evidence_ref':'e'}]
        self.assertTrue(self.result(plan=p)['mechanical_structure_pass'])
        p['feedback']=[];self.fail('structure','not_exhaustive',plan=p)

    def test_human_listening_record_is_version_bound_and_cannot_be_historical_pass(self):
        p=copy.deepcopy(self.plan)
        log={'snapshot_fingerprint':fingerprint(self.after),'method':'human_listening','reviewer':'test-fixture',
             'observed_at':'test-time','evidence_ref':'synthetic-fixture-only','covered_output_frames':[0,800],
             'retained_speech_verified':True,'residual_interpretation':[],
             'joins':[{'frame':200,'speech_intact':True,'picture_pass':True,'av_subtitles_in_sync':True,'evidence_ref':'fixture'}]}
        path=self.dir/'listening.json';self.write(path,log)
        p['listening_log_ref']='listening';p['evidence_files']['listening']={'path':str(path),'sha256':file_sha(path),
            'baseline_fingerprint':self.before['fingerprint'],'kind':'human_listening_log'}
        result=self.result(plan=p,live_before=self.before,live_after=self.after)
        self.assertTrue(result['final_content_pass'])  # Synthetic contract test, never an actual listening claim.
        self.assertFalse(self.result(plan=p,live_before=self.before,live_after=self.after,historical=True)['final_content_pass'])
        log['snapshot_fingerprint']='old';self.write(path,log);p['evidence_files']['listening']['sha256']=file_sha(path)
        self.fail('actual_listening','not_current',plan=p)

    def test_applause_laughter_and_interaction_cannot_hide_under_repeat_label(self):
        for update in ({'interaction':True},{'purpose':'applause'},{'purpose':'laughter'},{'purpose':'meaningful_action'}):
            p=copy.deepcopy(self.plan);p['turns'][1].update(update)
            with self.subTest(update=update):self.fail('content_evidence','protected_or_review',plan=p)

    def test_authorized_nonspeech_trim_is_separate_from_interpreter_deletion(self):
        p=copy.deepcopy(self.plan);t=p['turns'][1];t.update(actual_speakers=['none'],purpose='chapter_card',user_authorized_trim=True)
        self.assertTrue(self.result(plan=p)['content_evidence_pass'])
        t['purpose']='speech';self.assertFalse(self.result(plan=p)['content_evidence_pass'])

    def test_unrelated_nonwhite_marker_cannot_change_without_explicit_authority(self):
        b=copy.deepcopy(self.before);b['markers']['100']={'color':'Blue','duration':1,'name':'human','note':'keep','customData':'x'}
        b['fingerprint']=fingerprint(b);p=copy.deepcopy(self.plan);p['baseline_fingerprint']=b['fingerprint'];p['evidence_files']['e']['baseline_fingerprint']=b['fingerprint'];a=predicted(b,p)
        a['markers']['100']['note']='changed'
        self.fail('structure','out_of_scope_marker_changed',before=b,after=a,plan=p)

    def test_review_is_retained_while_independently_confirmed_deletions_can_proceed(self):
        p=copy.deepcopy(self.plan);p['turns'][2].update(action='review',role_confirmed=False,actual_speakers=['unknown'])
        path=self.dir/'plan.json';self.write(path,p)
        gate=preflight(self.path,path,live=self.before)
        self.assertTrue(gate['ready_for_live_edit']);self.assertTrue(gate['safe_deletions_verified'])
        self.assertFalse(gate['content_evidence_pass']);self.assertFalse(gate['final_content_pass'])

    def test_legacy_anchor_gate_accepts_44_feedback_and_one_final_anchor(self):
        from anchor_review import validate as anchor_validate
        source=self.dir/'source-feedback.json';current=self.dir/'anchor-snapshot.json';review_path=self.dir/'anchor-review.json'
        mark={'color':'Blue','name':'anchor','note':'sync','duration':1,'customData':'event'}
        self.write(source,{'timeline_id':'original-feedback','markers':{str(i):{} for i in range(44)}})
        self.write(current,{'timeline_id':'final','start':0,'end':100,'markers':{'10':mark}})
        review={'snapshot_sha256':file_sha(current),'timeline_id':'final',
                'coverage':{'frames':[0,100],'speakers':True,'interaction_resume':True,'display_and_specific_gestures':True},
                'feedback_snapshot':str(source),'feedback_snapshot_sha256':file_sha(source),'feedback_timeline_id':'original-feedback',
                'feedback':[{'marker_frame':str(i),'status':'resolved','evidence':'fixture'} for i in range(44)],
                'anchors':[{'frame':10,'purpose':'user_requested','evidence':'fixture','marker':mark}],
                'required_user_anchor_frames':[10]}
        self.write(review_path,review);result=anchor_validate(current,review_path)
        self.assertEqual(result['feedback_resolved'],44);self.assertEqual(result['anchor_frames'],[10])
        review['feedback'].pop();self.write(review_path,review)
        with self.assertRaisesRegex(ValueError,'用户反馈'):anchor_validate(current,review_path)

    def test_750_cannot_cross_interpreter_picture_window(self):
        self.assertEqual(expected_duration(2,750),160)
        c={'interaction':True,'picture_windows_by_role':{'lecturer':{'mode':'on_screen','allowed_ranges_ms':[[0,100]],
           'forbidden_ranges_ms':[[100,300]],'evidence_ref':'picture'}},'role_bindings':{'lecturer':{
           'voice_track':'voice','lip_sync_subject':'face','evidence_ref':'binding'}}}
        self.assertIn('dub_overlaps_forbidden_picture',interaction_segment_errors('lecturer',0,160,'voice','face',c))

    def test_multi_role_single_cue_requires_split_not_ratio_guess(self):
        b=copy.deepcopy(self.before);b['tracks']['subtitle']=[dict(track=1,start=100,end=600,src=None,path=None,name='甲乙丙')]
        b['fingerprint']=fingerprint(b);p=copy.deepcopy(self.plan);p.update(baseline_fingerprint=b['fingerprint'],deleted_ranges=[],authorized_ranges=[],allowed_caption_indices=[0])
        for t in p['turns']:t['action']='keep';t['purpose']='interaction';t['protected']=True
        p['evidence_files']['e']['baseline_fingerprint']=b['fingerprint'];a=predicted(b,p)
        self.fail('content_evidence','multiple_speakers_requires_real_turn_split',before=b,after=a,plan=p)
        a['tracks']['subtitle']=[dict(track=1,start=x,end=y,src=None,path=None,name=txt) for x,y,txt in [(100,200,'甲'),(200,400,'乙'),(400,600,'丙')]]
        p['caption_groups']=[{'source_indices':[0],'output_indices':[0,1,2],'source_joiners':[], 'output_joiners':['',''],
            'turn_mapping_reviewed':True,'turn_evidence_ref':'e','segments':[
                {'baseline_range':[x,y],'actual_speaker':role,'voice_track':role+'_voice','lip_sync_subject':role+'_face'}
                for x,y,role in [(100,200,'lecturer'),(200,400,'interpreter'),(400,600,'lecturer')]]}]
        self.assertTrue(self.result(before=b,after=a,plan=p)['content_evidence_pass'])
        p['candidate_subtitles']=copy.deepcopy(a['tracks']['subtitle'])
        source=self.dir/'mixed-source.json';self.write(source,b);p['baseline_snapshot_sha256']=file_sha(source)
        planpath=self.dir/'mixed-plan.json';self.write(planpath,p)
        self.assertTrue(preflight(source,planpath,live=b)['ready_for_live_edit'])
        a['tracks']['subtitle'][1]['name']='改字';self.fail('structure','original_text_not_restored',before=b,after=a,plan=p)


if __name__=='__main__':unittest.main()
