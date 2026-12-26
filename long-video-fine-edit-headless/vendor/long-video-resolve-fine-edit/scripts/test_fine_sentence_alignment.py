from pathlib import Path
import sys
import tempfile
import unittest
from copy import deepcopy

FINE=Path(__file__).resolve().parent
sys.path[:0]=[str(FINE),str(FINE.parents[1]/'long-video-resolve'/'scripts')]
from delivery_plan import adopt, record
from fine_sentence_alignment import adapter_config, sentence_input
from fine_subtitle_display import time_display
from subtitles import Cue, parse, serialize


class SentenceAlignment(unittest.TestCase):
    def test_registry_scoped_and_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            p=root/'verified.json'; adopt(p,{'language_code':'mn','method':'acoustic'})
            reg=root/'registry.json'; adopt(reg,{'schema':1,'languages':{
                'mn':{'status':'verified-local','config':record(p),'evidence':'model & sample readback'},
                'he':{'status':'pending'}}})
            self.assertEqual(adapter_config(None,reg,'mn'),p.resolve())
            self.assertIsNone(adapter_config(None,reg,'he'))
            self.assertIsNone(adapter_config(None,reg,'ta'))
            self.assertEqual(adapter_config(p,None,'mn'),p)
            p.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                adapter_config(None,reg,'mn')

    def test_exact_content_scope_mapping_hint_and_insert_protection(self):
        original=serialize([Cue('1',100,4100,('First. Second.','一。二。'))])
        seg={'srt':{'sha256':'srt'},'video':{'sha256':'mp4'},
             'target_line_counts':{'1':1},'source_ids_by_cue':{'1':['8','9']}}
        def sentence(target, zh, source, hint):
            return {'target':[target],'chinese':[zh],'source_ids':[source],'hint_ms':hint,
                    'one_sentence':True,'bilingual_match':True,'evidence':'逐句审定稿'}
        proof={'srt_sha256':'srt','video_sha256':'mp4','groups':{'1':[
            sentence('First.','一。','8',[100,600]),sentence('Second.','二。','9',[2200,4100])]}}
        data,counts,mapping,review=sentence_input(original,seg,proof)
        self.assertEqual(mapping,{'1':['8'],'2':['9']})
        self.assertEqual(counts,{'1':1,'2':1})
        self.assertEqual([c.id for c in parse(data).cues],['1','2'])
        self.assertEqual(parse(time_display(data,150,25,silence_intervals_ms=[])).cues[0].end,2200)
        self.assertEqual(parse(time_display(data,150,25,protected_after={'1'},silence_intervals_ms=[])).cues[0].end,600)
        for key,value in [('chinese',['二！']),('source_ids',['8']),('hint_ms',[0,4100]),
                          ('one_sentence',False)]:
            changed=deepcopy(proof)
            changed['groups']['1'][1][key]=value
            with self.assertRaises(ValueError):
                sentence_input(original,seg,changed)
