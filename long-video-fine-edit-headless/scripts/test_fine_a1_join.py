from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import wave

import numpy as np

from fine_a1_dynamics import speech_support
from fine_a1_join import gain_values, plan_joins, render_join_pcm
from fine_timeline import PROVENANCE, rebind


class ExistingA1JoinTests(TestCase):
    def fixture(self):
        model = rebind({'provenance':PROVENANCE, 'settings':{'timelineFrameRate':'50'}, 'sources':{},
                        'start':0, 'end':80, 'main_frames':80,
                        'tracks':{'audio':[dict(path=str(Path(__file__).resolve()), track=1, start=a, end=b,
                                                src=a, gain_db=g) for a,b,g in [(0,40,0),(40,80,4)]],
                                  'video':[dict(path=str(Path(__file__).resolve()), track=1, start=0,end=80,src=0)],
                                  'subtitle':[]}})
        active=np.ones(80,dtype=bool)
        report={'a1_join_support':speech_support(active,active,~active),
                'a1_cut_measurements':[{'frame':40,'content':'speech','continuous_source':True,
                                        'windows':[[32,40],[40,48]],'voiced_masks':[[True]*8,[True]*8],
                                        'delta_lu':4.,'gain_step_db':4.,'without_gain_delta_lu':0.,
                                        'speech_lufs':[-24.,-20.]}]}
        energy=np.r_[np.full(40,.01),np.full(40,.01*10**.4)]
        return model,report,energy

    def test_ramp_only_changes_the_two_edges_and_samples_in_them(self):
        model,report,energy=self.fixture()
        result,edits=plan_joins(model,report,energy)
        self.assertEqual(len(edits),2)
        left,right=result['tracks']['audio']
        self.assertEqual(gain_values(left,39),gain_values(right,0))
        self.assertEqual(gain_values(left,25),0)
        self.assertEqual(gain_values(right,15),4)
        for a,b in zip(model['tracks']['audio'],result['tracks']['audio'],strict=True):
            self.assertEqual(a,{k:v for k,v in b.items() if k!='gain_keyframes'})
        self.assertEqual(model['tracks']['video'],result['tracks']['video'])
        with TemporaryDirectory() as tmp:
            source=Path(tmp)/'prior.wav'
            path=Path(tmp)/'curve.wav'
            expected=np.full((80*960,2),30_000_000,dtype='<i4')
            with wave.open(str(source),'wb') as wav:
                wav.setparams((2,4,48000,0,'NONE','not compressed'))
                wav.writeframes(expected.tobytes())
            render_join_pcm(source,model,result,path)
            with wave.open(str(path),'rb') as wav:
                observed=np.frombuffer(wav.readframes(wav.getnframes()),dtype='<i4').reshape(-1,2)
            self.assertTrue(np.array_equal(observed[:25*960],expected[:25*960]))
            self.assertTrue(np.array_equal(observed[55*960:],expected[55*960:]))
            self.assertGreater(observed[40*960-1,0],expected[40*960-1,0])
            self.assertLess(observed[40*960,0],expected[40*960,0])

    def test_natural_gain_changes_and_protected_joins_are_left_alone(self):
        model,report,energy=self.fixture()
        self.assertEqual(plan_joins(model,report,energy,protected=[(39,41)]),(model,[]))
        report['a1_cut_measurements'][0]['without_gain_delta_lu']=3.5
        self.assertEqual(plan_joins(model,report,energy),(model,[]))

    def test_scans_past_the_cut_when_the_edge_windows_match(self):
        model,report,_=self.fixture()
        model['tracks']['audio'][1]['gain_db']=6.
        report['a1_cut_measurements'][0].update(delta_lu=0., gain_step_db=6.,
                                               without_gain_delta_lu=-6., speech_lufs=[-20.691]*2)
        energy=np.full(80,.01)
        energy[40:52]=[.005,.004,.003,.005,.007,.012,.017,.027,.030,.030,.024,.013]

        result,edits=plan_joins(model,report,energy)

        self.assertEqual(len(edits),1)
        spike=edits[0]['spike']
        self.assertEqual(spike['frame'],40)
        self.assertEqual(spike['frames'],[47,51])
        self.assertEqual(result['tracks']['audio'][0],model['tracks']['audio'][0])
        right=result['tracks']['audio'][1]
        self.assertLess(gain_values(right,8),5.)
        self.assertEqual(gain_values(right,0),6.)
        self.assertEqual(gain_values(right,20),6.)
        self.assertEqual(plan_joins(model,report,energy,protected=[(47,51)]),(model,[]))
        report['a1_cut_measurements'][0]['gain_step_db']=0.
        self.assertEqual(plan_joins(model,report,energy),(model,[]))
