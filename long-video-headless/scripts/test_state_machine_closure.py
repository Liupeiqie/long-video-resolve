#!/usr/bin/env python3
"""Runtime state-machine closure tests for ALL 6 pending_reviews kinds (v3 Phase 2).

Proves BOTH static completeness AND live end-to-end runtime closure for every kind in
PENDING_REVIEW_REGISTRY:
  1. observation_conflict     (blocks stage2_decisions)
  2. packaging_review         (blocks stage2_decisions; both missing-file & invalid-decision paths)
  3. interactive_chain_review (blocks stage2_decisions)
  4. onset_unresolved         (blocks stage2_decisions)
  5. short_clip_review        (blocks stage2_decisions)
  6. anchor_refinement        (does NOT block stage2_decisions; DOES block stage4_anchors)

Also proves negative anti-bypass invariants:
  - Tampered/stale followup media SHA256 cannot clear a pending block.
  - Unknown pending_reviews kinds raise ContractViolationError in BOTH prepare_followup_evidence
    and api_batch_runner.cmd_stage2_followups.
"""
from __future__ import annotations

from argparse import Namespace
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import types
import unittest
from unittest import mock

import numpy as np

import api_batch_runner as abr
import boundary_adjudicator as ba
from course_plan import sha
import deterministic_compiler as dc
from evidence_integrity import ObservationIntegrityError
import multimodal_provider as mp
import obs_contracts as oc
import scene_detection as scene


def _write(p: Path, data) -> None:
    oc.atomic_write_json(p, data)


def _make_real_mp4(p: Path, *, dur_s: float = 10.0, fps: int = 50) -> dict:
    p.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            'ffmpeg', '-nostdin', '-v', 'error', '-y',
            '-f', 'lavfi', '-i', f'color=c=0x204080:s=160x90:r={fps}:d={dur_s}',
            '-f', 'lavfi', '-i', f'sine=frequency=240:sample_rate=16000:duration={dur_s}',
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(p),
        ],
        check=True, timeout=30,
    )
    return scene.probe(p)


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
    Image.new('RGB', (64, 36), (40, 90, 140)).save(p, format='PNG')
    return sha(p)


def _fake_api_resp(result_obj: dict) -> dict:
    return {
        'provider': 'gemini', 'model': 'gemini-3.8-flash', 'wall_seconds': 0.05,
        'usage': {'input_tokens': 50, 'candidate_tokens': 20, 'thoughts_tokens': 0, 'output_tokens': 20, 'total_tokens': 70},
        'result': result_obj,
    }


def _followup_args(course_p: Path, run_dir: Path) -> Namespace:
    return Namespace(
        course=str(course_p), run=str(run_dir),
        provider='gemini', model='gemini-3.8-flash',
        thinking_budget=0, thinking_level=None, max_workers=2,
    )


