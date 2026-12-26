#!/usr/bin/env python3
"""Unit & contract regression tests for Step 2: Independent Stage 3 Shadow Mode."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

import numpy as np

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from course_plan import sha
from course_workflow import write
import joins_evidence as je
from obs_contracts import ContractViolationError
import stage3_shadow as s3s


class Stage3ShadowTests(unittest.TestCase):
    def test_01_write_wav_from_spans_checked_refuses_empty_or_oob_silence_fabrication(self):
        fps = 50.0
        # 4 seconds of PCM = 64000 samples (200 frames at 50fps)
        # First 100f = +0.5 amplitude, next 50f (deleted!) = -0.9, last 50f = +0.25
        spf = int(16000 / fps)  # 320 samples/frame
        pcm = np.concatenate([
            np.full(100 * spf, 0.5, dtype=np.float32),
            np.full(50 * spf, -0.9, dtype=np.float32),
            np.full(50 * spf, 0.25, dtype=np.float32),
        ])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Empty spans -> ValueError (never fabricates 1600 zeros!)
            with self.assertRaisesRegex(ValueError, 'empty'):
                je.write_wav_from_spans_checked(pcm, fps, [], root / 'empty.wav')
            # 2) Out-of-bounds span -> ValueError
            with self.assertRaisesRegex(ValueError, 'beyond PCM length'):
                je.write_wav_from_spans_checked(pcm, fps, [[250, 300]], root / 'oob.wav')
            # 3) Truncation > 2.5 frames past EOF -> ValueError
            with self.assertRaisesRegex(ValueError, 'truncation'):
                je.write_wav_from_spans_checked(pcm, fps, [[180, 210]], root / 'trunc.wav')
            # 4) Valid multi-span stitch skips deleted [100, 150) completely!
            meta = je.write_wav_from_spans_checked(pcm, fps, [[50, 100], [150, 200]], root / 'ok.wav')
            self.assertEqual(meta['samples'], 100 * spf)
            self.assertEqual(meta['duration_s'], 2.0)
            self.assertEqual(meta['source_spans_01'], [[50, 100], [150, 200]])
            with wave.open(meta['wav_path'], 'rb') as wf:
                raw = np.frombuffer(wf.readframes(wf.getnframes()), dtype='<i2')
            # Zero samples from deleted [-0.9] region may appear in stitched 02 WAV!
            self.assertGreater(float(np.min(raw)), 0.0)

    def test_02_reconstruct_02_gaps_ignores_reused_and_atomize_fragments(self):
        fps = 50.0
        # 01 total = 1000f; deleted [200, 400) -> 02 total = 800f
        edit = {
            'frames': 800,
            'deleted': [[200, 400]],
            'retained': [[0, 200, 0, 1], [400, 1000, 200, 1]],
            'joins': [200],
        }
        # Subtitles cover [0, 100) and [392, 650) -> full un-subtitled gaps:
        #   gap 0: [100, 392) = 5.84s crossing join at 200!
        #   gap 1: [650, 800) = 3.00s outro!
        cues_02 = [
            {'id': '1', 'start': 0, 'end': 100, 'text': '观众提问结束'},
            {'id': '2', 'start': 392, 'end': 650, 'text': '主讲开始回答'},
        ]
        db_01 = np.full(1000, -52.0, dtype=np.float64)
        db_01[110:195] = -20.0  # voiced before join
        db_01[405:560] = -18.0  # voiced after join
        db_01[900:980] = -22.0  # voiced outro

        # Old Stage 3 chopped [100, 392) into 4 fragments and marked ALL 4 as reused!
        old_res = {
            'candidates': [],
            'reused': [
                {'id': 'f1', 'timeline_frames': [100, 175]},
                {'id': 'f2', 'timeline_frames': [175, 250]},
                {'id': 'f3', 'timeline_frames': [250, 325]},
                {'id': 'f4', 'timeline_frames': [325, 392]},
            ],
        }
        inv = s3s.reconstruct_02_gaps(
            edit=edit, cues_02=cues_02, total_02=800, fps=fps, db_01=db_01,
            old_residual_doc=old_res,
        )
        self.assertEqual(inv['raw_gap_count'], 2)
        self.assertEqual(len(inv['audited_candidates']), 2)
        g0 = inv['audited_candidates'][0]
        self.assertEqual(g0['timeline_frames_02'], [100, 392])
        self.assertAlmostEqual(g0['duration_s'], 5.84, places=2)
        self.assertEqual(g0['source_spans_01'], [[100, 200], [400, 592]])
        self.assertTrue(g0['crosses_join'])
        self.assertEqual(g0['old_stage3_comparison']['status'], 'fully_reused_bypassed')
        g1 = inv['audited_candidates'][1]
        self.assertEqual(g1['timeline_frames_02'], [650, 800])
        self.assertTrue(g1['is_outro'])
        self.assertEqual(g1['old_stage3_comparison']['status'], 'untracked_by_old_stage3')

    def test_03_pack_shadow_audit_chunks_stitches_02_wav_exact_rel_s_and_splits_overlong(self):
        fps = 50.0
        spf = int(16000 / fps)
        # 01 total = 4000f (80s), deleted [500, 700), retained [0, 500) + [700, 4000) -> 02 = 3800f (76s)
        pcm = np.full(4000 * spf, 0.2, dtype=np.float32)
        pcm[500 * spf:700 * spf] = -0.95  # deleted region signature
        edit = {
            'frames': 3800,
            'deleted': [[500, 700]],
            'retained': [[0, 500, 0, 1], [700, 4000, 500, 1]],
            'joins': [500],
        }
        cues_02 = [
            {'id': '1', 'start': 0, 'end': 400, 'text': '前句'},
            {'id': '2', 'start': 700, 'end': 1000, 'text': '中句'},
        ]
        # Candidate 1 crosses join [400, 700) (6s); Candidate 2 is an overlong 56s gap [1000, 3800) -> must split!
        cands = [
            {
                'candidate_id': 'g0', 'gap_index': 0, 'timeline_frames_02': [400, 700],
                'duration_frames': 300, 'duration_s': 6.0, 'source_spans_01': [[400, 500], [700, 900]],
                'voiced_s': 5.0, 'voiced_ratio': 0.83, 'peak_db': -18.0, 'p90_db': -20.0,
                'crosses_join': True, 'near_join': True, 'is_opening': False, 'is_outro': False,
                'campplus_priority': {'available': False}, 'old_stage3_comparison': {'status': 'fully_reused_bypassed'},
                'selection_reasons': ['audible_full_gap'], 'preceding_cues': [], 'following_cues': [],
            },
            {
                'candidate_id': 'g1', 'gap_index': 1, 'timeline_frames_02': [1000, 3800],
                'duration_frames': 2800, 'duration_s': 56.0, 'source_spans_01': [[1200, 4000]],
                'voiced_s': 50.0, 'voiced_ratio': 0.89, 'peak_db': -16.0, 'p90_db': -18.0,
                'crosses_join': False, 'near_join': False, 'is_opening': False, 'is_outro': True,
                'campplus_priority': {'available': False}, 'old_stage3_comparison': {'status': 'untracked_by_old_stage3'},
                'selection_reasons': ['audible_full_gap'], 'preceding_cues': [], 'following_cues': [],
            },
        ]
        with TemporaryDirectory() as tmp:
            chunks = s3s.pack_shadow_audit_chunks(
                course={'source': {'path': '', 'rate': '50', 'frames': 4000}},
                edit=edit, cues_02=cues_02, candidates=cands, total_02=3800, fps=fps, pcm=pcm,
                out_dir=Path(tmp), pad_s=3.0, max_chunk_s=45.0, render_strips=False,
            )
            # g0 in chunk 0; g1 split into g1#p0 and g1#p1 -> total 3 chunks, every chunk <= 45s + 2*pad
            self.assertEqual(len(chunks), 3)
            ch0 = chunks[0]
            self.assertEqual(ch0['candidates'][0]['rel_s'], [3.0, 9.0])
            self.assertEqual(ch0['duration_s'], 12.0)
            self.assertEqual(ch0['wav_samples'], int(12.0 * 16000))
            # Verify deleted PCM (-0.95) is NOT inside chunk 0 WAV
            with wave.open(ch0['wav_path'], 'rb') as wf:
                arr = np.frombuffer(wf.readframes(wf.getnframes()), dtype='<i2')
            self.assertGreater(float(np.min(arr)), 0.0)
            # Split parts preserve parent_candidate_id
            part_ids = [c['candidate_id'] for ch in chunks[1:] for c in ch['candidates']]
            self.assertEqual(part_ids, ['g1#p0', 'g1#p1'])

    def test_04_validate_shadow_chunk_result_enforces_completeness_and_5way_contract(self):
        good = {
            'items': [
                {
                    'candidate_id': 'c1', 'category': 'repeat_interpretation',
                    'audio_observed': True, 'boundary_clear': True, 'protected_kind': None,
                    'speaker': 'interpreter', 'language': 'en', 'repeats_prior_or_next': 'audience',
                    'overlaps_with_retained_speech': False, 'audible_speech_rel_s': [3.0, 12.0],
                    'action_rel_s': [3.0, 12.0], 'verbatim_transcript': 'So her question is...',
                    'summary': 'Interpreter translates audience Q',
                    'reason': 'Uncaptioned English repeat of Chinese audience question',
                },
                {
                    'candidate_id': 'c2', 'category': 'protected_non_dub_audio',
                    'audio_observed': True, 'boundary_clear': True, 'protected_kind': 'tibetan_recitation',
                    'speaker': 'lecturer', 'language': 'bo', 'repeats_prior_or_next': 'none',
                    'overlaps_with_retained_speech': False, 'audible_speech_rel_s': [15.0, 19.2],
                    'action_rel_s': [15.0, 19.2], 'verbatim_transcript': '',
                    'summary': 'Tibetan verse', 'reason': 'Sacred recitation',
                },
            ],
        }
        res = s3s.validate_shadow_chunk_result(good, ['c1', 'c2'])
        self.assertEqual(len(res['items']), 2)

        # Missing candidate_id -> ContractViolationError
        with self.assertRaisesRegex(ContractViolationError, 'missed required'):
            s3s.validate_shadow_chunk_result({'items': [good['items'][0]]}, ['c1', 'c2'])
        # Invalid category -> ContractViolationError
        bad_cat = dict(good['items'][0], category='delete_it')
        with self.assertRaisesRegex(ContractViolationError, 'invalid category'):
            s3s.validate_shadow_chunk_result({'items': [bad_cat]}, ['c1'])
        # repeat_interpretation without repeats_prior_or_next -> ContractViolationError
        bad_rep = dict(good['items'][0], repeats_prior_or_next='none')
        with self.assertRaisesRegex(ContractViolationError, 'repeats_prior_or_next'):
            s3s.validate_shadow_chunk_result({'items': [bad_rep]}, ['c1'])
        # protected_non_dub_audio without protected_kind -> ContractViolationError
        bad_pk = dict(good['items'][1], protected_kind=None)
        with self.assertRaisesRegex(ContractViolationError, 'protected_kind'):
            s3s.validate_shadow_chunk_result({'items': [bad_pk]}, ['c2'])
        # audio_observed=False on non-evidence_missing -> ContractViolationError
        bad_aud = dict(good['items'][0], audio_observed=False)
        with self.assertRaisesRegex(ContractViolationError, 'audio_observed'):
            s3s.validate_shadow_chunk_result({'items': [bad_aud]}, ['c1'])
        # repeat_interpretation without verbatim_transcript -> ContractViolationError
        bad_vt = dict(good['items'][0], verbatim_transcript='')
        with self.assertRaisesRegex(ContractViolationError, 'verbatim_transcript'):
            s3s.validate_shadow_chunk_result({'items': [bad_vt]}, ['c1'])

    def test_05_run_stage3_shadow_strictly_read_only_and_scores_golden_fixture(self):
        fps = 50.0
        spf = int(16000 / fps)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course_p = root / 'course.json'
            run_dir = root / 'run'
            run_dir.mkdir()
            write(course_p, {
                'source': {'path': str(root / 'missing.mp4'), 'rate': '50', 'frames': 1000},
                'source_languages': {'lecturer': 'zh', 'interpreter': 'en', 'subtitle': 'zh'},
            })
            edit_p = run_dir / 'edit.json'
            sdk02_p = run_dir / '02.sdk.json'
            old_res_p = run_dir / 'residual-candidates.json'
            write(edit_p, {
                'frames': 1000, 'deleted': [], 'retained': [[0, 1000, 0, 1]], 'joins': [],
            })
            write(sdk02_p, {
                'fingerprint': 'fp-02', 'end': 1000,
                'settings': {'timelineFrameRate': '50'},
                'tracks': {'subtitle': [
                    {'start': 0, 'end': 100, 'name': '观众提问'},
                    {'start': 400, 'end': 550, 'name': '龙猛菩萨有一句叫做'},
                    {'start': 800, 'end': 1000, 'name': '轮回和涅槃'},
                ]},
            })
            write(old_res_p, {
                'candidates': [],
                'reused': [{'id': 'old', 'timeline_frames': [100, 400]}],
            })
            golden_p = root / 'golden.json'
            write(golden_p, {
                'ny_qa_samples': [
                    {'id': 'leak-1', 'source_frames_01': [100, 400], 'expected_action': 'delete_repeat_interpretation'},
                    {'id': 'tib-1', 'source_frames_01': [550, 800], 'expected_action': 'protect_non_dub_cyan_single_merged_span'},
                ],
            })
            edit_sha_before = sha(edit_p)
            sdk02_sha_before = sha(sdk02_p)
            old_res_sha_before = sha(old_res_p)

            pcm = np.full(1000 * spf, 0.15, dtype=np.float32)
            rms = np.full(1000, 0.15, dtype=np.float32)

            def _fake_batch(tasks, cfg, max_workers=1):
                recs = []
                for t in tasks:
                    cids = t['meta']['expected_cids']
                    items = []
                    for cid in cids:
                        if '100-400' in cid:
                            items.append({
                                'candidate_id': cid, 'category': 'repeat_interpretation',
                                'audio_observed': True, 'boundary_clear': True, 'protected_kind': None,
                                'speaker': 'interpreter', 'language': 'en', 'repeats_prior_or_next': 'audience',
                                'overlaps_with_retained_speech': False, 'verbatim_transcript': 'Her question is...',
                                'summary': 'en interp of audience Q', 'reason': 'repeat',
                            })
                        else:
                            items.append({
                                'candidate_id': cid, 'category': 'protected_non_dub_audio',
                                'audio_observed': True, 'boundary_clear': True, 'protected_kind': 'tibetan_recitation',
                                'speaker': 'lecturer', 'language': 'bo', 'repeats_prior_or_next': 'none',
                                'overlaps_with_retained_speech': False, 'summary': 'tibetan verse', 'reason': 'recitation',
                            })
                    validated = t['validator']({'items': items})
                    recs.append({
                        'task_id': t['task_id'], 'meta': t['meta'], 'result': validated,
                        'output_path': t['output_path'], 'cache_hit': False, 'wall_seconds': 0.1,
                        'usage': {'input_tokens': 1000, 'output_tokens': 200, 'thoughts_tokens': 50, 'cache_read_tokens': 0},
                    })
                return recs

            with patch('stage3_shadow.extract_pcm_and_rms', return_value=(pcm, rms, fps, 1000)), \
                 patch('stage3_shadow.load_provider_config', return_value={'model': 'gemini-3.8-flash', 'thinking_budget': 256}), \
                 patch('stage3_shadow.run_api_batch', side_effect=_fake_batch):
                prep = s3s.run_stage3_shadow(course_p, run_dir, prepare_only=True, render_strips=False)
                self.assertFalse(prep['mutated_production_files'])
                self.assertEqual(prep['gap_inventory']['audited_candidate_count'], 2)

                rep = s3s.run_stage3_shadow(course_p, run_dir, golden_path=golden_p, render_strips=False)

            # Production files MUST be 100% byte-identical and evidence/residual untouched!
            self.assertEqual(sha(edit_p), edit_sha_before)
            self.assertEqual(sha(sdk02_p), sdk02_sha_before)
            self.assertEqual(sha(old_res_p), old_res_sha_before)
            self.assertFalse((run_dir / 'evidence' / 'residual').exists())
            self.assertFalse(rep['mutated_production_files'])
            self.assertEqual(rep['category_counts']['repeat_interpretation'], 1)
            self.assertEqual(rep['category_counts']['protected_non_dub_audio'], 1)
            ge = rep['golden_evaluation']
            self.assertEqual(ge['leak_recall'], 1.0)
            self.assertEqual(ge['protected_recall'], 1.0)
            self.assertEqual(ge['false_delete_count'], 0)

    def test_06_seam_acoustic_telemetry_detects_hot_energy_seam(self):
        fps = 50.0
        edit = {
            'frames': 400,
            'retained': [[0, 200, 0, 1], [300, 400, 200, 1], [500, 600, 300, 1]],
            'joins': [200, 300],
        }
        db_01 = np.full(600, -50.0, dtype=np.float64)
        # Join 200 (199 -> 300): loud speech right across the cut -> hot_energy_seam_flag=True
        db_01[195:200] = -15.0
        db_01[300:306] = -14.0
        # Join 300 (399 -> 500): clean silence -> hot_energy_seam_flag=False
        tel = s3s.scan_seam_acoustics(edit, 400, fps, db_01)
        self.assertEqual(len(tel), 2)
        self.assertTrue(tel[0]['hot_energy_seam_flag'])
        self.assertFalse(tel[1]['hot_energy_seam_flag'])


if __name__ == '__main__':
    unittest.main()
