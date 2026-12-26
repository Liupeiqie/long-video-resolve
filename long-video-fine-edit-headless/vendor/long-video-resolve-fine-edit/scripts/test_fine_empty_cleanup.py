"""Synthetic content evidence tests; these do not certify real breath classification."""
from pathlib import Path
from tempfile import TemporaryDirectory
from copy import deepcopy
import unittest

import fine_silence as f
from fine_content_evidence import CHECKS,POLICY
from test_fine_silence import fixture
from delivery_plan import adopt,record
from course_workflow import write
from resolve_revision import fingerprint


def decide(root, review, frames, **extra):
    proof={'policy':POLICY,'binding':review['binding'],'source_reference':review['source_reference'],
           'tracks':{k:v['pcm'] for k,v in review['tracks'].items()},'frames':frames,
           'audio_class':'background-only','method':'local-agent-av-review',
           **{k:True for k in CHECKS},**{k:'Synthetic fixture, not actual listening.' for k in
                ('audio_evidence','picture_evidence','content_evidence','tail_evidence')},**extra}
    path=root/'empty-proof.json';write(path,proof);review['empty_content']=[record(path)]
    return path


class EmptyCleanup(unittest.TestCase):
    def test_noise_and_breath_do_not_veto_confirmed_empty_content(self):
        for cls in ('background-only','breath-only'):
            with self.subTest(cls=cls),TemporaryDirectory() as tmp:
                root=Path(tmp);h,p,s,r=fixture(root,loud_a2=1100)
                self.assertEqual(f.make_plan(h,p,s,r)['remove_frames'],[])
                decide(root,r,[1010,1030],audio_class=cls)
                plan=f.make_plan(h,p,s,r)
                self.assertEqual(plan['remove_frames'],[[1010,1030]])
                self.assertFalse(plan['checks'][0]['measurements']['A2']['passed'])
                self.assertEqual(plan['checks'][0]['decision_route'],'confirmed-empty-content')
                self.assertFalse(plan['applied'])

    def test_three_frame_remnant_is_removed_without_leaving_six_frames(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root)
            s['markers']['10']['duration']=3;s['fingerprint']=fingerprint(s)
            r['binding']['timeline_revision']=s['fingerprint'];decide(root,r,[1010,1013])
            plan=f.make_plan(h,p,s,r)
            self.assertEqual(plan['remove_frames'],[[1010,1013]])
            self.assertEqual(plan['predicted']['end'],1107)
            self.assertEqual(plan['predicted']['tracks']['subtitle'][0]['name'],'目标语\n中文')

    def test_all_protected_events_including_silent_smile_still_win(self):
        from fine_source_reference import NATIVE_EVENTS
        for kind in sorted(NATIVE_EVENTS):
            with self.subTest(kind=kind),TemporaryDirectory() as tmp:
                root=Path(tmp);h,p,s,r=fixture(root,source_kind=kind)
                decide(root,r,[1010,1030])
                self.assertEqual(f.make_plan(h,p,s,r)['remove_frames'],[])

    def test_chinese_speech_clock_does_not_protect_fully_expressed_target_wait(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root,source_kind='speech')
            decide(root,r,[1010,1030])
            self.assertEqual(f.make_plan(h,p,s,r)['remove_frames'],[])
            decide(root,r,[1010,1030],source_content_represented=True)
            self.assertEqual(f.make_plan(h,p,s,r)['remove_frames'],[[1010,1030]])

    def test_vad_only_stale_or_incomplete_claims_do_not_authorize_deletion(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root)
            for extra in ({'required_picture_absent':False},{'method':'vad-only'},
                          {'binding':{**r['binding'],'timeline_revision':'stale'}},
                          {'method':'verified-local-classifier-and-av-review','classification':{'path':'missing','sha256':'x'}}):
                decide(root,r,[1010,1030],**extra)
                with self.assertRaises((ValueError,FileNotFoundError)):f.make_plan(h,p,s,r)

    def test_red_noise_can_be_reclassified_without_a_second_user_request(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root,loud_a2=1100)
            s['markers']['10']['color']='Red';s['fingerprint']=fingerprint(s)
            r['binding']['timeline_revision']=s['fingerprint'];decide(root,r,[1010,1030])
            self.assertEqual(f.make_plan(h,p,s,r)['remove_frames'],[[1010,1030]])

    def test_must_recover_caption_pairing_before_a_complete_cue_collapses(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root);decide(root,r,[1040,1060])
            plan=f.make_plan(h,p,s,r)
            row=next(x for x in plan['checks'] if x['frames']==[1040,1060])
            self.assertIn('完整字幕会归零',row['reasons'][0])
            self.assertNotIn([1040,1060],plan['remove_frames'])

    def test_uploaded_rough_hash_must_match_actual_return_task(self):
        from course_plan import load
        from fine_source_reference import original_basis
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root)
            registry=load(root/'return-tasks.json');registry['fixture']['base_sha256']='wrong'
            write(root/'return-tasks.json',registry)
            with self.assertRaisesRegex(ValueError,'上传粗剪文件哈希'):original_basis(h,load(root/'course.json'))


if __name__=='__main__':unittest.main()