def _scaffold_run(
    root: Path,
    *,
    source: dict,
    shots: list[dict],
    rms: np.ndarray,
    windows_spec: list[dict],
    pkg_tasks: list[dict] | None = None,
    cues: list[dict] | None = None,
    srt_text: str = '1\n00:00:00,400 --> 00:00:03,000\n主讲开示第一句\n',
) -> tuple[Path, Path]:
    run = root / 'run'
    total = int(source['frames'])
    fp = 'fp-closure-test-001'
    srt = root / 'c.srt'
    srt.write_text(srt_text, encoding='utf-8')

    course_p = root / 'course.json'
    _write(course_p, {
        'schema': 1, 'project': 'cl', 'course': 'cl', 'date': '2026-11-29', 'date_reference': 't',
        'content': '问答', 'language': '中文', 'root': str(root),
        'source': source,
        'source_languages': {
            'lecturer': {'code': 'zh', 'name': '中文'},
            'interpreter': {'code': 'ja', 'name': '日语'},
            'subtitle': {'code': 'zh', 'name': '中文'},
        },
        'srt': str(srt), 'srt_sha256': sha(srt),
        'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
    })
    _write(run / '01.sdk.json', {
        'fingerprint': fp, 'start': 0, 'end': total, 'rate': source['rate'], 'markers': {},
        'captions': cues or [{'id': 'c1', 'start': 20, 'end': 150, 'text': '主讲开示第一句'}],
    })
    _write(run / 'scenes.json', {'source': {'frames': total, 'rate': source['rate']}, 'shots': shots})
    _write(run / 'source-cleanup.json', {'candidates': []})
    _write(run / 'interpretation-candidates.json', {'candidates': []})

    ac_dir = run / 'evidence' / 'acoustics'
    ac_dir.mkdir(parents=True, exist_ok=True)
    np.save(ac_dir / 'source-frame-rms.npy', rms.astype(np.float32))
    sr = 16000
    pcm = np.full(int(round(total / 50.0 * sr)), 0.05, dtype=np.float32)
    np.save(ac_dir / 'source-mix.npy', pcm)
    _write(ac_dir / 'silence-valleys.json', {'valleys': []})
    _write(ac_dir / 'boundary-ctc.json', {'boundaries': {}})
    _write(run / 'evidence' / 'decisions' / 'same-course-voice-scores.json', {'voice_matches': []})

    pdir = run / 'evidence' / 'perception'
    plan_windows = []
    for ws in windows_spec:
        wid = ws['window_id']
        w_wav = pdir / f'{wid}.wav'
        w_png = pdir / f'{wid}.png'
        w_sha = _make_wav(w_wav)
        p_sha = _make_png(w_png)
        plan_windows.append({
            'window_id': wid,
            'source_frames': ws['source_frames'],
            'core_frames': ws['core_frames'],
            'core_rel_s': ws['core_rel_s'],
            'duration_s': (ws['source_frames'][1] - ws['source_frames'][0]) / 50.0,
            'wav_path': str(w_wav.resolve()),
            'wav_sha256': w_sha,
            'strip_path': str(w_png.resolve()),
            'strip_sha256': p_sha,
            'cues': ws.get('cues') or [],
        })
        _write(pdir / f'obs-{wid}.json', {
            'provider': 'gemini', 'model': 'gemini-3.8-flash', 'backend': 'api',
            'schema_version': oc.CONTRACT_SCHEMA_VERSIONS['obs_window'],
            'normalizer_version': oc.NORMALIZER_VERSION,
            'media_files': [
                {'path': str(w_wav.resolve()), 'sha256': w_sha},
                {'path': str(w_png.resolve()), 'sha256': p_sha},
            ],
            'result': ws['result'],
        })

    _write(pdir / 'plan.json', {
        'baseline_fingerprint': fp, 'fps': 50, 'total_frames': total,
        'packaging_tasks': pkg_tasks or [],
        'windows': plan_windows,
    })
    return course_p, run


class StateMachineClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp_vid_dir = TemporaryDirectory()
        cls.vid_path = Path(cls._tmp_vid_dir.name) / 'clip10s.mp4'
        cls.vid_source = _make_real_mp4(cls.vid_path, dur_s=10.0, fps=50)

    @classmethod
    def tearDownClass(cls):
        cls._tmp_vid_dir.cleanup()

    def test_00_static_four_end_registry_completeness(self):
        reg_kinds = set(oc.PENDING_REVIEW_REGISTRY.keys())
        self.assertEqual(reg_kinds, set(ba.PREPARE_FOLLOWUP_KINDS))
        self.assertEqual(reg_kinds, set(abr.STAGE2_FOLLOWUP_KINDS))
        self.assertEqual(dc._BLOCKING_PENDING_KINDS, oc.blocking_pending_kinds_for('stage2_decisions'))
        self.assertEqual(oc.blocking_pending_kinds_for('stage4_anchors'), frozenset({'anchor_refinement'}))

    def test_01_observation_conflict_full_runtime_closure_and_stale_rejection(self):
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            rms = np.full(total, 0.1, dtype=np.float32)
            # Two overlapping windows disagree on [200, 300) (4.0s..6.0s): w00 calls it repeat_interpretation, w01 calls it audience speech
            course_p, run = _scaffold_run(
                Path(tmp), source=self.vid_source,
                shots=[{'start': 0, 'end': total, 'class': 'lecturer'}], rms=rms,
                windows_spec=[
                    {
                        'window_id': 'w00', 'source_frames': [0, 350], 'core_frames': [0, 250], 'core_rel_s': [0.0, 5.0],
                        'result': {
                            'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                            'segments': [
                                {'start_s': 0.0, 'end_s': 4.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'},
                                {'start_s': 4.0, 'end_s': 7.0, 'speaker': 'interpreter', 'language': 'ja', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'overlaps_with_retained': False, 'summary': 'interp'},
                            ], 'events': [],
                        },
                    },
                    {
                        'window_id': 'w01', 'source_frames': [150, total], 'core_frames': [250, total], 'core_rel_s': [2.0, 7.0],
                        'result': {
                            'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                            'segments': [
                                {'start_s': 0.0, 'end_s': 1.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'},
                                {'start_s': 1.0, 'end_s': 4.0, 'speaker': 'audience', 'language': 'ja', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'audience q'},
                                {'start_s': 4.0, 'end_s': 7.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec2'},
                            ], 'events': [],
                        },
                    },
                ],
            )
            # 1. adjudicate blocks and emits observation_conflict
            with self.assertRaises(ObservationIntegrityError):
                ba.adjudicate(course_p, run)
            pend = json.loads((run / 'evidence' / 'pending-reviews.json').read_text(encoding='utf-8'))
            self.assertTrue(any(it['kind'] == 'observation_conflict' for it in pend['items']))
            cf_rng = [it['source_frames'] for it in pend['items'] if it['kind'] == 'observation_conflict'][0]

            # 2. prepare_followup_evidence + cmd_stage2_followups resolve it
            prep = ba.prepare_followup_evidence(course_p, run)
            self.assertEqual(prep['conflict_tasks'], 1)

            def fake_call(prompt, media, cfg, **kw):
                return _fake_api_resp({
                    'audio_observed': True, 'picture_observed': True, 'source_frames': cf_rng,
                    'resolved_speaker': 'audience', 'resolved_language': 'ja',
                    'resolved_content_type': 'speech', 'resolved_repeat_interpretation': False,
                    'overlaps_with_retained': False, 'reason': 'audience mic question',
                })

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_call):
                fup = abr.cmd_stage2_followups(_followup_args(course_p, run))
            self.assertEqual(fup['handled'], 1)

            # 3. Re-running adjudicate consumes obs-conflict-* and clears the block!
            ab = ba.adjudicate(course_p, run)
            self.assertFalse(any(it['kind'] == 'observation_conflict' for it in ab['pending_reviews']))

            # 4. Negative check: tampering media file invalidates obs-conflict and fails closed!
            cf_obs_p = next((run / 'evidence' / 'conflict-review').glob('obs-conflict-*.json'))
            cf_doc = json.loads(cf_obs_p.read_text(encoding='utf-8'))
            Path(cf_doc['media_files'][0]['path']).write_bytes(b'corrupted-wav-bytes')
            with self.assertRaises(ObservationIntegrityError):
                ba.adjudicate(course_p, run)

    def test_02_packaging_review_both_missing_and_invalid_decision_closure(self):
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            rms = np.full(total, 0.1, dtype=np.float32)
            root = Path(tmp)
            pdir = root / 'run' / 'evidence' / 'perception'
            p_wav = pdir / 'pkg-fade1.wav'
            p_png = pdir / 'pkg-fade1.png'
            pw_sha = _make_wav(p_wav)
            pp_sha = _make_png(p_png)
            pkg_tasks = [{
                'task_id': 'pkg-fade1', 'kind': 'source_fade',
                'candidate_range': [200, 230], 'source_frames': [150, 280],
                'wav_path': str(p_wav.resolve()), 'wav_sha256': pw_sha,
                'strip_path': str(p_png.resolve()), 'strip_sha256': pp_sha,
            }]
            course_p, run = _scaffold_run(
                root, source=self.vid_source,
                shots=[{'start': 0, 'end': total, 'class': 'lecturer'}], rms=rms,
                pkg_tasks=pkg_tasks,
                windows_spec=[{
                    'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total], 'core_rel_s': [0.0, 10.0],
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [{'start_s': 0.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'}],
                        'events': [],
                    },
                }],
            )
            # Case 2a: missing obs-pkg-fade1.json -> emits packaging_review
            ab1 = ba.adjudicate(course_p, run)
            self.assertEqual([it['kind'] for it in ab1['pending_reviews']], ['packaging_review'])

            # Case 2b: invalid source_fade obs missing fade_start_frame -> ALSO emits packaging_review (no KeyError!)
            _write(pdir / 'obs-pkg-fade1.json', {
                'provider': 'gemini', 'model': 'gemini-3.8-flash', 'backend': 'api',
                'media_files': [
                    {'path': str(p_wav.resolve()), 'sha256': pw_sha},
                    {'path': str(p_png.resolve()), 'sha256': pp_sha},
                ],
                'result': {'decision': 'source_fade', 'audio_observed': True, 'frame_accurate_observed': True, 'cut_start_frame': 200, 'cut_end_frame': 230},
            })
            ab2 = ba.adjudicate(course_p, run)
            self.assertEqual([it['kind'] for it in ab2['pending_reviews']], ['packaging_review'])
            # Confirm Stage 2 compiler blocks while packaging_review is pending
            _write(run / 'scope.json', {'candidates': []})
            with self.assertRaises(ObservationIntegrityError):
                dc.compile_decisions(course_p, run)

            # prepare_followup_evidence + cmd_stage2_followups re-observe and fix obs-pkg-fade1.json
            prep = ba.prepare_followup_evidence(course_p, run)
            self.assertEqual(prep['packaging_tasks'], 1)
            with mock.patch.object(mp, 'call_gemini_rest', return_value=_fake_api_resp({
                'decision': 'source_fade', 'audio_observed': True, 'frame_accurate_observed': True,
                'fade_start_frame': 200, 'first_stable_bright_frame': 230, 'stable_picture_verified': True,
                'summary': 'verified mid-clip source fade',
            })):
                fup = abr.cmd_stage2_followups(_followup_args(course_p, run))
            self.assertEqual(fup['handled'], 1)

            # Re-running adjudicate clears packaging_review and emits verified source_fade cut!
            ab3 = ba.adjudicate(course_p, run)
            self.assertFalse(any(it['kind'] == 'packaging_review' for it in ab3['pending_reviews']))
            self.assertTrue(any(c['purpose'] == 'source_fade' and c['source_frames'] == [200, 230] for c in ab3['cuts']))

    def test_03_interactive_chain_review_runtime_closure(self):
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            rms = np.full(total, 0.1, dtype=np.float32)
            # D6 trigger: interpreter followed by audience -> routes to interactive_chain_review
            course_p, run = _scaffold_run(
                Path(tmp), source=self.vid_source,
                shots=[{'start': 0, 'end': total, 'class': 'lecturer'}], rms=rms,
                windows_spec=[{
                    'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total], 'core_rel_s': [0.0, 10.0],
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [
                            {'start_s': 0.0, 'end_s': 3.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'},
                            {'start_s': 3.0, 'end_s': 6.0, 'speaker': 'interpreter', 'language': 'ja', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'overlaps_with_retained': False, 'summary': 'q translate'},
                            {'start_s': 6.0, 'end_s': 10.0, 'speaker': 'audience', 'language': 'ja', 'content_type': 'interaction', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'audience'},
                        ], 'events': [],
                    },
                }],
            )
            ab1 = ba.adjudicate(course_p, run)
            inter_items = [it for it in ab1['pending_reviews'] if it['kind'] == 'interactive_chain_review']
            self.assertEqual(len(inter_items), 1)
            sa, sb = inter_items[0]['source_frames']

            prep = ba.prepare_followup_evidence(course_p, run)
            self.assertEqual(prep['interaction_tasks'], 1)
            def _fake_inter_or_anchor(prompt, media, cfg, **kw):
                if 'Speaker switches' in prompt:
                    return _fake_api_resp({
                        'audio_observed': True, 'est_source_frame': 300,
                        'refined_source_frame': 305, 'reason': 'audience voice begins',
                    })
                return _fake_api_resp({
                    'audio_observed': True, 'source_frames': [sa, sb],
                    'decision': 'keep_interaction', 'reason': 'live Q&A facilitation',
                })

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=_fake_inter_or_anchor):
                abr.cmd_stage2_followups(_followup_args(course_p, run))

            ab2 = ba.adjudicate(course_p, run)
            self.assertFalse(any(it['kind'] == 'interactive_chain_review' for it in ab2['pending_reviews']))

    def test_04_onset_unresolved_runtime_closure(self):
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            # Silence after interpreter cut [150, 300) so resumed onset is unresolved!
            rms = np.full(total, 0.0001, dtype=np.float32)
            rms[0:140] = 0.1
            course_p, run = _scaffold_run(
                Path(tmp), source=self.vid_source,
                shots=[{'start': 0, 'end': total, 'class': 'lecturer'}], rms=rms,
                windows_spec=[{
                    'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total], 'core_rel_s': [0.0, 10.0],
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [
                            {'start_s': 0.0, 'end_s': 3.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec1'},
                            {'start_s': 3.0, 'end_s': 6.0, 'speaker': 'interpreter', 'language': 'ja', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'overlaps_with_retained': False, 'summary': 'interp'},
                            {'start_s': 6.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec2'},
                        ], 'events': [],
                    },
                }],
            )
            ab1 = ba.adjudicate(course_p, run)
            on_items = [it for it in ab1['pending_reviews'] if it['kind'] == 'onset_unresolved']
            self.assertEqual(len(on_items), 1)
            bf = int(on_items[0]['boundary_frame'])
            cid = str(on_items[0]['cut_id'])

            prep = ba.prepare_followup_evidence(course_p, run)
            self.assertEqual(prep['onset_tasks'], 1)
            with mock.patch.object(mp, 'call_gemini_rest', return_value=_fake_api_resp({
                'audio_observed': True, 'onset_verified': True, 'cut_id': cid,
                'boundary_frame': bf, 'onset_frame': bf + 5,
                'audible_speech_ranges': [[bf + 5, bf + 80]], 'reason': 'quiet breath then onset',
            })):
                abr.cmd_stage2_followups(_followup_args(course_p, run))

            ab2 = ba.adjudicate(course_p, run)
            self.assertFalse(any(it['kind'] == 'onset_unresolved' for it in ab2['pending_reviews']))

    def test_05_short_clip_review_runtime_closure(self):
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            rms = np.full(total, 0.1, dtype=np.float32)
            # 20-frame (<1s) V1 shot triggers short_clip_review
            course_p, run = _scaffold_run(
                Path(tmp), source=self.vid_source,
                shots=[
                    {'start': 0, 'end': 240, 'class': 'lecturer'},
                    {'start': 240, 'end': 260, 'class': 'audience'},
                    {'start': 260, 'end': total, 'class': 'lecturer'},
                ], rms=rms,
                windows_spec=[{
                    'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total], 'core_rel_s': [0.0, 10.0],
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [{'start_s': 0.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'}],
                        'events': [],
                    },
                }],
            )
            ab1 = ba.adjudicate(course_p, run)
            sh_items = [it for it in ab1['pending_reviews'] if it['kind'] == 'short_clip_review']
            self.assertEqual(len(sh_items), 1)
            sa, sb = sh_items[0]['source_frames']

            prep = ba.prepare_followup_evidence(course_p, run)
            self.assertEqual(prep['short_tasks'], 1)
            with mock.patch.object(mp, 'call_gemini_rest', return_value=_fake_api_resp({
                'audio_observed': True, 'picture_observed': True, 'source_frames': [sa, sb],
                'decision': 'keep', 'verified_content': 'speech',
                'audible_speech_ranges': [[sa, sb]], 'reason': 'continuous lecturer speech over audience reaction',
            })):
                abr.cmd_stage2_followups(_followup_args(course_p, run))

            ab2 = ba.adjudicate(course_p, run)
            self.assertFalse(any(it['kind'] == 'short_clip_review' for it in ab2['pending_reviews']))
            self.assertEqual(len(ab2['local_keeps']), 1)

    def test_06_anchor_refinement_stage4_blocking_and_runtime_closure(self):
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            # Constant quiet RMS -> CAM++ finds no burst -> speaker switch falls back to multimodal_est -> emits anchor_refinement!
            rms = np.full(total, 0.0001, dtype=np.float32)
            course_p, run = _scaffold_run(
                Path(tmp), source=self.vid_source,
                shots=[{'start': 0, 'end': total, 'class': 'lecturer'}], rms=rms,
                windows_spec=[{
                    'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total], 'core_rel_s': [0.0, 10.0],
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [
                            {'start_s': 0.0, 'end_s': 4.0, 'speaker': 'host', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'host'},
                            {'start_s': 4.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'},
                        ], 'events': [],
                    },
                }],
            )
            ab1 = ba.adjudicate(course_p, run)
            ar_items = [it for it in ab1['pending_reviews'] if it['kind'] == 'anchor_refinement']
            self.assertEqual(len(ar_items), 1)
            sf = int(ar_items[0]['source_frame'])

            # anchor_refinement MUST NOT block Stage 2 (compile_decisions)!
            _write(run / 'scope.json', {'candidates': []})
            dc.compile_decisions(course_p, run)
            self.assertTrue((run / 'reviews' / 'decisions.json').is_file())

            # anchor_refinement MUST block Stage 4 (compile_anchors)!
            _write(run / '02.sdk.json', {'fingerprint': 'fp2', 'start': 0, 'end': total, 'rate': '50/1', 'markers': {}})
            _write(run / 'edit.json', {'deleted': [], 'frames': total, 'no_dub_gaps': []})
            with self.assertRaises(ObservationIntegrityError):
                dc.compile_anchors(course_p, run)

            # Followup resolves anchor_refinement -> adjudicate clears it and binds refinement_obs_path!
            prep = ba.prepare_followup_evidence(course_p, run)
            self.assertEqual(prep['anchor_tasks'], 1)
            with mock.patch.object(mp, 'call_gemini_rest', return_value=_fake_api_resp({
                'audio_observed': True, 'est_source_frame': sf, 'refined_source_frame': sf + 6,
                'reason': 'clear lecturer onset at sf+6',
            })):
                abr.cmd_stage2_followups(_followup_args(course_p, run))

            ab2 = ba.adjudicate(course_p, run)
            self.assertFalse(any(it['kind'] == 'anchor_refinement' for it in ab2['pending_reviews']))
            lec_anc = next(a for a in ab2['speaker_anchors'] if a['to_speaker'] == 'lecturer')
            self.assertEqual(lec_anc['source_frame'], sf + 6)
            self.assertEqual(lec_anc['method'], 'local_agent_acoustic_refine')
            self.assertFalse(lec_anc['needs_agent_refinement'])
            self.assertTrue(Path(lec_anc['refinement_obs_path']).is_file())

    def test_07_unknown_pending_kind_fails_closed_in_both_prepare_and_runner(self):
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            rms = np.full(total, 0.1, dtype=np.float32)
            course_p, run = _scaffold_run(
                Path(tmp), source=self.vid_source,
                shots=[{'start': 0, 'end': total, 'class': 'lecturer'}], rms=rms,
                windows_spec=[{
                    'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total], 'core_rel_s': [0.0, 10.0],
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [{'start_s': 0.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'}],
                        'events': [],
                    },
                }],
            )
            _write(run / 'evidence' / 'pending-reviews.json', {
                'baseline_fingerprint': 'fp-closure-test-001',
                'items': [{'kind': 'brand_new_unregistered_gate', 'source_frames': [10, 50]}],
            })
            with self.assertRaises(oc.ContractViolationError):
                ba.prepare_followup_evidence(course_p, run)
            with self.assertRaises(oc.ContractViolationError):
                abr.cmd_stage2_followups(_followup_args(course_p, run))

    def test_08_local_join_review_runtime_closure(self):
        """7th pending kind: local_delete extending a repeat_interpretation cut must emit local_join_review,
        block decisions compilation, materialize stitched join media, and close cleanly upon obs-local-join-f*.json."""
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTEST'}):
            total = int(self.vid_source['frames'])
            rms = np.full(total, 0.1, dtype=np.float32)
            # Silence valley at [145, 155) and [298, 322) so cut locks cleanly around [150, 300), leaving empty 20f sliver [300, 320)
            rms[145:155] = 0.001
            rms[298:322] = 0.001
            course_p, run = _scaffold_run(
                Path(tmp), source=self.vid_source,
                shots=[
                    {'start': 0, 'end': 150, 'class': 'lecturer'},
                    {'start': 150, 'end': 320, 'class': 'other'},
                    {'start': 320, 'end': total, 'class': 'lecturer'},
                ],
                rms=rms,
                windows_spec=[{
                    'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total], 'core_rel_s': [0.0, 10.0],
                    'result': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [
                            {'start_s': 0.0, 'end_s': 3.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec1'},
                            {'start_s': 3.0, 'end_s': 6.0, 'speaker': 'interpreter', 'language': 'ja', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'overlaps_with_retained': False, 'summary': 'interp'},
                            {'start_s': 6.0, 'end_s': 10.0, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec2'},
                        ], 'events': [],
                    },
                }],
            )
            # Round 1: emits short_clip_review on sliver [300, 320)
            ab1 = ba.adjudicate(course_p, run)
            short_items = [it for it in ab1['pending_reviews'] if it['kind'] == 'short_clip_review']
            self.assertEqual(len(short_items), 1)
            sa, sb = short_items[0]['source_frames']
            self.assertEqual(sb, 320)

            # Followup round 1: mark short clip as empty delete
            def _fake_short_del(prompt, media, cfg, **kw):
                strip_path = str(media[-1])
                return _fake_api_resp({
                    'audio_observed': True, 'picture_observed': True, 'source_frames': [sa, sb],
                    'picture_path': strip_path, 'decision': 'delete', 'verified_content': 'none',
                    'audible_speech_ranges': [], 'meaningful_content_lost': False,
                    'effective_event_lost': False, 'no_effective_audio': True,
                    'boundary_role': 'empty', 'reason': 'empty 20f dead air sliver after cut',
                })

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=_fake_short_del):
                abr.cmd_stage2_followups(_followup_args(course_p, run))

            # Round 2: local_delete extends repeat_interpretation cut -> MUST emit local_join_review & block compile_decisions!
            ab2 = ba.adjudicate(course_p, run)
            lj_items = [it for it in ab2['pending_reviews'] if it['kind'] == 'local_join_review']
            self.assertEqual(len(lj_items), 1)
            bf = int(lj_items[0]['boundary_frame'])
            self.assertEqual(bf, sb)
            with self.assertRaises(ObservationIntegrityError):
                dc.compile_decisions(course_p, run)

            # Prepare + followup round 2 -> produces verified obs-local-join-f{bf:06d}.json!
            prep = ba.prepare_followup_evidence(course_p, run)
            self.assertEqual(prep['local_join_tasks'], 1)
            with mock.patch.object(mp, 'call_gemini_rest', return_value=_fake_api_resp({
                'audio_observed': True, 'junction_verified': True, 'speech_release_intact': True,
                'next_onset_intact': True, 'picture_continuity_checked': True,
                'residual_interpretation': False, 'lecturer_onset_frame': bf + 2,
                'audible_speech_ranges': [[bf + 2, bf + 80]], 'issues': [],
                'reason': 'assembled seam plays cleanly with intact onset at bf+2',
            })):
                abr.cmd_stage2_followups(_followup_args(course_p, run))

            # Round 3: local_join_review cleared -> compile_decisions succeeds on Attempt 1!
            ab3 = ba.adjudicate(course_p, run)
            self.assertFalse(any(it['kind'] == 'local_join_review' for it in ab3['pending_reviews']))
            _write(run / 'evidence' / 'decisions' / 'same-course-voice-scores.json', {
                'course_sha256': sha(course_p), 'baseline_fingerprint': ab3['baseline_fingerprint'],
                'model': 'campplus-test', 'references': {'lecturer': [[10, 120]], 'interpreter': [[160, 280]]},
                'voice_matches': [],
            })
            dec_res = dc.compile_decisions(course_p, run)
            self.assertEqual(dec_res['local_boundary_reviews'], 1)

    def test_09_conflict_slices_raw_events_and_local_delete_pregap_guard(self):
        # 1) _phase1b_resolve_window_conflicts MUST slice overlapping stale raw_events (e.g. applause)
        #    when obs-conflict resolves the overlap to repeat_interpretation!
        with TemporaryDirectory() as td:
            run = Path(td)
            cdir = run / 'evidence' / 'conflict-review'
            cdir.mkdir(parents=True, exist_ok=True)
            wav_p = cdir / 'conf.wav'
            wav_p.write_bytes(b'RIFF0000WAVE')
            _write(cdir / 'obs-conflict-f000100-000140.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [{'path': str(wav_p.resolve()), 'sha256': sha(wav_p)}],
                'result': {
                    'audio_observed': True, 'picture_observed': True,
                    'source_frames': [100, 140], 'resolved_speaker': 'interpreter',
                    'resolved_language': 'ja', 'resolved_content_type': 'repeat_interpretation',
                    'resolved_repeat_interpretation': True, 'overlaps_with_retained': False,
                    'reason': 'applause ended before 100 and interpreter started',
                },
            })
            dummy_ctx = types.SimpleNamespace(
                run_dir=run, sdk={'fingerprint': 'fp-test'}, total_frames=300, fps=50.0,
            )
            segs = [
                {'start': 0, 'end': 140, 'raw_start': 0, 'raw_end': 140, 'speaker': 'audience', 'language': 'none',
                 'content_type': 'applause', 'repeat_interpretation': False, 'overlaps_with_retained': False,
                 'window_id': 'w0', 'obs_path': 'obs-w0.json'},
                {'start': 100, 'end': 300, 'raw_start': 100, 'raw_end': 300, 'speaker': 'interpreter', 'language': 'ja',
                 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'overlaps_with_retained': False,
                 'window_id': 'w1', 'obs_path': 'obs-w1.json'},
            ]
            win_raw = {
                'win_records': [{'window_id': 'w0', 'core_frames': [0, 150]}, {'window_id': 'w1', 'core_frames': [150, 300]}],
                'raw_segments': list(segs),
                'unclipped_segments': list(segs),
                'raw_events': [
                    {'source_frames': [0, 140], 'kind': 'applause', 'speaker': 'audience', 'window_id': 'w0', 'obs_path': 'obs-w0.json'},
                ],
            }
            resolved = ba._phase1b_resolve_window_conflicts(dummy_ctx, win_raw)
            self.assertEqual([ev['source_frames'] for ev in resolved['raw_events']], [[0, 100]])

            # 2) _apply_local_delete_onsets MUST NOT create pre_speech_gap over applause or before non-lecturer (host)!
            sdir = run / 'evidence' / 'short-review'
            sdir.mkdir(parents=True, exist_ok=True)
            jwav = sdir / 'join.wav'
            jwav.write_bytes(b'RIFF0000WAVE')
            _write(sdir / 'obs-local-join-f000200.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [{'path': str(jwav.resolve()), 'sha256': sha(jwav)}],
                'result': {
                    'audio_observed': True, 'junction_verified': True, 'speech_release_intact': True,
                    'next_onset_intact': True, 'picture_continuity_checked': True,
                    'residual_interpretation': False, 'lecturer_onset_frame': 300,
                    'audible_speech_ranges': [[300, 400]], 'issues': [], 'reason': 'applause then host',
                },
            })
            cctx = types.SimpleNamespace(
                run_dir=run,
                cues=[],
                approved={
                    'local_deletes': [{'source_frames': [150, 200], 'reviewed_range': [100, 500]}],
                    'retained_events': [{'source_frames': [200, 302], 'purpose': 'applause'}],
                    'retained_roles': [{'source_frames': [300, 450], 'speaker': 'host'}],
                },
            )
            pg_out, on_out = dc._apply_local_delete_onsets(cctx, [], {})
            self.assertEqual(pg_out, [])
            self.assertIn('300', on_out)

            # 3) _refine_left_edge MUST NOT jump forward >= 0.45s across loud uncaptioned speech
            #    (e.g. interpreter starting immediately after applause) just to snap to a later valley!
            db = np.full(400, -25.0, dtype=np.float32)
            db[148:155] = -45.0  # valley 0.96s AFTER raw_a=100
            _rel, cut_a = ba._refine_left_edge(
                100, 300, 'repeat_interpretation',
                db=db, valleys=[[148, 155]], ctc_tokens=[], shot_cuts=[],
                cues=[], protected_spans=[[0, 100]], fps=50.0, total_frames=400,
            )
            self.assertLessEqual(cut_a, 108, f'Expected cut_a tight near raw_a=100, got {cut_a}')


if __name__ == '__main__':
    unittest.main()
