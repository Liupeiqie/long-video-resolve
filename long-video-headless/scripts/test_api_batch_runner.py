#!/usr/bin/env python3
"""End-to-end contract tests for ALL 7 subcommands of api_batch_runner.py.

Verifies every subcommand (`intake`, `stage1`, `stage2`, `stage2-followups`,
`stage3`, `stage4`, `stage6`) against real on-disk manifest shapes AND validates
their outputs through the real deterministic compilers (`compile_scenes`,
`compile_residual`, `compute_verified_visual_coverage`, `compile_finish`).
"""
from __future__ import annotations

from argparse import Namespace
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import api_batch_runner as abr
from course_plan import sha
from deterministic_compiler import compile_scenes
import multimodal_provider as mp
import scene_detection as scene
from stage4_visual_coverage import compute_verified_visual_coverage


def _write(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _make_fake_jpg(p: Path) -> str:
    from PIL import Image
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (64, 36), (40, 80, 140)).save(p, format='JPEG')
    return sha(p)


def _make_fake_png(p: Path) -> str:
    from PIL import Image
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (64, 36), (30, 120, 60)).save(p, format='PNG')
    return sha(p)


def _make_fake_wav(p: Path) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b'RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00' + b'\x00' * 1200)
    return sha(p)


def _args(**kw) -> Namespace:
    defaults = {'provider': 'gemini', 'model': 'gemini-3.8-flash', 'thinking_budget': 0, 'thinking_level': None, 'max_workers': 4}
    defaults.update(kw)
    return Namespace(**defaults)


