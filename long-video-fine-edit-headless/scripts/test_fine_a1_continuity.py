from pathlib import Path
from unittest import TestCase

import numpy as np

from fine_a1_continuity import A1Continuity
from fine_a1_dynamics import speech_support
from fine_a1_join import gain_values
from fine_timeline import PROVENANCE, rebind


class A1ContinuityTest(TestCase):
    def fixture(self, clips):
        path = str(Path(__file__).resolve())
        audio = [dict(path=path, track=1, start=a, end=b, src=a, gain_db=g) for a,b,g in clips]
        model = rebind(dict(provenance=PROVENANCE, settings={'timelineFrameRate':'50'}, sources={},
                            start=0, end=240, main_frames=240,
                            tracks={'audio':audio,'video':[dict(path=path,track=1,start=0,end=240,src=0)],
                                    'subtitle':[]}))
        active = np.ones(240, dtype=bool)
        report = {'a1_join_support':speech_support(active,active,~active),
                  'a1_cut_measurements':[dict(frame=a,continuous_source=True, content='speech',
                                              windows=[(a-8,a),(a,a+8)],voiced_masks=[[True]*8,[True]*8])
                                         for a,_,_ in clips[1:]]}
        return model,report

    def test_short_clip_considers_both_neighboring_levels(self):
        model,report = self.fixture([(0,95,0.),(95,130,6.),(130,240,0.)])
        energy = np.full(240,.01)
        energy[95:130] *= 10**.6

        audit = A1Continuity(model,report,energy)
        edited,changes,_ = audit.plan(model)
        self.assertEqual([row['clip_start'] for row in changes],[95])
        self.assertEqual(edited['tracks']['audio'][0],model['tracks']['audio'][0])
        self.assertEqual(edited['tracks']['audio'][2],model['tracks']['audio'][2])
        self.assertLess(gain_values(edited['tracks']['audio'][1],10),6.)
        worse = energy.copy()
        worse[95:130] *= 10**.3
        self.assertEqual(audit.regressions(worse,interior=False),[95,130])

    def test_finds_gain_amplified_peak_inside_a_clip(self):
        model,report = self.fixture([(0,240,0.)])
        clip = model['tracks']['audio'][0]
        clip['gain_keyframes'] = [[0,0.],[104,0.],[105,6.],[108,6.],[110,0.],[239,0.]]
        energy = .01 * 10 ** (gain_values(clip,np.arange(240)+.5)/10)

        audit = A1Continuity(model,report,energy)
        _,changes,_ = audit.plan(model)
        self.assertTrue(any(row['reason']=='short-peak' and 104 <= row['frame'] <= 110 for row in changes))
        del clip['gain_keyframes']
        natural = A1Continuity(model,report,energy)
        self.assertFalse(natural.plan(model)[1])


    def test_one_frame_clip_uses_voiced_windows_for_rollback(self):
        model, report = self.fixture([(0,99,0.),(99,100,0.),(100,240,0.)])
        original = np.full(240,.01)
        audit = A1Continuity(model, report, original)
        preview = original.copy()
        preview[99] *= .25
        self.assertGreater(audit.gap(preview,100),5.)
        self.assertEqual(audit.regressions(preview,interior=False),[])
        preview[100:] *= 2.7
        self.assertIn(100,audit.regressions(preview,interior=False))
