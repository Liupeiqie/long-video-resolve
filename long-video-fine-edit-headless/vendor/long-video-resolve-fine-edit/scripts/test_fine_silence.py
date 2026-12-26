import tempfile
from pathlib import Path
import unittest
import wave

import fine_silence as f
from resolve_revision import fingerprint


def fixture(root, loud_a2=0, second_track=True, source_kind='waiting'):
    from test_fine_source_reference import fixture as source_fixture
    from fine_source_reference import prepare
    handoff,course,source_review=source_fixture(root,'蒙语',kind=source_kind)
    source_reference=prepare(root,handoff,course,source_review)
    process={'handoff_id':'h','project_id':'p','timeline_id':'t','main_frames':100}
    snapshot={'project_id':'p','timeline_id':'t','provenance':'resolve-sdk-live','settings':{'timelineFrameRate':'25'},
              'start':1000,'end':1110,'track_meta':{'video':[],'audio':[],'subtitle':[]},
              'tracks':{'video':[{'track':1,'path':'return','src':0,'start':1000,'end':1100,'audio_links':[[1000,1100]]},
                                 {'track':3,'path':'audience','src':0,'start':1100,'end':1110}],
                        'audio':[{'track':i,'path':'return','src':0,'start':1000,'end':1100} for i in (1,2)],
                        'subtitle':[{'track':1,'name':'目标语\n中文','start':1040,'end':1060}]},
              'markers':{'10':{'color':'Blue','name':'Blue verified candidate','duration':20},
                         '42':{'color':'Blue','name':'subtitle','duration':18},
                         '61':{'color':'Red','name':'Red protect','duration':18},
                         '80':{'color':'Blue','name':'possible applause','duration':18}}}
    snapshot['fingerprint']=fingerprint(snapshot)
    review={'binding':{'handoff_id':'h','project_id':'p','timeline_id':'t','timeline_revision':snapshot['fingerprint'],'language':'蒙语'},
            'main_frames':[1000,1100],'protection_scan_complete':True,'protection_evidence':'audition and actual decoded tracks',
            'protected':[{'frames':[1083,1090],'reason':'保护掌声','evidence':'fixture applause'}],'tracks':{}}
    for track in ('A1','A2') if second_track else ('A1',):
        path=root/(track+'.wav')
        with wave.open(str(path),'wb') as pcm:
            pcm.setnchannels(2); pcm.setsampwidth(3); pcm.setframerate(8000)
            row=bytes(3)+(loud_a2 if track=='A2' else 0).to_bytes(3,'little',signed=True)
            pcm.writeframes(row*32000)
        review['tracks'][track]={'source':'current-timeline-isolated-track','frames':[1000,1100],
                                  'evidence':'from current two track stems','pcm':f.record(path)}
    video=handoff['segments'][0]['video']['path']
    for kind in ('video','audio'):
        for row in snapshot['tracks'][kind]:
            if row['path']=='return':row['path']=video
    snapshot['fingerprint']=fingerprint(snapshot)
    review['binding']['timeline_revision']=snapshot['fingerprint']
    review['source_reference']=f.record(source_reference)
    return handoff,process,snapshot,review


class BlueSilence(unittest.TestCase):
    def test_safe_blue_ripple_plans_all_tracks_markers_and_caps(self):
        with tempfile.TemporaryDirectory() as d:
            plan=f.make_plan(*fixture(Path(d)))
            self.assertFalse(plan['applied'])
            self.assertEqual(plan['remove_frames'],[[1019,1027]])
            self.assertEqual(plan['tail_policy']['extra_outgoing_tail_frames'],6)
            self.assertEqual(plan['predicted']['end'],1102)
            self.assertEqual(plan['predicted']['tracks']['subtitle'][0]['start'],1032)
            self.assertEqual(plan['predicted']['tracks']['subtitle'][0]['name'],'目标语\n中文')
            self.assertEqual(plan['predicted']['tracks']['video'][-1]['start'],1092)
            self.assertEqual(plan['predicted']['tracks']['video'][1]['audio_links'],[[1019,1092]])
            self.assertEqual(plan['predicted']['markers']['19']['name'],'[已处理] 静音已删')
            self.assertEqual([r['reasons'] for r in plan['retained']],[['命中字幕覆盖'],['红标不自动删'],['保护掌声']])
    def test_missing_track_loud_nonzero_and_stale(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for level in (400,1100):  # 400 fails only RMS; 1100 also fails peak; channel 2 only.
                plan=f.make_plan(*fixture(root,level))
                self.assertEqual(plan['remove_frames'],[])
                self.assertIn('双阈值',plan['retained'][0]['reasons'][0])
                self.assertTrue(plan['retained'][0]['measurements']['A1']['passed'])
                self.assertFalse(plan['retained'][0]['measurements']['A2']['passed'])
            with self.assertRaisesRegex(ValueError,'A1/A2'):
                f.make_plan(*fixture(root,second_track=False))
            h,p,s,r=fixture(root)
            r['binding']['timeline_revision']='stale'
            with self.assertRaisesRegex(ValueError,'同版'):
                f.make_plan(h,p,s,r)

    def test_short_candidate_is_retained_if_tail_margin_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            h,p,s,r=fixture(Path(d))
            s['settings']['timelineFrameRate']='10'
            s['markers']={'10':{'color':'Blue','name':'600ms short candidate','duration':6}}
            s['fingerprint']=fingerprint(s);r['binding']['timeline_revision']=s['fingerprint']
            for track in ('A1','A2'):
                path=Path(d)/(track+'.wav')
                with wave.open(str(path),'wb') as pcm:
                    pcm.setnchannels(2);pcm.setsampwidth(3);pcm.setframerate(8000)
                    pcm.writeframes(bytes(6)*80000)
                r['tracks'][track]['pcm']=f.record(path)
            plan=f.make_plan(h,p,s,r)
            self.assertEqual(plan['remove_frames'],[])
            self.assertIn('尾部再留 6 帧',plan['retained'][0]['reasons'][0])

    def test_silent_returns_cannot_delete_original_events_or_missing_mapping(self):
        from fine_source_reference import NATIVE_EVENTS
        for kind in sorted(NATIVE_EVENTS):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory() as d:
                plan=f.make_plan(*fixture(Path(d),source_kind=kind))
                self.assertEqual(plan['remove_frames'],[])
                self.assertEqual(plan['retained'][0]['source_check']['status'],'protected')
        with tempfile.TemporaryDirectory() as d:
            h,p,s,r=fixture(Path(d));r.pop('source_reference')
            with self.assertRaisesRegex(ValueError,'原画'):f.make_plan(h,p,s,r)

    def test_seek_only_source_windows_do_not_require_stretched_a2_clips(self):
        from course_plan import load
        from fine_source_reference import prepare
        import json
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);h,p,s,r=fixture(root)
            review=load(root/'source-review.json');review['pieces'][0]['frame_sync']=False
            (root/'source-review.json').write_text(json.dumps(review))
            ref=prepare(root,h,load(root/'course.json'),root/'source-review.json')
            r['source_reference']=f.record(ref)
            s['tracks']['audio']=[x for x in s['tracks']['audio'] if x['track']==1]
            s['tracks']['video']=[x for x in s['tracks']['video'] if x['track']!=2]
            s['track_meta']['audio']=[{'index':1},{'index':2}]
            s['fingerprint']=fingerprint(s);r['binding']['timeline_revision']=s['fingerprint']
            self.assertEqual(f.make_plan(h,p,s,r)['remove_frames'],[[1019,1027]])
