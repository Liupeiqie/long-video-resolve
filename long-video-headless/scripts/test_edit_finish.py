"""Regression contracts for complete join coverage; no live Resolve operations."""
import copy
import json
from fractions import Fraction
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from course_plan import make_edit, sha, verified_caption_padding
from edit_finish import catalog, choose_boundary, intro_boundary, check_finish, POLICY
from resolve_revision import fingerprint


def write(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8');return str(path)


def evidence(bundle,root,ref,kind,data):
    data={'baseline_fingerprint':bundle['baseline_fingerprint'],**data}
    path=Path(root)/(ref+'.json');write(path,data)
    bundle.setdefault('evidence_files',{})[ref]={'path':str(path),'sha256':sha(path),'kind':kind,
        'baseline_fingerprint':bundle['baseline_fingerprint']}


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.bundle={'baseline_fingerprint':'fixture'};self.turn={'end':706,'intro_boundary_ref':'intro'}
        self.proof=dict(confirmed=True,evidence_ref='fixture',reviewed_range=[0,800],frame_accurate=True,
            first_retained_frame=706,last_packaging_frame=703,first_required_audio_frame=718,
            retained_opening_role='host',host_intro_and_gifts_preserved=True,packaging_absent_after_cut=True)
    def check(self):
        evidence(self.bundle,self.root,'intro','intro_boundary_review',self.proof)
        return intro_boundary(self.turn,self.bundle)
    def test_exact_packaging_boundary_preserves_host(self):self.assertTrue(self.check()['confirmed'])
    def test_coarse_boundary_leaving_title_is_rejected(self):
        self.turn['end']=459;self.proof['first_retained_frame']=459
        with self.assertRaisesRegex(ValueError,'intro_boundary'):self.check()
    def test_boundary_into_host_speech_is_rejected(self):
        self.turn['end']=720;self.proof['first_retained_frame']=720
        with self.assertRaises(ValueError):self.check()
    def test_no_contact_sheet_only_or_unchecked_after_cut(self):
        for key in ('frame_accurate','host_intro_and_gifts_preserved','packaging_absent_after_cut'):
            with self.subTest(key=key):
                old=self.proof[key];self.proof[key]=False
                with self.assertRaises(ValueError):self.check()
                self.proof[key]=old
    def test_changed_evidence_and_wrong_baseline_rejected(self):
        self.check();Path(self.bundle['evidence_files']['intro']['path']).write_bytes(b'{}')
        with self.assertRaisesRegex(ValueError,'hash_changed'):intro_boundary(self.turn,self.bundle)
        self.check();self.bundle['baseline_fingerprint']='different'
        with self.assertRaises(ValueError):intro_boundary(self.turn,self.bundle)
    def test_audio_safe_scene_snap_ignores_subtitle_end(self):
        r=choose_boundary(10,20,50,[499,502,506],postroll=.10);self.assertEqual(r['cut_start_frame'],502)
        self.assertGreaterEqual(r['cut_start_frame'],r['audio_end_frame'])
        self.assertLessEqual(r['cut_end_frame'],r['next_audio_onset_frame'])
    def test_default_boundary_adds_no_inaudible_postroll(self):
        result=choose_boundary(10,20,50,[499,502,506])
        self.assertEqual(result['cut_start_frame'],500)

    def test_no_safe_window_does_not_guess(self):
        with self.assertRaises(ValueError):choose_boundary(10,10.1,25)
    def test_silent_tail_limit_scales_with_frame_rate(self):
        row=dict(purpose='subtitle_silent_tail',start=100,end=160,actual_speakers=['lecturer'],meaningful=False,
                 protected=False,overlap=False,conflict=False,interaction=False,evidence={'audio':'raw'})
        raw=dict(confirmed=True,evidence_ref='fixture',caption_tail_trim=[100,160],measured_audio_end_frame=95,
                 preserve_source_subtitle_text=True)
        with patch('speech_junctions.artifact',return_value=raw):
            with self.assertRaises(ValueError):verified_caption_padding(row,{},[{'start':0,'end':160}],25)
            self.assertTrue(verified_caption_padding(row,{},[{'start':0,'end':160}],30))
    def test_micro_catalog_has_every_1_to_5_frame_piece(self):
        spans=[];out=0
        for n in range(1,6):spans.append([out,out+n,out,1]);out+=n
        result=catalog({'retained':spans,'frames':out,'joins':[1,3,6,10]},50)
        self.assertEqual(len(result['short_clips']),5);self.assertTrue(all(x['micro_picture_candidate'] for x in result['short_clips']))
        self.assertEqual(len(result['joins']),4)
    def test_short_review_uses_seconds_for_fractional_rates(self):
        x=catalog({'retained':[[0,72,0,1]],'frames':72,'joins':[]},'30000/1001')
        self.assertEqual(len(x['short_clips']),1);self.assertFalse(x['short_clips'][0]['forced_review'])


class FinishTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.edit={'retained':[[0,250,0,1],[300,305,250,1],[305,750,255,1]],'frames':700,'joins':[250],'baseline_fingerprint':'source-fixture'}
        self.snap={'project_id':'p','timeline_id':'t','start':0,'end':700,'settings':{'timelineFrameRate':'50'},
                   'sources':{'course.mov':{'sha256':'fixture'}}}
        self.snap['tracks']={k:[dict(start=o,end=o+b-a,src=a,track=t if k=='video' else 1,path='course.mov')
                                for a,b,o,t in self.edit['retained']] for k in ('video','audio')}
        self.snap['tracks']['subtitle']=[]
        self.snap['markers']={}
        self.snap['fingerprint']=fingerprint(self.snap)
        self.readback=dict(mechanical_structure_pass=True,safe_deletions_verified=True,speech_boundary_policy_verified=True,
            live_readback_verified=True,content_evidence_pass=True,baseline_fingerprint='source-fixture',project_id='p',timeline_id='t',candidate_fingerprint=self.snap['fingerprint'])
        self.edit_path=write(self.root/'edit.json',self.edit);self.snap_path=write(self.root/'snap.json',self.snap)
        self.readback_path=write(self.root/'readback.json',self.readback)
        self.review=dict(policy=POLICY,edit_sha256=sha(self.edit_path),candidate_fingerprint=self.snap['fingerprint'],
            baseline_fingerprint=self.snap['fingerprint'],checks=[],repairable_issues_remaining=[])
        for item in catalog(self.edit,50)['joins']+catalog(self.edit,50)['short_clips']:
            ref=item['id'].replace(':','-');decision='keep_verified'
            self.review['checks'].append({'id':item['id'],'decision':decision,'evidence_ref':ref})
            evidence(self.review,self.root,ref,'edit_finish_review',dict(item_id=item['id'],decision=decision,
                confirmed=True,evidence_ref='fixture',speech_release_intact=True,next_onset_intact=True,
                picture_continuity_checked=True,subtitle_text_intact=True,av_subtitles_in_sync=True,reviewed_output_range=[200,300]))
    def check(self,**kw):
        p=write(self.root/'review.json',self.review)
        return check_finish(self.edit_path,self.snap_path,p,self.readback_path,**kw)
    def test_complete_machine_finish_does_not_claim_human_listening(self):
        result=self.check();self.assertTrue(result['finish_pass']);self.assertFalse(result['final_pass'])
        self.assertFalse(result['live_readback_verified']);self.assertEqual(result['short_clips_checked'],1)
    def test_missing_one_join_or_micro_clip_blocks_handoff(self):
        self.review['checks'].pop()
        with self.assertRaisesRegex(ValueError,'not_exhaustive'):self.check()
    def test_review_status_does_not_close_repairable_issue(self):
        self.review['checks'][0]['decision']='review'
        with self.assertRaisesRegex(ValueError,'unfinished_edit_issue'):self.check()
    def test_remaining_repairable_issue_blocks_handoff(self):
        self.review['repairable_issues_remaining']=['flash']
        with self.assertRaisesRegex(ValueError,'repairable_issues_remain'):self.check()
    def test_old_finish_report_cannot_pass_changed_live_timeline(self):
        with patch('resolve_revision.read_live',return_value={}),self.assertRaisesRegex(ValueError,'finish_live_changed'):
            self.check(live=True)
    def test_live_readback_required_for_live_handoff(self):
        with patch('resolve_revision.read_live',return_value=self.snap):self.assertTrue(self.check(live=True)['live_readback_verified'])
    def test_historical_source_report_rejected(self):
        self.readback['historical_regression']=True;write(Path(self.readback_path),self.readback)
        with self.assertRaisesRegex(ValueError,'source_readback_not_passed'):self.check()
    def test_unregistered_picture_repair_cannot_pass(self):
        self.review['checks'][1]['decision']='picture_repaired'
        # A renamed decision alone also invalidates its independent evidence.
        with self.assertRaises(ValueError):self.check()

    def test_short_shot_gate_uses_single_existing_live_readback(self):
        from rough_feedback import short_audience
        from short_shots import verify_short_shots
        from picture_cleanup import make_plan

        self.review['checks'] = self.review['checks'][:1]
        scenes = {'shots':[{'start':0, 'end':750, 'class':'lecturer'}]}
        scene_path = write(self.root/'scenes.json', scenes)
        self.edit['scenes_sha256'] = sha(scene_path)
        write(Path(self.edit_path), self.edit)
        self.review['edit_sha256'] = sha(self.edit_path)
        plan = make_plan(self.snap,{'baseline_fingerprint':self.snap['fingerprint']},
                         scenes=scenes,scope={'turns':[]})
        plan_path = write(self.root/'picture.json', plan)
        scan_path = write(self.root/'cleanup.json', dict(fingerprint=self.snap['fingerprint'], timeline_id='t',
            video_items_scanned=3, short_audience=short_audience(self.snap), no_subtitle_regions=[], dark_entries=[]))
        with patch('resolve_revision.read_live', return_value=self.snap) as read_live, \
                patch('short_shots.verify_short_shots', wraps=verify_short_shots) as verify:
            result = self.check(live=True, picture_plan=plan_path, picture_baseline=self.snap_path,
                                cleanup_scan=scan_path, scenes_path=scene_path)
        read_live.assert_called_once_with('p', 't')
        verify.assert_called_once_with(self.snap, scenes, plan)
        self.assertTrue(result['final_pass'])
        self.assertEqual(result['retained_short_shots'], [])


class ShortPictureTests(unittest.TestCase):
    def setUp(self):
        import short_shots

        self.shorts = short_shots
        self.shots = [
            {'start':0, 'end':240, 'class':'lecturer'},
            {'start':240, 'end':500, 'class':'audience'},
            {'start':500, 'end':740, 'class':'lecturer'},
        ]
        self.retained = [[0,240,0,1], [489,500,240,2], [511,740,251,1]]
        self.silent = dict(start=489, end=500, action='keep', actual_speakers=['none'],
                           role_confirmed=True, purpose='empty_picture')
        self.rows = [dict(row, path='course.mov', name='course.mov') for row in short_shots.from_retained(self.retained)]
        self.rate = Fraction(50)
        self.before = {'settings':{'timelineFrameRate':'50'}, 'markers':{}, 'end':740,
                       'tracks':{'video':self.rows}}

    def test_only_confirmed_complete_silence_allows_ripple(self):
        edit = {'retained':self.retained, 'deleted':[[240,489]], 'speech_junctions_verified':[]}
        for turns, subtitles, protected, wanted in (
            ([], [], [], []),
            ([dict(self.silent, end=499)], [], [], []),
            ([self.silent], [[488,490]], [], []),
            ([self.silent], [], [[499,501]], []),
            ([self.silent], [], [], [[489,500]]),
        ):
            with self.subTest(turns=turns, subtitles=subtitles, protected=protected):
                trims = self.shorts.trim_plan(edit, self.shots, turns, subtitles, self.before, protected=protected)
                self.assertEqual([span for trim in trims for span in trim['source_ranges']], wanted)

    def test_visible_picture_repeats_and_backjumps_still_fail(self):
        issues = self.shorts.picture_join_issues([
            dict(path='course.mov', start=0, end=20, src=50),
            dict(path='course.mov', start=20, end=30, src=60),
            dict(path='course.mov', start=30, end=40, src=10)])
        self.assertEqual([r['kind'] for r in issues],['repeat','backjump'])

    def test_trim_v1_strictly_below_one_second_requires_current_av_evidence(self):
        shots = [{'start':0,'end':200,'class':'lecturer'},
                 {'start':200,'end':249,'class':'lecturer'},
                 {'start':249,'end':740,'class':'lecturer'}]
        retained = [[0,200,0,1],[200,249,200,1],[249,740,249,1]]
        edit = {'retained':retained,'deleted':[],'speech_junctions_verified':[]}
        turn = dict(self.silent,start=200,end=250,protected=False,interaction=False,overlap=False,
                    conflict=False,evidence={'audio':'a','picture':'p'})
        with tempfile.TemporaryDirectory() as tmp:
            bundle = {'baseline_fingerprint':'fixture'}
            for key, kind in [('a','raw_audio_analysis'),('p','continuous_picture_review')]:
                evidence(bundle,tmp,key,kind,{'reviewed_range':[200,250],'confirmed':True,'evidence_ref':'fixture'})
            def trims(s=shots,e=edit,sub=(),intent=None):
                return self.shorts.trim_plan(e,s,[turn],sub,self.before,
                                             evidence=bundle,authorized=intent)
            result = trims()
            self.assertEqual([(x['kind'],x['source_ranges']) for x in result],
                             [('v1_subsecond',[[200,249]])])
            self.assertEqual(trims(sub=[[248,249]]),[])
            self.assertEqual(trims(intent=[[201,250]]),[])
            longer = [{'start':200,'end':250,'class':'lecturer'},{'start':250,'end':740,'class':'lecturer'}]
            self.assertEqual(trims([shots[0],*longer],{**edit,'retained':[[0,200,0,1],[200,250,200,1],[250,740,250,1]]}),[])
            baseline = {**self.before,'tracks':{'video':[
                {'start':r['start'],'end':r['end'],'track':1} for r in shots]}}
            scope = {**bundle,'automatic_short_trims':result,
                     'turns':self.shorts.apply_trims([turn],result)}
            self.shorts.validate_trims(baseline,scope)
            with self.assertRaisesRegex(ValueError,'未经授权'):
                self.shorts.validate_trims(baseline,{**scope,'authorized_ranges':[[201,250]]})
            Path(bundle['evidence_files']['p']['path']).write_text('{}')
            self.assertEqual(trims(),[])
            with self.assertRaisesRegex(ValueError,'同版|本版'):
                self.shorts.validate_trims(baseline,scope)

if __name__=='__main__':unittest.main()
