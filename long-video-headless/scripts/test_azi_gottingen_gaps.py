"""Regression tests closing all gaps discovered from the 2026-12-10 Göttingen speech rough-cut log."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import api_batch_runner
import bootstrap
import deterministic_compiler as dc
from evidence_integrity import ObservationIntegrityError
import headless_timeline as ht
import review_report as rr
import subscription_runner as sr


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


class AziGottingenGapRegressionTests(unittest.TestCase):
    def test_g1_compile_anchors_refuses_empty_anchors_without_explicit_zero_reason(self):
        """G1: Compiler must fail closed instead of fabricating a default zero_anchor_reason."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            course_p = root / '演讲.course.json'
            run = root / '临时' / '演讲' / 'rough-cut'
            run.mkdir(parents=True)
            png = run / 'evidence' / 'anchors' / 'browse_000.png'
            png.parent.mkdir(parents=True, exist_ok=True)
            png.write_bytes(b'fake-png')
            from course_plan import sha

            _write_json(course_p, {'source': {'path': str(root / 'src.mp4'), 'rate': '25', 'frames': 500}})
            _write_json(run / '02.sdk.json', {
                'fingerprint': 'fp-02',
                'start': 0,
                'end': 500,
                'settings': {'timelineFrameRate': '25'},
                'markers': {},
                'tracks': {'subtitle': [{'start': 5, 'end': 100, 'name': '大家好'}]},
            })
            _write_json(run / 'edit.json', {
                'deleted': [],
                'no_dub_gaps': [],
                'retained': [[0, 500, 0, 1]],
                'confirmed_interpretation_ranges': [],
            })
            _write_json(run / 'scenes.json', {'shots': [{'start': 0, 'end': 500, 'class': 'lecturer'}]})
            _write_json(run / 'scope.json', {})
            _write_json(run / 'evidence' / 'approved-boundaries.json', {
                'speaker_anchors': [],
                'dialogue_transitions': [],
                'retained_events': [],
            })
            _write_json(run / 'evidence' / 'anchors' / 'obs-anchors-visual.json', {
                'media_files': [{'path': str(png), 'sha256': sha(png), 'output_frames': [0, 500]}],
                'result': {'event_anchors': []},
            })

            with self.assertRaises(ObservationIntegrityError) as ctx:
                dc.compile_anchors(course_p, run)
            self.assertIn('zero_anchor_reason', str(ctx.exception))

            # Explicit upstream zero_anchor_reason still passes (preserves intentional empty-anchor flows)
            _write_json(run / 'evidence' / 'anchors' / 'obs-anchors-visual.json', {
                'media_files': [{'path': str(png), 'sha256': sha(png), 'output_frames': [0, 500]}],
                'result': {'event_anchors': [], 'zero_anchor_reason': '纯空镜测试片段无说话人与动作事件'},
            })
            out = dc.compile_anchors(course_p, run)
            self.assertEqual(out['anchors'], 0)

    def test_g2_stage4_prompts_restore_specific_gesture_and_quote_overlay(self):
        """G2: Stage 4 Layer-1 & Layer-2 prompts must allow specific_gesture & screen quote overlays while still excluding routine hand gestures."""
        src = Path(api_batch_runner.__file__).read_text(encoding='utf-8')
        self.assertIn('display|specific_gesture|no_subtitle_interaction', src)
        self.assertIn('overlaid quote/title card', src)
        self.assertIn('NEVER report ordinary hand gestures', src)
        # Purple review filter keeps on-screen quote overlays and verified specific_gesture while dropping routine gestures
        self.assertTrue(rr.is_high_bar_purple_marker({
            'name': '屏幕叠印荣格英文引文',
            'note': '右侧叠印白色英文引文卡',
            'customData': 'long-video-resolve:anchor:vis-36750',
        }))
        self.assertTrue(rr.is_high_bar_purple_marker({
            'name': '双手左右分指对照生死',
            'note': '主讲配合台词明确左右空间对照演示',
            'customData': 'long-video-resolve:anchor:vis-12000',
        }))
        self.assertFalse(rr.is_high_bar_purple_marker({
            'name': '提问者竖起食指强调词汇',
            'note': '自然说话手势',
            'customData': 'long-video-resolve:anchor:vis-900',
        }))

    def test_g3_speech_preserves_blue_labels_and_lists_blue_anchors_in_report(self):
        """G3: Non-Q&A speeches must NOT rename Blue anchors to '↳ 堪布回答', must show Blue anchors in report, and use real fps."""
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / 'rough-cut'
            out_dir = Path(td) / 'reports'
            run_dir.mkdir(parents=True)
            anc = {
                'settings': {'timelineFrameRate': '25'},
                'start': 0,
                'end': 41878,
                'project_name': '2013.04.12. 德国 哥廷根大学【宗教与现代生活】-多语种',
                'tracks': {'subtitle': [{'start': 5, 'end': 64, 'name': '堪布 我们刚刚介绍了您的背景'}]},
                'markers': {
                    '5': {'color': 'Blue', 'name': '主持人开场', 'duration': 1, 'note': '主持人欢迎', 'customData': 'long-video-resolve:anchor:spk-5'},
                    '222': {'color': 'Cyan', 'name': '现场掌声（不配音）', 'duration': 138, 'note': '开场掌声', 'customData': 'long-video-resolve:no-subtitle:ns-222'},
                    '538': {'color': 'Blue', 'name': '堪布开始讲话', 'duration': 1, 'note': '堪布开启主题演讲', 'customData': 'long-video-resolve:anchor:spk-538'},
                    '41707': {'color': 'Cyan', 'name': '现场掌声（不配音）', 'duration': 160, 'note': '结尾掌声', 'customData': 'long-video-resolve:no-subtitle:ns-41707'},
                },
            }
            _write_json(run_dir / 'anchored.sdk.json', anc)
            _write_json(run_dir / 'edit.json', {'frames': 41878, 'deleted': [[0, 1705]]})
            _write_json(run_dir / '01.sdk.json', {'end': 43583})

            tr = rr.transform_markers_for_resolve_review(anc['markers'], anc['tracks']['subtitle'], 41878, 25.0)
            blue_names = {m['name'] for _, m in tr['ordered_markers'] if m['color'] == 'Blue'}
            self.assertEqual(blue_names, {'主持人开场', '堪布开始讲话'})
            self.assertNotIn('↳ 堪布回答', blue_names)

            rep = rr.generate_review_report(
                run_dir,
                project_name='2013.04.12. 德国 哥廷根大学【宗教与现代生活】-多语种',
                timeline_name='【粗剪·演讲】德国 哥廷根大学【宗教与现代生活】_多语种',
                output_dir=out_dir,
            )
            self.assertEqual(len(rep['priority_3_blue_speakers']), 2)
            md = Path(rep['md_path']).read_text(encoding='utf-8')
            html_txt = Path(rep['html_path']).read_text(encoding='utf-8')
            self.assertIn('主持人开场', md)
            self.assertIn('堪布开始讲话', md)
            self.assertIn('25fps', html_txt)
            self.assertNotIn('50fps', html_txt)

    def test_g4_default_02_timeline_name_prefers_course_manifest_spec(self):
        """G4: import_to_resolve default 02 timeline name must read course.json timelines['02']."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / '2013.04.12. 德国 哥廷根大学【宗教与现代生活】-多语种'
            run_dir = root / '临时' / '演讲' / 'rough-cut'
            run_dir.mkdir(parents=True)
            _write_json(root / '演讲.course.json', {
                'timelines': {
                    '01': '【场景编辑检测·演讲】德国 哥廷根大学【宗教与现代生活】',
                    '02': '【粗剪·演讲】德国 哥廷根大学【宗教与现代生活】_多语种',
                }
            })
            name = ht._default_02_timeline_name(run_dir, root.name)
            self.assertEqual(name, '【粗剪·演讲】德国 哥廷根大学【宗教与现代生活】_多语种')

    def test_g5_bootstrap_probe_handles_symlink_dir_and_ffmpeg9_two_char_filter_flags(self):
        """G5: bootstrap must recognize symlinked ffmpeg 9.0 with 2-char filter flags and separate ffprobe target."""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            real_ff_dir = td_p / 'real-ff'
            real_fp_dir = td_p / 'real-fp'
            shim_dir = td_p / 'shim-bin'
            real_ff_dir.mkdir()
            real_fp_dir.mkdir()
            shim_dir.mkdir()

            real_ff = real_ff_dir / 'ffmpeg'
            real_fp = real_fp_dir / 'ffprobe'
            real_ff.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            real_fp.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            real_ff.chmod(0o755)
            real_fp.chmod(0o755)
            os.symlink(real_ff, shim_dir / 'ffmpeg')
            os.symlink(real_fp, shim_dir / 'ffprobe')

            class _Proc:
                def __init__(self, stdout: str, rc: int = 0):
                    self.stdout = stdout
                    self.returncode = rc

            def _fake_run(cmd, **_kw):
                if '-version' in cmd:
                    return _Proc('ffmpeg version 9.0 Copyright (c) 2000-2026 the FFmpeg developers\n')
                if '-encoders' in cmd:
                    return _Proc(' V....D libx264 H.264\n V....D libx265 H.265\n')
                if '-filters' in cmd:
                    return _Proc(' .. ass               V->V       Render ASS subtitles.\n .. subtitles         V->V       Render subtitles.\n')
                return _Proc('')

            with patch.object(bootstrap, 'DEFAULT_FFMPEG_CANDIDATE_DIRS', ()), \
                 patch.object(bootstrap.shutil, 'which', side_effect=lambda b: str(shim_dir / b)), \
                 patch.object(bootstrap.subprocess, 'run', side_effect=_fake_run), \
                 patch.dict(os.environ, {'LV_FFMPEG_BIN': str(shim_dir / 'ffmpeg'), 'LV_FFPROBE_BIN': str(shim_dir / 'ffprobe')}):
                info = bootstrap.detect_preferred_ffmpeg_bin()
            self.assertIsNotNone(info)
            self.assertTrue(info['has_libass'])
            self.assertTrue(info['has_libx264'])
            self.assertEqual(info['dir'], str(shim_dir))

    def test_g6_subscription_runner_normalizes_single_dict_and_result_alias(self):
        """G6: subscription_runner.record accepts single object, {'results': [...]}, and 'result' alias fail-closed."""
        out1 = sr._normalize_record_items({'task_id': 'w01', 'payload': {'ok': True}})
        self.assertEqual(out1, [{'task_id': 'w01', 'payload': {'ok': True}}])
        out2 = sr._normalize_record_items({'results': [{'task_id': 'w02', 'result': {'ok': True}}]})
        self.assertEqual(out2, [{'task_id': 'w02', 'result': {'ok': True}, 'payload': {'ok': True}}])
        with self.assertRaises(ValueError):
            sr._normalize_record_items({'task_id': 'w03', 'payload': {'a': 1}, 'result': {'a': 2}})
        with self.assertRaises(ValueError):
            sr._normalize_record_items({})


if __name__ == '__main__':
    unittest.main()