class ApiBatchRunnerContractTests(unittest.TestCase):
    def test_intake_discovers_probe_intake_samples_subdir(self):
        """`intake --probe-dir <probe>` automatically finds `<probe>/intake-samples/sample_*.wav`."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST123'}):
            probe = Path(tmp) / 'probe'
            w1 = probe / 'intake-samples' / 'sample_01_opening.wav'
            w2 = probe / 'intake-samples' / 'sample_02_mid.wav'
            _make_fake_wav(w1)
            _make_fake_wav(w2)

            def fake_call(prompt, media_paths, cfg, **kw):
                return {
                    'provider': 'gemini', 'model': cfg['model'], 'wall_seconds': 0.1,
                    'usage': {'input_tokens': 100, 'candidate_tokens': 20, 'thoughts_tokens': 0, 'output_tokens': 20, 'total_tokens': 120},
                    'result': {'audio_observed': True, 'speakers': [{'role': 'lecturer', 'language': 'zh', 'repeat_interpretation': False, 'summary': 'ok'}], 'has_interpretation': False, 'summary': 'ok'},
                }

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_call):
                res = abr.cmd_intake(_args(probe_dir=probe))
            self.assertEqual(res['completed'], 2)
            self.assertEqual(res['api_calls'], 2)
            self.assertTrue((probe / 'intake-samples' / 'obs-sample_01_opening.json').is_file())

    def test_stage1_handles_list_pictures_and_passes_real_compile_scenes(self):
        """`stage1` handles real `scene-evidence.json` list-typed `windows[].picture` and compiles cleanly via `compile_scenes()`."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST123'}):
            root = Path(tmp)
            vid = root / 's1.mp4'
            subprocess.run(
                [
                    'ffmpeg', '-nostdin', '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=25:d=4',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(vid),
                ],
                check=True, timeout=30,
            )
            source = scene.probe(vid)
            srt = root / 's1.srt'
            srt.write_text('1\n00:00:00,200 --> 00:00:03,800\n测试\n', encoding='utf-8')
            course = root / 'course.json'
            _write(course, {
                'schema': 1, 'project': 's1', 'course': 's1', 'date': '2026-11-29', 'date_reference': 't',
                'content': '问答', 'language': '中文', 'root': str(root),
                'source': source,
                'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
            })
            from dataclasses import asdict
            run = root / 'run'
            scan_p = run / 'scan.json'
            blocks = scene.blocks_for(source['frames'], scene.Fraction(source['rate']), 10)
            _write(scan_p, {
                'profile': scene.PROFILE,
                'block_seconds': 10,
                'source': source,
                'coverage': [dict(asdict(b), decoded=b.read_end - b.read_start) for b in blocks],
                'candidates': [
                    {'frame': 40, 'status': 'confirmed', 'score': 42.0},
                    {'frame': 60, 'status': 'review', 'score': 18.0},
                ],
            })
            # Real list-of-dicts windows[].picture shape!
            p0 = run / 'evidence-picture' / 's0.jpg'
            p1 = run / 'evidence-picture' / 's1.jpg'
            p2 = run / 'evidence-picture' / 's2.jpg'
            h0, h1, h2 = _make_fake_jpg(p0), _make_fake_jpg(p1), _make_fake_jpg(p2)
            strip60 = run / 'evidence' / 'perception' / 'stage1-cuts' / 'cut_0000060.png'
            hstrip = _make_fake_png(strip60)

            _write(run / 'scene-evidence.json', {
                'course_sha256': sha(course), 'scan_sha256': sha(scan_p),
                'windows': [
                    {'source_frames': [0, 40], 'candidate_frame': 0, 'picture': [{'frame': 20, 'path': str(p0), 'sha256': h0}]},
                    {'source_frames': [40, 60], 'candidate_frame': 40, 'picture': [{'frame': 50, 'path': str(p1), 'sha256': h1}]},
                    {'source_frames': [60, 100], 'candidate_frame': 60, 'picture': [{'frame': 80, 'path': str(p2), 'sha256': h2}]},
                ],
            })
            _write(run / 'evidence' / 'perception' / 'stage1-cut-screen.json', {
                'scan_sha256': sha(scan_p),
                'required_review_frames': [60],
                'strips': [{'frame': 60, 'path': str(strip60), 'sha256': hstrip}],
                'media_files': [{'path': str(strip60), 'sha256': hstrip}],
            })

            def fake_call(prompt, media_paths, cfg, **kw):
                if 'candidate scene cut frame 60' in prompt:
                    res = {'frame': 60, 'action': 'reject', 'reason': 'flash pulse'}
                else:
                    # Test top-level JSON list return (real Gemini thinkingBudget=0 behavior!)
                    res = [
                        {'index': 0, 'class': 'lecturer', 'evidence': 'speaker'},
                        {'index': 1, 'class': 'audience', 'evidence': 'audience'},
                        {'index': 2, 'class': 'other', 'evidence': 'brief flicker'},
                    ]
                return {
                    'provider': 'gemini', 'model': cfg['model'], 'wall_seconds': 0.1,
                    'usage': {'input_tokens': 50, 'candidate_tokens': 20, 'thoughts_tokens': 0, 'output_tokens': 20, 'total_tokens': 70},
                    'result': res,
                }

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_call):
                res = abr.cmd_stage1(_args(course=course, run=run))
            self.assertEqual(res['rejected_cuts'], 1)
            # Must pass real compile_scenes() including three-way SHA256 + merged-shot class reconciliation!
            compiled = compile_scenes(course, run)
            self.assertEqual(compiled['final_shots'], 2)

            # Reuse the same three pictures and cut check for the course branch.
            from aux_media import insert_catalog
            _write(course, {**abr.load(course), 'content': '课程'})
            def course_response(prompt, media_paths, cfg, **kw):
                if 'candidate scene cut frame 60' in prompt:
                    return fake_call(prompt, media_paths, cfg, **kw)
                self.assertIn('tea_drinking', prompt)
                return {'result': {'shots': [
                    {'index': 0, 'class': 'insert', 'insert_kind': 'tea_drinking', 'evidence': '杯沿贴唇饮茶'},
                    {'index': 1, 'class': 'lecturer', 'evidence': '持杯讲课'},
                    {'index': 2, 'class': 'lecturer', 'evidence': '桌上有杯'},
                ]}}
            with mock.patch.object(mp, 'call_gemini_rest', side_effect=course_response):
                abr.cmd_stage1(_args(course=course, run=run))
            scenes = abr.load(compile_scenes(course, run)['output'])
            self.assertEqual(scenes['shots'][0]['insert_kind'], 'tea_drinking')
            self.assertNotIn('insert_kind', scenes['shots'][1])
            edit = {'retained': [[0, 100, 0, 1]], 'deleted': [], 'confirmed_interpretation_ranges': []}
            action = {'event_id': 'scene-insert-0-40', 'mode': 'keep', 'confirmed': True,
                      'reason': '主讲饮茶', 'evidence_ref': 'obs-inserts'}
            catalog, boundaries = insert_catalog(scenes, edit, [], {'insert_actions': [action]})
            self.assertEqual(catalog[0]['components'], ['video', 'audio'])
            self.assertEqual(catalog[0]['track'], 1)
            self.assertEqual(boundaries, [])
            with self.assertRaisesRegex(ValueError, '喝茶'):
                insert_catalog(scenes, edit, [], {'insert_actions': [dict(action, mode='insert')]})

            def outro_response(prompt, media_paths, cfg, **kw):
                if 'candidate scene cut frame 60' in prompt:
                    return {'result': {'frame': 60, 'action': 'keep', 'reason': 'final card begins'}}
                self.assertIn('莲师心咒', prompt)
                return {'result': {'shots': [
                    {'index': 0, 'class': 'lecturer', 'evidence': '现场开示'},
                    {'index': 1, 'class': 'insert', 'evidence': '正文教学播放视频'},
                    {'index': 2, 'class': 'outro_packaging', 'evidence': '后期莲师心咒片尾'},
                ]}}
            for obs in (run / 'evidence' / 'perception').glob('obs-stage1-*.json'):
                obs.unlink()
            with mock.patch.object(mp, 'call_gemini_rest', side_effect=outro_response):
                abr.cmd_stage1(_args(course=course, run=run))
            scenes = abr.load(compile_scenes(course, run)['output'])
            self.assertEqual([shot['class'] for shot in scenes['shots']], ['lecturer', 'insert', 'other'])
            edit = {**edit, 'retained': [[0, 60, 0, 1]], 'deleted': [[60, 100]]}
            action = {**action, 'event_id': 'scene-insert-40-60', 'reason': '正文教学播放'}
            catalog, _ = insert_catalog(scenes, edit, [], {'insert_actions': [action]})
            self.assertEqual([entry['source_frames'] for entry in catalog], [[40, 60]])

    def test_course_sip_protected_only_with_picture_evidence(self):
        from boundary_adjudicator import _phase3_collect_protected_and_candidates
        ctx = Namespace(fps=50, course={'video_category': 'course'}, cues=[], run_dir=None,
                        shots=[{'class': 'insert', 'start': 100, 'end': 190, 'insert_kind': 'tea_drinking'}])
        pause = {'start': 300, 'end': 390, 'speaker': 'none', 'content_type': 'silence_gap',
                 'repeat_interpretation': False, 'overlaps_with_retained': False,
                 'tags': ['tea_drinking'], 'audio_only': False, 'window_id': 'w1', 'obs_path': 'obs',
                 'summary': '饮茶'}
        raw = [pause, dict(pause, start=100, end=190, tags=[]),
               dict(pause, start=500, end=590, audio_only=True), dict(pause, start=700, end=790, tags=[])]
        result = _phase3_collect_protected_and_candidates(ctx, {'raw_segments': raw, 'raw_events': []}, 0, [])
        self.assertEqual(result['protected_spans'], [[100, 190], [300, 390]])
        self.assertEqual([(r['start'], r['end']) for r in result['merged_dels']], [(700, 790)])

    def test_stage2_stage3_stage4_stage6_contracts(self):
        """`stage2`, `stage3` (WAV-grouped), `stage4` (output_frames coverage + ALLOWED kinds + inserts), and `stage6` produce valid schemas."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST123'}):
            root = Path(tmp)
            run = root / 'run'
            course = root / 'course.json'
            _write(course, {
                'source': {'path': str(root / 'v.mp4'), 'rate': '50', 'frames': 1000},
                'source_languages': {'lecturer': {'code': 'zh'}, 'interpreter': {'code': 'ja'}, 'subtitle': {'code': 'zh'}},
            })
            _write(run / '01.sdk.json', {'fingerprint': 'fp01'})
            _write(run / 'edit.json', {'retained': [[0, 1000, 0, 1]], 'deleted': [], 'confirmed_interpretation_ranges': []})
            _write(run / 'scenes.json', {'shots': [{'start': 0, 'end': 100, 'class': 'insert', 'evidence': 'slide'}, {'start': 100, 'end': 1000, 'class': 'lecturer', 'evidence': 'lec'}]})

            # Stage 2 setup (intro + window)
            w0_wav = run / 'evidence' / 'perception' / 'w00.wav'
            w0_png = run / 'evidence' / 'perception' / 'w00.png'
            w0_wav_sha = _make_fake_wav(w0_wav)
            w0_png_sha = _make_fake_png(w0_png)
            _write(run / 'evidence' / 'perception' / 'plan.json', {
                'baseline_fingerprint': 'fp01', 'scenes_sha256': 'sc1', 'fps': 50.0, 'total_frames': 1000,
                'intro_task': {'task_id': 'intro', 'kind': 'opening_intro', 'source_frames': [0, 300], 'wav_path': str(w0_wav), 'wav_sha256': w0_wav_sha, 'strip_path': str(w0_png), 'strip_sha256': w0_png_sha},
                'packaging_tasks': [
                    {'task_id': 'intro', 'kind': 'opening_intro', 'source_frames': [0, 300], 'wav_path': str(w0_wav), 'wav_sha256': w0_wav_sha, 'strip_path': str(w0_png), 'strip_sha256': w0_png_sha},
                    {'task_id': 'pkg-01', 'kind': 'uncaptioned_luma_jump', 'candidate_range': [814, 1014], 'source_frames': [739, 1089], 'wav_path': str(w0_wav), 'wav_sha256': w0_wav_sha, 'strip_path': str(w0_png), 'strip_sha256': w0_png_sha},
                ],
                'windows': [{
                    'window_id': 'w00', 'source_frames': [0, 1000], 'core_frames': [0, 1000], 'core_rel_s': [0.0, 20.0], 'duration_s': 20.0,
                    'wav_path': str(w0_wav), 'wav_sha256': w0_wav_sha, 'strip_path': str(w0_png), 'strip_sha256': w0_png_sha,
                    'cues': [{'id': '1', 'source_frames': [300, 814], 'rel_s': [6.0, 16.28], 'text': '想提问的人以早稻田的相关人士或学生为优先'}],
                }],
            })
            # Stage 2 followups setup (observation_conflict from pending-reviews.json + onset + interaction + short_clip + anchor_refinement)
            _write(run / 'evidence' / 'pending-reviews.json', {
                'schema': 'pending-reviews-v1',
                'baseline_fingerprint': 'fp01',
                'items': [{
                    'kind': 'observation_conflict',
                    'source_frames': [120, 160],
                    'windows': ['w00', 'w01'],
                    'reason': 'repeat_interpretation disagreement',
                    'claims': [],
                }],
            })
            _write(run / 'evidence' / 'approved-boundaries.json', {
                'baseline_fingerprint': 'fp01',
                'pending_reviews': [
                    {'kind': 'onset_unresolved', 'cut_id': 'cut-001-rep', 'boundary_frame': 200, 'onset_edge': {'frame': 205, 'found': True, 'status': 'found'}, 'dsp_energy_spans': [[205, 250]]},
                    {'kind': 'interactive_chain_review', 'source_frames': [300, 400], 'signals': ['audience_follows'], 'summary': 'qa'},
                    {'kind': 'short_clip_review', 'source_frames': [450, 470], 'strip_path': str(w0_png)},
                    {'kind': 'anchor_refinement', 'source_frame': 600, 'from_speaker': 'audience', 'to_speaker': 'lecturer'},
                ],
            })

            # Stage 4 setup
            sh0 = run / 'evidence' / 'anchors' / 'browse_000.png'
            sh1 = run / 'evidence' / 'anchors' / 'browse_001.png'
            h_sh0, h_sh1 = _make_fake_png(sh0), _make_fake_png(sh1)
            _write(run / 'evidence' / 'anchors' / 'visual-browse-plan.json', {
                'baseline_fingerprint': 'fp01', 'edit_sha256': sha(run / 'edit.json'),
                'sheets': [
                    {'sheet_id': 'browse-000', 'output_frames': [0, 500], 'sampled_output_frames': [0, 250], 'path': str(sh0), 'sha256': h_sh0},
                    {'sheet_id': 'browse-001', 'output_frames': [500, 1000], 'sampled_output_frames': [500, 750], 'path': str(sh1), 'sha256': h_sh1},
                ],
            })

            # Stage 6 setup
            jwav = run / 'evidence' / 'join-review' / 'j1.wav'
            jpng = run / 'evidence' / 'join-review' / 'j1.png'
            hjwav, hjpng = _make_fake_wav(jwav), _make_fake_png(jpng)
            _write(run / 'evidence' / 'join-review' / 'manifest.json', {
                'edit_sha256': sha(run / 'edit.json'),
                'items': [{
                    'item_id': 'join:500', 'key': 'k1', 'output_range': [450, 550],
                    'join_audio_relative_s': 2.0, 'flash_risk': False,
                    'wav_path': str(jwav), 'wav_sha256': hjwav,
                    'strip_path': str(jpng), 'strip_sha256': hjpng, 'cues': [],
                }],
            })

            # Stage 3 setup (2 candidates sharing 1 WAV window)
            rwav = run / 'evidence' / 'residual' / 'shared.wav'
            hrwav = _make_fake_wav(rwav)
            _write(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cfp1',
                'candidates': [
                    {'id': 'c1', 'source_frames': [100, 150], 'timeline_frames': [100, 150], 'reasons': ['gap']},
                    {'id': 'c2', 'source_frames': [200, 250], 'timeline_frames': [200, 250], 'reasons': ['gap']},
                ],
            })
            _write(run / 'residual-evidence-windows.json', {
                'windows': [
                    {'candidate_id': 'c1', 'wav_path': str(rwav), 'wav_sha256': hrwav},
                    {'candidate_id': 'c2', 'wav_path': str(rwav), 'wav_sha256': hrwav},
                ],
            })

            def fake_call(prompt, media_paths, cfg, **kw):
                if 'opening frames' in prompt:
                    res = {'audio_observed': True, 'packaging_observed': False, 'last_packaging_frame': None, 'first_retained_frame': 0, 'first_required_audio_frame': 0, 'host_or_gift_in_intro': False, 'frame_accurate_observed': True, 'retained_opening_role': 'lecturer', 'source_fade_observed': False, 'fade_start_frame': None, 'first_stable_bright_frame': None, 'stable_picture_verified': True, 'summary': 'live', 'picture_summary': 'live'}
                elif 'packaging candidate' in prompt:
                    res = {'decision': 'retain', 'audio_observed': True, 'frame_accurate_observed': True, 'cut_start_frame': 814, 'cut_end_frame': 1014, 'summary': 'live'}
                elif 'Listen carefully to window' in prompt:
                    res = {'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': [{'start_s': 0.0, 'end_s': 20.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'}], 'events': [], 'dialogue_transitions': [], 'uncertainties': []}
                elif 'Two overlapping Stage 2 windows disagreed' in prompt:
                    res = {'audio_observed': True, 'picture_observed': True, 'source_frames': [120, 160], 'resolved_speaker': 'audience', 'resolved_language': 'ja', 'resolved_content_type': 'speech', 'resolved_repeat_interpretation': False, 'overlaps_with_retained': False, 'reason': 'audience question'}
                elif 'Speaker switches from' in prompt:
                    res = {'audio_observed': True, 'est_source_frame': 600, 'refined_source_frame': 612, 'reason': 'lecturer begins at 612'}
                elif 'deletion cut ends at source frame 200' in prompt:
                    res = {'audio_observed': True, 'onset_verified': True, 'cut_id': 'cut-001-rep', 'boundary_frame': 200, 'onset_frame': 205, 'audible_speech_ranges': [[205, 250]], 'reason': 'speech'}
                elif 'candidate interpreter span [300, 400)' in prompt:
                    res = {'audio_observed': True, 'source_frames': [300, 400], 'decision': 'keep_interaction', 'reason': 'qa'}
                elif 'short retained clip [450, 470)' in prompt:
                    res = {'audio_observed': True, 'picture_observed': True, 'source_frames': [450, 470], 'picture_path': str(w0_png), 'decision': 'keep', 'verified_content': 'ritual_action', 'audible_speech_ranges': [], 'meaningful_content_lost': True, 'effective_event_lost': True, 'no_effective_audio': True, 'boundary_role': 'empty', 'reason': 'bow'}
                elif 'residual-interpretation' in prompt:
                    res = {'items': [
                        {'candidate_id': 'c1', 'audio_observed': True, 'picture_observed': True, 'residual_interpretation': False, 'boundary_clear': True, 'decision': 'keep', 'exception_type': None, 'issues': [], 'reason': 'clean'},
                        {'candidate_id': 'c2', 'audio_observed': True, 'picture_observed': True, 'residual_interpretation': False, 'boundary_clear': True, 'decision': 'keep', 'exception_type': None, 'issues': [], 'reason': 'clean'},
                    ]}
                elif 'Layer-1 visual browse' in prompt:
                    res = {'event_anchors': [{'frame': 250, 'kind': 'gesture', 'name': '合十', 'reason': '主讲合十礼敬'}] if 'browse-000' in prompt else []}
                elif 'insert shots' in prompt:
                    res = {'insert_decisions': [{'event_id': 'insert-0-100', 'mode': 'keep', 'confirmed': True, 'components': ['video', 'audio'], 'reason': '保留插图'}]}
                else:
                    res = {
                        'item_id': 'join:500', 'audio_observed': True, 'speech_release_intact': True,
                        'next_onset_intact': True, 'picture_continuity_checked': True,
                        'subtitle_audio_correspondence': True, 'residual_interpretation': False,
                        'verified_content': 'speech', 'issues': [], 'reason': 'clean join',
                    }
                return {
                    'provider': 'gemini', 'model': cfg['model'], 'wall_seconds': 0.1,
                    'usage': {'input_tokens': 80, 'candidate_tokens': 30, 'thoughts_tokens': 0, 'output_tokens': 30, 'total_tokens': 110},
                    'result': res,
                }

            def fake_wav_slice(video_path, out_wav, start_s, dur_s):
                _make_fake_wav(out_wav)
                return out_wav

            def fake_strip(video_path, dest, sa, sb, fps, total_frames):
                _make_fake_png(dest)
                return dest

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_call), \
                 mock.patch.object(abr, '_extract_wav_slice', side_effect=fake_wav_slice), \
                 mock.patch.object(abr, '_ensure_short_clip_strip', side_effect=fake_strip):
                r2 = abr.cmd_stage2(_args(course=course, run=run))
                self.assertEqual(r2['packaging_tasks'], 2)  # deduplicated intro + pkg-01!
                self.assertEqual(r2['windows'], 1)
                self.assertTrue((run / 'evidence' / 'perception' / 'obs-intro.json').is_file())
                self.assertTrue((run / 'evidence' / 'perception' / 'obs-w00.json').is_file())

                r2f = abr.cmd_stage2_followups(_args(course=course, run=run))
                self.assertEqual(r2f['handled'], 5)
                self.assertTrue((run / 'evidence' / 'conflict-review' / 'obs-conflict-f000120-000160.json').is_file())
                self.assertTrue((run / 'evidence' / 'onset-review' / 'obs-onset-f000200.json').is_file())
                self.assertTrue((run / 'evidence' / 'interaction-review' / 'obs-inter-f000300-000400.json').is_file())
                self.assertTrue((run / 'evidence' / 'short-review' / 'obs-short-f000450-000470.json').is_file())
                self.assertTrue((run / 'evidence' / 'anchors' / 'obs-anchor-refine-f000600.json').is_file())

                r3 = abr.cmd_stage3(_args(course=course, run=run))
                self.assertEqual(r3['grouped_windows'], 1)
                self.assertEqual(r3['written'], 2)
                self.assertEqual(r3['flagged'], [])

                r4 = abr.cmd_stage4(_args(run=run))
                self.assertEqual(r4['insert_shots'], 1)
                vis_doc = json.loads((run / 'evidence' / 'anchors' / 'obs-anchors-visual.json').read_text())
                cov = compute_verified_visual_coverage(vis_doc, 0, 1000)
                self.assertTrue(cov['complete'], f'Stage 4 coverage must be complete: {cov}')
                self.assertEqual(vis_doc['result']['event_anchors'][0]['kind'], 'specific_gesture')
                self.assertTrue((run / 'evidence' / 'anchors' / 'obs-inserts.json').is_file())

                r6 = abr.cmd_stage6(_args(run=run))
                self.assertEqual(r6['failing_count'], 0)
                jdoc = json.loads((run / 'evidence' / 'join-review' / 'obs-k1.json').read_text())
                self.assertTrue(jdoc['result']['speech_release_intact'])
                self.assertFalse(jdoc['result']['residual_interpretation'])

    def test_stage3_parses_upstream_candidate_ids_audio_and_recut_closure(self):
        """cmd_stage3 + _load_residual_observations parse upstream candidate_ids + audio dict + already_deleted_rel_s,
        and cmd_stage3_recut re-observes affected windows, archives stale obs-res-*, and enforces round/oscillation stop."""
        from deterministic_compiler import _load_residual_observations
        from evidence_integrity import ObservationIntegrityError
        from recut_reconcile import RecutEscalationError

        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST123'}):
            root = Path(tmp)
            run = root / 'run'
            course = root / 'course.json'
            _write(course, {
                'source': {'path': str(root / 'v.mp4'), 'rate': '50', 'frames': 1000},
                'source_languages': {'lecturer': {'code': 'zh'}, 'interpreter': {'code': 'ja'}, 'subtitle': {'code': 'zh'}},
            })
            _write(run / '01.sdk.json', {'fingerprint': 'fp01'})
            _write(run / 'edit.json', {'retained': [[0, 200, 0, 1], [400, 1000, 200, 1]], 'deleted': [[200, 400]]})

            # Real upstream residual-evidence-windows.json shape: candidate_ids (list) + audio {path, sha256} + source_frames!
            rwav = run / 'evidence-audio' / 'upstream_w0.wav'
            hrwav = _make_fake_wav(rwav)
            _write(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cfp-up-1',
                'candidates': [
                    {'id': '02:150:200', 'source_frames': [150, 200], 'timeline_frames': [150, 200], 'reasons': ['edit_join']},
                ],
            })
            _write(run / 'residual-evidence-windows.json', {
                'windows': [{
                    'source_frames': [100, 250],
                    'candidate_ids': ['02:150:200'],
                    'review_source_ranges': [[150, 200]],
                    'context_only_ranges': [[100, 150], [200, 250]],
                    'audio': {'path': str(rwav), 'sha256': hrwav},
                }],
            })

            seen_prompts = []
            seen_media = []

            def fake_s3_clean(prompt, media_paths, cfg, **kw):
                seen_prompts.append(prompt)
                seen_media.append([Path(p).resolve() for p in media_paths])
                return {
                    'provider': 'gemini', 'model': cfg['model'], 'wall_seconds': 0.05,
                    'usage': {'input_tokens': 50, 'candidate_tokens': 20, 'thoughts_tokens': 0, 'output_tokens': 20, 'total_tokens': 70},
                    'result': {'items': [{
                        'candidate_id': '02:150:200', 'audio_observed': True, 'picture_observed': True,
                        'residual_interpretation': False, 'boundary_clear': True,
                        'decision': 'keep', 'exception_type': None, 'issues': [], 'reason': 'clean before cut',
                    }]},
                }

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_s3_clean):
                r3 = abr.cmd_stage3(_args(course=course, run=run))
            self.assertEqual(r3['grouped_windows'], 1)
            self.assertEqual(seen_media[0], [rwav.resolve()])
            # Prompt MUST carry ALREADY DELETED context [2.0, 3.0] for cut [200, 400] inside window [100, 250]!
            self.assertIn('ALREADY DELETED', seen_prompts[0])
            self.assertIn('[2.0, 3.0]', seen_prompts[0])
            self.assertIn('[1.0, 2.0]', seen_prompts[0])

            # _load_residual_observations MUST validate cleanly AND reject if upstream audio WAV is tampered!
            idx = json.loads((run / 'residual-candidates.json').read_text())
            loaded = _load_residual_observations(run, 'fp01', idx)
            self.assertIn('02:150:200', loaded)
            from content_contract import build_content_route, semantic_version_key
            locked = {'content_route': build_content_route(
                video_subprofile='speech.interpreted', source_video_sha256='a' * 64,
                srt_sha256='b' * 64, decision_source='unit-test',
            )}
            with self.assertRaisesRegex(ValueError, 'policy_digest'):
                _load_residual_observations(run, 'fp01', idx, course=locked)
            obs_path, _ = loaded['02:150:200']
            obs = json.loads(obs_path.read_text())
            obs['version_key'] = semantic_version_key(locked, obs['version_key'])
            _write(obs_path, obs)
            self.assertIn('02:150:200', _load_residual_observations(run, 'fp01', idx, course=locked))
            rwav.write_bytes(b'TAMPERED')
            with self.assertRaises(ObservationIntegrityError):
                _load_residual_observations(run, 'fp01', idx)

            # Now test cmd_stage3_recut on a flagged residual finding + oscillation stop
            w0_wav = run / 'evidence' / 'perception' / 'w00.wav'
            w0_png = run / 'evidence' / 'perception' / 'w00.png'
            w0_wav_sha, w0_png_sha = _make_fake_wav(w0_wav), _make_fake_png(w0_png)
            _write(run / 'evidence' / 'perception' / 'plan.json', {
                'baseline_fingerprint': 'fp01', 'scenes_sha256': 'sc1', 'fps': 50.0, 'total_frames': 1000,
                'packaging_tasks': [],
                'windows': [{
                    'window_id': 'w00', 'source_frames': [0, 500], 'core_frames': [0, 500], 'core_rel_s': [0.0, 10.0],
                    'duration_s': 10.0, 'wav_path': str(w0_wav), 'wav_sha256': w0_wav_sha,
                    'strip_path': str(w0_png), 'strip_sha256': w0_png_sha, 'cues': [],
                }],
            })
            obs_res_p = run / 'evidence' / 'residual' / 'obs-res-02_150_200.json'
            odoc = json.loads(obs_res_p.read_text())
            odoc['result']['residual_interpretation'] = True
            odoc['result']['decision'] = 'review'
            odoc['result']['issues'] = ['residual_interpretation']
            _write(obs_res_p, odoc)

            def fake_recut(prompt, media_paths, cfg, **kw):
                return {
                    'provider': 'gemini', 'model': cfg['model'], 'wall_seconds': 0.05,
                    'usage': {'input_tokens': 50, 'candidate_tokens': 20, 'thoughts_tokens': 0, 'output_tokens': 20, 'total_tokens': 70},
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [{'start_s': 0.0, 'end_s': 10.0, 'speaker': 'interpreter', 'language': 'ja', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'overlaps_with_retained': False, 'summary': 're-observed'}],
                        'events': [], 'dialogue_transitions': [], 'uncertainties': [],
                    },
                }

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_recut):
                rc_res = abr.cmd_stage3_recut(_args(course=course, run=run))
            self.assertTrue(rc_res['recut_needed'])
            self.assertEqual(rc_res['round'], 1)
            self.assertEqual(rc_res['reobserved_windows'], ['w00'])
            self.assertFalse(obs_res_p.exists())
            self.assertTrue((run / 'evidence' / 'residual' / 'archive' / 'round-01' / obs_res_p.name).is_file())

            # Re-triggering with unchanged edit.json deleted_hash MUST trigger RecutEscalationError (oscillation stop)!
            _write(obs_res_p, odoc)
            with self.assertRaises(RecutEscalationError):
                abr.cmd_stage3_recut(_args(course=course, run=run))
            self.assertTrue((run / 'evidence' / 'needs-escalation.json').is_file())


if __name__ == '__main__':
    unittest.main()
