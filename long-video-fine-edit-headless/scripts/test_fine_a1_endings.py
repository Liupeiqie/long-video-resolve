from pathlib import Path
from unittest import TestCase

import numpy as np

from fine_a1_continuity import A1Continuity, relative_energy
from fine_a1_dynamics import speech_support
from fine_a1_endings import ending_regressions, plan_endings
from fine_timeline import PROVENANCE, rebind


class A1EndingTest(TestCase):
    def setUp(self):
        path = str(Path(__file__).resolve())
        rows = [(0,88,3.5),(88,101,7.),(101,120,9.),(120,240,4.)]
        audio = [dict(path=path,track=1,start=a,end=b,src=a,gain_db=g) for a,b,g in rows]
        self.model = rebind(dict(provenance=PROVENANCE,settings={'timelineFrameRate':'50'}, sources={},
                                 start=0,end=240,main_frames=240, tracks={
                                     'audio':audio,'subtitle':[],
                                     'video':[dict(path=path,track=1,start=0,end=240,src=0)]}))
        self.energy = np.full(240,.015)
        self.energy[88:101] = .0045 * 10**.7
        self.energy[101:115] = .0045 * 10**.9
        self.energy[115:120] = 3e-6
        self.energy[120:] = .02
        voiced = self.energy>6e-5
        self.report = {'a1_speaking_turns':[dict(frames=[0,120],speaker='first'),
                                           dict(frames=[120,240],speaker='second')],
                       'a1_join_support':speech_support(voiced,voiced,np.zeros(240,dtype=bool)),
                       'a1_cut_measurements':[dict(frame=a,continuous_source=a!=120) for a,_,_ in rows[1:]]}

    def test_caps_cumulative_gain_through_two_ending_clips(self):
        audit = A1Continuity(self.model,self.report,self.energy)
        result,changes = plan_endings(self.model,audit)
        self.assertEqual([row['frame'] for row in changes],[120])
        before,after = self.model['tracks']['audio'],result['tracks']['audio']
        self.assertEqual(before[0],after[0])
        self.assertEqual(before[-1],after[-1])
        self.assertEqual([max(v for _,v in c['gain_keyframes']) for c in after[1:3]],[4.5,4.5])
        output = self.energy.copy()
        for old,new in zip(before,after):
            a,b = old['start'],old['end']
            output[a:b] = relative_energy(output[a:b],old,new)
        self.assertFalse(ending_regressions(audit,output,changes))

    def test_keeps_natural_emphasis_and_human_gain_overrides(self):
        for clip in self.model['tracks']['audio']:
            clip['gain_db'] = 3.5
        self.assertFalse(plan_endings(self.model,A1Continuity(self.model,self.report,self.energy))[1])
        self.setUp()
        audit = A1Continuity(self.model,self.report,self.energy,protected=[(101,120)])
        self.assertFalse(plan_endings(self.model,audit)[1])
