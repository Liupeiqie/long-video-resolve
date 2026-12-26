"""Unit tests for v2 standalone pipeline: setup_env, local_acoustics, multimodal_provider,
boundary_adjudicator, deterministic_compiler, joins_evidence, and human-readable performance_report."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
import wave

import numpy as np

from boundary_adjudicator import _refine_left_edge, _refine_right_edge, adjudicate, plan_perception
from course_plan import sha
from course_workflow import compile_decisions as native_compile_decisions, write
from deterministic_compiler import compile_anchors, compile_decisions, compile_finish, compile_picture, compile_residual, compile_scenes
from interpretation_review import candidate_index
from joins_evidence import prepare_join_evidence
from local_acoustics import compute_silence_valleys, extract_pcm_and_rms
from multimodal_provider import load_provider_config
import performance_report
from resolve_revision import fingerprint
import scene_detection as scene
from setup_env import CAMPPLUS_SPEC, OMNI_SPEC, check_provider_config, run_check


class StandaloneV2PipelineTests(unittest.TestCase):
    def test_human_readable_performance_formatters(self):
        with TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            run.mkdir()
            course = Path(tmp) / 'course.json'
            write(course, {'source': {'rate': '50', 'frames': 19550}})
            write(run / 'state.json', {
                'status': 'delivered', 'course_path': str(course), 'received_at_epoch': 100.0,
                'invocations': [{'trace_id': 'inv1', 'status': 'delivered', 'start_epoch': 100.0, 'end_epoch': 225.5, 'machine_wall_seconds': 125.5}],
                'stages': {'scene_scan': {'status': 'done', 'attempts': [{'status': 'done', 'seconds': 125.5, 'start_epoch': 100.0, 'end_epoch': 225.5}]}},
            })
            res = performance_report.generate(run)
            html_txt = Path(res['report']).read_text(encoding='utf-8')
            perf_json = json.loads(Path(res['json']).read_text(encoding='utf-8'))
            self.assertIn('6 分 31.0 秒', html_txt)
            self.assertIn('2 分 05.5 秒', html_txt)
            self.assertIn('× 片长', html_txt)
            self.assertIn('≤0.5× 达标', html_txt)
            self.assertAlmostEqual(perf_json['source_duration_seconds'], 391.0, places=2)

    def test_setup_env_pins_and_default_subscription_backend(self):
        self.assertEqual(len(CAMPPLUS_SPEC['sha256']), 64)
        self.assertEqual(len(OMNI_SPEC['files']['model.onnx']), 64)
        with TemporaryDirectory() as tmp:
            env_backup = {k: os.environ.pop(k, None) for k in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'OPENAI_API_KEY', 'LV_HEADLESS_BACKEND', 'LV_HEADLESS_PROVIDER_CONFIG')}
            try:
                os.environ['LV_HEADLESS_PROVIDER_CONFIG'] = str(Path(tmp) / 'provider.json')
                cfg = load_provider_config()
                self.assertEqual(cfg['backend'], 'subscription')
                self.assertEqual(cfg['provider'], 'host_subscription')
                prov = check_provider_config()
                self.assertEqual(prov['active_backend'], 'subscription')
            finally:
                for k, v in env_backup.items():
                    if v is not None:
                        os.environ[k] = v
                    else:
                        os.environ.pop(k, None)

    def test_silence_valleys_and_anti_flash_shot_cut_pullback(self):
        fps = 50.0
        total = 500  # 10s
        rms = np.full(total, 0.08, dtype=np.float32)  # ~ -22 dBFS speech
        # Silence dip before shot cut at frame 200 (frames 192..204), short cough at 212..220, silence 222..238, interp 238..360
        rms[192:204] = 0.002  # -54 dBFS
        rms[204:212] = 0.003
        rms[212:220] = 0.025  # brief cough (-32 dBFS)
        rms[220:238] = 0.002  # -54 dBFS
        rms[360:380] = 0.002  # -54 dBFS valley before resumed lecturer at 380
        valleys = compute_silence_valleys(rms, fps, threshold_db=-40.0, min_ms=100.0)
        self.assertTrue(len(valleys) >= 2)

        db = 20.0 * np.log10(np.maximum(rms.astype(np.float64), 1e-7))
        cues = [
            {'id': '1', 'start': 10, 'end': 240, 'text': '前一句主讲'},
            {'id': '2', 'start': 378, 'end': 490, 'text': '下一句主讲'},
        ]
        # Shot cut at 200 is < 1s before raw_a=225; cough in [200, 225) should trigger anti-flash pull-back to 200!
        rel_f, cut_a = _refine_left_edge(
            225, 368, 'repeat_interpretation',
            db=db, valleys=valleys, ctc_tokens=[], shot_cuts=[200],
            cues=cues, protected_spans=[], fps=fps, total_frames=total,
        )
        self.assertEqual(cut_a, 200)
        self.assertLessEqual(rel_f, 200)

        # Right edge with CAM++ voiceprint guard: raw_b=340 stops mid-interpreter run [238, 360], must extend across 360!
        voice_matches = [{'start': 240, 'end': 360, 'scores': [['interpreter', 0.85], ['lecturer', 0.15]], 'best_margin': 0.70}]
        cut_b, next_on = _refine_right_edge(
            cut_a, 340, 'repeat_interpretation',
            db=db, valleys=valleys, ctc_tokens=[], shot_cuts=[200],
            cues=cues, protected_spans=[], voice_matches=voice_matches,
            next_retained_start=380, fps=fps, total_frames=total,
        )
        self.assertGreaterEqual(cut_b, 360)
        self.assertLessEqual(cut_b, 380)
        self.assertEqual(next_on, 380)

    def test_end_to_end_deterministic_compiler_and_joins_on_synthetic_clip(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / 'clip.mp4'
            # 24s synthetic 25fps stereo video (600 frames): 3 color shots [0,200), [200,400), [400,600)
            # Audio: tone 0..8s (lecturer), tone 8.4..15.6s (interpreter), tone 16.0..24.0s (lecturer)
            cmd = [
                'ffmpeg', '-nostdin', '-v', 'error',
                '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=25:d=8',
                '-f', 'lavfi', '-i', 'color=red:s=160x90:r=25:d=8',
                '-f', 'lavfi', '-i', 'color=green:s=160x90:r=25:d=8',
                '-f', 'lavfi', '-i', "aevalsrc='if(between(t,0.2,7.8),0.2*sin(2*PI*300*t),if(between(t,8.4,15.6),0.2*sin(2*PI*600*t),if(between(t,16.2,23.8),0.2*sin(2*PI*300*t),0)))':s=48000:c=stereo:d=24",
                '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
                '-map', '[v]', '-map', '3:a:0',
                '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(video),
            ]
            subprocess.run(cmd, check=True, timeout=60)

            srt = root / 'clip.srt'
            srt.write_text(
                '1\n00:00:00,200 --> 00:00:08,200\n主讲第一句\n\n'
                '2\n00:00:16,200 --> 00:00:23,800\n主讲第二句\n',
                encoding='utf-8',
            )
            source = scene.probe(video)
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'syn', 'course': 'syn', 'date': '2026-11-27',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
                'source_languages': {
                    'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'fixture'},
                    'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'fixture'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'fixture'},
                },
            })
            run = root / 'run'
            run.mkdir()
            write(run / 'state.json', {'course_path': str(course)})

            # Stage 1: scan + scenes-obs -> deterministic_compiler scenes
            from dataclasses import asdict
            blocks = scene.blocks_for(source['frames'], 25, 600)
            scan = {
                'profile': scene.PROFILE, 'source': source, 'block_seconds': 600,
                'coverage': [dict(asdict(b), decoded=b.read_end - b.read_start) for b in blocks],
                'candidates': [{'frame': 200, 'status': 'confirmed'}, {'frame': 400, 'status': 'pending', 'reason': 'cut'}],
            }
            write(run / 'scan.json', scan)
            (run / 'evidence' / 'perception').mkdir(parents=True, exist_ok=True)
            (run / 'evidence' / 'acoustics').mkdir(parents=True, exist_ok=True)
            (run / 'evidence' / 'decisions').mkdir(parents=True, exist_ok=True)
            scene_strip_p = run / 'evidence' / 'perception' / 'scene-cut-400.png'
            scene_strip_p.write_bytes(b'fake-scene-strip-png')
            write(run / 'evidence' / 'perception' / 'scenes-obs.json', {
                'media_files': [{'path': str(scene_strip_p), 'sha256': sha(scene_strip_p)}],
                'cut_decisions': [{'frame': 400, 'action': 'keep', 'reason': 'real camera cut'}],
                'shots': [
                    {'indices': [0, 2], 'class': 'lecturer', 'evidence': 'blue/green lecturer shots'},
                    {'indices': [1], 'class': 'other', 'evidence': 'red interpreter shot'},
                ],
                'interpretation_hints': [],
            })
            s1 = compile_scenes(course, run)
            self.assertEqual(s1['final_shots'], 3)
            write(run / 'scenes.json', {'course_sha256': sha(course), 'scan_sha256': sha(run / 'scan.json'), 'shots': json.loads((run / 'reviews' / 'scenes.json').read_text())['shots']})

            # Build REAL 01.sdk.json via headless_timeline resolve_01!
            from argparse import Namespace
            import headless_timeline
            headless_timeline.stage(Namespace(stage='resolve_01', course=course, run=run), run, json.loads(course.read_text()))
            snap01 = json.loads((run / '01.sdk.json').read_text())
            from speech_evidence import audio_binding
            write(run / 'speech.json', {
                'course_sha256': sha(course), 'audio_binding': audio_binding(json.loads(course.read_text())),
                'source_frames': 600, 'sample_rate': 16000,
                'channels': {ch: {'samples': 24 * 16000, 'interval_samples': [[3200, 124800], [134400, 249600], [259200, 380800]]} for ch in ('mix', 'left', 'right')},
            })
            write(run / 'interpretation-candidates.json', candidate_index(course, run))

            pcm, rms, fps, tf = extract_pcm_and_rms(json.loads(course.read_text()), run)
            valleys = compute_silence_valleys(rms, fps)
            write(run / 'evidence' / 'acoustics' / 'silence-valleys.json', {'fps': fps, 'total_frames': tf, 'valleys': valleys})
            write(run / 'evidence' / 'decisions' / 'same-course-voice-scores.json', {
                'course_sha256': sha(course), 'baseline_fingerprint': snap01['fingerprint'],
                'model': 'campplus-test', 'references': {'lecturer': [[10, 120]], 'interpreter': [[215, 290]]},
                'voice_matches': [
                    {'start': 125, 'end': 195, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                    {'start': 295, 'end': 390, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 405, 'end': 590, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                ],
            })

            # Plan perception & write realistic window observations
            plan = plan_perception(course, run, core_seconds=8.0, pad_seconds=1.5)
            self.assertGreaterEqual(plan['window_count'], 3)
            for w in plan['windows']:
                lo, hi = w['source_frames']
                segs = []
                # Lecturer [0, 200), Interpreter [205, 395), Lecturer [400, 600)
                for a, b, spk, ct, rep in [
                    (0, 200, 'lecturer', 'speech', False),
                    (200, 395, 'interpreter', 'repeat_interpretation', True),
                    (395, 600, 'lecturer', 'speech', False),
                ]:
                    sa, sb = max(lo, a), min(hi, b)
                    if sb > sa:
                        segs.append({
                            'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                            'speaker': spk, 'language': 'en' if rep else 'bo',
                            'content_type': ct, 'repeat_interpretation': rep,
                            'overlaps_with_retained': False, 'summary': f'{spk} {ct}',
                        })
                write(run / 'evidence' / 'perception' / f'obs-{w["window_id"]}.json', {
                    'schema': 'multimodal-observation-v1', 'task_id': w['window_id'],
                    'backend': 'subscription', 'model': 'flash',
                    'media_files': [
                        {'path': w['wav_path'], 'sha256': w['wav_sha256']},
                        {'path': w['strip_path'], 'sha256': w['strip_sha256']},
                    ],
                    'result': {
                        'window_id': w['window_id'], 'audio_observed': True, 'boundary_clear': True,
                        'subtitle_audio_consistent': True, 'segments': segs, 'events': [],
                        'dialogue_transitions': [], 'uncertainties': [],
                    },
                })
            for pt in plan.get('packaging_tasks') or []:
                if pt.get('task_id') == 'intro':
                    continue
                write(run / 'evidence' / 'perception' / f'obs-{pt["task_id"]}.json', {
                    'schema': 'multimodal-observation-v1', 'task_id': pt['task_id'],
                    'media_files': [
                        {'path': pt['wav_path'], 'sha256': pt['wav_sha256']},
                        {'path': pt['strip_path'], 'sha256': pt['strip_sha256']},
                    ],
                    'result': {'decision': 'retain', 'audio_observed': True, 'frame_accurate_observed': True, 'summary': 'interpreter shot handled by speech cut'},
                })

            # Adjudicate + deterministic compile decisions + run FROZEN native_compile_decisions!
            app = adjudicate(course, run)
            self.assertEqual(len(app['cuts']), 1)
            self.assertEqual(app['cuts'][0]['purpose'], 'repeat_interpretation')

            dec_res = compile_decisions(course, run)
            self.assertEqual(dec_res['cuts'], 1)

            # Verify ZERO whole-clip audit warnings in observability.audit_review_outputs!
            import observability as obs
            warnings = obs.audit_review_outputs(run, [str(run / 'reviews' / 'decisions.json')])
            self.assertEqual(warnings, [], f'Unexpected audit warnings: {warnings}')

            # Verify frozen native_compile_decisions passes on Attempt 1!
            old_env = os.environ.get('LV_ROUGH_OFFLINE_FIXTURE')
            os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = '1'
            try:
                native_compile_decisions(course, run, no_interpretation=False, require_languages=True)
            finally:
                if old_env is None:
                    os.environ.pop('LV_ROUGH_OFFLINE_FIXTURE', None)
                else:
                    os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = old_env

            self.assertTrue((run / 'edit.json').is_file())
            self.assertTrue((run / 'edited.srt').is_file())

            # Test joins_evidence on real edit.json!
            jman = prepare_join_evidence(course, run)
            self.assertEqual(jman['join_count'], 1)
            for it in jman['items']:
                self.assertTrue(Path(it['wav_path']).is_file())
                self.assertTrue(Path(it['strip_path']).is_file())

    def test_speaker_anchors_ignore_applause_and_decouple_from_srt(self):
        from boundary_adjudicator import _build_speaker_anchors

        fps = 50.0
        total = 1500
        # Build synthetic waveform: host [0, 300), silence [300, 340), audience [340, 700),
        # applause [700, 900), lecturer [920, 1200), applause [1200, 1300), lecturer [1310, 1500)
        db = np.full(total, -55.0, dtype=np.float32)
        db[10:300] = -18.0
        db[340:700] = -18.0
        db[700:900] = -20.0
        db[920:1200] = -18.0
        db[1200:1300] = -20.0
        db[1310:1490] = -18.0
        raw_segments = [
            {'start': 0, 'end': 300, 'speaker': 'host', 'language': 'en', 'content_type': 'interaction', 'repeat_interpretation': False, 'summary': 'host intro'},
            {'start': 350, 'end': 700, 'speaker': 'audience', 'language': 'zh', 'content_type': 'interaction', 'repeat_interpretation': False, 'summary': 'audience q'},
            {'start': 700, 'end': 900, 'speaker': 'audience', 'language': 'none', 'content_type': 'applause', 'repeat_interpretation': False, 'summary': 'applause'},
            {'start': 925, 'end': 1200, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'lecturer a1'},
            {'start': 1200, 'end': 1300, 'speaker': 'audience', 'language': 'none', 'content_type': 'applause', 'repeat_interpretation': False, 'summary': 'applause 2'},
            {'start': 1310, 'end': 1500, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'lecturer a2'},
        ]
        # Synthesize non-empty 16kHz PCM tagged with 3 distinct amplitudes and verify the real
        # CAM++ change-point + RMS walkback path cleanly snaps 350->340 and 925->920 while skipping applause.
        sr = 16000
        pcm = np.zeros(int(round(total / fps * sr)), dtype=np.float32)
        def _tag(f0, f1, val):
            pcm[int(round(f0 / fps * sr)):int(round(f1 / fps * sr))] = val
        _tag(10, 300, 0.1)     # host
        _tag(340, 700, 0.5)    # audience
        _tag(920, 1200, 0.9)   # lecturer
        _tag(1310, 1490, 0.9)

        class _FakeStream:
            def __init__(self):
                self.mean = 0.0
            def accept_waveform(self, _sr, wav):
                self.mean = float(np.max(wav)) if len(wav) else 0.0
            def input_finished(self):
                pass

        class _FakeExtractor:
            def __init__(self, _cfg):
                pass
            def create_stream(self):
                return _FakeStream()
            def is_ready(self, _st):
                return True
            def compute(self, st):
                if st.mean < 0.3:
                    return np.array([1.0, 0.0, 0.0], dtype=np.float32)
                if st.mean < 0.7:
                    return np.array([0.0, 1.0, 0.0], dtype=np.float32)
                return np.array([0.0, 0.0, 1.0], dtype=np.float32)

        from unittest import mock as _mock
        with _mock.patch('sherpa_onnx.SpeakerEmbeddingExtractor', _FakeExtractor):
            anchors = _build_speaker_anchors(
                raw_segments=raw_segments,
                cut_spans=[],
                opening_end=0,
                db=db,
                pcm=pcm,
                fps=fps,
                total_frames=total,
            )
        # Expected 6 anchors:
        # 1) opening host @ 10
        # 2) host->audience @ 340
        # 3) retained >=1.5s applause [700, 900)
        # 4) audience->lecturer @ 920
        # 5) retained >=1.5s applause [1200, 1300)
        # 6) post-applause lecturer resume @ 1310
        self.assertEqual(len(anchors), 6)
        self.assertEqual((anchors[0]['from_speaker'], anchors[0]['to_speaker'], anchors[0]['kind'], anchors[0]['source_frame']),
                         ('opening', 'host', 'speaker_boundary', 10))
        self.assertEqual((anchors[1]['from_speaker'], anchors[1]['to_speaker'], anchors[1]['kind'], anchors[1]['source_frame']),
                         ('host', 'audience', 'speaker_boundary', 340))
        self.assertEqual((anchors[2]['kind'], anchors[2]['source_frame'], anchors[2]['source_end_frame']),
                         ('no_subtitle_interaction', 700, 900))
        self.assertEqual((anchors[3]['from_speaker'], anchors[3]['to_speaker'], anchors[3]['kind'], anchors[3]['source_frame']),
                         ('audience', 'lecturer', 'interaction_resume', 920))
        self.assertEqual((anchors[4]['kind'], anchors[4]['source_frame'], anchors[4]['source_end_frame']),
                         ('no_subtitle_interaction', 1200, 1300))
        self.assertEqual((anchors[5]['from_speaker'], anchors[5]['to_speaker'], anchors[5]['kind'], anchors[5]['source_frame']),
                         ('lecturer', 'lecturer', 'interaction_resume', 1310))

    def test_shadow_targeted_perception_keeps_default_unchanged_and_covers_mandatory_candidates(self):
        from boundary_adjudicator import _build_shadow_targeted_plan

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course = root / 'course.json'
            write(course, {'project': 'shadow-test', 'source': {'rate': '25', 'frames': 3000}})
            run = root / 'run'
            run.mkdir()
            write(run / 'interpretation-candidates.json', {
                'candidates': [
                    {'source_frames': [600, 750], 'reason': 'subtitle_gap_boundary'},
                    {'source_frames': [1800, 1950], 'reason': 'speech_under_caption'},
                ]
            })
            full_windows = [
                {'window_id': f'w{i:02d}', 'source_frames': [i * 600, (i + 1) * 600]}
                for i in range(5)
            ]
            shadow = _build_shadow_targeted_plan(
                course_path=course,
                run_dir=run,
                sdk={'fingerprint': 'fp-shadow'},
                shots=[{'start': 0, 'end': 3000, 'class': 'lecturer'}],
                cues=[],
                gaps=[(600, 750)],
                voice_doc={'voice_matches': [{'start': 1810, 'end': 1940, 'scores': [['interpreter', 0.9]], 'best_margin': 0.8}]},
                fade_cands=[],
                intro_task=None,
                full_windows=full_windows,
                fps=25.0,
                total_frames=3000,
            )
            out_path = run / 'evidence' / 'perception' / 'shadow-targeted-plan.json'
            self.assertTrue(out_path.is_file())
            self.assertEqual(shadow['mode'], 'shadow_only')
            self.assertTrue(shadow['active_execution_unchanged'])
            self.assertTrue(shadow['all_interpretation_candidates_covered'])
            self.assertEqual(shadow['mandatory_candidates_count'], 2)
            self.assertGreater(shadow['reduction_ratio'], 0.0)
            self.assertLess(shadow['coverage_ratio'], 1.0)

    def test_real_course_bug_regressions_host_opening_silence_gap_and_residual_reuse(self):
        """Regression tests for 3 bugs caught on real Cambridge lecture + cleanup_scan cache merge."""
        from interpretation_review import GAP_POLICY, residual_index, reusable_findings
        from scene_detection import _use_videotoolbox
        from test_edit_finish import evidence as make_evidence
        from unittest.mock import patch

        # 1. _use_videotoolbox guards tiny synthetic clips and honors LV_DISABLE_HW_DECODE=1
        self.assertFalse(_use_videotoolbox({'frames': 100}))
        with patch.dict(os.environ, {'LV_DISABLE_HW_DECODE': '1'}):
            self.assertFalse(_use_videotoolbox({'frames': 200000}))

        # 2. interpretation_review: subtitle_gap_boundary with gap_exception_ref unpacks gap metadata,
        #    and residual_index refuses to reuse a non-gap finding for an 02 subtitle_gap row!
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course = root / 'course.json'
            write(course, {'source': {'path': str(root / 'v.mp4'), 'frames': 1000, 'rate': '25', 'identity': {'k': 1}}})
            index = {
                'course_sha256': sha(course),
                'gap_policy': GAP_POLICY,
                'voiced_source_ranges': [[100, 200], [400, 500]],
                'candidates': [
                    {'id': 'src:100:200', 'source_frames': [100, 200], 'reasons': ['subtitle_gap_boundary']},
                    {'id': 'src:400:500', 'source_frames': [400, 500], 'reasons': ['continuous_voice_under_caption']},
                ],
            }
            bundle = {
                'baseline_fingerprint': 'fp01',
                'turns': [
                    {'start': 0, 'end': 1000, 'action': 'keep', 'speaker': 'lecturer', 'role_confirmed': True,
                     'gap_exception_ref': 'gap0'},
                ],
                'findings': [],
                'evidence_files': {},
            }
            for i, cid in enumerate(('src:100:200', 'src:400:500')):
                span = [100, 200] if i == 0 else [400, 500]
                make_evidence(bundle, root, f'aud{i}', 'raw_audio_analysis',
                              {'confirmed': True, 'evidence_ref': 'syn', 'reviewed_range': span, 'method': 'joint_machine_review', 'spoken_language': 'bo'})
                make_evidence(bundle, root, f'sem{i}', 'semantic_review',
                              {'confirmed': True, 'evidence_ref': 'syn', 'reviewed_range': span, 'repeat_interpretation': False, 'independent_content': True})
                make_evidence(bundle, root, f'pic{i}', 'continuous_picture_review',
                              {'confirmed': True, 'evidence_ref': 'syn', 'reviewed_range': span})
                part = {'source_frames': span, 'outcome': 'non_repeat', 'reason': 'ok',
                        'audio_ref': f'aud{i}', 'semantic_ref': f'sem{i}'}
                if i == 0:
                    make_evidence(bundle, root, 'gap0', 'subtitle_gap_review', {
                        'confirmed': True, 'evidence_ref': 'syn', 'source_frames': span, 'reviewed_range': span,
                        'subtitle_audio_matched': True, 'decision': 'keep', 'method': 'joint_machine_review',
                        'boundaries_verified': True, 'exception_type': 'applause', 'retained_content': '现场掌声',
                        'audio_ref': 'aud0', 'picture_ref': 'pic0', 'semantic_ref': 'sem0',
                    })
                    part['gap_exception_ref'] = 'gap0'
                bundle['findings'].append({'id': cid, 'parts': [part]})
            # Turn without gap_exception_ref for second candidate
            bundle['turns'] = [
                {'start': 0, 'end': 300, 'action': 'keep', 'speaker': 'lecturer', 'role_confirmed': True, 'gap_exception_ref': 'gap0'},
                {'start': 300, 'end': 1000, 'action': 'keep', 'speaker': 'lecturer', 'role_confirmed': True},
            ]
            langs = {'signature': 'sig', 'pending': [], 'languages': {'lecturer': {'code': 'bo', 'confirmed': True}}}
            reused = reusable_findings(index, bundle, 'fp01', langs)
            by_span = {tuple(r['source_frames']): r for r in reused}
            self.assertEqual(by_span[(100, 200)].get('gap_exception_type'), 'applause')
            self.assertEqual(by_span[(100, 200)].get('gap_retained_content'), '现场掌声')
            self.assertNotIn('gap_exception_type', by_span[(400, 500)])

            # residual_index: 02 has uncaptioned gaps covering BOTH [100, 200] and [400, 500].
            # [100, 200] MUST be reused (has valid applause gap metadata); [400, 500] MUST NOT be blindly reused without gap metadata!
            snap02 = {
                'timeline_id': '02', 'start': 0, 'end': 1000, 'settings': {'timelineFrameRate': '25'},
                'tracks': {
                    'audio': [{'src': 0, 'start': 0, 'end': 1000}],
                    'subtitle': [{'start': 0, 'end': 100}, {'start': 200, 'end': 400}, {'start': 500, 'end': 1000}],
                },
            }
            snap02['fingerprint'] = fingerprint(snap02)
            res_idx = residual_index(index, snap02, {'frames': 1000, 'deleted': [], 'retained': [[0, 1000, 0, 1]]}, initial_findings=reused)
            reused_spans = [r['source_frames'] for r in res_idx['reused']]
            cand_spans = [r['source_frames'] for r in res_idx['candidates']]
            self.assertIn([100, 200], reused_spans)
            self.assertIn([400, 500], cand_spans)

        # 3. course_workflow cleanup_scan merges previous cleanup.json + source-cleanup.json cache and uses multi-worker scan
        with TemporaryDirectory() as tmp:
            from argparse import Namespace
            from course_workflow import run_stage
            root = Path(tmp)
            course = root / 'course.json'
            write(course, {'source': {'path': str(root / 'v.mp4'), 'frames': 1000, 'rate': '25'}})
            write(root / 'picture-final.sdk.json', {'timeline_id': '02', 'fingerprint': 'fp2', 'settings': {'timelineFrameRate': '25'}, 'tracks': {'video': []}, 'markers': {}})
            write(root / 'source-cleanup.json', {'entry_evidence': {'k_src': {'entry': 5}}})
            write(root / 'cleanup.json', {'entry_evidence': {'k_prev': {'entry': 9}}})
            captured = {}
            def fake_inspect(snap, workers=1, previous=None):
                captured['workers'] = workers
                captured['keys'] = set((previous or {}).get('entry_evidence', {}).keys())
                return {'timeline_id': '02', 'fingerprint': 'fp2', 'video_items_scanned': 0,
                        'short_audience': [], 'dark_entries': [], 'entry_evidence': {'k_prev': {'entry': 9}}, 'no_subtitle_regions': []}
            with patch.dict(os.environ, {'LV_ROUGH_OFFLINE_FIXTURE': '1'}), \
                 patch('rough_feedback.inspect_timeline', side_effect=fake_inspect), \
                 patch('os.cpu_count', return_value=8):
                run_stage(Namespace(stage='cleanup_scan', course=course, run=root, picture_repair=True))
            self.assertEqual(captured['workers'], 6)
            self.assertEqual(captured['keys'], {'k_src', 'k_prev'})

        # 4. boundary_adjudicator: host-opening suppresses lecturer-only pre_speech_gap, and
        #    silence padding after repeat_interpretation still resolves next_speaker='lecturer' & emits onset!
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / 'clip.mp4'
            video.write_bytes(b'dummy')
            srt = root / 'clip.srt'
            srt.write_text('1\n00:00:02,500 --> 00:00:06,000\nHost intro\n\n2\n00:00:12,000 --> 00:00:19,500\nLecturer body\n', encoding='utf-8')
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'syn', 'course': 'syn', 'date': '2026-11-27',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': {'path': str(video), 'rate': '25', 'frames': 500, 'identity': scene.identity(video)},
                'srt': str(srt), 'srt_sha256': sha(srt), 'resolution': [160, 90],
                'timelines': {'01': 's', '02': 'r', '03': 'a'},
                'source_languages': {
                    'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'f'},
                    'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'f'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'f'},
                },
            })
            run = root / 'run'
            for sub in ('evidence/acoustics', 'evidence/decisions', 'evidence/perception/media'):
                (run / sub).mkdir(parents=True, exist_ok=True)
            # 20s @ 25fps = 500 frames: [0,50) intro, [50,62) silence, [62,150) host, [155,280) interp, [280,300) silence, [300,488) lecturer
            rms = np.full(500, 0.08, dtype=np.float32)
            rms[0:62] = 0.001
            rms[150:158] = 0.001
            rms[280:300] = 0.001
            pcm = np.zeros(20 * 16000, dtype=np.float32)
            np.save(run / 'evidence/acoustics/source-frame-rms.npy', rms)
            np.save(run / 'evidence/acoustics/source-mix.npy', pcm)
            write(run / '01.sdk.json', {
                'fingerprint': 'fp-host', 'timeline_id': '01', 'start': 0, 'end': 500,
                'settings': {'timelineFrameRate': '25'}, 'markers': {},
                'tracks': {'subtitle': [
                    {'id': '1', 'start': 62, 'end': 150, 'name': 'Host intro'},
                    {'id': '2', 'start': 300, 'end': 488, 'name': 'Lecturer body'},
                ]},
            })
            write(run / 'scenes.json', {'shots': [{'start': 0, 'end': 50, 'class': 'other'}, {'start': 50, 'end': 500, 'class': 'lecturer'}]})
            write(run / 'evidence/acoustics/silence-valleys.json', {'fps': 25.0, 'total_frames': 500, 'valleys': compute_silence_valleys(rms, 25.0)})
            write(run / 'evidence/decisions/same-course-voice-scores.json', {'voice_matches': [
                {'start': 160, 'end': 275, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                {'start': 305, 'end': 480, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
            ]})
            wav_p = run / 'evidence/perception/media/w00.wav'; wav_p.write_bytes(b'w')
            png_p = run / 'evidence/perception/media/w00.png'; png_p.write_bytes(b'p')
            write(run / 'evidence/perception/plan.json', {
                'baseline_fingerprint': 'fp-host',
                'intro_task': {'source_frames': [0, 150], 'wav_path': str(wav_p), 'wav_sha256': sha(wav_p), 'strip_path': str(png_p), 'strip_sha256': sha(png_p)},
                'windows': [{'window_id': 'w00', 'source_frames': [0, 500], 'core_frames': [0, 500],
                             'wav_path': str(wav_p), 'wav_sha256': sha(wav_p), 'strip_path': str(png_p), 'strip_sha256': sha(png_p)}],
            })
            write(run / 'evidence/perception/obs-intro.json', {
                'schema': 'multimodal-observation-v1', 'task_id': 'intro',
                'media_files': [
                    {'path': str(wav_p), 'sha256': sha(wav_p)},
                    {'path': str(png_p), 'sha256': sha(png_p)},
                ],
                'result': {'has_opening_packaging': True, 'last_packaging_frame': 49, 'first_retained_frame': 50,
                           'first_required_audio_frame': 62, 'retained_opening_role': 'host', 'summary': 'host intro'},
            })
            write(run / 'evidence/perception/obs-w00.json', {
                'schema': 'multimodal-observation-v1', 'task_id': 'w00',
                'media_files': [
                    {'path': str(wav_p), 'sha256': sha(wav_p)},
                    {'path': str(png_p), 'sha256': sha(png_p)},
                ],
                'result': {'window_id': 'w00', 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': [
                    {'start_s': 2.0, 'end_s': 6.0, 'speaker': 'host', 'language': 'en', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'host'},
                    {'start_s': 6.2, 'end_s': 11.2, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'interp'},
                    {'start_s': 11.2, 'end_s': 12.0, 'speaker': 'other', 'language': 'none', 'content_type': 'silence', 'repeat_interpretation': False, 'summary': 'brief silence'},
                    {'start_s': 12.0, 'end_s': 19.5, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'lecturer'},
                ], 'events': [], 'dialogue_transitions': [], 'uncertainties': []},
            })
            with patch('boundary_adjudicator.extract_pcm_and_rms', return_value=(pcm, rms, 25.0, 500)):
                app = adjudicate(course, run)
            # Host opening must NOT produce an opening pre_speech_gap [50, 62)!
            self.assertFalse(any(pg['source_frames'][0] == 50 for pg in app.get('pre_speech_gaps', [])))
            # Cut after repeat_interpretation must resolve next_speaker='lecturer' (skipping silence 'other') and emit onset!
            rep_cuts = [c for c in app['cuts'] if c['purpose'] == 'repeat_interpretation']
            self.assertEqual(len(rep_cuts), 1)
            self.assertEqual(rep_cuts[0]['next_speaker'], 'lecturer')
            self.assertIn(str(rep_cuts[0]['actual_next_onset_frame']), app['onsets'])


if __name__ == '__main__':
    unittest.main()
