#!/usr/bin/env python3
"""Comprehensive regression tests for Step 3 (Blocking Gate & Local Proposal State Machine)
and Step 4 (editorial_rules, boundary/marker hardening, Chinese-master & shared-base guards).
"""
from __future__ import annotations

from argparse import Namespace
from fractions import Fraction
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import api_batch_runner as abr
import boundary_adjudicator as ba
import borrow_timing as bt
from course_plan import sha
from course_workflow import write
import editorial_rules as er
import headless_shared_base as hsb
import stage3_gate as s3g
from subtitles import Cue


class Step3AndStep4HardeningTests(unittest.TestCase):
    def test_01_five_factor_gate_routes_leaks_to_auto_and_borderline_to_human(self):
        lang_info = er.resolve_course_languages(
            {'source_languages': {'lecturer': 'zh', 'interpreter': 'en', 'subtitle': 'zh'}},
        )
        # 1) Genuine audience-question English translation -> passes all 5 factors -> auto_propose_delete
        good_leak = {
            'candidate_id': 'c-leak',
            'category': 'repeat_interpretation',
            'audio_observed': True,
            'boundary_clear': True,
            'speaker': 'interpreter',
            'language': 'en',
            'repeats_prior_or_next': 'audience',
            'overlaps_with_retained_speech': False,
            'verbatim_transcript': 'So her first question was how to practice.',
            'action_spans_01': [[7378, 8290]],
            'preceding_cues': [{'text': '你用英语说吗'}],
            'following_cues': [{'text': '我把这两个问题一起回答好吧'}],
        }
        ev_good = er.evaluate_five_factor_repeat_delete(good_leak, lang_info=lang_info, fps=50.0)
        self.assertTrue(ev_good['eligible'])
        self.assertEqual(ev_good['route'], 'auto_propose_delete')

        # 2) Short lecturer-prompted translation ("你翻译一下好吧", 4.32s) -> routed to human_review_borderline!
        prompted = {
            **good_leak,
            'candidate_id': 'c-border',
            'action_spans_01': [[92942, 93158]],
            'preceding_cues': [{'text': '你翻译一下好吧'}],
            'following_cues': [{'text': 'OK 你拿上来'}],
        }
        ev_prompt = er.evaluate_five_factor_repeat_delete(prompted, lang_info=lang_info, fps=50.0)
        self.assertFalse(ev_prompt['eligible'])
        self.assertEqual(ev_prompt['route'], 'human_review_borderline')
        self.assertIn('lecturer_prompted_borderline_guard', ev_prompt['failed_factors'])

        # 3) Tiny 0.3s tail ('tions.') -> fails f3 & f5 -> human_review_borderline!
        tiny_tail = {
            **good_leak,
            'candidate_id': 'c-tail',
            'verbatim_transcript': 'tions.',
            'action_spans_01': [[14608, 14623]],
        }
        ev_tail = er.evaluate_five_factor_repeat_delete(tiny_tail, lang_info=lang_info, fps=50.0)
        self.assertFalse(ev_tail['eligible'])
        self.assertEqual(ev_tail['route'], 'human_review_borderline')

        # 4) Action span invading a subtitled cue -> fails f4!
        invades = er.evaluate_five_factor_repeat_delete(good_leak, lang_info=lang_info, cues_01=[(7500, 7700)], fps=50.0)
        self.assertFalse(invades['eligible'])
        self.assertIn('action_span_invades_subtitled_cue', invades['failed_factors'])

        # 5) evidence_missing -> route='evidence_missing'
        miss = er.evaluate_five_factor_repeat_delete({'category': 'evidence_missing'}, lang_info=lang_info, fps=50.0)
        self.assertEqual(miss['route'], 'evidence_missing')

    def test_02_stage3_gate_state_machine_multi_source_resume_signoff_and_no_progress(self):
        fps = 50.0
        spf = int(16000 / fps)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course_p = root / 'course.json'
            run_dir = root / 'run'
            (run_dir / 'evidence' / 'perception').mkdir(parents=True)
            write(course_p, {
                'source': {'path': str(root / 'v.mp4'), 'rate': '50', 'frames': 2000},
                'source_languages': {'lecturer': 'zh', 'interpreter': 'en', 'subtitle': 'zh'},
            })
            obs_w00 = run_dir / 'evidence' / 'perception' / 'obs-w00.json'
            write(obs_w00, {'media_files': [], 'result': {'audio_observed': True, 'segments': []}})
            obs_w00_sha = sha(obs_w00)
            obs_s3 = run_dir / 'evidence' / 'stage3-shadow-r00' / 'obs-s3sh-w000.json'
            obs_s3.parent.mkdir(parents=True)
            write(obs_s3, {'result': {'items': []}})

            edit_p = run_dir / 'edit.json'
            write(edit_p, {
                'frames': 1800,
                'deleted': [[500, 700]],
                'retained': [[0, 500, 0, 1], [700, 2000, 500, 1]],
                'joins': [500],
            })
            write(run_dir / '01.sdk.json', {
                'fingerprint': 'fp01', 'end': 2000,
                'tracks': {'subtitle': [
                    {'start': 0, 'end': 100, 'name': '观众提问'},
                    {'start': 1200, 'end': 1400, 'name': '主讲回答'},
                ]},
            })
            write(run_dir / 'evidence' / 'approved-boundaries.json', {
                'revision': 0,
                'cuts': [],
                'retained_events': [{'source_frames': [1500, 1700], 'purpose': 'tibetan_recitation', 'reason': 'keep'}],
                'windows': [{'window_id': 'w00', 'source_frames': [0, 2000], 'obs_path': str(obs_w00)}],
            })

            pcm = np.zeros(2000 * spf, dtype=np.float32)
            rms = np.full(2000, 0.002, dtype=np.float32)
            rms[200:480] = 0.15
            rms[720:980] = 0.15

            calls = {'shadow': 0, 'reconcile': 0}

            def _fake_shadow(cp, rd, **kw):
                calls['shadow'] += 1
                cur_sha = sha(edit_p)
                if calls['shadow'] == 1:
                    # Round 0: multi-source cut-crossing repeat_interpretation ([200,480] + [720,980]) + 1 borderline
                    return {
                        'edit_sha256': cur_sha,
                        'findings': [
                            {
                                'candidate_id': 'g-cross', 'category': 'repeat_interpretation',
                                'audio_observed': True, 'boundary_clear': True, 'speaker': 'interpreter',
                                'language': 'en', 'repeats_prior_or_next': 'audience',
                                'overlaps_with_retained_speech': False,
                                'verbatim_transcript': 'So her question was about mindfulness.',
                                'timeline_frames_02': [200, 780],
                                'source_spans_01': [[200, 500], [700, 980]],
                                'action_spans_01': [[200, 480], [720, 980]],
                                'duration_s': 11.6, 'obs_path': str(obs_s3),
                                'preceding_cues': [{'text': '观众提问'}], 'following_cues': [{'text': '主讲回答'}],
                                'summary': 'en interp', 'reason': 'repeat',
                            },
                            {
                                'candidate_id': 'g-border', 'category': 'human_review_borderline',
                                'audio_observed': True, 'boundary_clear': True, 'speaker': 'interpreter',
                                'language': 'en', 'repeats_prior_or_next': 'audience',
                                'overlaps_with_retained_speech': False,
                                'verbatim_transcript': 'Okay.',
                                'timeline_frames_02': [1050, 1150],
                                'source_spans_01': [[1050, 1150]],
                                'action_spans_01': [[1050, 1150]],
                                'duration_s': 2.0, 'obs_path': str(obs_s3),
                                'preceding_cues': [{'text': '你翻译一下'}], 'following_cues': [{'text': '好'}],
                                'summary': 'short line', 'reason': 'borderline',
                            },
                            {
                                'candidate_id': 'g-tib', 'category': 'protected_non_dub_audio',
                                'protected_kind': 'tibetan_recitation',
                                'audio_observed': True, 'boundary_clear': True, 'speaker': 'lecturer',
                                'language': 'bo', 'repeats_prior_or_next': 'none',
                                'overlaps_with_retained_speech': False,
                                'verbatim_transcript': 'khor ba',
                                'timeline_frames_02': [1300, 1500],
                                'source_spans_01': [[1500, 1700]],
                                'action_spans_01': [[1500, 1700]],
                                'duration_s': 4.0, 'obs_path': str(obs_s3),
                                'summary': 'tibetan verse', 'reason': 'protected',
                            },
                        ],
                        'seam_acoustic_summary': {'total_joins': 1, 'hot_energy_seams': []},
                    }
                # Round 1 (after local recut): auto_delete cleared, only g-border remains!
                return {
                    'edit_sha256': cur_sha,
                    'findings': [
                        {
                            'candidate_id': 'g-border', 'category': 'human_review_borderline',
                            'audio_observed': True, 'boundary_clear': True, 'speaker': 'interpreter',
                            'language': 'en', 'repeats_prior_or_next': 'audience',
                            'overlaps_with_retained_speech': False,
                            'verbatim_transcript': 'Okay.',
                            'timeline_frames_02': [500, 600],
                            'source_spans_01': [[1050, 1150]],
                            'action_spans_01': [[1050, 1150]],
                            'duration_s': 2.0, 'obs_path': str(obs_s3),
                            'preceding_cues': [{'text': '你翻译一下'}], 'following_cues': [{'text': '好'}],
                            'summary': 'short line', 'reason': 'borderline',
                        },
                    ],
                    'seam_acoustic_summary': {'total_joins': 2, 'hot_energy_seams': []},
                }

            committed_apps = []

            def _fake_reconcile(cp, rd, *, new_approved, **kw):
                calls['reconcile'] += 1
                committed_apps.append(new_approved)
                write(rd / 'evidence' / 'approved-boundaries.json', new_approved)
                # Mutate edit.json to simulate rebuilt 02
                write(edit_p, {
                    'frames': 1260,
                    'deleted': [[200, 480], [500, 700], [720, 980]],
                    'retained': [[0, 200, 0, 1], [480, 500, 200, 1], [700, 720, 220, 1], [980, 2000, 240, 1]],
                    'joins': [200, 220, 240],
                })
                return {'status': 'awaiting_fresh_stage3_verification'}

            with patch('stage3_gate.extract_pcm_and_rms', return_value=(pcm, rms, fps, 2000)):
                # Run 1: auto-recuts the 2 multi-source spans, preserves obs-w00 & retained_events,
                # then blocks cleanly on unsigned g-border!
                with self.assertRaises(s3g.Stage3GateBlockedError) as cm:
                    s3g.run_stage3_gate(
                        course_p, run_dir, mode='enforce', max_rounds=2,
                        shadow_runner=_fake_shadow, reconcile_runner=_fake_reconcile,
                    )
                self.assertEqual(cm.exception.status, 'blocked_human_review')
                self.assertEqual(calls['reconcile'], 1)
                # Multi-source cut-crossing gap produced 2 local 01 cuts AND preserved obs-w00 + retained_events!
                self.assertEqual(len(committed_apps[0]['cuts']), 2)
                self.assertEqual(len(committed_apps[0]['retained_events']), 1)
                self.assertEqual(sha(obs_w00), obs_w00_sha)
                self.assertTrue((run_dir / 'evidence' / 'human-boundary-review.md').is_file())
                self.assertTrue((run_dir / 'evidence' / 'stage3-protected-ranges.json').is_file())

                # Now operator signs off g-border='keep' -> gate MUST verify and PASS without re-committing!
                write(run_dir / 'evidence' / 'human-boundary-signoff.json', {
                    'decisions': [{'candidate_id': 'g-border', 'edit_sha256': sha(edit_p), 'decision': 'keep', 'note': 'ok'}],
                })
                res = s3g.run_stage3_gate(
                    course_p, run_dir, mode='enforce', max_rounds=2,
                    shadow_runner=_fake_shadow, reconcile_runner=_fake_reconcile,
                )
                self.assertEqual(res['status'], 'verified_pass')
                self.assertEqual(calls['reconcile'], 1)  # did NOT double-commit!

    def test_03_post_stage4_marker_projection_verifier_catches_missing_and_drifted_cyan(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            edit_p = run_dir / 'edit.json'
            write(edit_p, {'frames': 1000, 'deleted': [[0, 100]], 'retained': [[100, 1100, 0, 1]]})
            edit_sha = sha(edit_p)
            s3g.write_protected_ranges_registry(run_dir, edit_sha, [
                {'candidate_id': 'tib-1', 'protected_kind': 'tibetan_recitation', 'source_spans_01': [[300, 500]]},  # -> 02 [200, 400)
            ])
            (run_dir / 'reviews').mkdir(parents=True, exist_ok=True)
            # 1) Exact projection -> PASS
            write(run_dir / 'reviews' / 'anchors.json', {
                'anchors': [{'frame': 200, 'duration': 200, 'color': 'Cyan', 'name': '藏文念诵（不配音·保留原声）'}],
            })
            ok = s3g.verify_stage4_marker_projection(run_dir, fps=50.0)
            self.assertTrue(ok['ok'])
            self.assertEqual(ok['checked_protected_ranges'], 1)

            # 2) Drifted >0.5s (starts at 240 -> 0.8s missing head!) -> FAIL (NO 85% weak loophole!)
            write(run_dir / 'reviews' / 'anchors.json', {
                'anchors': [{'frame': 240, 'duration': 160, 'color': 'Cyan', 'name': '藏文念诵（不配音·保留原声）'}],
            })
            bad_drift = s3g.verify_stage4_marker_projection(run_dir, fps=50.0)
            self.assertFalse(bad_drift['ok'])
            self.assertEqual(bad_drift['failures'][0]['reason'], 'cyan_marker_edge_drift_or_fragmented')

            # 3) Missing Cyan marker completely -> FAIL
            write(run_dir / 'reviews' / 'anchors.json', {'anchors': []})
            bad_miss = s3g.verify_stage4_marker_projection(run_dir, fps=50.0)
            self.assertFalse(bad_miss['ok'])
            self.assertEqual(bad_miss['failures'][0]['reason'], 'missing_cyan_marker')

    def test_04_editorial_rules_tibetan_primary_no_flood_and_captioned_mantra_kept(self):
        # 1) Tibetan-primary lecture (`lecturer_lang='bo'`): plain spoken Tibetan MUST NOT trigger flood!
        segs_bo = [
            {'start': 0, 'end': 200, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'Normal Tibetan dharma teaching'},
        ]
        self.assertEqual(ba.detect_protected_tibetan_and_mantra_events(segs_bo, [], 50.0, lecturer_lang='bo'), [])

        # 2) Chinese lecture merely mentioning "经文" in normal Chinese speech MUST NOT false-trigger!
        segs_zh_talk = [
            {'start': 0, 'end': 200, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': '讲师提到一部经文里的心咒含义'},
        ]
        self.assertEqual(ba.detect_protected_tibetan_and_mantra_events(segs_zh_talk, [], 50.0, lecturer_lang='zh'), [])

        # 3) Chinese lecture with uncaptioned Tibetan verse -> DETECTED!
        segs_zh_tib = [
            {'start': 0, 'end': 212, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'Nagarjuna verse in Tibetan'},
        ]
        ev_tib = ba.detect_protected_tibetan_and_mantra_events(segs_zh_tib, [], 50.0, lecturer_lang='zh')
        self.assertEqual(len(ev_tib), 1)
        self.assertEqual(ev_tib[0]['kind'], 'tibetan_recitation')

        # 4) Explicitly tagged captioned mantra carrying phonetic Chinese subtitle -> PRESERVED!
        segs_mantra = [
            {'start': 100, 'end': 300, 'speaker': 'lecturer', 'language': 'sa', 'content_type': 'mantra', 'repeat_interpretation': False, 'summary': 'Om Mani Padme Hum chanting'},
        ]
        cues = [{'id': '1', 'start': 100, 'end': 300, 'text': '嗡嘛呢呗美吽'}]
        ev_m = ba.detect_protected_tibetan_and_mantra_events(segs_mantra, cues, 50.0, lecturer_lang='zh')
        self.assertEqual(len(ev_m), 1)
        self.assertTrue(ev_m[0]['explicit_captioned_mantra'])

    def test_05_refine_left_edge_backward_speech_barrier_and_right_edge_onset_recompute(self):
        fps = 50.0
        # P0-7: Lecturer speaking loudly on [100, 175) (-18dB), brief mid-sentence valley at [70, 95],
        # interpreter starts immediately at raw_a=175 -> _refine_left_edge MUST NOT jump backward to [70, 95]!
        db = np.full(400, -50.0, dtype=np.float64)
        db[100:250] = -18.0
        valleys = [[70, 95], [260, 290]]
        rel_f, cut_a = ba._refine_left_edge(
            175, 250, 'repeat_interpretation',
            db=db, valleys=valleys, ctc_tokens=[], shot_cuts=[], cues=[], protected_spans=[],
            fps=fps, total_frames=400,
        )
        self.assertGreaterEqual(cut_a, 165, f'_refine_left_edge jumped backward across loud lecturer speech to {cut_a}!')

        # P0-9: spoken cue [220, 350] has loud speech at [220, 235) and [265, 350) with valley [240, 264];
        # blocking_heads pulls cut_b back from 265 to 220 -> next_onset_f MUST recompute to 220 (NOT stay stale 265)!
        db2 = np.full(400, -50.0, dtype=np.float64)
        db2[100:210] = -20.0
        db2[220:235] = -18.0  # loud speech right at cue start 220 (non-silent head -> blocks head overhang!)
        db2[265:350] = -18.0
        cues2 = [{'id': '1', 'start': 220, 'end': 350, 'text': '讲师说话'}]
        cut_b, next_on = ba._refine_right_edge(
            100, 260, 'repeat_interpretation',
            db=db2, valleys=[[240, 264]], ctc_tokens=[], shot_cuts=[], cues=cues2,
            protected_spans=[], voice_matches=[], next_retained_start=None,
            fps=fps, total_frames=400,
        )
        self.assertLessEqual(cut_b, 220)
        self.assertLessEqual(next_on, 225, f'Stale next_onset_f={next_on} was not recomputed after pull-back!')

    def test_06_chinese_master_rejects_overlong_and_mid_sentence_and_hard_crossing(self):
        # Codex Finding #4a: 91s single cue MUST NOT be blind-signed sentence_reviewed=True!
        cues_91s = [Cue(id='1', start=0, end=91000, lines=['一条超长 91 秒字幕'])]
        mg1 = bt.build_chinese_master_groups(cues_91s, {'1': 'lecturer'}, [], [], max_duration_ms=90000)
        self.assertEqual(len(mg1), 1)
        self.assertFalse(mg1[0]['sentence_reviewed'])
        self.assertTrue(any('block_exceeds_max_duration' in x for x in mg1[0]['review_issues']))

        # 3x 40s cues where ONLY last cue is in sentence_end_ids -> greedy fallback splits at cue 2 (mid-sentence!)
        # Block 1 MUST have sentence_reviewed=False + 'block_ends_mid_sentence'!
        cues_3x40 = [
            Cue(id='1', start=0, end=40000, lines=['前半句一']),
            Cue(id='2', start=40000, end=80000, lines=['前半句二']),
            Cue(id='3', start=80000, end=120000, lines=['完整句尾。']),
        ]
        mg2 = bt.build_chinese_master_groups(
            cues_3x40, {'1': 'lecturer', '2': 'lecturer', '3': 'lecturer'},
            [], [], sentence_end_ids={'3'}, max_duration_ms=90000,
        )
        self.assertEqual(len(mg2), 2)
        self.assertFalse(mg2[0]['sentence_reviewed'])
        self.assertIn('block_ends_mid_sentence', mg2[0]['review_issues'])
        self.assertTrue(mg2[1]['sentence_reviewed'])

    def test_07_shared_base_per_channel_catches_lr_swap_antiphase_and_empty_probes(self):
        sr = 48000
        n = sr * 2  # 2 seconds
        t = np.arange(n, dtype=np.float64) / sr
        left_sig = (0.3 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        right_sig = (0.3 * np.sin(2.0 * np.pi * 880.0 * t)).astype(np.float32)
        ref_stereo = np.stack([left_sig, right_sig], axis=1)
        ops = [{'kind': 'source', 'local_frames': [0, 100], 'out_frames': 100}]
        rate = Fraction(50)

        with TemporaryDirectory() as tmp:
            wav_p = Path(tmp) / 'stage_a.wav'
            hsb._write_f32_wav(wav_p, ref_stereo, sr)

            # 1) Exact match -> PASS with both L and R pearson_r >= 0.999
            with patch('headless_shared_base._decode_audio_slice', side_effect=lambda _p, s, d, _sr: ref_stereo[int(s * sr):int((s + d) * sr)]):
                res, min_r = hsb.verify_voiced_audio_correlation(wav_p, Path(tmp) / 'ok.mov', ops, rate, sr)
                self.assertEqual(len(res), 1)
                self.assertGreaterEqual(min_r, 0.999)
                self.assertGreaterEqual(res[0]['pearson_r_left'], 0.999)
                self.assertGreaterEqual(res[0]['pearson_r_right'], 0.999)

            # 2) L/R channel swap -> MUST FAIL (mono mean would have falsely passed with r=1.0!)
            swapped = np.stack([right_sig, left_sig], axis=1)
            with patch('headless_shared_base._decode_audio_slice', side_effect=lambda _p, s, d, _sr: swapped[int(s * sr):int((s + d) * sr)]):
                with self.assertRaisesRegex(ValueError, '逐声道'):
                    hsb.verify_voiced_audio_correlation(wav_p, Path(tmp) / 'swap.mov', ops, rate, sr)

            # 3) Anti-phase signal (R = -L, mono mean == 0!) with corrupted output -> MUST NOT skip and MUST FAIL!
            anti = np.stack([left_sig, -left_sig], axis=1)
            wav_anti = Path(tmp) / 'anti.wav'
            hsb._write_f32_wav(wav_anti, anti, sr)
            wrong_anti = np.stack([left_sig, left_sig], axis=1)  # right channel polarity inverted!
            with patch('headless_shared_base._decode_audio_slice', side_effect=lambda _p, s, d, _sr: wrong_anti[int(s * sr):int((s + d) * sr)]):
                with self.assertRaisesRegex(ValueError, '逐声道'):
                    hsb.verify_voiced_audio_correlation(wav_anti, Path(tmp) / 'anti.mov', ops, rate, sr)

    def test_08_stage4_layer2_empty_rejection_and_delivery_master_group_validation(self):
        # 1) P1-3: Stage 4 Layer-2 verify_event returning [] MUST suppress Layer-1 browse false positive!
        with TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            anc_dir = run / 'evidence' / 'anchors'
            anc_dir.mkdir(parents=True)
            img1 = anc_dir / 's1.png'; img1.write_bytes(b'PNG1')
            img2 = anc_dir / 'v1.png'; img2.write_bytes(b'PNG2')
            write(run / 'edit.json', {'frames': 500, 'deleted': [], 'retained': [[0, 500, 0, 1]], 'confirmed_interpretation_ranges': []})
            write(run / 'scenes.json', {'shots': []})
            write(anc_dir / 'visual-browse-plan.json', {
                'baseline_fingerprint': 'fp1', 'edit_sha256': sha(run / 'edit.json'), 'fps': '50',
                'sheets': [{'sheet_id': 'sh0', 'output_frames': [0, 500], 'path': str(img1)}],
            })
            write(anc_dir / 'event-verify-plan.json', {
                'baseline_fingerprint': 'fp1', 'edit_sha256': sha(run / 'edit.json'),
                'candidates': [{'event_candidate_id': 'ev0', 'path': str(img2), 'verify_window': [100, 200], 'sampled_output_frames': [120, 150, 180], 'hints': ['display']}],
            })
            def _fake_batch(tasks, cfg, max_workers=1):
                out = []
                for t in tasks:
                    kind = (t.get('meta') or {}).get('kind')
                    if kind == 'browse_sheet':
                        # Layer 1 hallucinates a display event at frame 150
                        res = {'event_anchors': [{'frame': 150, 'kind': 'display', 'name': 'fake', 'reason': 'l1 guess'}]}
                    else:
                        # Layer 2 rejects it cleanly by returning empty list []
                        res = {'event_anchors': []}
                    out.append({'meta': t['meta'], 'media_files': [{'path': t['media_paths'][0], 'sha256': sha(Path(t['media_paths'][0]))}], 'result': res, 'output_path': t['output_path'], 'cache_hit': False, 'wall_seconds': 0.01, 'usage': {}})
                return out
            with patch('api_batch_runner.run_api_batch', side_effect=_fake_batch), \
                 patch('api_batch_runner.load_provider_config', return_value={'provider': 'gemini', 'model': 'gemini-3.8-flash'}):
                abr.cmd_stage4(Namespace(run=str(run), prepare_only=False, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
            vis_obs = json.loads((anc_dir / 'obs-anchors-visual.json').read_text(encoding='utf-8'))
            self.assertEqual(vis_obs['result']['event_anchors'], [])

        # 2) Verify P0-13 + P1-4 + delivery_plan ST1 validation hooks are present
        dc_src = (SCRIPTS / 'deterministic_compiler.py').read_text(encoding='utf-8')
        self.assertIn('NEVER let a point marker', dc_src)
        self.assertIn('covering_obs_p', dc_src)
        dp_src = (SCRIPTS / 'delivery_plan.py').read_text(encoding='utf-8')
        self.assertIn('中文主块 ST1 起帧向量与当前中文源字幕不一致', dp_src)
        self.assertIn('拒绝自动放行', dp_src)


if __name__ == '__main__':
    unittest.main()
