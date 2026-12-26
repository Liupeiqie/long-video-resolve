#!/usr/bin/env python3
"""Phase 0 deterministic failing reproductions for all confirmed v3 Phase-1 defects.

On frozen baseline 8027322, these tests are decorated with @unittest.expectedFailure
(so unittest proves each one genuinely FAILS on 8027322 while keeping CP0 green).
In Phase 1, the decorators are removed and every test MUST pass!
"""
from __future__ import annotations

from argparse import Namespace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import numpy as np

import api_batch_runner as abr
import boundary_adjudicator as ba
from course_plan import sha
import deterministic_compiler as dc
import multimodal_provider as mp
import scene_detection as scene


def _write_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _make_wav(p: Path) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(
        b'RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00'
        + b'\x00' * 1600
    )
    return sha(p)


def _make_png(p: Path) -> str:
    from PIL import Image
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (64, 36), (50, 100, 150)).save(p, format='PNG')
    return sha(p)


def _build_minimal_adjudicate_run(root: Path, *, include_pcm: bool = True, include_short_shot: bool = True, mid_pkg_obs: dict | None = None, window_obs_override: dict | None = None, short_obs: dict | None = None) -> tuple[Path, Path]:
    """Construct a tiny self-contained run directory exercising adjudicate()."""
    run = root / 'run'
    fp = 'fp-test-0001'
    total_frames = 500
    fps = 50

    srt = root / 'test.srt'
    srt.write_text('1\n00:00:01,000 --> 00:00:09,000\n主讲测试\n', encoding='utf-8')
    vid = root / 'test.mp4'
    vid.write_bytes(b'dummy-mp4')

    course_p = root / 'course.json'
    _write_json(course_p, {
        'schema': 1, 'project': 't', 'course': 't', 'date': '2026-11-29', 'date_reference': 't',
        'content': '演讲', 'language': '中文', 'root': str(root),
        'source': {
            'path': str(vid), 'rate': '50/1', 'frames': total_frames, 'duration': 10.0,
            'identity': scene.identity(vid),
        },
        'source_languages': {
            'lecturer': {'code': 'zh', 'name': '中文'},
            'interpreter': {'code': 'ja', 'name': '日语'},
            'subtitle': {'code': 'zh', 'name': '中文'},
        },
        'srt': str(srt), 'srt_sha256': sha(srt),
        'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
    })

    _write_json(run / '01.sdk.json', {
        'fingerprint': fp, 'start': 0, 'end': total_frames, 'rate': '50/1', 'markers': {},
        'captions': [{'id': 'c1', 'start': 50, 'end': 450, 'text': '主讲测试'}],
    })
    shots_list = [
        {'start': 0, 'end': 240, 'class': 'lecturer'},
        {'start': 240, 'end': 260, 'class': 'audience'},
        {'start': 260, 'end': 500, 'class': 'lecturer'},
    ] if include_short_shot else [
        {'start': 0, 'end': 500, 'class': 'lecturer'},
    ]
    _write_json(run / 'scenes.json', {
        'source': {'frames': total_frames, 'rate': '50/1'},
        'shots': shots_list,
    })
    _write_json(run / 'source-cleanup.json', {'candidates': []})
    _write_json(run / 'interpretation-candidates.json', {'candidates': []})

    ac_dir = run / 'evidence' / 'acoustics'
    ac_dir.mkdir(parents=True, exist_ok=True)
    rms = np.full(total_frames, 0.1, dtype=np.float32)
    rms[240:260] = 0.0001
    np.save(ac_dir / 'source-frame-rms.npy', rms)
    if include_pcm:
        pcm = np.zeros(int(10 * 16000), dtype=np.float32)
        np.save(ac_dir / 'source-mix.npy', pcm)
    _write_json(ac_dir / 'silence-valleys.json', {'valleys': []})
    _write_json(ac_dir / 'boundary-ctc.json', {'boundaries': {}})
    _write_json(run / 'evidence' / 'decisions' / 'same-course-voice-scores.json', {'voice_matches': []})

    perc_dir = run / 'evidence' / 'perception'
    w_wav = perc_dir / 'w00.wav'
    w_png = perc_dir / 'w00.png'
    w_wav_sha = _make_wav(w_wav)
    w_png_sha = _make_png(w_png)

    pkg_tasks = []
    if mid_pkg_obs is not None:
        p_wav = perc_dir / 'pkg-mid1.wav'
        p_png = perc_dir / 'pkg-mid1.png'
        p_wav_sha = _make_wav(p_wav)
        p_png_sha = _make_png(p_png)
        pkg_tasks.append({
            'task_id': 'pkg-mid1',
            'kind': 'source_fade',
            'candidate_range': [200, 230],
            'source_frames': [150, 280],
            'wav_path': str(p_wav.resolve()),
            'wav_sha256': p_wav_sha,
            'strip_path': str(p_png.resolve()),
            'strip_sha256': p_png_sha,
        })
        if mid_pkg_obs != 'MISSING':
            _write_json(perc_dir / 'obs-pkg-mid1.json', {
                'provider': 'gemini', 'model': 'gemini-3.8-flash', 'backend': 'api',
                'observed_at': '2026-11-29T00:00:00Z',
                'media_files': [
                    {'path': str(p_wav.resolve()), 'sha256': p_wav_sha},
                    {'path': str(p_png.resolve()), 'sha256': p_png_sha},
                ],
                'result': mid_pkg_obs,
            })

    _write_json(perc_dir / 'plan.json', {
        'baseline_fingerprint': fp,
        'fps': fps,
        'total_frames': total_frames,
        'packaging_tasks': pkg_tasks,
        'windows': [{
            'window_id': 'w00',
            'source_frames': [0, total_frames],
            'core_frames': [0, total_frames],
            'core_rel_s': [0.0, 10.0],
            'duration_s': 10.0,
            'wav_path': str(w_wav.resolve()),
            'wav_sha256': w_wav_sha,
            'strip_path': str(w_png.resolve()),
            'strip_sha256': w_png_sha,
            'cues': [{'id': 'c1', 'rel_s': [1.0, 9.0], 'source_frames': [50, 450], 'text': '主讲测试'}],
        }],
    })

    w_res = {
        'audio_observed': True,
        'boundary_clear': True,
        'subtitle_audio_consistent': True,
        'segments': [{
            'start_s': 0.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh',
            'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False,
            'summary': '主讲测试',
        }],
        'events': [],
        'dialogue_transitions': [],
        'uncertainties': [],
    }
    if window_obs_override is not None:
        w_res = window_obs_override
    _write_json(perc_dir / 'obs-w00.json', {
        'provider': 'gemini', 'model': 'gemini-3.8-flash', 'backend': 'api',
        'observed_at': '2026-11-29T00:00:00Z',
        'media_files': [
            {'path': str(w_wav.resolve()), 'sha256': w_wav_sha},
            {'path': str(w_png.resolve()), 'sha256': w_png_sha},
        ],
        'result': w_res,
    })

    if short_obs is not None:
        sdir = run / 'evidence' / 'short-review'
        s_wav = sdir / 'short-f000240-000260.wav'
        s_png = sdir / 'short-f000240-000260.png'
        s_wav_sha = _make_wav(s_wav)
        s_png_sha = _make_png(s_png)
        _write_json(sdir / 'obs-short-f000240-000260.json', {
            'provider': 'gemini', 'model': 'gemini-3.8-flash', 'backend': 'api',
            'observed_at': '2026-11-29T00:00:00Z',
            'media_files': [
                {'path': str(s_wav.resolve()), 'sha256': s_wav_sha},
                {'path': str(s_png.resolve()), 'sha256': s_png_sha},
            ],
            'result': short_obs,
        })

    return course_p, run


