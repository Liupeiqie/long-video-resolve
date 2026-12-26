from pathlib import Path
from tempfile import TemporaryDirectory
from copy import deepcopy
import unittest

import fine_short_shots as f
from test_fine_silence import fixture
from resolve_revision import fingerprint


class ShortShots(unittest.TestCase):
    def test_continuous_native_source_technical_splits_are_one_shot(self):
        with TemporaryDirectory() as tmp:
            h,p,s,r=fixture(Path(tmp));video=s['tracks']['video'][0]
            s['tracks']['video']=[{**video,'end':1050},{**video,'start':1050,'src':50}]
            s['fingerprint']=fingerprint(s)
            p['placements']=[{'media':h['segments'][0]['video'],'cuts':[]}]
            self.assertEqual(f.scan(s,h,p)['short_shots'],[])

    def test_baked_in_scene_boundary_finds_three_frame_flash_and_requires_resolution(self):
        with TemporaryDirectory() as tmp:
            h,p,s,r=fixture(Path(tmp));p['placements']=[{'media':h['segments'][0]['video'],'cuts':[10,13]}]
            report=f.scan(s,h,p)
            self.assertEqual([x['frames'] for x in report['short_shots']],[[1000,1010],[1010,1013]])
            with self.assertRaisesRegex(ValueError,'缺逐项'):f.check_outcomes(report,[],s)

    def test_v3_must_actually_cover_flash_not_just_have_a_marker(self):
        with TemporaryDirectory() as tmp:
            h,p,s,r=fixture(Path(tmp));p['placements']=[{'media':h['segments'][0]['video'],'cuts':[10,13]}]
            s['tracks']['video'].append({'track':3,'path':'audience','src':0,'start':1000,'end':1013})
            s['fingerprint']=fingerprint(s);report=f.scan(s,h,p)
            rows=[{'frames':c['frames'],'resolution':'covered','reason':'fixture covering',
                   'evidence':'fixture only','actual_playback_checked':True,'v3_visible_verified':True}
                  for c in report['short_shots']]
            self.assertTrue(f.check_outcomes(report,rows,s))
            rows[0]['v3_visible_verified']=False
            with self.assertRaisesRegex(ValueError,'可见'):f.check_outcomes(report,rows,s)

    def test_native_meaningful_short_picture_can_remain_with_evidence(self):
        with TemporaryDirectory() as tmp:
            h,p,s,r=fixture(Path(tmp));p['placements']=[{'media':h['segments'][0]['video'],'cuts':[50]}]
            report=f.scan(s,h,p)
            rows=[{'frames':c['frames'],'resolution':'meaningful-native-shot','required_picture_verified':True,
                   'reason':'fixture silent smile','evidence':'fixture only','actual_playback_checked':True}
                  for c in report['short_shots']]
            self.assertTrue(f.check_outcomes(report,rows,s))
            rows[0]['resolution']='marked-pending'
            with self.assertRaisesRegex(ValueError,'无效短残镜'):f.check_outcomes(report,rows,s)
