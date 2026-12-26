"""Offline return parking and paired-skill entry regression. No real downloads."""
import copy
import importlib.util
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import heygen_return
from course_plan import delivery_name, sha, language_label
from course_workflow import write
from aux_media import asset_lists
from resolve_course import auxiliary_layout
from resolve_revision import digest


class ReturnNamesTests(unittest.TestCase):
    def download_fixture(self,root,brand='isom'):
        info={'format':{'duration':'2','format_name':'mov,mp4,m4a,3gp,3g2,mj2','tags':{'major_brand':brand}},
              'streams':[{'codec_type':'video','nb_frames':'50','avg_frame_rate':'25/1'}, {'codec_type':'audio'}]}
        class Response(io.BytesIO):headers={'Content-Length':'13'}
        def fetch(request,reader,**kw):return reader(Response(b'fixture-bytes'))
        return patch('heygen_return.fetch',side_effect=fetch),patch('heygen_return.media_info',return_value=info)
    def test_platform_title_does_not_enter_formal_return_name(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);name=delivery_name({'course':'大学【课】','content':'问答'},ordinal=1,language='蒙古语',extension='.mp4')
            a,b=self.download_fixture(root)
            with a,b:
                receipt=heygen_return.download('https://fixture.invalid/上传01-无字幕底板-taskhash.mp4',root/name,root/'receipt.json',{'task_id':'one'},True)
            self.assertEqual(Path(receipt['video']['path']).name,'大学【课】问答-01_蒙语.mp4')
            self.assertTrue((root/name).is_file());self.assertTrue(receipt['platform_caption_available'])
    def test_actual_mov_container_is_not_disguised_as_mp4_and_resume_reuses_file(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'课问答-01_蒙语.mp4';a,b=self.download_fixture(root,'qt  ')
            with a,b:
                first=heygen_return.download('https://fixture.invalid/v',path,root/'receipt.json',{'task_id':'one'},False)
            self.assertTrue(path.with_suffix('.mov').exists());self.assertFalse(path.exists())
            with patch('heygen_return.fetch') as network:
                second=heygen_return.download('https://fixture.invalid/v',path.with_suffix('.mov'),root/'receipt.json',{'task_id':'one'},False)
            self.assertEqual(first,second);network.assert_not_called()
    def test_same_formal_name_different_task_never_overwrites(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'课问答-01_蒙语.mp4';a,b=self.download_fixture(root)
            with a,b:first=heygen_return.download('https://fixture.invalid/v',path,root/'receipt.json',{'task_id':'one'},False)
            old=path.read_bytes()
            with self.assertRaisesRegex(ValueError,'另一任务'):
                heygen_return.download('https://fixture.invalid/v',path,root/'receipt.json',{'task_id':'two'},False)
            self.assertEqual(path.read_bytes(),old)
    def test_interrupted_parking_recovers_staged_native_container_without_redownload(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'课问答-01_蒙语.mp4';a,b=self.download_fixture(root,'qt')
            with a,b,patch('heygen_return.os.link',side_effect=OSError('simulated filesystem interruption')):
                with self.assertRaises(OSError):heygen_return.download('https://fixture.invalid/v',path,root/'receipt.json',{'task_id':'one'},False)
            with patch('heygen_return.fetch') as network:
                result=heygen_return.download('https://fixture.invalid/v',path.with_suffix('.mov'),root/'receipt.json',{'task_id':'one'},False)
            network.assert_not_called();self.assertTrue(Path(result['video']['path']).is_file())
    def test_auxiliary_asset_identity_is_shared_with_restore_subset(self):
        expected=[[100,150,2],[500,560,1]]
        scenes,subset=asset_lists(expected,[{'event_id':'scene-insert-500-560','source_frames':[500,560],
                                         'mode':'replace','before':{'frame':200},'after':{'frame':260}}])
        self.assertEqual(scenes[1]['asset_id'],subset[0]['asset_id'])
        self.assertEqual(subset[0]['axis03_frames'],[50,110])
        self.assertEqual(subset[0]['mode'],'replace')
    def test_names_reject_unsafe_inputs_and_keep_content_number_separate(self):
        with self.assertRaises(ValueError):delivery_name({'course':'../course','content':'演讲'},ordinal=1)
        self.assertEqual(delivery_name({'course':'课','content':'演讲2'},ordinal=3,language='mn'),'课演讲2-03_蒙语')
        self.assertEqual(language_label('蒙古语'),language_label('mn'))


class FineEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys
        script=Path(__file__).resolve()
        repo_root=script.parents[2]
        candidates=[repo_root/'long-video-resolve-fine-edit/scripts/fine_edit.py',
                    repo_root/'long-video-fine-edit-headless/vendor/long-video-resolve-fine-edit/scripts/fine_edit.py']
        source=next((p for p in candidates if p.is_file()),None)
        if source is None:raise unittest.SkipTest('paired fine Skill not present')
        before=list(sys.path)
        spec=importlib.util.spec_from_file_location('fine_edit_regression',source)
        cls.fine=importlib.util.module_from_spec(spec);spec.loader.exec_module(cls.fine)
        cls._added_paths=[p for p in sys.path if p not in before]
    @classmethod
    def tearDownClass(cls):
        import sys
        for p in getattr(cls,'_added_paths',[]):
            while p in sys.path:sys.path.remove(p)
    def test_fine_uses_adopted_rc15_shared_helpers(self):
        script=Path(__file__).resolve()
        repo_root=script.parents[2]
        shared_dir=self.fine._shared.resolve()
        self.assertTrue((shared_dir/'scripts/course_plan.py').is_file())
        self.assertTrue(shared_dir.is_relative_to(repo_root))
        if script.parents[1].name=='long-video-resolve':
            import course_plan
            self.assertEqual(Path(course_plan.__file__).resolve().parent,shared_dir/'scripts')
    def test_schema2_restore_dispatches_to_replacement_not_legacy_empty_slot(self):
        from unittest.mock import Mock
        with patch.object(self.fine,'load',return_value={'handoff_id':'same','entries':[{'mode':'replace'}],'schema':2}),\
             patch.object(self.fine,'replacement_restore',return_value='replacement') as restore:
            result=self.fine.restore(Path('/offline'),{'handoff_id':'same'},{},Path('/offline/plan.json'))
        self.assertEqual(result,'replacement');restore.assert_called_once()
    def test_schema2_restore_plan_routes_to_actual_return_evidence_entry(self):
        with patch.object(self.fine,'replacement_restore_plan',return_value='new') as dispatch:
            self.assertEqual(self.fine.restore_plan(Path('/offline'),{'schema':2,'inserts':[{'mode':'replace'}]}, {},Path('/offline/review')),'new')
        dispatch.assert_called_once()
    def test_no_insert_handoff_skips_restore_without_resolve(self):
        with TemporaryDirectory() as tmp,patch.object(self.fine,'sdk_lock') as sdk:
            path=self.fine.restore_plan(Path(tmp),{'schema':2,'handoff_id':'same','inserts':[]},{},None)
            self.assertTrue(path.is_file());sdk.assert_not_called()

if __name__=='__main__':unittest.main()
