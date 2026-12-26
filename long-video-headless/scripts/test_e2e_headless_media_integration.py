#!/usr/bin/env python3
"""L3 End-to-End Integration Tests with Real Synthesized Media, Real Acoustics, and Real Validators.

Exercises the full headless v2 pipeline on a real FFmpeg-synthesized 24s MP4 + SRT:
  - Real `local_acoustics` (`source-mix.npy` + RMS + silence valleys)
  - Real `evidence_integrity.py` live-disk three-way SHA256 checks
  - Real `api_batch_runner.py` across ALL 7 stages (`intake`, `stage1`, `stage2`,
    `stage2-followups` resolving a live `observation_conflict`, `stage3`, `stage4`, `stage6`)
  - Real `boundary_adjudicator.adjudicate()`, ALL 6 `deterministic_compiler.py` stages,
    real `headless_timeline` OTIO snapshots, native RC18 `course_workflow.compile_decisions`,
    frozen `check_finish(live=False)`, and `observability.audit_review_outputs()` (0 warnings!)
  - Corrupt-cache self-healing & crash-safe `atomic_write_json` recovery.
"""
from __future__ import annotations

from argparse import Namespace
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from PIL import Image

import api_batch_runner as abr
from boundary_adjudicator import adjudicate, plan_perception
from course_plan import sha
import course_workflow as cw
from course_workflow import compile_decisions as native_compile_decisions, write
from deterministic_compiler import (
    compile_anchors,
    compile_decisions,
    compile_finish,
    compile_picture,
    compile_residual,
    compile_scenes,
)
from evidence_integrity import ObservationIntegrityError
import headless_timeline
from interpretation_review import candidate_index
from joins_evidence import prepare_join_evidence
from local_acoustics import compute_silence_valleys, extract_pcm_and_rms
import multimodal_provider as mp
import obs_contracts as oc
import observability as obs_mod
import scene_detection as scene
from speech_evidence import audio_binding
from stage4_visual_coverage import build_browsing_scan


def _args(**kw) -> Namespace:
    defaults = {
        'provider': 'gemini',
        'model': 'gemini-3.8-flash',
        'thinking_budget': 0,
        'thinking_level': None,
        'max_workers': 4,
    }
    defaults.update(kw)
    return Namespace(**defaults)


def _fake_api_envelope(result, model: str = 'gemini-3.8-flash') -> dict:
    return {
        'provider': 'gemini',
        'model': model,
        'wall_seconds': 0.05,
        'usage': {
            'input_tokens': 120,
            'candidate_tokens': 40,
            'thoughts_tokens': 0,
            'output_tokens': 40,
            'total_tokens': 160,
        },
        'result': result,
    }


def _synthesize_clip(video: Path, srt: Path) -> None:
    """Synthesize a real 24s 25fps stereo MP4 with 3 color shots and distinct speech/interp tones."""
    cmd = [
        'ffmpeg', '-nostdin', '-v', 'error', '-y',
        '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=25:d=8',
        '-f', 'lavfi', '-i', 'color=red:s=160x90:r=25:d=8',
        '-f', 'lavfi', '-i', 'color=green:s=160x90:r=25:d=8',
        '-f', 'lavfi', '-i',
        "aevalsrc='if(between(t,0.2,7.8),0.2*sin(2*PI*300*t),"
        "if(between(t,8.4,15.6),0.2*sin(2*PI*600*t),"
        "if(between(t,16.2,23.8),0.2*sin(2*PI*300*t),0)))':s=48000:c=stereo:d=24",
        '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
        '-map', '[v]', '-map', '3:a:0',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest',
        str(video),
    ]
    subprocess.run(cmd, check=True, timeout=60)
    srt.write_text(
        '1\n00:00:00,200 --> 00:00:08,200\n主讲第一句\n\n'
        '2\n00:00:16,200 --> 00:00:23,800\n主讲第二句\n',
        encoding='utf-8',
    )