class Phase0ConfirmedDefectRepros(unittest.TestCase):
    """Exact failing reproductions of all Phase 1 targets on baseline 8027322."""

    def test_bug1_mid_source_fade_missing_fields_routes_to_packaging_review_not_keyerror(self):
        """Bug #1: mid-clip source_fade missing fade_start_frame must route to packaging_review, NOT KeyError."""
        with TemporaryDirectory() as tmp:
            course_p, run = _build_minimal_adjudicate_run(
                Path(tmp),
                include_short_shot=False,
                mid_pkg_obs={
                    'decision': 'source_fade',
                    'audio_observed': True,
                    'frame_accurate_observed': True,
                    'cut_start_frame': 200,
                    'cut_end_frame': 230,
                    'summary': 'fade',
                },
            )
            ab = ba.adjudicate(course_p, run)
            pkg_items = [p for p in ab.get('pending_reviews') or [] if p.get('kind') == 'packaging_review']
            self.assertEqual(len(pkg_items), 1)
            self.assertEqual(pkg_items[0]['task_id'], 'pkg-mid1')
            self.assertIn('source_frames', pkg_items[0])

    def test_bug1_stage2_mid_packaging_prompt_mentions_source_fade_fields(self):
        """Bug #1 prompt side: api_batch_runner stage2 mid-packaging prompt must request fade_start_frame & first_stable_bright_frame."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            course_p, run = _build_minimal_adjudicate_run(Path(tmp), mid_pkg_obs='MISSING')
            captured_prompts = []

            def fake_batch(tasks, cfg, **kw):
                for t in tasks:
                    if t['task_id'] == 'pkg-mid1':
                        captured_prompts.append(t['prompt'])
                return []

            args = Namespace(
                course=str(course_p), run=str(run),
                provider='gemini', model='gemini-3.8-flash', thinking_budget=0, thinking_level=None, max_workers=2,
            )
            with mock.patch.object(abr, 'run_api_batch', side_effect=fake_batch):
                abr.cmd_stage2(args)
            self.assertEqual(len(captured_prompts), 1)
            self.assertIn('fade_start_frame', captured_prompts[0])
            self.assertIn('first_stable_bright_frame', captured_prompts[0])
            self.assertIn('stable_picture_verified', captured_prompts[0])

    def test_bug2_packaging_review_unrecognized_decision_has_source_frames_and_followup_handler(self):
        """Bug #2: unrecognized packaging decision emits complete packaging_review AND stage2-followups handles it."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            course_p, run = _build_minimal_adjudicate_run(
                Path(tmp),
                include_short_shot=False,
                mid_pkg_obs={
                    'decision': 'bogus_card',
                    'audio_observed': True,
                    'frame_accurate_observed': True,
                    'summary': 'unclear',
                },
            )
            ab = ba.adjudicate(course_p, run)
            pkg_items = [p for p in ab.get('pending_reviews') or [] if p.get('kind') == 'packaging_review']
            self.assertEqual(len(pkg_items), 1)
            self.assertIn('source_frames', pkg_items[0])
            self.assertIn('wav_path', pkg_items[0])

            args = Namespace(
                course=str(course_p), run=str(run),
                provider='gemini', model='gemini-3.8-flash', thinking_budget=0, thinking_level=None, max_workers=2,
            )
            with mock.patch.object(abr, 'run_api_batch', return_value=[]):
                res = abr.cmd_stage2_followups(args)
            self.assertEqual(res['handled'], 1)

    def test_bug2_unknown_pending_kind_raises_not_silent_skip(self):
        """Unknown pending_reviews kind must raise explicitly, never silently count in skipped_other_kinds."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            course_p, run = _build_minimal_adjudicate_run(Path(tmp))
            _write_json(run / 'evidence' / 'pending-reviews.json', {
                'baseline_fingerprint': 'fp-test-0001',
                'items': [{'kind': 'unknown_review_x', 'source_frames': [10, 20]}],
            })
            args = Namespace(
                course=str(course_p), run=str(run),
                provider='gemini', model='gemini-3.8-flash', thinking_budget=0, thinking_level=None, max_workers=2,
            )
            with self.assertRaises(ValueError):
                abr.cmd_stage2_followups(args)

    def test_silent_fallback_1_missing_pcm_fails_closed(self):
        """P0-2: Missing source-mix.npy must fail closed, never silently substitute np.zeros(0)."""
        with TemporaryDirectory() as tmp:
            course_p, run = _build_minimal_adjudicate_run(Path(tmp), include_pcm=False)
            with self.assertRaises((FileNotFoundError, ValueError)):
                ba.adjudicate(course_p, run)

    def test_silent_fallback_2_missing_campplus_fails_closed_when_turns_ge_2(self):
        """P0-2: Missing CAM++ model when len(turns) >= 2 must fail closed, never silently set ext = None."""
        pcm = np.zeros(16000 * 10, dtype=np.float32)
        db = np.full(500, -20.0, dtype=np.float32)
        raw_segments = [
            {'start': 0, 'end': 200, 'speaker': 'lecturer', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'a', 'window_id': 'w00', 'obs_path': '/tmp/o.json'},
            {'start': 200, 'end': 450, 'speaker': 'audience', 'content_type': 'interaction', 'repeat_interpretation': False, 'summary': 'b', 'window_id': 'w00', 'obs_path': '/tmp/o.json'},
        ]
        with mock.patch('setup_env.locate_campplus', return_value=None):
            with self.assertRaises((FileNotFoundError, RuntimeError)):
                ba._build_speaker_anchors(
                    raw_segments=raw_segments, cut_spans=[], opening_end=0,
                    pcm=pcm, db=db, fps=50.0, total_frames=500,
                )

    def test_default_true_1_window_obs_missing_subtitle_audio_consistent_must_not_default_true(self):
        """P1-6 (1/7): Missing subtitle_audio_consistent in obs-w*.json must NOT silently default to True."""
        with TemporaryDirectory() as tmp:
            w_res = {
                'audio_observed': True,
                'boundary_clear': True,
                # intentionally omit 'subtitle_audio_consistent'
                'segments': [{
                    'start_s': 0.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh',
                    'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False,
                    'summary': '主讲测试',
                }],
                'events': [], 'dialogue_transitions': [], 'uncertainties': [],
            }
            course_p, run = _build_minimal_adjudicate_run(Path(tmp), window_obs_override=w_res)
            with self.assertRaises(ValueError):
                ba.adjudicate(course_p, run)

    def test_default_true_2_short_clip_missing_no_effective_audio_must_not_default_true(self):
        """P1-6 (3/7): obs-short-*.json with boundary_role='empty' omitting no_effective_audio must NOT default True."""
        with TemporaryDirectory() as tmp:
            course_p, run = _build_minimal_adjudicate_run(
                Path(tmp),
                short_obs={
                    'source_frames': [240, 260],
                    'decision': 'delete',
                    'audio_observed': True,
                    'picture_observed': True,
                    'meaningful_content_lost': False,
                    'effective_event_lost': False,
                    'boundary_role': 'empty',
                    # intentionally omit 'no_effective_audio'
                    'reason': 'empty clip',
                },
            )
            ab = ba.adjudicate(course_p, run)
            self.assertEqual(len(ab.get('local_deletes') or []), 0)

    def test_default_true_3_stage3_missing_picture_observed_and_boundary_clear_must_not_default_true(self):
        """P1-6 (6-7/7): api_batch_runner stage3 must NOT silently default picture_observed/boundary_clear to True."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            course_p, run = _build_minimal_adjudicate_run(Path(tmp))
            _write_json(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cfp-1',
                'candidates': [{'id': 'c0', 'source_frames': [50, 150], 'timeline_frames': [50, 150], 'reasons': ['r']}],
            })
            wav_p = run / 'res.wav'
            wsha = _make_wav(wav_p)
            _write_json(run / 'residual-evidence-windows.json', {
                'windows': [{'candidate_id': 'c0', 'wav_path': str(wav_p.resolve())}],
            })

            def fake_batch(tasks, cfg, **kw):
                return [{
                    'provider': 'gemini', 'model': 'gemini-3.8-flash', 'observed_at': '2026-11-29T00:00:00Z',
                    'task_sha256': 'abc', 'cache_hit': False,
                    'media_files': [{'path': str(wav_p.resolve()), 'sha256': wsha}],
                    'meta': tasks[0]['meta'],
                    'result': {'items': [{
                        'candidate_id': 'c0',
                        'audio_observed': True,
                        # intentionally omit picture_observed and boundary_clear
                        'residual_interpretation': False,
                        'decision': 'keep',
                        'issues': [],
                        'reason': 'clean',
                    }]},
                }]

            args = Namespace(
                course=str(course_p), run=str(run),
                provider='gemini', model='gemini-3.8-flash', thinking_budget=0, thinking_level=None, max_workers=2,
            )
            with mock.patch.object(abr, 'run_api_batch', side_effect=fake_batch):
                with self.assertRaises(ValueError):
                    abr.cmd_stage3(args)

    def test_cache_hit_must_validate_result_and_invalidate_corrupt_cache(self):
        """P0-1 / P1-3: run_api_batch() must validate cached results and re-run if invalid."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / 'a.wav'
            wsha = _make_wav(wav)
            out_p = root / 'obs-a.json'
            cfg = {'provider': 'gemini', 'model': 'gemini-3.8-flash', 'api_key': 'AIzaTEST', 'thinking_budget': 0}
            t_sha = mp.compute_task_sha256(
                'prompt', [{'path': str(wav.resolve()), 'sha256': wsha}], cfg,
                version_key='v1', schema_version='2.0', normalizer_version='norm-v1',
            )
            # Plant a corrupted cached observation matching task_sha256, schema_version & media sha256!
            _write_json(out_p, {
                'provider': 'gemini', 'model': 'gemini-3.8-flash',
                'schema_version': '2.0', 'normalizer_version': 'norm-v1', 'task_sha256': t_sha,
                'media_files': [{'path': str(wav.resolve()), 'sha256': wsha}],
                'result': {'audio_observed': False, 'corrupt': True},
            })

            def strict_validator(res):
                if res.get('audio_observed') is not True:
                    raise ValueError('audio_observed must be True')

            called = []

            def fake_call(prompt, media_paths, cfg, **kw):
                called.append(prompt)
                return {
                    'provider': 'gemini', 'model': cfg['model'], 'wall_seconds': 0.05,
                    'usage': {'input_tokens': 10, 'candidate_tokens': 5, 'thoughts_tokens': 0, 'output_tokens': 5, 'total_tokens': 15},
                    'result': {'audio_observed': True, 'ok': True},
                }

            tasks = [{
                'task_id': 'a', 'version_key': 'v1', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                'media_paths': [str(wav)], 'output_path': str(out_p), 'prompt': 'prompt',
                'validator': strict_validator,
            }]
            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_call):
                recs = mp.run_api_batch(tasks, cfg, max_workers=1)
            self.assertEqual(len(called), 1)
            self.assertFalse(recs[0]['cache_hit'])
            self.assertTrue(recs[0]['result']['audio_observed'])

    def test_default_true_4_compiler_window_missing_subtitle_audio_consistent_must_fail(self):
        """P1-6 (2/7): deterministic_compiler window proof must NOT silently default subtitle_audio_consistent=True."""
        with TemporaryDirectory() as tmp:
            course_p, run = _build_minimal_adjudicate_run(Path(tmp))
            ab = ba.adjudicate(course_p, run)
            # Strip subtitle_audio_consistent from approved['windows'][0]
            ab['windows'][0].pop('subtitle_audio_consistent', None)
            _write_json(run / 'evidence' / 'approved-boundaries.json', ab)
            _write_json(run / 'scope.json', {'candidates': []})
            with self.assertRaises(ValueError):
                dc.compile_decisions(course_p, run)

    def test_default_true_5_compiler_local_delete_missing_no_effective_audio_must_fail(self):
        """P1-6 (4-5/7): deterministic_compiler local_deletes must NOT silently default no_effective_audio=True."""
        with TemporaryDirectory() as tmp:
            course_p, run = _build_minimal_adjudicate_run(
                Path(tmp),
                short_obs={
                    'source_frames': [240, 260],
                    'decision': 'delete',
                    'audio_observed': True,
                    'picture_observed': True,
                    'meaningful_content_lost': False,
                    'effective_event_lost': False,
                    'boundary_role': 'empty',
                    'no_effective_audio': True,
                    'reason': 'empty clip',
                },
            )
            # Keep [240, 260) outside subtitle cues so boundary_review's caption-overlap guard admits it cleanly
            srt_p = Path(tmp) / 'test.srt'
            srt_p.write_text(
                '1\n00:00:01,000 --> 00:00:04,700\n主讲测试前\n\n2\n00:00:05,300 --> 00:00:09,000\n主讲测试后\n',
                encoding='utf-8',
            )
            c_doc = json.loads(course_p.read_text(encoding='utf-8'))
            c_doc['srt_sha256'] = sha(srt_p)
            _write_json(course_p, c_doc)
            ab = ba.adjudicate(course_p, run)
            self.assertEqual(len(ab.get('local_deletes') or []), 1)
            # Strip no_effective_audio from approved['local_deletes'][0]
            ab['local_deletes'][0].pop('no_effective_audio', None)
            _write_json(run / 'evidence' / 'approved-boundaries.json', ab)
            _write_json(run / 'scope.json', {'candidates': []})
            with self.assertRaises(ValueError):
                dc.compile_decisions(course_p, run)


if __name__ == '__main__':
    unittest.main()
