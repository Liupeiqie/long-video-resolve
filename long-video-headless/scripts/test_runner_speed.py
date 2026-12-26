import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from course_runner import stage_code,source_hash_cached,Runner
import test_course_runner as fixtures


class SpeedTests(unittest.TestCase):
    def test_code_closure_excludes_unrelated_script_but_includes_imports(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);main=root/'main.py';dep=root/'dep.py';unrelated=root/'elsewhere.py'
            main.write_text('import dep\n',encoding='utf-8');dep.write_text('value=1\n',encoding='utf-8');unrelated.write_text('x=1',encoding='utf-8')
            step={'argv':['python',str(main)]};first=stage_code(step,lambda x:x)
            unrelated.write_text('x=2',encoding='utf-8');self.assertEqual(stage_code(step,lambda x:x),first)
            dep.write_text('value=2\n',encoding='utf-8');self.assertNotEqual(stage_code(step,lambda x:x),first)
            step['code_inputs']=[str(unrelated)];self.assertIn(str(unrelated.resolve()),stage_code(step,lambda x:x))
    def test_shared_source_hash_reused_across_run_versions(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);source=root/'source';source.write_bytes(b'123')
            with patch('course_runner.sha',return_value='digest') as hashing:
                first=source_hash_cached(source,root/'cache');second=source_hash_cached(source,root/'cache')
                self.assertEqual(first,second);self.assertEqual(hashing.call_count,1)
                source.write_bytes(b'changed source');source_hash_cached(source,root/'cache');self.assertEqual(hashing.call_count,2)
    def test_source_change_while_hashing_does_not_publish_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);source=root/'source';source.write_bytes(b'123')
            def changed(_):source.write_bytes(b'4567');return 'stale'
            with patch('course_runner.sha',side_effect=changed),self.assertRaisesRegex(ValueError,'changed during full hashing'):
                source_hash_cached(source,root/'cache')
            self.assertEqual(list((root/'cache').glob('*.json')),[])
    def test_only_changed_window_invalidates_local_followup(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);course,config=fixtures.RunnerTests().fixture(root)
            runner=Runner(course,config,root/'run',offline=True);runner.load_state();runner.binding={'source':'same'}
            a,b=str(root/'window-a.json'),str(root/'window-b.json')
            runner.state['stages']['audio_analysis']={'outputs':{a:'first',b:'second'}}
            step={'id':'align_b','kind':'file','argv':['{python}','-c','pass'],'outputs':['unused'],
                  'needs':['audio_analysis'],'dependency_outputs':{'audio_analysis':[b]}}
            first=runner.key(step)
            runner.state['stages']['audio_analysis']['outputs'][a]='changed-a'
            self.assertEqual(first,runner.key(step))
            runner.state['stages']['audio_analysis']['outputs'][b]='changed-b'
            self.assertNotEqual(first,runner.key(step))
    def test_unregistered_dependency_selector_rejected_before_work(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);course,config=fixtures.RunnerTests().fixture(root)
            config['stages'][-1]['dependency_outputs']={'readback':['unregistered']}
            with self.assertRaisesRegex(ValueError,'Invalid selected dependency outputs'):
                Runner(course,config,root/'run',offline=True).execute()
    def test_joint_evidence_is_cached_only_within_each_validation(self):
        from speech_junctions import check
        from test_speech_junctions import scenario,mock_artifact
        m,shots,bundle,cues=scenario('tail')
        with patch('speech_junctions.artifact',side_effect=mock_artifact) as loader:
            check([(0,300)],bundle['turns'],[[350,600]],bundle)
            first=loader.call_count
            self.assertEqual(first,len({(c.args[1],c.args[2]) for c in loader.call_args_list}))
            check([(0,300)],bundle['turns'],[[350,600]],bundle)
            self.assertEqual(loader.call_count,2*first)
    def test_finish_stage_is_mandatory_before_any_full_source_work(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);course,config=fixtures.RunnerTests().fixture(root)
            config['stages']=[x for x in config['stages'] if x['id']!='finish_check']
            with patch('course_runner.preflight') as probe,self.assertRaisesRegex(ValueError,'finish_check'):
                Runner(course,config,root/'run',offline=True).execute()
            probe.assert_not_called()
    def test_finish_cannot_run_before_readback(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);course,config=fixtures.RunnerTests().fixture(root)
            next(x for x in config['stages'] if x['id']=='finish_check')['needs']=[]
            with self.assertRaisesRegex(ValueError,'Wrong stage order: finish_check'):
                Runner(course,config,root/'run',offline=True).execute()

if __name__=='__main__':unittest.main()
