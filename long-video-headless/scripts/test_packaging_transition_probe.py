#!/usr/bin/env python3
"""Unit tests for Track 2B (packaging_probe + api_batch_runner multi-sheet + evidence_integrity) & Track 3B ledger suppression."""
from __future__ import annotations

from argparse import Namespace
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

import api_batch_runner as abr
import boundary_adjudicator as ba
from course_plan import sha
from course_workflow import write
from evidence_integrity import (
    ObservationIntegrityError,
    build_expected_from_native_followup_plans,
    resolve_packaging_expected_media,
    verify_stage_observations_against_expected,
)
import ffmpeg_env
from obs_contracts import ContractViolationError, validate_mid_packaging_obs
import packaging_probe as pp
import scene_detection as sd


def _make_rgb_tiles(count: int, *, w: int = 64, h: int = 36) -> list[Image.Image]:
    imgs: list[Image.Image] = []
    for idx in range(count):
        val = (20 + (idx * 19) % 200)
        arr = np.full((h, w, 3), val, dtype=np.uint8)
        imgs.append(Image.fromarray(arr))
    return imgs


def _scaffold_followup_course(root: Path, *, total_frames: int = 240) -> tuple[Path, Path]:
    vid = root / 'dummy.mp4'
    vid.write_bytes(b'dummy')
    course_p = root / 'course.json'
    write(course_p, {
        'root': str(root),
        'project': 'pkg-probe-test',
        'course': '测试课5',
        'content': '演讲',
        'resolution': [320, 180],
        'timelines': {'01': '01', '02': '02', '03': '03'},
        'source': {'path': str(vid), 'rate': '25', 'frames': total_frames},
        'source_languages': {
            'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'test'},
            'interpreter': {'code': 'zh', 'confirmed': True, 'evidence': 'test'},
            'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'test'},
        },
    })
    run_dir = root / 'run'
    (run_dir / 'evidence' / 'perception').mkdir(parents=True, exist_ok=True)
    return course_p, run_dir


def _scaffold_real_plan_course(root: Path, vid: Path, *, total_frames: int = 300, fps_str: str = '25/1') -> tuple[Path, Path]:
    srt = root / 'cues.srt'
    # Subtitle covers [0..60) at 25fps so [60..300) becomes uncaptioned outro_packaging
    srt.write_text('1\n00:00:00,000 --> 00:00:02,400\n主讲测试\n', encoding='utf-8')
    course_p = root / 'course.json'
    fps_val = float(Fraction(fps_str))
    write(course_p, {
        'schema': 1,
        'root': str(root),
        'project': 'real-pkg-probe-test',
        'course': '测试课5',
        'content': '演讲',
        'language': '中文',
        'resolution': [64, 36],
        'timelines': {'01': '01', '02': '02', '03': '03'},
        'source': {
            'path': str(vid),
            'rate': fps_str,
            'frames': total_frames,
            'duration': total_frames / fps_val,
            'identity': sd.identity(vid),
        },
        'srt': str(srt),
        'srt_sha256': sha(srt),
        'source_languages': {
            'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'test'},
            'interpreter': {'code': 'zh', 'confirmed': True, 'evidence': 'test'},
            'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'test'},
        },
    })
    run_dir = root / 'run'
    ac_dir = run_dir / 'evidence' / 'acoustics'
    (run_dir / 'evidence' / 'perception').mkdir(parents=True, exist_ok=True)
    (run_dir / 'evidence' / 'decisions').mkdir(parents=True, exist_ok=True)
    ac_dir.mkdir(parents=True, exist_ok=True)
    write(run_dir / '01.sdk.json', {
        'fingerprint': 'fp-real-pkg-01',
        'start': 0,
        'end': total_frames,
        'rate': fps_str,
        'markers': {},
        'captions': [{'id': 'c1', 'start': 0, 'end': 60, 'text': '主讲测试'}],
    })
    write(run_dir / 'scenes.json', {
        'source': {'frames': total_frames, 'rate': fps_str},
        'shots': [{'start': 0, 'end': total_frames, 'class': 'lecturer'}],
    })
    write(run_dir / 'source-cleanup.json', {'candidates': []})
    pcm = np.zeros(int(round((total_frames / fps_val) * 16000)), dtype=np.float32)
    rms = np.full(total_frames, 0.05, dtype=np.float32)
    np.save(ac_dir / 'source-mix.npy', pcm)
    np.save(ac_dir / 'source-frame-rms.npy', rms)
    write(ac_dir / 'silence-valleys.json', {'valleys': []})
    write(ac_dir / 'boundary-ctc.json', {'boundaries': {}})
    write(run_dir / 'evidence' / 'decisions' / 'same-course-voice-scores.json', {'voice_matches': []})
    return course_p, run_dir