def _save_jpg(path: Path, color: tuple[int, int, int]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (160, 90), color).save(path, format='JPEG')
    return sha(path)


def _save_png(path: Path, color: tuple[int, int, int]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (160, 90), color).save(path, format='PNG')
    return sha(path)


class HeadlessMediaE2EIntegrationTests(unittest.TestCase):
    def test_full_7_stage_real_media_e2e_with_conflict_closure_and_zero_warnings(self):
        """Drive real synthesized MP4 through intake -> stage1 -> stage2 -> conflict followup ->
        decisions -> stage3 -> stage4 -> picture -> stage6 finish -> check_finish + 0 audit warnings."""
        with TemporaryDirectory(prefix='l3_e2e_') as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaE2ETEST'}):
            root = Path(tmp)
            video = root / 'clip.mp4'
            srt = root / 'clip.srt'
            _synthesize_clip(video, srt)
            source = scene.probe(video)
            course_p = root / 'course.json'
            course_doc = {
                'schema': 1, 'project': 'e2e', 'course': 'e2e', 'date': '2026-11-29',
                'date_reference': 'l3-test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
                'source_languages': {
                    'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'l3 fixture'},
                    'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'l3 fixture'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'l3 fixture'},
                },
            }
            write(course_p, course_doc)
            run = root / 'run'
            run.mkdir()
            write(run / 'state.json', {'course_path': str(course_p)})

            # 0. Intake: extract real 2s WAV slice & run cmd_intake
            probe_dir = root / 'probe'
            in_wav = probe_dir / 'intake-samples' / 'sample_01_opening.wav'
            in_wav.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(video), '-t', '2', '-ar', '16000', '-ac', '1', str(in_wav)],
                check=True, timeout=30,
            )
            with mock.patch.object(
                mp, 'call_gemini_rest',
                side_effect=lambda *a, **k: _fake_api_envelope({
                    'audio_observed': True,
                    'speakers': [{'role': 'lecturer', 'language': 'bo', 'repeat_interpretation': False, 'summary': 'lecturer tone'}, {'role': 'interpreter', 'language': 'en', 'repeat_interpretation': True, 'summary': 'interpretation'}],
                    'has_interpretation': True,
                    'summary': 'intake verified',
                }),
            ):
                intake_res = abr.cmd_intake(_args(probe_dir=probe_dir))
            self.assertEqual(intake_res['completed'], 1)
            self.assertTrue((probe_dir / 'intake-samples' / 'obs-sample_01_opening.json').is_file())

            # 1. Stage 1: scan + scene-evidence + stage1-cut-screen -> cmd_stage1 -> compile_scenes
            blocks = scene.blocks_for(source['frames'], 25, 600)
            scan_p = run / 'scan.json'
            write(scan_p, {
                'profile': scene.PROFILE, 'source': source, 'block_seconds': 600,
                'coverage': [dict(asdict(b), decoded=b.read_end - b.read_start) for b in blocks],
                'candidates': [
                    {'frame': 200, 'status': 'confirmed', 'score': 45.0},
                    {'frame': 400, 'status': 'review', 'score': 30.0},
                ],
            })
            p0 = run / 'evidence-picture' / 's0.jpg'
            p1 = run / 'evidence-picture' / 's1.jpg'
            p2 = run / 'evidence-picture' / 's2.jpg'
            h0, h1, h2 = _save_jpg(p0, (20, 40, 200)), _save_jpg(p1, (200, 30, 30)), _save_jpg(p2, (30, 180, 40))
            cut400 = run / 'evidence' / 'perception' / 'stage1-cuts' / 'cut_0000400.png'
            hc400 = _save_png(cut400, (40, 120, 80))
            write(run / 'scene-evidence.json', {
                'course_sha256': sha(course_p), 'scan_sha256': sha(scan_p),
                'windows': [
                    {'source_frames': [0, 200], 'candidate_frame': 0, 'picture': [{'frame': 100, 'path': str(p0), 'sha256': h0}]},
                    {'source_frames': [200, 400], 'candidate_frame': 200, 'picture': [{'frame': 300, 'path': str(p1), 'sha256': h1}]},
                    {'source_frames': [400, 600], 'candidate_frame': 400, 'picture': [{'frame': 500, 'path': str(p2), 'sha256': h2}]},
                ],
            })
            write(run / 'evidence' / 'perception' / 'stage1-cut-screen.json', {
                'scan_sha256': sha(scan_p),
                'required_review_frames': [400],
                'strips': [{'frame': 400, 'path': str(cut400), 'sha256': hc400}],
                'media_files': [{'path': str(cut400), 'sha256': hc400}],
            })

            def fake_stage1(prompt, media_paths, cfg, **kw):
                if 'candidate scene cut frame 400' in prompt:
                    return _fake_api_envelope({'frame': 400, 'action': 'keep', 'reason': 'real camera cut'})
                return _fake_api_envelope([
                    {'index': 0, 'class': 'lecturer', 'evidence': 'blue lecturer shot'},
                    {'index': 1, 'class': 'other', 'evidence': 'red interpreter shot'},
                    {'index': 2, 'class': 'lecturer', 'evidence': 'green lecturer shot'},
                ])

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_stage1):
                abr.cmd_stage1(_args(course=course_p, run=run))
            s1 = compile_scenes(course_p, run)
            self.assertEqual(s1['final_shots'], 3)
            write(run / 'scenes.json', {
                'course_sha256': sha(course_p),
                'scan_sha256': sha(scan_p),
                'shots': json.loads((run / 'reviews' / 'scenes.json').read_text(encoding='utf-8'))['shots'],
            })

            # 2. Real 01.sdk.json + real local_acoustics (source-mix.npy + RMS + silence valleys) + real plan_perception
            headless_timeline.stage(Namespace(stage='resolve_01', course=course_p, run=run), run, course_doc)
            snap01 = json.loads((run / '01.sdk.json').read_text(encoding='utf-8'))
            write(run / 'speech.json', {
                'course_sha256': sha(course_p),
                'audio_binding': audio_binding(course_doc),
                'source_frames': 600, 'sample_rate': 16000,
                'channels': {
                    ch: {'samples': 24 * 16000, 'interval_samples': [[3200, 124800], [134400, 249600], [259200, 380800]]}
                    for ch in ('mix', 'left', 'right')
                },
            })
            write(run / 'interpretation-candidates.json', candidate_index(course_p, run))
            _pcm, rms, fps, tf = extract_pcm_and_rms(course_doc, run)
            valleys = compute_silence_valleys(rms, fps)
            (run / 'evidence' / 'acoustics').mkdir(parents=True, exist_ok=True)
            (run / 'evidence' / 'decisions').mkdir(parents=True, exist_ok=True)
            write(run / 'evidence' / 'acoustics' / 'silence-valleys.json', {'fps': fps, 'total_frames': tf, 'valleys': valleys})
            write(run / 'evidence' / 'decisions' / 'same-course-voice-scores.json', {
                'course_sha256': sha(course_p),
                'baseline_fingerprint': snap01['fingerprint'],
                'model': 'campplus-e2e',
                'references': {'lecturer': [[10, 120]], 'interpreter': [[215, 290]]},
                'voice_matches': [
                    {'start': 125, 'end': 195, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                    {'start': 295, 'end': 390, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 405, 'end': 590, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                ],
            })

            plan = plan_perception(course_p, run, core_seconds=8.0, pad_seconds=2.0)
            self.assertGreaterEqual(plan['window_count'], 3)
            win_by_id = {w['window_id']: w for w in plan['windows']}

            # Stage 2 via cmd_stage2: intentionally introduce ONE observation_conflict between w00 & w01!
            def fake_stage2(prompt, media_paths, cfg, **kw):
                matched_wid = next((w['window_id'] for w in plan['windows'] if f'`{w["window_id"]}`' in prompt), None)
                if matched_wid is None:
                    if 'has_packaged_intro' in prompt:
                        return _fake_api_envelope({
                            'has_packaged_intro': False, 'has_source_fade': False,
                            'audio_observed': True, 'frame_accurate_observed': True,
                            'summary': 'live lecture starts immediately',
                        })
                    return _fake_api_envelope({
                        'decision': 'retain', 'audio_observed': True,
                        'frame_accurate_observed': True, 'summary': 'interpreter shot handled by speech cut',
                    })
                wid = matched_wid
                w = win_by_id[wid]
                lo, hi = w['source_frames']
                segs = []
                # On w00, mislabel [200, 250) as lecturer while w01 labels [200, 395) as repeat_interpretation -> real conflict!
                spans = (
                    [(0, 250, 'lecturer', 'speech', False)]
                    if wid == 'w00' else
                    [(0, 200, 'lecturer', 'speech', False), (200, 395, 'interpreter', 'repeat_interpretation', True), (395, 600, 'lecturer', 'speech', False)]
                )
                for a, b, spk, ct, rep in spans:
                    sa, sb = max(lo, a), min(hi, b)
                    if sb > sa:
                        segs.append({
                            'start_s': round((sa - lo) / fps, 3),
                            'end_s': round((sb - lo) / fps, 3),
                            'speaker': spk,
                            'language': 'en' if rep else 'bo',
                            'content_type': ct,
                            'repeat_interpretation': rep,
                            'overlaps_with_retained': False,
                            'summary': f'{spk} {ct}',
                        })
                return _fake_api_envelope({
                    'window_id': wid, 'audio_observed': True, 'boundary_clear': True,
                    'subtitle_audio_consistent': True, 'segments': segs,
                    'events': [], 'dialogue_transitions': [], 'uncertainties': [],
                })

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_stage2):
                abr.cmd_stage2(_args(course=course_p, run=run))

            # First adjudicate() MUST fail-closed on observation_conflict and write evidence/pending-reviews.json!
            with self.assertRaises(ObservationIntegrityError):
                adjudicate(course_p, run)
            pending_doc = json.loads((run / 'evidence' / 'pending-reviews.json').read_text(encoding='utf-8'))
            conflict_items = [p for p in pending_doc.get('items') or [] if p.get('kind') == 'observation_conflict']
            self.assertGreaterEqual(len(conflict_items), 1)

            # Resolve conflict via real cmd_stage2_followups (extracts real WAV slice + writes obs-conflict-*.json)!
            def fake_followup(prompt, media_paths, cfg, **kw):
                for mp_file in media_paths:
                    self.assertTrue(Path(mp_file).is_file())
                sf = conflict_items[0]['source_frames']
                return _fake_api_envelope({
                    'audio_observed': True,
                    'source_frames': sf,
                    'resolved_speaker': 'interpreter',
                    'resolved_language': 'en',
                    'resolved_content_type': 'repeat_interpretation',
                    'resolved_repeat_interpretation': True,
                    'overlaps_with_retained': False,
                    'reason': 're-listened overlap: interpreter 600Hz tone',
                })

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_followup):
                fu_res = abr.cmd_stage2_followups(_args(course=course_p, run=run))
            self.assertEqual(fu_res['handled'], len(conflict_items))

            # Re-adjudicate -> conflict cleared, exactly 1 repeat_interpretation cut!
            ab_clean = adjudicate(course_p, run)
            blocking_left = [p for p in ab_clean.get('pending_reviews') or [] if p.get('kind') in oc.blocking_pending_kinds_for('stage2_decisions')]
            self.assertEqual(blocking_left, [])
            self.assertEqual(len(ab_clean['cuts']), 1)
            self.assertEqual(ab_clean['cuts'][0]['purpose'], 'repeat_interpretation')

            # 3. Compile decisions + audit 0 warnings + frozen native RC18 compile_decisions + real 02.otio/02.sdk.json!
            dec_res = compile_decisions(course_p, run)
            self.assertEqual(dec_res['cuts'], 1)
            self.assertEqual(obs_mod.audit_review_outputs(run, [str(run / 'reviews' / 'decisions.json')]), [])

            old_env = os.environ.get('LV_ROUGH_OFFLINE_FIXTURE')
            os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = '1'
            try:
                native_compile_decisions(course_p, run, no_interpretation=False, require_languages=True)
            finally:
                if old_env is None:
                    os.environ.pop('LV_ROUGH_OFFLINE_FIXTURE', None)
                else:
                    os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = old_env
            headless_timeline.stage(Namespace(stage='resolve_02', course=course_p, run=run), run, course_doc)

            # 4. Stage 3 residual candidates -> cmd_stage3 -> compile_residual
            edit_doc = json.loads((run / 'edit.json').read_text(encoding='utf-8'))
            write(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cfp-e2e-1',
                'candidates': [
                    {'id': 'res-1', 'source_frames': [0, 20], 'timeline_frames': [0, 20], 'reasons': ['subtitle_gap']},
                ],
            })
            with mock.patch.object(
                mp, 'call_gemini_rest',
                side_effect=lambda *a, **k: _fake_api_envelope({
                    'items': [{
                        'candidate_id': 'res-1', 'audio_observed': True, 'picture_observed': True,
                        'residual_interpretation': False, 'boundary_clear': True,
                        'decision': 'keep', 'exception_type': 'substantive_speech',
                        'issues': [], 'reason': 'clean opening room tone before lecturer',
                    }],
                }),
            ):
                s3_api = abr.cmd_stage3(_args(course=course_p, run=run))
            self.assertEqual(s3_api['written'], 1)
            self.assertEqual(s3_api['flagged'], [])
            res_compiled = compile_residual(course_p, run)
            self.assertEqual(res_compiled['findings'], 1)

            # 5. Stage 4 visual browse scan (real PNG contact sheets) -> cmd_stage4 -> compile_anchors -> real RC18 Stage 4-5-6 stages!
            build_browsing_scan(course_p, run)
            with mock.patch.object(
                mp, 'call_gemini_rest',
                side_effect=lambda *a, **k: _fake_api_envelope({'event_anchors': []}),
            ):
                s4_api = abr.cmd_stage4(_args(run=run))
            self.assertGreaterEqual(s4_api['sheets'], 1)
            anc_compiled = compile_anchors(course_p, run)
            self.assertTrue(anc_compiled['display_and_specific_gestures'])

            def _run_cw(stage_name: str) -> None:
                old_e = os.environ.get('LV_ROUGH_OFFLINE_FIXTURE')
                os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = '1'
                try:
                    cw.run_stage(Namespace(
                        stage=stage_name, course=course_p, run=run,
                        no_interpretation=False, picture_repair=True,
                    ))
                finally:
                    if old_e is None:
                        os.environ.pop('LV_ROUGH_OFFLINE_FIXTURE', None)
                    else:
                        os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = old_e

            _run_cw('source_cleanup_scan')
            _run_cw('anchor_plan')
            _run_cw('anchors')
            _run_cw('readback')
            pic_compiled = compile_picture(course_p, run)
            self.assertEqual(pic_compiled['stage'], 'picture')
            _run_cw('picture_plan')
            _run_cw('picture_cleanup')
            _run_cw('cleanup_scan')

            # 6. Stage 6 real stitched 6s WAV + 12-frame PNG joins_evidence -> cmd_stage6 -> compile_finish (real check_finish!)
            jman = prepare_join_evidence(course_p, run)
            self.assertEqual(jman['join_count'], 1)

            def fake_stage6(prompt, media_paths, cfg, **kw):
                for mp_file in media_paths:
                    self.assertTrue(Path(mp_file).is_file())
                iid = next(it['item_id'] for it in jman['items'] if f'`{it["item_id"]}`' in prompt)
                return _fake_api_envelope({
                    'item_id': iid, 'audio_observed': True,
                    'speech_release_intact': True, 'next_onset_intact': True,
                    'picture_continuity_checked': True, 'subtitle_audio_correspondence': True,
                    'residual_interpretation': False, 'verified_content': 'speech',
                    'issues': [], 'reason': 'clean stitched 6s wav and 12-frame png seam',
                })

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_stage6):
                s6_api = abr.cmd_stage6(_args(run=run))
            self.assertEqual(s6_api['failing_count'], 0)
            fin_compiled = compile_finish(course_p, run)
            self.assertEqual(fin_compiled['joins_verified'], 1)

            # Final audit check: ZERO warnings across ALL review outputs!
            all_reviews = [
                str(run / 'reviews' / name)
                for name in ('scenes.json', 'decisions.json', 'residual.json', 'anchors.json', 'picture.json', 'finish.json')
            ]
            self.assertEqual(obs_mod.audit_review_outputs(run, all_reviews), [])

    def test_corrupt_cache_self_healing_and_atomic_write_crash_safety(self):
        """Corrupt cached observation auto-invalidates and re-runs with original media; crashed write leaves zero .tmp files."""
        with TemporaryDirectory(prefix='l3_cache_') as tmp:
            root = Path(tmp)
            wav_p = root / 'clip.wav'
            wav_p.write_bytes(b'RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00' + b'\x00' * 800)
            out_p = root / 'obs-onset-f000100.json'
            cfg = {'provider': 'gemini', 'model': 'gemini-3.8-flash', 'api_key': 'AIzaTEST', 'thinking_budget': 0}

            calls = []

            def provider_call(prompt, media_paths, cfg_in, **kw):
                calls.append(list(media_paths))
                return _fake_api_envelope({
                    'audio_observed': True,
                    'onset_verified': True,
                    'boundary_frame': 100,
                    'onset_frame': 105,
                    'audible_speech_ranges': [[105, 160]],
                    'reason': 'clear onset at 105',
                })

            task = {
                'task_id': 'onset-f000100',
                'version_key': 'v-e2e',
                'schema_version': oc.CONTRACT_SCHEMA_VERSIONS['obs_onset'],
                'normalizer_version': oc.NORMALIZER_VERSION,
                'media_paths': [str(wav_p)],
                'output_path': str(out_p),
                'validator': oc.validate_onset_obs,
                'prompt': 'find onset',
            }

            with mock.patch.object(mp, 'call_gemini_rest', side_effect=provider_call):
                r1 = mp.run_api_batch([task], cfg, max_workers=1)
                self.assertEqual(len(calls), 1)
                self.assertFalse(r1[0]['cache_hit'])

                # Second call hits valid cache -> zero API calls
                r2 = mp.run_api_batch([task], cfg, max_workers=1)
                self.assertEqual(len(calls), 1)
                self.assertTrue(r2[0]['cache_hit'])

                # Corrupt cached result by removing required audio_observed -> MUST auto-invalidate & re-fetch!
                doc = json.loads(out_p.read_text(encoding='utf-8'))
                del doc['result']['audio_observed']
                oc.atomic_write_json(out_p, doc)

                r3 = mp.run_api_batch([task], cfg, max_workers=1)
                self.assertEqual(len(calls), 2)
                self.assertFalse(r3[0]['cache_hit'])
                self.assertEqual([Path(p).resolve() for p in calls[1]], [wav_p.resolve()])
                healed = json.loads(out_p.read_text(encoding='utf-8'))
                self.assertIs(healed['result']['audio_observed'], True)

            # Simulate crash during atomic_write_json (unserializable payload): original file intact, zero .tmp leftovers!
            before_bytes = out_p.read_bytes()
            with self.assertRaises(TypeError):
                oc.atomic_write_json(out_p, {'bad': object()})
            self.assertEqual(out_p.read_bytes(), before_bytes)
            tmp_leftovers = [p for p in root.iterdir() if '.tmp.' in p.name]
            self.assertEqual(tmp_leftovers, [])


if __name__ == '__main__':
    unittest.main()
