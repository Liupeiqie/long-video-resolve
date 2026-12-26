"""Read-only common-padding handoff checks; no media/SDK or language model calls."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

FINE=Path(__file__).resolve().parent
sys.path[:0]=[str(FINE),str(FINE.parents[1]/'long-video-resolve/scripts')]
import fine_edit as f
from shared_padding import build_plan


class PaddingHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.snapshot={'timeline_id':'axis02','project_id':'project','start':0,'end':300,
                       'markers':{'200':{'name':'before'},'260':{'name':'after'}}}
        self.snapshot['fingerprint']=f.fingerprint(self.snapshot)
        self.binding={'project':'课程','content':'演讲','project_id':'project','timeline_id':'axis02',
                      'fingerprint':self.snapshot['fingerprint'],'source_srt_sha256':'original-source'}
        point={'id':'sentence-end','frame':100,'kind':'lecture_sentence_end','role':'lecturer',
               'confirmed':True,'evidence_ref':'existing-verified-sentence','source_cue_ids':['1'],'binding':self.binding}
        request={'binding':self.binding,'language_code':'id','interval_frames':[0,100],
                 'safe_point_id':point['id'],'groups':[{'source_cue_ids':['1'],'target_lines':['a'*75]}]}
        self.padding=build_plan(self.binding,'25',300,[request],safe_points=[point],anchors=[200,260],
                                cue_ranges={'1':[0,100],'2':[100,200],'3':[260,300]},insert_ranges=[[200,260]])
        self.course={'root':str(self.root),'project':'课程','content':'演讲','source':{'rate':'25'}}
        original={'before':{'frame':200,'cue_id':'2'},'after':{'frame':260,'cue_id':'3'}}
        self.shared={'binding':self.binding,'rate':'25','source_frames':300,'frames':350,
                     'segments':[{'ordinal':1,'frames':[0,350]}],
                     'padding_plan':f.record(self.dump('padding.json',self.padding))}
        self.handoff={'schema':2,'status':'ready','binding':self.binding,'course':f.record(self.dump('course.json',self.course)),
                      'shared_plan':f.record(self.dump('shared.json',self.shared)),
                      'anchors':f.record(self.dump('anchors.json',self.snapshot)),
                      'language':'蒙语','padding_plan':self.shared['padding_plan'],
                      'segments':[{'ordinal':1,'frames':[0,350],'task_id':'human-generated-task'}],
                      'axis03':{'status':'structural-pass','project_id':'project'},'audience':[],
                      'inserts':[{'ordinal':1,'event_id':'insert','original_axis02':original,
                                  'before':{'frame':250,'cue_id':'2'},'after':{'frame':310,'cue_id':'3'},
                                  'axis02_frames':[250,310],'bottom_plate_offset_ms':10000}]}

    def dump(self,name,value):
        path=self.root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(value));return path

    def handoff_path(self,handoff=None):
        value=deepcopy(handoff or self.handoff);value['handoff_id']=f.digest({k:v for k,v in value.items() if k!='handoff_id'})
        return self.dump('临时/演讲/fine-edit/蒙语/handoff.json',value)

    def test_read_handoff_accepts_original_anchors_and_derived_insert_positions(self):
        path=self.handoff_path();anchor_bytes=(self.root/'anchors.json').read_bytes()
        handoff,course=f.read_handoff(path)
        self.assertEqual(handoff['inserts'][0]['original_axis02']['before']['frame'],200)
        self.assertEqual(handoff['inserts'][0]['before']['frame'],250)
        self.assertEqual(course,self.course)
        self.assertEqual((self.root/'anchors.json').read_bytes(),anchor_bytes)

    def test_missing_handoff_padding_reference_blocks_only_that_handoff(self):
        bad=deepcopy(self.handoff);bad.pop('padding_plan')
        with self.assertRaisesRegex(ValueError,'补黑计划引用'):
            f.read_handoff(self.handoff_path(bad))
        self.assertEqual(f.read_handoff(self.handoff_path())[0]['language'],'蒙语')

    def test_different_padding_reference_is_rejected(self):
        bad=deepcopy(self.handoff);bad['padding_plan']={**bad['padding_plan'],'sha256':'0'*64}
        with self.assertRaisesRegex(ValueError,'补黑计划引用'):
            f.validate_padding_handoff(bad,self.shared,self.snapshot,self.course)
        for reference in ({},{'path':'missing.json'}):
            bad=deepcopy(self.handoff);shared=deepcopy(self.shared)
            bad['padding_plan']=shared['padding_plan']=reference
            with self.assertRaisesRegex(ValueError,'缺少同版文件引用'):
                f.validate_padding_handoff(bad,shared,self.snapshot,self.course)

    def test_plan_requires_the_original_binding(self):
        bad=deepcopy(self.handoff);bad['binding']={**self.binding,'source_srt_sha256':'another-subtitle'}
        with self.assertRaisesRegex(ValueError,'来源版本'):
            f.validate_padding_handoff(bad,self.shared,self.snapshot,self.course)

    def test_derived_frame_cannot_be_shifted_again_or_lose_cue_identity(self):
        for field,value in [('frame',251),('cue_id','other-cue')]:
            bad=deepcopy(self.handoff);bad['inserts'][0]['before'][field]=value
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,'派生帧位或句子身份'):
                f.validate_padding_handoff(bad,self.shared,self.snapshot,self.course)

    def test_original_pair_must_match_actual_original_snapshot_anchors(self):
        bad=deepcopy(self.handoff);bad['inserts'][0]['original_axis02']['before']['frame']=201
        with self.assertRaisesRegex(ValueError,'原二号锚点'):
            f.validate_padding_handoff(bad,self.shared,self.snapshot,self.course)

    def test_segment_offset_and_axis02_range_are_bound_to_the_same_map(self):
        for field,value in [('bottom_plate_offset_ms',10040),('axis02_frames',[200,260])]:
            bad=deepcopy(self.handoff);bad['inserts'][0][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):
                f.validate_padding_handoff(bad,self.shared,self.snapshot,self.course)

    def test_original_and_derived_lengths_cannot_be_interchanged(self):
        for key,value in [('source_frames',350),('frames',300)]:
            shared=deepcopy(self.shared);shared[key]=value
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'总帧'):
                f.validate_padding_handoff(self.handoff,shared,self.snapshot,self.course)

    def test_unpadded_legacy_handoff_remains_compatible_but_not_orphaned_mapped_inserts(self):
        shared=deepcopy(self.shared);shared.pop('padding_plan')
        handoff=deepcopy(self.handoff);handoff.pop('padding_plan');handoff['inserts']=[]
        self.assertIsNone(f.validate_padding_handoff(handoff,shared,self.snapshot,self.course))
        handoff['inserts']=self.handoff['inserts']
        with self.assertRaisesRegex(ValueError,'缺少共同补黑计划'):
            f.validate_padding_handoff(handoff,shared,self.snapshot,self.course)


if __name__=='__main__':
    unittest.main()
