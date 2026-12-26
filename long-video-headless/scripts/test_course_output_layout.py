"""Synthetic regression fixtures for course paths and third-axis media; no live Resolve."""
import argparse
from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from aux_media import asset_lists, export_one, media_info
from course_plan import course_run_directory, course_temporary_path, require_course_run_directory
from course_runner import Runner
from course_workflow import run_stage, write
from resolve_course import AUX_AUDIO_POLICY, auxiliary_discard, work_dependencies
from scene_detection import probe


class CourseOutputLayoutTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_declared_paths_reject_escape_and_existing_symlinks(self):
        project = self.root/'project'
        project.mkdir()
        course = {'root':str(project), 'content':'问答2'}
        run = course_run_directory(course)
        self.assertEqual(run,project.resolve()/'临时'/'问答2'/'rough-cut')
        with self.assertRaisesRegex(ValueError,'课程运行目录'):
            require_course_run_directory(course,self.root/'unauthorized')
        with self.assertRaisesRegex(ValueError,'独立目录名'):
            course_temporary_path(course,'..','not-course')
        outside = self.root/'outside'
        outside.mkdir()
        try:
            (project/'临时').symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314: raise
            self.skipTest("Windows account cannot create symbolic links")
        with self.assertRaisesRegex(ValueError,'符号链接'):
            course_run_directory(course)
        self.assertEqual(list(outside.iterdir()),[])

    def test_formal_single_course_rejects_outside_before_creation_and_fixture_cannot_use_sdk(self):
        course = self.root/'course.json'
        write(course,{'root':str(self.root/'project'),'content':'演讲'})
        outside = self.root/'outside'
        with self.assertRaisesRegex(ValueError,'课程运行目录'):
            Runner(course,{'workflow':'rough-cut'},outside)
        self.assertFalse(outside.exists())
        self.assertEqual(Runner(course,{'workflow':'rough-cut'},outside,offline=True).run,outside.resolve())
        with patch.dict('os.environ',{'LV_ROUGH_OFFLINE_FIXTURE':'1'}), \
                patch('resolve_course.sdk_manager') as sdk:
            with self.assertRaisesRegex(ValueError,'不能连接'):
                run_stage(argparse.Namespace(course=course,run=outside,stage='sdk_probe'))
            sdk.assert_not_called()

    def test_existing_process_symlink_rejected(self):
        course = self.root/'course.json'
        manifest = {'root':str(self.root/'project'),'content':'演讲'}
        write(course,manifest)
        run = course_run_directory(manifest)
        run.mkdir(parents=True)
        try:
            (run/'state.json').symlink_to(self.root/'not-course.json')
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314: raise
            self.skipTest("Windows account cannot create symbolic links")
        with self.assertRaisesRegex(ValueError, '符号链接'):
            Runner(course,{'workflow':'rough-cut'},run)
        self.assertFalse((self.root/'not-course.json').exists())

    def test_work_assets_nested_and_03_only_discard_unselected_audio(self):
        pre = object()
        pool = object()
        with patch('resolve_course.box') as box:
            work_dependencies(pool,pre)
            self.assertEqual(box.call_args,call(pool,pre,'粗剪工作依赖'))

        def clip(a,b):
            return Mock(**{'GetStart.return_value':a,'GetEnd.return_value':b})

        audience, insert, unrelated = clip(10,20),clip(30,40),clip(20,30)
        audience_audio, insert_audio, unrelated_audio = clip(10,20),clip(30,40),clip(20,30)
        subtitle = clip(10,19)
        items = {'video':[(2,audience),(1,insert),(1,unrelated)],
                 'audio':[(1,audience_audio),(1,insert_audio),(1,unrelated_audio)],
                 'subtitle':[(1,subtitle)]}
        with patch('resolve_course.all_items',side_effect=lambda _,kind:items[kind]):
            discard = auxiliary_discard(Mock(),[(10,20,10,2),(30,40,30,1)])
        self.assertEqual(discard,[unrelated,unrelated_audio,subtitle])

    def test_all_03_assets_preserve_separate_reinsert_subset(self):
        selected = {'event_id':'critical-insert','source_frames':[56,75],
                    'before':{'frame':31},'after':{'frame':31}}
        scenes, former_handoff = asset_lists([[0,10,2],[40,55,1],[55,80,1],[100,125,2]], [selected])
        self.assertEqual([r['source_frames'] for r in scenes],[[0,10],[40,55],[55,80],[100,125]])
        self.assertEqual([r['source_frames'] for r in former_handoff],[[56,75],[0,10],[100,125]])
        row=former_handoff[0]
        self.assertEqual(row['source_frames'],[56,75])
        self.assertEqual(row['asset_source_frames'],[55,80])
        self.assertEqual(row['asset_frames'],[1,20])
        self.assertEqual(row['before'],selected['before'])
        self.assertEqual(row['after'],selected['after'])
        cross={**selected,'source_frames':[44,75]}
        with self.assertRaisesRegex(ValueError,'跨多个三号物理资产'):
            asset_lists([[40,55,1],[55,80,1]],[cross])
        with self.assertRaisesRegex(ValueError,'超出'):
            asset_lists([[40,50,1],[60,80,1]],[cross])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'local FFmpeg required')
    def test_synthetic_per_segment_export_has_exact_source_frames_and_stereo(self):
        source_path = self.root/'synthetic.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=128x96:rate=25',
                        '-f','lavfi','-i','aevalsrc=0.4*sin(2*PI*360*t)|0.25*sin(2*PI*610*t):s=48000',
                        '-t','2','-c:v','libx264','-g','25','-c:a','aac',str(source_path)],
                       check=True,timeout=30)
        source = probe(source_path)
        for label,start,end in (('audience',9,19),('insert',27,40)):
            with self.subTest(label=label):
                target = self.root/(label+'.mov')
                sidecar = self.root/(label+'.json')
                media = export_one(source,Fraction(25),{'source_frames':[start,end],'kind':label},
                                   target,sidecar,{'audio_policy':AUX_AUDIO_POLICY})
                evidence = media['verification']
                self.assertEqual(evidence['frames'],end-start)
                self.assertEqual(evidence['first_source_pts'],source['pts_start']+start*source['pts_stride'])
                self.assertEqual(evidence['last_source_pts'],source['pts_start']+(end-1)*source['pts_stride'])
                self.assertEqual(evidence['audio_channels'],2)
                audio, = [s for s in media_info(target)['streams'] if s['codec_type']=='audio']
                self.assertEqual(audio['codec_name'],'pcm_s24le')
                self.assertAlmostEqual(float(audio['duration']),(end-start)/25,places=3)


if __name__ == '__main__':
    unittest.main()
