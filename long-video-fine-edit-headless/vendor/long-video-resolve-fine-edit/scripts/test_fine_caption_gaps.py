"""Final gap closure preserves onsets, native A/V and marker frames."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

from fine_caption_gaps import build, verify, prepare, check_receipt, apply
from course_plan import load
from delivery_plan import adopt, record
from resolve_revision import fingerprint


class FinalGaps(unittest.TestCase):
    def fixture(self, rate='25'):
        snapshot={'project_id':'p','timeline_id':'t','name':'过程', 'provenance':'resolve-sdk-live',
                  'settings':{'timelineFrameRate':rate},'start':0,'end':200,'sources':{},'track_meta':{},
                  'markers':{'40':{'name':'anchor'}},'tracks':{'video':[], 'audio':[], 'subtitle':[
                      {'start':0,'end':25,'track':1,'name':'one\n原文','src':None,'path':None},
                      {'start':50,'end':75,'track':1,'name':'two','src':None,'path':None}]}}
        snapshot['fingerprint']=fingerprint(snapshot)
        handoff={'handoff_id':'h','language':'泰米尔语','binding':{'project_id':'p','timeline_id':'two'}}
        review={'handoff_id':'h','language':'泰米尔语','timeline_revision':snapshot['fingerprint'],
                'subtitle_track':1,'frames':[0,200],'silence_and_inserts_complete':True,
                'protection_review_complete':True,'evidence':'bound current stage review',
                'continuous':[{'frames':[0,75],'reason':'连续讲解换气','evidence':'cached local audio'}]}
        return snapshot,handoff,review

    def test_no_camera_cut_short_pause_closes_with_exact_onsets(self):
        for rate in ('25','50','30000/1001'):
            with self.subTest(rate=rate):
                before,h,r=self.fixture(rate);plan=build(before,h,r);after=plan['change']['after']
                self.assertEqual(after['tracks']['subtitle'][0]['end'],50)
                self.assertEqual(after['tracks']['subtitle'][1]['start'],50)
                self.assertEqual(after['markers'],before['markers'])
                self.assertEqual(after['tracks']['audio'],before['tracks']['audio'])
                self.assertEqual(verify(plan,after),after['tracks']['subtitle'])
                self.assertEqual(before['tracks']['subtitle'][0]['end'],25)

    def test_protected_laughter_insert_or_no_dub_overrides_continuity(self):
        for reason in ('笑声','掌声','中插锚点','无配音','有效互动'):
            with self.subTest(reason=reason):
                before,h,r=self.fixture();r['protected']=[{'frames':[30,40],'reason':reason,'evidence':'current mapped event'}]
                plan=build(before,h,r)
                self.assertEqual(plan['change']['operations'],[])
                self.assertEqual(plan['decisions'][0]['action'],'preserve')

    def test_unresolved_has_concrete_frames_and_cannot_pass(self):
        before,h,r=self.fixture();r['continuous']=[]
        plan=build(before,h,r)
        self.assertEqual(plan['pending'][0]['frames'],[25,50])
        with self.assertRaisesRegex(ValueError,'待处理'):
            verify(plan,plan['change']['after'])

    def test_two_seconds_and_last_end_remain(self):
        before,h,r=self.fixture();before['tracks']['subtitle'][1]['start']=75
        before['tracks']['subtitle'][1]['end']=100;before['fingerprint']=fingerprint(before)
        r['timeline_revision']=before['fingerprint'];plan=build(before,h,r)
        self.assertEqual(plan['change']['operations'],[])

    def test_wrong_language_revision_or_missing_stage_evidence_rejected(self):
        before,h,r=self.fixture()
        for key,value in [('language','法语'),('timeline_revision','stale'),('protection_review_complete',False),
                          ('silence_and_inserts_complete',False)]:
            with self.subTest(key=key),self.assertRaises(ValueError):
                build(before,h,{**r,key:value})

    def test_local_plan_cache_and_native_readback(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);before,h,r=self.fixture();snap=root/'snapshot.json';adopt(snap,before)
            r['snapshot']=record(snap);review=root/'review.json';adopt(review,r)
            adopt(root/'process.json',{'handoff_id':'h','timeline_id':'t','project_id':'p'})
            plan_path=prepare(root,h,review)
            self.assertEqual(prepare(root,h,review),plan_path)
            after=load(plan_path)['change']['after']
            project=Mock();project.GetUniqueId.return_value='p';project.GetTimelineCount.return_value=1
            timeline=Mock();timeline.GetUniqueId.return_value='t';project.GetTimelineByIndex.return_value=timeline
            manager=Mock();manager.SaveProject.return_value=True
            course={'course':'课'}
            with patch('fine_edit.activate',return_value=(manager,project)),patch('fine_edit.sdk_lock'),\
                 patch('fine_edit.box'),patch('timeline_delta.apply',return_value=after) as writer:
                receipt=apply(root,h,course,plan_path)
                self.assertEqual(writer.call_count,1)
            reference=record(plan_path.with_suffix('.readback.json'))
            self.assertEqual(check_receipt(reference,h,'t',after['fingerprint']),receipt)
            with patch('fine_edit.activate',return_value=(manager,project)),patch('fine_edit.sdk_lock'),\
                 patch('fine_edit.collect',return_value=after),patch('timeline_delta.apply') as writer:
                self.assertEqual(apply(root,h,course,plan_path),receipt)
                writer.assert_not_called()
            with self.assertRaises(ValueError):
                check_receipt(reference,h,'t','stale')
            from fine_progress import evaluate
            proof={'handoff_id':'h','language':'泰米尔语','timeline_id':'t',
                   'timeline_revision':after['fingerprint'],'stage':'caption_edges','status':'passed',
                   'observed':{'outgoing_tail_6frames_reviewed':True,'native_audio_fades_8frames_reviewed':True,'cutaway_subtitle_edges_reviewed':True,'near_cuts_checked':True,'speech_onsets_preserved':True,'subtitle_readback':True}}
            proof_path=root/'caption-proof.json';adopt(proof_path,proof)
            evidence={'handoff_id':'h','language':'泰米尔语','timeline_id':'t',
                      'timeline_revision':after['fingerprint'],'stages':{'caption_edges':{
                      'status':'passed','reason':'current final readback','evidence':record(proof_path)}}}
            ready_h={**h,'status':'ready'}
            with self.assertRaisesRegex(ValueError,'缺最终收尾'):
                evaluate(ready_h,evidence)
            proof['final_caption_receipt']=reference
            adopted_proof=root/'caption-proof-final.json';adopt(adopted_proof,proof)
            evidence['stages']['caption_edges']['evidence']=record(adopted_proof)
            self.assertEqual(evaluate(ready_h,evidence)['stages']['caption_edges']['status'],'passed')
            from fine_delivery import plan_delivery
            review_data={'handoff_id':'h','timeline_id':'copy','frames':[0,200],'subtitle_track':1,
                         'human_reviewed':True,'online_media':True,'picture_without_baked_subtitles':True,
                         'evidence':'actual playback','final_caption_receipt':reference}
            delivery_review=root/'delivery-review.json';adopt(delivery_review,review_data)
            state={'project_id':'p','timeline_id':'copy','timeline':'成品','fingerprint':'copy-revision',
                   'subtitle_clips':[(r['start'],r['end'],r['name']) for r in after['tracks']['subtitle']]}
            h['axis03']={'timeline_id':'three'}
            course.update(source={'rate':'25'},resolution=[1920,1080])
            with patch('fine_delivery.sdk_lock'),patch('fine_delivery.activate',return_value=(manager,project)),\
                 patch('fine_delivery.adopted_state',return_value=(timeline,state)),\
                 patch('fine_delivery.fine_prefix',return_value='正式前缀'):
                result=plan_delivery(root,h,course,delivery_review)
                self.assertTrue(Path(result['plan']).is_file())
                state['subtitle_clips'][0]=(0,25,'one\n原文')
                with self.assertRaisesRegex(ValueError,'不一致'):
                    plan_delivery(root,h,course,delivery_review)



    def test_readback_mismatch_blocks(self):
        before,h,r=self.fixture();plan=build(before,h,r)
        with self.assertRaisesRegex(ValueError,'实际写后回读'):
            verify(plan,before)


if __name__=='__main__':
    unittest.main()