class PackagingTransitionProbeTests(unittest.TestCase):
    # --- T07: probe_packaging_transitions + spatial hard cut + select_packaging_strip_frame_chunks ---
    def test_t07_probe_gradual_fade_spatial_hard_cut_dummy_fallback_and_chunks(self):
        # 1. Gradual dark fade into bright card (luma 160 -> 0 -> 150)
        fade_frames: list[tuple[int, np.ndarray]] = []
        for f in range(40, 110):
            if f < 52:
                val = 160.0
            elif f < 64:
                frac = (f - 52) / 12.0
                val = 160.0 * (1.0 - frac) + 8.0 * frac
            elif f < 74:
                val = 4.0
            else:
                val = 150.0
            fade_frames.append((f, np.full((36, 64), val, dtype=np.float32)))

        res_fade = pp.probe_packaging_transitions(
            '/tmp/nonexistent.mp4', 40, 110, 25.0, 200, ca=50, cb=90,
            scan_gray_frames_fn=lambda vp, a, b, fps, **kw: fade_frames,
        )
        self.assertIn(74, res_fade['transition_frames'])
        self.assertTrue(any(h['kind'] == 'dark_exit' and h['frame'] == 74 for h in res_fade['transition_hints']))
        self.assertTrue(any(h['kind'] == 'dark_onset' for h in res_fade['transition_hints']))
        self.assertGreaterEqual(len(res_fade['luma_samples']), 4)

        # 2. Equal-luma spatial hard cut (mean_luma constant 127.5 across cut at f=120, dluma=0, pair_mad=255)
        spatial_frames: list[tuple[int, np.ndarray]] = []
        left_w = np.zeros((36, 64), dtype=np.float32)
        left_w[:, :32] = 255.0
        right_w = np.zeros((36, 64), dtype=np.float32)
        right_w[:, 32:] = 255.0
        for f in range(100, 145):
            spatial_frames.append((f, left_w if f < 120 else right_w))

        res_spatial = pp.probe_packaging_transitions(
            '/tmp/nonexistent.mp4', 100, 145, 25.0, 200, ca=110, cb=135,
            scan_gray_frames_fn=lambda vp, a, b, fps, **kw: spatial_frames,
        )
        self.assertEqual(res_spatial['transition_frames'], [120])
        self.assertEqual(res_spatial['transition_hints'][0]['kind'], 'spatial_cut')
        self.assertEqual(res_spatial['transition_hints'][0]['delta_luma'], 0.0)
        self.assertGreaterEqual(res_spatial['transition_hints'][0]['pair_mad'], 200.0)

        # 3. Uniform bright window -> empty transitions
        bright_frames = [(f, np.full((36, 64), 140.0, dtype=np.float32)) for f in range(0, 40)]
        res_bright = pp.probe_packaging_transitions(
            '/tmp/nonexistent.mp4', 0, 40, 25.0, 200,
            scan_gray_frames_fn=lambda vp, a, b, fps, **kw: bright_frames,
        )
        self.assertEqual(res_bright['transition_frames'], [])
        self.assertEqual(res_bright['transition_hints'], [])

        # 4. Dummy / missing video without hooks degrades safely to empty (never raises)
        with TemporaryDirectory() as td:
            dummy = Path(td) / 'dummy.mp4'
            dummy.write_bytes(b'dummy')
            self.assertEqual(
                pp.probe_packaging_transitions(dummy, 0, 100, 25.0, 200),
                {'transition_frames': [], 'transition_hints': [], 'luma_samples': []},
            )
            self.assertEqual(
                pp.probe_packaging_transitions(Path(td) / 'missing.mp4', 0, 100, 25.0, 200),
                {'transition_frames': [], 'transition_hints': [], 'luma_samples': []},
            )

        # 5. Coarse stride + step=1 refinement via explicit test decode_batch_fn recovers exact odd cut frame
        decode_calls: list[list[int]] = []

        def _fake_decode(vp, frame_list, fps, **kw):
            decode_calls.append(list(frame_list))
            out = []
            for f in frame_list:
                val = 150 if f < 133 else (5 if f < 141 else 155)
                out.append(Image.fromarray(np.full((36, 64, 3), val, dtype=np.uint8)))
            return out

        res_dec = pp.probe_packaging_transitions(
            '/tmp/nonexistent.mp4', 100, 180, 25.0, 200,
            decode_batch_fn=_fake_decode,
        )
        self.assertGreaterEqual(len(decode_calls), 2)
        self.assertEqual(res_dec['transition_frames'], [133, 141])

        # 6. F-007: validate_mid_packaging_obs MUST fail-closed when frame_accurate_observed=False
        with self.assertRaises(ContractViolationError):
            validate_mid_packaging_obs({
                'decision': 'chapter_card',
                'audio_observed': True,
                'frame_accurate_observed': False,
                'cut_start_frame': 60,
                'cut_end_frame': 90,
                'summary': 'contact sheet gap prevented exact cut verification',
            }, scope=[40, 120])
        with self.assertRaises(ContractViolationError):
            validate_mid_packaging_obs({
                'decision': 'source_fade',
                'audio_observed': True,
                'frame_accurate_observed': False,
                'fade_start_frame': 60,
                'first_stable_bright_frame': 90,
                'stable_picture_verified': True,
                'summary': 'contact sheet gap prevented exact fade verification',
            }, scope=[40, 120])

    def test_t07a_real_plan_perception_detects_4f_off_grid_flash(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            vid = root / 'flash_offgrid.mp4'
            ff = ffmpeg_env.ffmpeg_bin()
            run_env = ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff)
            # bright [0..107) -> 4f black [107..111) -> identical bright [111..300)
            subprocess.run(
                [
                    ff, '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'color=c=white:s=64x36:r=25:d=4.28',
                    '-f', 'lavfi', '-i', 'color=c=black:s=64x36:r=25:d=0.16',
                    '-f', 'lavfi', '-i', 'color=c=white:s=64x36:r=25:d=7.56',
                    '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono',
                    '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
                    '-map', '[v]', '-map', '3:a',
                    '-t', '12.0', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(vid),
                ],
                check=True, env=run_env, timeout=60,
            )
            course_p, run_dir = _scaffold_real_plan_course(root, vid, total_frames=300, fps_str='25/1')
            plan = ba.plan_perception(course_p, run_dir)
            pkg_list = plan.get('packaging_tasks') or []
            covering = [
                pt for pt in pkg_list
                if pt['source_frames'][0] <= 107 and pt['source_frames'][1] >= 112
            ]
            self.assertGreaterEqual(len(covering), 1)
            pt = covering[0]
            tframes = [int(h['frame']) for h in (pt.get('transition_hints') or [])]
            self.assertIn(107, tframes)
            self.assertIn(111, tframes)
            for req in range(105, 113):
                self.assertIn(req, pt['sampled_frames'])

    def test_t07b_critical_50fps_and_5994fps_dark_dip_detection(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            ff = ffmpeg_env.ffmpeg_bin()
            run_env = ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff)

            # 50fps: min_black_n = round(0.10 * 50) = 5 (5f luma ~23 between ~28 passes; 4f fails)
            # Uses Y=28 vs Y=23 directly (|Δluma|=5 < 12, pair_mad=5 < 10) so detection strictly tests min_black_n!
            p50_hit = root / 'p50_5f.mp4'
            p50_miss = root / 'p50_4f.mp4'
            for path_out, dark_dur in ((p50_hit, 0.10), (p50_miss, 0.08)):
                subprocess.run(
                    [
                        ff, '-v', 'error', '-y',
                        '-f', 'lavfi', '-i', 'color=c=#1c1c1c:s=64x36:r=50:d=1.0',
                        '-f', 'lavfi', '-i', f'color=c=#171717:s=64x36:r=50:d={dark_dur:.3f}',
                        '-f', 'lavfi', '-i', 'color=c=#1c1c1c:s=64x36:r=50:d=1.0',
                        '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
                        '-map', '[v]', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path_out),
                    ],
                    check=True, env=run_env, timeout=60,
                )
            res50_hit = pp.probe_packaging_transitions(p50_hit, 0, 105, 50.0, 105)
            self.assertEqual(res50_hit['transition_frames'], [50, 55])
            self.assertEqual([h['kind'] for h in res50_hit['transition_hints']], ['dark_onset', 'dark_exit'])
            res50_miss = pp.probe_packaging_transitions(p50_miss, 0, 104, 50.0, 104)
            self.assertEqual(res50_miss['transition_frames'], [])

            # 59.94fps: min_black_n = round(0.10 * 59.94) = 6 (6f luma ~23 between ~28 passes; 5f fails)
            fps59 = 60000.0 / 1001.0
            p59_hit = root / 'p59_6f.mp4'
            p59_miss = root / 'p59_5f.mp4'
            for path_out, dark_cnt in ((p59_hit, 6), (p59_miss, 5)):
                subprocess.run(
                    [
                        ff, '-v', 'error', '-y',
                        '-f', 'lavfi', '-i', f'color=c=#1c1c1c:s=64x36:r=60000/1001:d={60 / fps59:.6f}',
                        '-f', 'lavfi', '-i', f'color=c=#171717:s=64x36:r=60000/1001:d={dark_cnt / fps59:.6f}',
                        '-f', 'lavfi', '-i', f'color=c=#1c1c1c:s=64x36:r=60000/1001:d={60 / fps59:.6f}',
                        '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
                        '-map', '[v]', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path_out),
                    ],
                    check=True, env=run_env, timeout=60,
                )
            res59_hit = pp.probe_packaging_transitions(p59_hit, 0, 126, fps59, 126)
            self.assertEqual(res59_hit['transition_frames'], [60, 66])
            self.assertEqual([h['kind'] for h in res59_hit['transition_hints']], ['dark_onset', 'dark_exit'])
            res59_miss = pp.probe_packaging_transitions(p59_miss, 0, 125, fps59, 125)
            self.assertEqual(res59_miss['transition_frames'], [])

    def test_t07c_all_8_boundaries_from_4_dark_flashes_preserved_across_chunks(self):
        def _scan_4_flashes(vp, a, b, fps, **kw):
            rows = []
            for f in range(a, b):
                is_dark = (60 <= f < 66) or (110 <= f < 116) or (160 <= f < 166) or (210 <= f < 216)
                rows.append((f, np.full((36, 64), 2.0 if is_dark else 160.0, dtype=np.float32)))
            return rows

        probe_res = pp.probe_packaging_transitions(
            '/tmp/nonexistent.mp4', 40, 250, 25.0, 300,
            scan_gray_frames_fn=_scan_4_flashes,
        )
        expected_boundaries = [60, 66, 110, 116, 160, 166, 210, 216]
        self.assertEqual(probe_res['transition_frames'], expected_boundaries)
        self.assertEqual([h['frame'] for h in probe_res['transition_hints']], expected_boundaries)

        chunks = pp.select_packaging_strip_frame_chunks(
            40, 250, 300, ca=40, cb=250, transition_frames=probe_res['transition_frames'], max_frames=18,
        )
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(all(1 <= len(ch) <= 18 for ch in chunks))
        flat = [f for ch in chunks for f in ch]
        self.assertEqual(flat, sorted(flat))
        for bf in expected_boundaries:
            for d in (-2, -1, 0, 1, 2):
                self.assertIn(bf + d, flat)

        summary = pp.format_transition_hints_summary(probe_res)
        self.assertIn('(+2 more)', summary)

    # --- T08: real plan_perception spatial hard cut at odd frame 121 + reprobe followups + ledger suppression ---
    def test_t08_real_plan_perception_odd_spatial_hard_cut_at_121(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            vid = root / 'spatial_121.mp4'
            ff = ffmpeg_env.ffmpeg_bin()
            run_env = ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff)
            subprocess.run(
                [
                    ff, '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', "color=c=#3c3c3c:s=64x36:r=25:d=4.84,geq=lum='if(lt(X,32),120,0)':cb=128:cr=128",
                    '-f', 'lavfi', '-i', "color=c=#3c3c3c:s=64x36:r=25:d=7.16,geq=lum='if(gte(X,32),120,0)':cb=128:cr=128",
                    '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono',
                    '-filter_complex', '[0:v][1:v]concat=n=2:v=1:a=0[v]',
                    '-map', '[v]', '-map', '2:a',
                    '-t', '12.0', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(vid),
                ],
                check=True, env=run_env, timeout=60,
            )
            course_p, run_dir = _scaffold_real_plan_course(root, vid, total_frames=300, fps_str='25/1')
            plan = ba.plan_perception(course_p, run_dir)
            covering = [
                pt for pt in (plan.get('packaging_tasks') or [])
                if pt['source_frames'][0] <= 121 < pt['source_frames'][1]
            ]
            self.assertGreaterEqual(len(covering), 1)
            pt = covering[0]
            hints_121 = [h for h in (pt.get('transition_hints') or []) if int(h['frame']) == 121]
            self.assertEqual(len(hints_121), 1)
            self.assertEqual(hints_121[0]['kind'], 'spatial_cut')
            for req in range(119, 124):
                self.assertIn(req, pt['sampled_frames'])

    def test_t08_reprobe_followup_stage2_multisheet_and_ledger_suppression(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            course_p, run_dir = _scaffold_followup_course(root, total_frames=300)
            pdir = run_dir / 'evidence' / 'perception'

            def _scan_multi(vp, a, b, fps, **kw):
                rows = []
                for f in range(a, b):
                    is_dark = (60 <= f < 66) or (110 <= f < 116) or (160 <= f < 166) or (210 <= f < 216)
                    rows.append((f, np.full((36, 64), 2.0 if is_dark else 160.0, dtype=np.float32)))
                return rows

            dest = pdir / 'pkg-01-followup.png'
            rep = pp.reprobe_packaging_followup(
                root / 'dummy.mp4', 40, 250, 25.0, 300,
                dest_png=dest,
                scan_gray_frames_fn=_scan_multi,
                decode_batch_fn=lambda vp, fs, fps, **kw: _make_rgb_tiles(len(fs), w=240, h=135),
            )
            self.assertGreaterEqual(len(rep['strip_paths']), 2)
            self.assertEqual(len(rep['strip_paths']), len(rep['strip_sha256s']))
            self.assertTrue(Path(rep['strip_paths'][0]).name == 'pkg-01-followup.png')
            self.assertTrue(Path(rep['strip_paths'][1]).name == 'pkg-01-followup-part2.png')
            for sp, expected_sha in zip(rep['strip_paths'], rep['strip_sha256s']):
                self.assertTrue(Path(sp).is_file())
                self.assertEqual(sha(Path(sp)), expected_sha)
            summary_txt = pp.format_transition_hints_summary(rep)
            self.assertIn('Detected visual transitions:', summary_txt)

            # 2. cmd_stage2 attaches all strip_paths & embeds transition hints into pkg-01 prompt
            wav1 = pdir / 'pkg-01.wav'
            wav1.write_bytes(b'RIFF' + b'\x00' * 2048)
            w_strip = pdir / 'w000.png'
            _make_rgb_tiles(1, w=240, h=135)[0].save(w_strip, format='PNG')
            plan_doc = {
                'schema': 'perception-plan-v2',
                'baseline_fingerprint': 'fp-t08',
                'fps': 25.0,
                'total_frames': 300,
                'windows': [{
                    'window_id': 'w-000',
                    'source_frames': [0, 40],
                    'core_frames': [0, 40],
                    'duration_s': 1.6,
                    'core_rel_s': [0.0, 1.6],
                    'wav_path': str(wav1),
                    'wav_sha256': sha(wav1),
                    'strip_path': str(w_strip),
                    'strip_sha256': sha(w_strip),
                }],
                'packaging_tasks': [{
                    'task_id': 'pkg-01',
                    'kind': 'outro_packaging',
                    'candidate_range': [40, 250],
                    'source_frames': [40, 250],
                    'wav_path': str(wav1),
                    'strip_path': rep['strip_paths'][0],
                    'strip_paths': rep['strip_paths'],
                    'strip_sha256s': rep['strip_sha256s'],
                    'transition_hints': rep['transition_hints'],
                }],
            }
            write(pdir / 'plan.json', plan_doc)
            captured_s2_tasks: list[dict] = []

            def _fake_batch_s2(tasks, cfg, max_workers=4):
                captured_s2_tasks.extend(tasks)
                return []

            with patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}), \
                 patch.object(abr, 'run_api_batch', side_effect=_fake_batch_s2):
                abr.cmd_stage2(Namespace(
                    course=str(course_p), run=str(run_dir),
                    provider='gemini', model='gemini-3.8-flash',
                    thinking_budget=0, thinking_level=None, max_workers=2, prepare_only=False,
                ))
            pkg_tasks_out = [t for t in captured_s2_tasks if t['task_id'] == 'pkg-01']
            self.assertEqual(len(pkg_tasks_out), 1)
            self.assertEqual(
                pkg_tasks_out[0]['media_paths'],
                [str(wav1), *rep['strip_paths']],
            )
            self.assertIn('Detected visual transitions:', pkg_tasks_out[0]['prompt'])

            # 3. cmd_stage2_followups on frame_accurate_observed=False re-probes and syncs packaging-followup-plan.json
            (Path(rep['strip_paths'][0])).unlink()
            (Path(rep['strip_paths'][1])).unlink()
            stale_strip = pdir / 'pkg-01.png'
            _make_rgb_tiles(1, w=240, h=135)[0].save(stale_strip, format='PNG')
            write(run_dir / 'evidence' / 'approved-boundaries.json', {'baseline_fingerprint': 'fp-t08', 'pending_reviews': []})
            write(run_dir / 'evidence' / 'pending-reviews.json', {
                'baseline_fingerprint': 'fp-t08',
                'items': [{
                    'kind': 'packaging_review',
                    'task_id': 'pkg-01',
                    'packaging_kind': 'outro_packaging',
                    'candidate_range': [40, 250],
                    'source_frames': [40, 250],
                    'wav_path': str(wav1),
                    'strip_path': str(stale_strip),
                    'reason': 'frame_accurate_observed=False due to contact-sheet gap',
                }],
            })

            def _mock_reprobe(vp, sa, sb, fps, tf, *, dest_png, **kw):
                return pp.reprobe_packaging_followup(
                    vp, sa, sb, fps, tf, dest_png=dest_png,
                    scan_gray_frames_fn=_scan_multi,
                    decode_batch_fn=lambda _vp, fs, _fps, **_kw: _make_rgb_tiles(len(fs), w=240, h=135),
                )

            with patch.object(abr, 'reprobe_packaging_followup', side_effect=_mock_reprobe) as spy_reprobe:
                prep_fup = abr.cmd_stage2_followups(Namespace(
                    course=str(course_p), run=str(run_dir),
                    prepare_only=True, subscription_mode=False, round=0, max_workers=2,
                ))
            self.assertEqual(spy_reprobe.call_count, 1)
            fup_plan = json.loads((pdir / 'packaging-followup-plan.json').read_text(encoding='utf-8'))
            self.assertEqual(len(fup_plan['tasks']), 1)
            self.assertGreaterEqual(len(fup_plan['tasks'][0]['strip_paths']), 2)
            exp_doc = json.loads(Path(prep_fup['expected_manifest']).read_text(encoding='utf-8'))
            self.assertEqual(len(exp_doc['entries']), 1)
            self.assertGreaterEqual(len(exp_doc['entries'][0]['expected_media']), 3)

            # Subsequent call with synced packaging-followup-plan.json MUST reuse strips without reprobing
            captured_fup_tasks: list[dict] = []
            with patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}), \
                 patch.object(abr, 'reprobe_packaging_followup', side_effect=AssertionError('must not reprobe synced entry')), \
                 patch.object(abr, 'run_api_batch', side_effect=lambda t, c, max_workers=4: (captured_fup_tasks.extend(t), [])[1]):
                abr.cmd_stage2_followups(Namespace(
                    course=str(course_p), run=str(run_dir),
                    provider='gemini', model='gemini-3.8-flash',
                    prepare_only=False, subscription_mode=False, round=0, max_workers=2,
                ))
            self.assertEqual(len(captured_fup_tasks), 1)
            self.assertGreaterEqual(len(captured_fup_tasks[0]['media_paths']), 3)
            self.assertIn('Detected visual transitions:', captured_fup_tasks[0]['prompt'])

            # 4. Bogus model='none' / subscription_replay ledger suppression
            ledger_p = run_dir / 'observability' / 'api-ledger.jsonl'
            ledger_p.unlink(missing_ok=True)
            abr._summarize_batch('stage2', [], abr._cfg_from_args(Namespace(prepare_only=True)), 0.1, run_dir=run_dir)
            abr._summarize_batch('stage2', [], abr._cfg_from_args(Namespace(subscription_mode=True)), 0.1, run_dir=run_dir)
            with patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
                replay_cfg = abr._cfg_from_args(Namespace(
                    prepare_only=False, subscription_mode=False, subscription_replay=True,
                    provider='gemini', model='gemini-3.8-flash',
                ))
            abr._summarize_batch('stage2', [], replay_cfg, 0.1, run_dir=run_dir)
            self.assertFalse(ledger_p.exists())

            # Real API call DOES append to api-ledger.jsonl
            with patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
                real_cfg = abr._cfg_from_args(Namespace(
                    prepare_only=False, subscription_mode=False, subscription_replay=False,
                    provider='gemini', model='gemini-3.8-flash',
                ))
            abr._summarize_batch('stage2', [], real_cfg, 0.25, run_dir=run_dir)
            lines = [json.loads(line) for line in ledger_p.read_text(encoding='utf-8').splitlines() if line.strip()]
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]['model'], 'gemini-3.8-flash')

    # --- T09: evidence_integrity + _phase2_adjudicate_packaging + cmd_stage2_followups strict SHA256 verification ---
    def test_t09_multisheet_expected_verification_and_phase2_adjudicate_packaging(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            run_dir = root / 'run'
            ev = run_dir / 'evidence'
            pdir = ev / 'perception'
            pdir.mkdir(parents=True, exist_ok=True)

            wav = pdir / 'pkg-01.wav'
            wav.write_bytes(b'RIFF-wav-payload')
            strip_a = pdir / 'pkg-01-followup.png'
            strip_b = pdir / 'pkg-01-followup-part2.png'
            extra_png = pdir / 'extra-unmanifested.png'
            _make_rgb_tiles(1, w=64, h=36)[0].save(strip_a, format='PNG')
            _make_rgb_tiles(1, w=64, h=36)[0].save(strip_b, format='PNG')
            strip_b.write_bytes(strip_b.read_bytes() + b'b-part')
            _make_rgb_tiles(1, w=64, h=36)[0].save(extra_png, format='PNG')
            extra_png.write_bytes(extra_png.read_bytes() + b'extra')

            wav_sha = sha(wav)
            a_sha = sha(strip_a)
            b_sha = sha(strip_b)
            extra_sha = sha(extra_png)

            fup_plan_p = pdir / 'packaging-followup-plan.json'
            obs_p = pdir / 'obs-pkg-01.json'

            def _write_obs(media_items: list[tuple[Path, str]]) -> None:
                write(obs_p, {
                    'media_files': [{'path': str(p.resolve()), 'sha256': s} for p, s in media_items],
                    'result': {
                        'decision': 'chapter_card',
                        'audio_observed': True,
                        'frame_accurate_observed': True,
                        'cut_start_frame': 60,
                        'cut_end_frame': 90,
                        'summary': 'verified packaging outro',
                    },
                })

            def _make_ctx(pkg_task: dict) -> ba.AdjudicationContext:
                pcm = np.zeros(200 * 640, dtype=np.float32)
                rms = np.full(200, 0.05, dtype=np.float32)
                db = ba._rms_db(rms)
                pcm.setflags(write=False)
                rms.setflags(write=False)
                db.setflags(write=False)
                return ba.AdjudicationContext(
                    course_path=root / 'course.json',
                    run_dir=run_dir,
                    perc_dir=pdir,
                    course={'source': {'path': str(root / 'dummy.mp4'), 'rate': '25/1', 'frames': 200}},
                    sdk={'fingerprint': 'fp-t09'},
                    plan={'packaging_tasks': [pkg_task]},
                    shots=[{'start': 0, 'end': 200, 'class': 'lecturer'}],
                    shot_cuts=[],
                    cues=[{'id': '1', 'start': 0, 'end': 50, 'text': 'hi'}],
                    fps=Fraction(25, 1),
                    total_frames=200,
                    pcm=pcm,
                    rms=rms,
                    db=db,
                    valleys=[],
                    ctc_tokens=[],
                    voice_matches=[],
                )

            base_pkg_task = {
                'task_id': 'pkg-01',
                'kind': 'outro_packaging',
                'candidate_range': [60, 120],
                'source_frames': [40, 150],
                'wav_path': str(wav),
                'wav_sha256': wav_sha,
                'strip_path': str(strip_a),
                'strip_sha256': a_sha,
                'strip_paths': [str(strip_a), str(strip_b)],
                'strip_sha256s': [a_sha, b_sha],
            }

            # Case 1: Multi-sheet {wav, A, B} with matching strip_sha256s PASSES in BOTH evidence_integrity and _phase2_adjudicate_packaging
            write(fup_plan_p, {
                'schema': 'packaging-followup-plan-v1',
                'tasks': [{
                    'task_id': 'pkg-01',
                    'wav_path': str(wav),
                    'wav_sha256': wav_sha,
                    'strip_path': str(strip_a),
                    'strip_sha256': a_sha,
                    'strip_paths': [str(strip_a), str(strip_b)],
                    'strip_sha256s': [a_sha, b_sha],
                }],
            })
            _write_obs([(wav, wav_sha), (strip_a, a_sha), (strip_b, b_sha)])
            exp1 = build_expected_from_native_followup_plans(run_dir)
            report1 = verify_stage_observations_against_expected(exp1)
            self.assertEqual(report1['observations_verified'], 1)
            self.assertEqual(report1['media_files_verified_three_way'], 3)
            self.assertEqual(report1['two_way_degraded_count'], 0)
            p2_ok = ba._phase2_adjudicate_packaging(_make_ctx(base_pkg_task))
            self.assertEqual(p2_ok['pending'], [])
            self.assertEqual(len(p2_ok['mid_packaging_cuts']), 1)

            # Case 2a: Obs omits B.png when plan expects {wav, A, B} -> FAILS strict exact set in BOTH entrypoints
            _write_obs([(wav, wav_sha), (strip_a, a_sha)])
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp1)
            with self.assertRaises(ObservationIntegrityError):
                ba._phase2_adjudicate_packaging(_make_ctx(base_pkg_task))

            # Case 2b: Extra unmanifested PNG in obs media_files -> FAILS strict_exact_set=True in _phase2_adjudicate_packaging
            _write_obs([(wav, wav_sha), (strip_a, a_sha), (strip_b, b_sha), (extra_png, extra_sha)])
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp1)
            with self.assertRaises(ObservationIntegrityError):
                ba._phase2_adjudicate_packaging(_make_ctx(base_pkg_task))

            # Case 2c: Tampered B.png on disk -> FAILS three-way live SHA check
            _write_obs([(wav, wav_sha), (strip_a, a_sha), (strip_b, b_sha)])
            strip_b.write_bytes(b'tampered-png-bytes')
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp1)
            with self.assertRaises(ObservationIntegrityError):
                ba._phase2_adjudicate_packaging(_make_ctx(base_pkg_task))

            # Case 2d: Missing B.png on disk -> FAILS live disk check
            strip_b.unlink()
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp1)
            with self.assertRaises(ObservationIntegrityError):
                ba._phase2_adjudicate_packaging(_make_ctx(base_pkg_task))

            # Restore B.png for Cases 3, 4, 5
            _make_rgb_tiles(1, w=64, h=36)[0].save(strip_b, format='PNG')
            strip_b.write_bytes(strip_b.read_bytes() + b'b-part2')
            b_sha2 = sha(strip_b)

            # Case 3a: Length-mismatched strip_sha256s -> raises fail-closed
            write(fup_plan_p, {
                'schema': 'packaging-followup-plan-v1',
                'tasks': [{
                    'task_id': 'pkg-01',
                    'wav_path': str(wav),
                    'wav_sha256': wav_sha,
                    'strip_paths': [str(strip_a), str(strip_b)],
                    'strip_sha256s': [a_sha],
                }],
            })
            with self.assertRaises(ValueError):
                build_expected_from_native_followup_plans(run_dir)
            with self.assertRaises((ValueError, ContractViolationError)):
                ba._phase2_adjudicate_packaging(_make_ctx({**base_pkg_task, 'strip_sha256s': [a_sha]}))

            # Case 3b (F-004): Explicit strip_sha256s=[hashA, ""] MUST fail/refuse everywhere (NO silent disk fallback or B drop!)
            bad_entry = {
                'task_id': 'pkg-01',
                'wav_path': str(wav),
                'wav_sha256': wav_sha,
                'strip_paths': [str(strip_a), str(strip_b)],
                'strip_sha256s': [a_sha, ''],
            }
            write(fup_plan_p, {'schema': 'packaging-followup-plan-v1', 'tasks': [bad_entry]})
            _write_obs([(wav, wav_sha), (strip_a, a_sha)])
            with self.assertRaises(ValueError):
                build_expected_from_native_followup_plans(run_dir)
            with self.assertRaises((ValueError, ContractViolationError)):
                ba._phase2_adjudicate_packaging(_make_ctx({**base_pkg_task, 'strip_sha256s': [a_sha, '']}))
            _write_obs([(wav, wav_sha), (strip_a, a_sha), (strip_b, b_sha2)])
            with self.assertRaises((ValueError, ContractViolationError)):
                ba._phase2_adjudicate_packaging(_make_ctx({**base_pkg_task, 'strip_sha256s': [a_sha, '']}))
            self.assertIsNone(abr._is_synced_followup_pkg_entry(bad_entry))

            # Explicit empty legacy strip_sha256="" also refused
            bad_legacy = {
                'task_id': 'pkg-01',
                'wav_path': str(wav),
                'wav_sha256': wav_sha,
                'strip_path': str(strip_a),
                'strip_sha256': '',
            }
            write(fup_plan_p, {'schema': 'packaging-followup-plan-v1', 'tasks': [bad_legacy]})
            with self.assertRaises(ValueError):
                build_expected_from_native_followup_plans(run_dir)
            with self.assertRaises((ValueError, ContractViolationError)):
                ba._phase2_adjudicate_packaging(_make_ctx({
                    'task_id': 'pkg-01', 'kind': 'outro_packaging',
                    'candidate_range': [60, 120], 'source_frames': [40, 150],
                    'wav_path': str(wav), 'wav_sha256': wav_sha,
                    'strip_path': str(strip_a), 'strip_sha256': '',
                }))
            self.assertIsNone(abr._is_synced_followup_pkg_entry(bad_legacy))

            # Case 4: Manual-item fallback WITHOUT strip_sha256s (+ duplicate strip_path) computes live SHA256s & deduplicates
            write(fup_plan_p, {
                'schema': 'packaging-followup-plan-v1',
                'tasks': [{
                    'task_id': 'pkg-01',
                    'wav_path': str(wav),
                    'strip_path': str(strip_a),
                    'strip_paths': [str(strip_a), str(strip_b)],
                }],
            })
            _write_obs([(wav, wav_sha), (strip_a, a_sha), (strip_b, b_sha2)])
            exp4 = build_expected_from_native_followup_plans(run_dir)
            exp4_doc = json.loads(exp4.read_text(encoding='utf-8'))
            self.assertEqual(len(exp4_doc['entries'][0]['expected_media']), 3)
            report4 = verify_stage_observations_against_expected(exp4)
            self.assertEqual(report4['observations_verified'], 1)
            self.assertEqual(report4['media_files_verified_three_way'], 3)

            # Case 5: Legacy single-sheet (strip_path + strip_sha256 only) PASSES
            write(fup_plan_p, {
                'schema': 'packaging-followup-plan-v1',
                'tasks': [{
                    'task_id': 'pkg-01',
                    'wav_path': str(wav),
                    'wav_sha256': wav_sha,
                    'strip_path': str(strip_a),
                    'strip_sha256': a_sha,
                }],
            })
            _write_obs([(wav, wav_sha), (strip_a, a_sha)])
            exp5 = build_expected_from_native_followup_plans(run_dir)
            report5 = verify_stage_observations_against_expected(exp5)
            self.assertEqual(report5['observations_verified'], 1)
            self.assertEqual(report5['media_files_verified_three_way'], 2)

            # Case 6 (F-004): strip_paths=[] + strip_sha256s=[] + non-empty legacy strip_path/strip_sha256 preserves legacy PNG
            f004_entry = {
                'task_id': 'pkg-01',
                'wav_path': str(wav),
                'wav_sha256': wav_sha,
                'strip_paths': [],
                'strip_sha256s': [],
                'strip_path': str(strip_a),
                'strip_sha256': a_sha,
            }
            f004_ctx_task = {
                'task_id': 'pkg-01', 'kind': 'outro_packaging',
                'candidate_range': [60, 120], 'source_frames': [40, 150],
                **f004_entry,
            }
            write(fup_plan_p, {'schema': 'packaging-followup-plan-v1', 'tasks': [f004_entry]})
            exp6 = build_expected_from_native_followup_plans(run_dir)
            _write_obs([(wav, wav_sha)])
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp6)
            with self.assertRaises(ObservationIntegrityError):
                ba._phase2_adjudicate_packaging(_make_ctx(f004_ctx_task))
            _write_obs([(wav, wav_sha), (strip_a, a_sha)])
            report6 = verify_stage_observations_against_expected(exp6)
            self.assertEqual(report6['media_files_verified_three_way'], 2)
            p2_f004 = ba._phase2_adjudicate_packaging(_make_ctx(f004_ctx_task))
            self.assertEqual(p2_f004['pending'], [])
            self.assertEqual(abr._is_synced_followup_pkg_entry(f004_entry), [str(strip_a.resolve())])

            # Case 7 (F-006): strip_paths=[A, B] (no strip_sha256s) + strip_path=A + strip_sha256=H_old MUST honor H_old
            orig_a_bytes = strip_a.read_bytes()
            h_old = a_sha
            f006_entry = {
                'task_id': 'pkg-01',
                'wav_path': str(wav),
                'wav_sha256': wav_sha,
                'strip_paths': [str(strip_a), str(strip_b)],
                'strip_path': str(strip_a),
                'strip_sha256': h_old,
            }
            f006_ctx_task = {
                'task_id': 'pkg-01', 'kind': 'outro_packaging',
                'candidate_range': [60, 120], 'source_frames': [40, 150],
                **f006_entry,
            }
            write(fup_plan_p, {'schema': 'packaging-followup-plan-v1', 'tasks': [f006_entry]})
            # Tamper A on disk -> H_new, and write obs declaring H_new
            strip_a.write_bytes(orig_a_bytes + b'tamper-f006')
            h_new = sha(strip_a)
            self.assertNotEqual(h_new, h_old)
            _write_obs([(wav, wav_sha), (strip_a, h_new), (strip_b, b_sha2)])
            exp7_tamper = build_expected_from_native_followup_plans(run_dir)
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp7_tamper)
            with self.assertRaises(ObservationIntegrityError):
                ba._phase2_adjudicate_packaging(_make_ctx(f006_ctx_task))
            self.assertIsNone(abr._is_synced_followup_pkg_entry(f006_entry))

            # Restore A intact matching H_old -> PASSES both
            strip_a.write_bytes(orig_a_bytes)
            _write_obs([(wav, wav_sha), (strip_a, h_old), (strip_b, b_sha2)])
            exp7_ok = build_expected_from_native_followup_plans(run_dir)
            report7 = verify_stage_observations_against_expected(exp7_ok)
            self.assertEqual(report7['media_files_verified_three_way'], 3)
            p2_f006 = ba._phase2_adjudicate_packaging(_make_ctx(f006_ctx_task))
            self.assertEqual(p2_f006['pending'], [])

            # Case 8 (F-006b): conflicting explicit hashes on same resolved path MUST raise ValueError
            conflict_entry = {
                'task_id': 'pkg-01',
                'wav_path': str(wav),
                'wav_sha256': wav_sha,
                'strip_paths': [str(strip_a), str(strip_b)],
                'strip_sha256s': [h_old, b_sha2],
                'strip_path': str(strip_a),
                'strip_sha256': '0' * 64,
            }
            with self.assertRaises(ValueError):
                resolve_packaging_expected_media(conflict_entry, require_existing_for_fallback=False)
            write(fup_plan_p, {'schema': 'packaging-followup-plan-v1', 'tasks': [conflict_entry]})
            with self.assertRaises(ValueError):
                build_expected_from_native_followup_plans(run_dir)
            with self.assertRaises((ValueError, ContractViolationError)):
                ba._phase2_adjudicate_packaging(_make_ctx({**f006_ctx_task, **conflict_entry}))
            self.assertIsNone(abr._is_synced_followup_pkg_entry(conflict_entry))

    def test_t09b_real_prepare_followup_evidence_to_native_manifest_and_verify(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            vid = root / 'multi_flash_followup.mp4'
            ff = ffmpeg_env.ffmpeg_bin()
            run_env = ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff)
            # 300f @ 25fps with 4 spaced 6f dark flashes inside [40..250): [60,66), [110,116), [160,166), [210,216) -> >=2 strip parts
            subprocess.run(
                [
                    ff, '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'color=c=white:s=64x36:r=25:d=2.40',
                    '-f', 'lavfi', '-i', 'color=c=black:s=64x36:r=25:d=0.24',
                    '-f', 'lavfi', '-i', 'color=c=white:s=64x36:r=25:d=1.76',
                    '-f', 'lavfi', '-i', 'color=c=black:s=64x36:r=25:d=0.24',
                    '-f', 'lavfi', '-i', 'color=c=white:s=64x36:r=25:d=1.76',
                    '-f', 'lavfi', '-i', 'color=c=black:s=64x36:r=25:d=0.24',
                    '-f', 'lavfi', '-i', 'color=c=white:s=64x36:r=25:d=1.76',
                    '-f', 'lavfi', '-i', 'color=c=black:s=64x36:r=25:d=0.24',
                    '-f', 'lavfi', '-i', 'color=c=white:s=64x36:r=25:d=3.36',
                    '-filter_complex', ''.join(f'[{i}:v]' for i in range(9)) + 'concat=n=9:v=1:a=0[v]',
                    '-map', '[v]', '-t', '12.0', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(vid),
                ],
                check=True, env=run_env, timeout=60,
            )
            course_p, run_dir = _scaffold_real_plan_course(root, vid, total_frames=300, fps_str='25/1')
            pdir = run_dir / 'evidence' / 'perception'
            write(run_dir / 'evidence' / 'pending-reviews.json', {
                'baseline_fingerprint': 'fp-real-pkg-01',
                'items': [{
                    'kind': 'packaging_review',
                    'task_id': 'pkg-01',
                    'packaging_kind': 'outro_packaging',
                    'candidate_range': [40, 250],
                    'source_frames': [40, 250],
                    'reason': 'frame_accurate_observed=False due to contact-sheet gap',
                }],
            })
            fup_res = ba.prepare_followup_evidence(course_p, run_dir)
            self.assertEqual(fup_res['packaging_tasks'], 1)
            fup_plan_p = pdir / 'packaging-followup-plan.json'
            self.assertTrue(fup_plan_p.is_file())
            fup_doc = json.loads(fup_plan_p.read_text(encoding='utf-8'))
            self.assertEqual(len(fup_doc['tasks']), 1)
            ft = fup_doc['tasks'][0]
            self.assertGreaterEqual(len(ft['strip_paths']), 2)
            self.assertEqual(len(ft['strip_sha256s']), len(ft['strip_paths']))
            wav_p = Path(ft['wav_path'])
            strip_a = Path(ft['strip_paths'][0])
            strip_b = Path(ft['strip_paths'][1])
            self.assertTrue(wav_p.is_file() and strip_a.is_file() and strip_b.is_file())

            obs_p = pdir / 'obs-pkg-01.json'
            full_media = [
                {'path': str(wav_p.resolve()), 'sha256': ft['wav_sha256']},
                *[{'path': str(Path(p).resolve()), 'sha256': s} for p, s in zip(ft['strip_paths'], ft['strip_sha256s'])],
            ]
            write(obs_p, {
                'media_files': full_media,
                'result': {
                    'decision': 'chapter_card',
                    'audio_observed': True,
                    'frame_accurate_observed': True,
                    'cut_start_frame': 60,
                    'cut_end_frame': 216,
                    'summary': 'verified full followup chain',
                },
            })
            exp = build_expected_from_native_followup_plans(run_dir)
            rep = verify_stage_observations_against_expected(exp)
            self.assertEqual(rep['observations_verified'], 1)
            self.assertEqual(rep['media_files_verified_three_way'], len(full_media))

            # Missing B from obs media_files -> rejected
            write(obs_p, {
                'media_files': full_media[:-1],
                'result': {
                    'decision': 'chapter_card', 'audio_observed': True, 'frame_accurate_observed': True,
                    'cut_start_frame': 60, 'cut_end_frame': 216, 'summary': 'missing part2',
                },
            })
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp)

            # Tampered B on disk -> rejected
            write(obs_p, {
                'media_files': full_media,
                'result': {
                    'decision': 'chapter_card', 'audio_observed': True, 'frame_accurate_observed': True,
                    'cut_start_frame': 60, 'cut_end_frame': 216, 'summary': 'tampered part2',
                },
            })
            strip_b.write_bytes(b'tampered-b-png')
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(exp)


if __name__ == '__main__':
    unittest.main()
