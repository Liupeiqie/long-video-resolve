"""Outcome gates require source checks and actual post-edit evidence, not a plan alone."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fine_progress import verify_silence_outcome
from fine_silence import make_plan
from test_fine_silence import fixture
from delivery_plan import adopt, record
from course_workflow import write


class SilenceOutcomeTests(unittest.TestCase):
    def test_plan_with_eligible_ranges_is_neither_complete_nor_skippable(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root);plan=make_plan(h,p,s,r);path=root/'plan.json';write(path,plan)
            revision=s['fingerprint']
            with self.assertRaisesRegex(ValueError,'不等于已删除'):
                verify_silence_outcome(h,'t',revision,{'status':'passed','blue_plan':record(path)})
            with self.assertRaisesRegex(ValueError,'不能跳过'):
                verify_silence_outcome(h,'t',revision,{'status':'skipped','blue_plan':record(path)})
            plan.update(status='no-auto-eligible-blue',remove_frames=[],predicted=None)
            write(path,plan)
            verify_silence_outcome(h,'t',revision,{'status':'skipped','blue_plan':record(path)})
            with self.assertRaisesRegex(ValueError,'当前修订'):
                verify_silence_outcome(h,'t','other',{'status':'skipped','blue_plan':record(path)})

    def test_legacy_silence_plan_cannot_bypass_new_source_rule(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root);plan=make_plan(h,p,s,r);path=root/'plan.json'
            plan['policy']='fine-blue-ripple-v1';write(path,plan)
            with self.assertRaisesRegex(ValueError,'蓝标计划'):
                verify_silence_outcome(h,'t',s['fingerprint'],{'status':'skipped','blue_plan':record(path)})

    def test_previous_source_only_policy_does_not_imply_six_frame_tails(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root);plan=make_plan(h,p,s,r);path=root/'plan.json'
            plan['policy']='fine-blue-ripple-v2-source';plan.pop('tail_policy');write(path,plan)
            with self.assertRaisesRegex(ValueError,'蓝标计划'):
                verify_silence_outcome(h,'t',s['fingerprint'],{'status':'passed','blue_plan':record(path)})

    def test_no_caption_edge_edits_cannot_skip_new_finishing_checks(self):
        from fine_progress import evaluate
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,p,s,r=fixture(root);path=root/'caption-stage.json'
            content={'handoff_id':'h','language':h['language'],'timeline_id':'t','timeline_revision':'v',
                     'stage':'caption_edges','status':'skipped','skip_code':'no_edge_changes_needed'}
            write(path,content)
            review={'handoff_id':'h','language':h['language'],'timeline_id':'t','timeline_revision':'v','stages':{
                'caption_edges':{'status':'skipped','reason':'no caption edit','skip_code':'no_edge_changes_needed','evidence':record(path)}}}
            with self.assertRaisesRegex(ValueError,'6 帧尾量'):evaluate(h,review)

    def test_missing_original_chanting_cannot_be_skipped_as_no_insert(self):
        from test_fine_source_reference import fixture as source_fixture
        from fine_source_reference import prepare
        from fine_progress import evaluate,STAGES
        from course_plan import load
        import json
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=source_fixture(root,kind='chanting');review=load(r)
            proof_path=root/'piece-evidence.json';proof=load(proof_path);proof.update(return_preserved=False,restore_components=['audio'],audio_source_frames=[0,100],source_audio_content_checked=True,
                unrelated_source_speech_excluded=True,audio_boundary_evidence='Offline fixture chanting');proof_path.write_text(json.dumps(proof))
            review['pieces'][0]['evidence']=record(proof_path)
            review['events'][0].update(return_preserved=False,restore_components=['audio'],audio_source_frames=[0,100],evidence=record(proof_path));r.write_text(json.dumps(review))
            ref=prepare(root,h,c,r)
            src=root/'source-stage.json';adopt(src,{'handoff_id':'h','language':h['language'],'stage':'source_reference',
                'status':'passed','source_reference':record(ref),'observed':{k:True for k in STAGES['source_reference'][1]}})
            restore=root/'restore-stage.json';adopt(restore,{'handoff_id':'h','language':h['language'],
                'timeline_id':'t','timeline_revision':'v','stage':'insert_restore','status':'skipped','skip_code':'no_insert_required'})
            check={'handoff_id':'h','language':h['language'],'timeline_id':'t','timeline_revision':'v','stages':{
                'source_reference':{'status':'passed','reason':'offline binding only','evidence':record(src)},
                'insert_restore':{'status':'skipped','reason':'no PPT','skip_code':'no_insert_required','evidence':record(restore)}}}
            with self.assertRaisesRegex(ValueError,'原声现场事件待恢复'):evaluate(h,check)
