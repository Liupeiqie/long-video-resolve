"""Offline production entry points on one 59.94 fps course and one run directory.

Only the external reviewer responses are scripted. All stage artifacts are
created by the production planner, subscription recorder, compiler and Runner.
"""
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

from course_plan import load, course_run_directory
from ffmpeg_env import ffmpeg_bin
from frame_rates import frame_sample_boundary
from subtitles import stamp
import multimodal_provider as provider
from subscription_runner import _capture_live_tasks


SCRIPTS = Path(__file__).resolve().parent
RATE = Fraction(60000, 1001)


class StandardCourseE2E(unittest.TestCase):
    def test_ntsc_course_from_init_to_rough_delivery(self):
        with TemporaryDirectory(prefix='standard-course-e2e-') as dirname:
            root = Path(dirname)
            video, srt = root / 'standard.mp4', root / 'standard.srt'
            subprocess.run([
                ffmpeg_bin(), '-v', 'error', '-nostdin', '-y',
                '-f', 'lavfi', '-i', 'color=c=royalblue:size=160x90:rate=60000/1001:duration=205',
                '-f', 'lavfi', '-i', 'sine=frequency=410:sample_rate=48000:duration=205.020',
                '-map', '0:v', '-map', '1:a', '-c:v', 'libx264', '-preset', 'ultrafast',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ac', '2', '-video_track_timescale', '60000',
                str(video),
            ], check=True, timeout=90)
            srt.write_text(''.join(
                f'{i + 1}\n{stamp(a)} --> {stamp(min(a + 5000, 205000))}\n合成测试讲解第{i + 1}句。\n\n'
                for i, a in enumerate(range(0, 205000, 5000))
            ), encoding='utf-8')
            init = self.cli(
                'course_plan.py', 'init', '--root', root / 'work', '--video', video, '--srt', srt,
                '--date', '2026-12-11', '--date-reference', 'synthetic', '--place', '线上',
                '--institution', '测试', '--title', '合成开示', '--content', '课程', '--language', '中文',
                '--category', 'course', '--subprofile', 'course.standard', '--interpretation', 'absent',
                '--lecturer-language', 'zh', '--subtitle-language', 'zh',
            )
            course = Path(init.strip())
            run = course_run_directory(load(course))
            self.assertEqual(load(course)['source']['rate'], str(RATE))

            def advance(stage=None, *, resume=True):
                out = self.cli(
                    'course_runner.py', '--course', course, '--run', run, '--interpretation', 'absent',
                    '--render-review-mp4', *(['--resume'] if resume else []), json_result=True,
                )
                job = out['courses'][0]
                if stage:
                    self.assertIn(stage, [r['stage'] for r in job['requests']], out)
                return job

            def subscription(stage, response, *, explicit_course=True):
                args = ['--course', course] if explicit_course else []
                plan = self.cli('subscription_runner.py', 'plan', '--stage', stage, '--run', run,
                                '--batch-size', '2', '--full', *args, json_result=True)
                pending = [t for t in plan['tasks'] if not t['already_done']]
                for start in range(0, len(pending), 2):
                    path = root / f'{stage}-{start}.json'
                    path.write_text(json.dumps([
                        {'task_id': task['task_id'], 'payload': response(task)}
                        for task in pending[start:start + 2]
                    ]), encoding='utf-8')
                    self.cli('subscription_runner.py', 'record', '--plan', plan['plan_path'], '--input', path,
                             json_result=True)
                verified = self.cli('subscription_runner.py', 'verify', '--plan', plan['plan_path'], json_result=True)
                self.assertEqual(verified['done'], verified['total'], verified)
                return plan

            advance('scenes', resume=False)
            self.cli('scene_packager.py', '--course', course, '--run', run)
            self.cli('stage1_cut_screener.py', '--course', course, '--run', run)
            subscription('stage1', lambda task: [
                {'index': i, 'class': 'lecturer', 'evidence': 'synthetic continuous lecturer shot'}
                for i in task['meta']['indices']
            ])
            self.cli('deterministic_compiler.py', 'scenes', '--course', course, '--run', run)
            advance('decisions')
            self.cli('local_acoustics.py', '--course', course, '--run', run, '--skip-ctc', '--skip-voice')
            self.cli('boundary_adjudicator.py', 'plan-perception', '--course', course, '--run', run)
            perception = load(run / 'evidence/perception/plan.json')
            windows = {w['window_id']: w for w in perception['windows']}
            self.assertLess(len(windows), math.ceil(205 / 33))
            audio_only = [w for w in windows.values() if w['media_mode'] == 'audio_only']
            self.assertTrue(audio_only)
            self.assertTrue(all(not w.get('strip_path') and not w['sampled_frames'] for w in audio_only))
            self.assertTrue(any(w['duration_s'] >= 120 for w in audio_only), windows.keys())

            def stage2(task):
                w = windows[task['task_id']]
                a, b = w['source_frames']
                wav = task['media_paths'][0]
                with wave.open(wav, 'rb') as stream:
                    self.assertAlmostEqual(stream.getnframes(),
                        frame_sample_boundary(b, RATE, 16000) - frame_sample_boundary(a, RATE, 16000), delta=1)
                self.assertEqual(len(task['media_paths']), 1 if w['media_mode'] == 'audio_only' else 2)
                event_frame = round(70 * RATE)
                contains = w['core_frames'][0] <= event_frame < w['core_frames'][1]
                event_s = float((event_frame - a) / RATE)
                return {
                    'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                    'segments': [{'start_s': 0, 'end_s': w['duration_s'], 'speaker': 'lecturer',
                                  'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False,
                                  'summary': 'synthetic lecturer tone and fixture subtitles'}],
                    'events': ([{'start_s': event_s + 2, 'end_s': event_s + 4, 'kind': 'laughter',
                                 'speaker': 'lecturer', 'summary': 'scripted lecturer laugh'}] if contains else []),
                    'dialogue_transitions': ([{'time_s': event_s, 'mode_before': 'lecture', 'mode_after': 'joke',
                                              'speech_evidence': 'scripted audible shift in the lecturer speech'}] if contains else []),
                }

            # Take one genuine REST-format cache record into the subscription
            # job. Only the external response is mocked.
            live = _capture_live_tasks('stage2', course=course, run=run)
            rest_task = next(t for t in live if t['task_id'] == audio_only[0]['window_id'])
            with patch.object(provider, 'call_gemini_rest', return_value={'result': stage2(rest_task)}) as remote:
                rest_obs, = provider.run_api_batch([rest_task], {'provider': 'gemini', 'model': 'fixture'})
                remote.assert_called_once()
            self.assertEqual(rest_obs['version_key'], rest_task['version_key'])
            stage2_plan = subscription('stage2', stage2)
            self.assertEqual(stage2_plan['already_done_count'], 1)
            self.cli('boundary_adjudicator.py', 'adjudicate', '--course', course, '--run', run)
            approved = load(run / 'evidence/approved-boundaries.json')
            self.assertTrue(any(d.get('visual_review_pending') for d in approved['dialogue_transitions']))
            self.assertTrue(approved['laughter_events'])
            self.cli('deterministic_compiler.py', 'decisions', '--course', course, '--run', run)
            advance('anchor_plan')
            self.assertFalse((run / 'residual-candidates.json').exists())
            self.cli('stage4_visual_coverage.py', 'browse', '--course', course, '--run', run)
            self.cli('stage4_visual_coverage.py', 'verify', '--course', course, '--run', run)

            def stage4(task):
                if task['meta']['kind'] == 'dialogue_picture':
                    return {'frame': task['meta']['frame'], 'picture_observed': True,
                            'visual_evidence': 'The same synthetic lecturer shot continues across the boundary.'}
                return {'event_anchors': [], 'zero_anchor_reason': 'Synthetic static color frames have no visual gestures.'}

            subscription('stage4', stage4, explicit_course=False)
            self.cli('deterministic_compiler.py', 'anchors', '--course', course, '--run', run)
            advance('finish_check')
            self.cli('deterministic_compiler.py', 'picture', '--course', course, '--run', run)
            self.cli('joins_evidence.py', '--course', course, '--run', run)
            subscription('stage6', lambda task: {
                'item_id': task['meta']['item_id'], 'audio_observed': True, 'opening_packaging_absent': True,
                'speech_release_intact': True, 'next_onset_intact': True, 'picture_continuity_checked': True,
                'subtitle_audio_correspondence': True, 'residual_interpretation': False, 'verified_content': 'speech',
                'issues': [], 'reason': 'Synthetic source starts with continuous picture and lecturer tone.',
            }, explicit_course=False)
            self.cli('deterministic_compiler.py', 'finish', '--course', course, '--run', run)
            advance()
            for fname in ('01.otio', '02.otio', '03.receipt.json', 'rough-delivery.json', 'edited.srt', '02-review.mp4'):
                self.assertTrue((run / fname).is_file(), fname)
            self.assertTrue(load(run / 'finish-report.json')['finish_pass'])
            self.assertTrue(load(run / 'anchor-report.json')['anchors_verified'])
            self.assertEqual(load(run / 'anchored.sdk.json')['settings']['timelineFrameRate'], str(RATE))

    def cli(self, script, *args, json_result=False):
        command = [sys.executable, '-B', str(SCRIPTS / script), *map(str, args)]
        env = {**os.environ, 'LV_PERCEPTION_MODE': 'subscription', 'LV_ALLOW_DIRTY_SKILL': '1',
               'LV_SKIP_AUDIO_BACKEND_CHECK': '1'}  # The test supplies offline reviewer fixtures.
        p = subprocess.run(command, env=env, capture_output=True, text=True, timeout=180)
        if json_result and script == 'course_runner.py' and p.stdout:
            out = json.loads(p.stdout)
            self.assertIn(out.get('status'), ('in-progress', 'delivered'),
                          (command, out, p.stderr))
            return out
        self.assertEqual(p.returncode, 0, (command, p.stdout, p.stderr))
        return json.loads(p.stdout) if json_result else p.stdout
