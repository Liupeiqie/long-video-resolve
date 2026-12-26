"""Unit tests for PLAN-r5 F13.2: zero-network `--prepare-only`, real producer contracts, multi-round stage3-recut replay, and strict 3-way manifest verification."""
from __future__ import annotations

from argparse import Namespace
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import api_batch_runner as abr
import boundary_adjudicator as ba
from course_plan import sha
from course_workflow import write
import deterministic_compiler as dc
from evidence_integrity import (
    ObservationIntegrityError,
    build_expected_from_native_followup_plans,
    verify_observation_media,
    verify_stage_observations_against_expected,
)


def _make_tiny_media(root: Path) -> Path:
    vid = root / 'tiny.mp4'
    subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-y',
         '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25',
         '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=16000',
         '-t', '6', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
         '-c:a', 'aac', '-ac', '2', str(vid)],
        check=True,
        timeout=60,
    )
    return vid


class ReplayThreeWayContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TemporaryDirectory()
        cls.base = Path(cls._tmp.name).resolve()
        cls.video = _make_tiny_media(cls.base)
        cls.sample_png = cls.base / 'sample.png'
        subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(cls.video), '-frames:v', '1', str(cls.sample_png)],
            check=True,
            timeout=30,
        )
        cls.sample_wav = cls.base / 'sample.wav'
        subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(cls.video), '-t', '1.0', '-vn', '-ac', '1', '-ar', '16000', str(cls.sample_wav)],
            check=True,
            timeout=30,
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _course_doc(self, root: Path) -> Path:
        cp = root / 'course.json'
        write(cp, {
            'root': str(root),
            'project': 'replay-contract-test',
            'course': '测试课',
            'content': '演讲',
            'resolution': [320, 180],
            'timelines': {'01': '01', '02': '02', '03': '03'},
            'source': {'path': str(self.video), 'rate': '25', 'frames': 150},
            'source_languages': {
                'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'test'},
                'interpreter': {'code': 'zh', 'confirmed': True, 'evidence': 'test'},
                'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'test'},
            },
        })
        return cp

    def test_negative_two_way_call_sets_verified_three_way_false_and_missing_or_tampered_fail(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            m1 = root / 'm1.wav'
            m1.write_bytes(self.sample_wav.read_bytes())
            obs = {'media_files': [{'path': str(m1), 'sha256': sha(m1)}]}

            # Negative 2: expected_media=None MUST return verified_three_way=False
            res = verify_observation_media(obs, None, context='two-way-check')
            self.assertEqual(len(res), 1)
            self.assertIs(res[0]['verified_three_way'], False)

            # Negative 4: tampered bytes on disk -> fail
            m1.write_bytes(b'tampered-bytes')
            with self.assertRaises(ObservationIntegrityError):
                verify_observation_media(obs, [{**obs['media_files'][0]}], context='tamper-check')

            # Negative 3: missing file on disk -> fail
            m1.unlink()
            with self.assertRaises(ObservationIntegrityError):
                verify_observation_media(obs, [{**obs['media_files'][0]}], context='missing-check')

    def test_positive_1_stage1_strips_plus_shot_representatives_and_zero_network(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            course_p = self._course_doc(root)
            run = root / 'run'
            perc = run / 'evidence' / 'perception'
            perc.mkdir(parents=True)

            strip_50 = perc / 'cut_50.png'
            rep_0 = run / 'rep_0.jpg'
            rep_1 = run / 'rep_1.jpg'
            for p in (strip_50, rep_0, rep_1):
                p.write_bytes(self.sample_png.read_bytes())

            scan_p = run / 'scan.json'
            write(scan_p, {
                'course_sha256': sha(course_p),
                'source': {'path': str(self.video), 'rate': '25', 'frames': 150},
                'candidates': [{'frame': 50, 'status': 'pending'}],
            })
            write(perc / 'stage1-cut-screen.json', {
                'scan_sha256': sha(scan_p),
                'required_review_frames': [50],
                'strips': [{'frame': 50, 'path': str(strip_50), 'sha256': sha(strip_50)}],
                'media_files': [{'path': str(strip_50), 'sha256': sha(strip_50)}],
            })
            write(run / 'scene-evidence.json', {
                'windows': [
                    {'source_frames': [0, 50], 'picture': [{'path': str(rep_0), 'sha256': sha(rep_0)}]},
                    {'source_frames': [50, 150], 'picture': [{'path': str(rep_1), 'sha256': sha(rep_1)}]},
                ],
            })

            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                prep = abr.cmd_stage1(Namespace(course=course_p, run=run, prepare_only=True, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
            self.assertTrue(prep['prepare_only'])
            man_p = Path(prep['expected_manifest'])
            self.assertTrue(man_p.is_file())

            # Stage valid scenes-obs.json containing BOTH strip_50 AND shot reps rep_0, rep_1!
            obs_p = perc / 'scenes-obs.json'
            write(obs_p, {
                'schema': 'scenes-obs-v2',
                'scan_sha256': sha(scan_p),
                'media_files': [
                    {'path': str(strip_50.resolve()), 'sha256': sha(strip_50)},
                    {'path': str(rep_0.resolve()), 'sha256': sha(rep_0)},
                    {'path': str(rep_1.resolve()), 'sha256': sha(rep_1)},
                ],
                'result': {
                    'cut_decisions': [{'frame': 50, 'action': 'keep', 'reason': 'real camera cut'}],
                    'shots': [
                        {'index': 0, 'class': 'lecturer', 'evidence': 'speaker at podium'},
                        {'index': 1, 'class': 'audience', 'evidence': 'audience seated'},
                    ],
                },
            })
            audit_p = run / 'replay-three-way-audit.json'
            audit = verify_stage_observations_against_expected(man_p, audit_log_path=audit_p)
            self.assertEqual(audit['observations_verified'], 1)
            self.assertEqual(audit['media_files_verified_three_way'], 3)
            self.assertEqual(audit['two_way_degraded_count'], 0)

            # Negative: extra unmanifested image on disk added to scenes-obs.json MUST be rejected!
            extra_img = root / 'extra.png'
            extra_img.write_bytes(self.sample_png.read_bytes())
            bad_doc = json.loads(obs_p.read_text())
            bad_doc['media_files'].append({'path': str(extra_img.resolve()), 'sha256': sha(extra_img)})
            write(obs_p, bad_doc)
            with self.assertRaisesRegex(ObservationIntegrityError, 'unexpected unmanifested media'):
                verify_stage_observations_against_expected(man_p)

    def test_positive_2_local_onset_followup_and_negative_cross_contract_mismatch(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            course_p = self._course_doc(root)
            run = root / 'run'
            ev = run / 'evidence'
            (ev / 'onset-review' / 'media').mkdir(parents=True)
            write(ev / 'pending-reviews.json', {
                'baseline_fingerprint': 'fp-01',
                'items': [{
                    'kind': 'onset_unresolved',
                    'priority': 'P0',
                    'cut_id': 'cut-1',
                    'boundary_frame': 75,
                    'source_frames': [50, 75],
                    'reason': 'check onset',
                }],
            })

            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                prep = abr.cmd_stage2_followups(Namespace(course=course_p, run=run, prepare_only=True, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
            man_p = Path(prep['expected_manifest'])
            api_wav = ev / 'onset-review' / 'onset-f000075.wav'
            self.assertTrue(api_wav.is_file())

            obs_p = ev / 'onset-review' / 'obs-onset-f000075.json'
            write(obs_p, {
                'media_files': [{'path': str(api_wav.resolve()), 'sha256': sha(api_wav)}],
                'result': {
                    'audio_observed': True, 'onset_verified': True,
                    'cut_id': 'cut-1', 'boundary_frame': 75, 'onset_frame': 75,
                    'audible_speech_ranges': [[75, 100]], 'reason': 'speech starts cleanly at 75',
                },
            })
            audit = verify_stage_observations_against_expected(man_p)
            self.assertEqual(audit['observations_verified'], 1)
            loaded = ba._load_verified_local_obs(run, 'onset-review', 'obs-onset-*.json')
            self.assertEqual(len(loaded), 1)

            # Negative 1: Native onset-plan.json expects onset_000_75.wav (both exist on disk with valid disk hashes!),
            # MUST reject obs-onset-f000075.json / mismatched manifest!
            native_wav = ev / 'onset-review' / 'media' / 'onset_000_75.wav'
            native_wav.write_bytes(self.sample_wav.read_bytes())
            write(ev / 'onset-review' / 'onset-plan.json', {
                'schema': 'onset-plan-v1',
                'tasks': [{
                    'task_id': 'onset-f000075',
                    'cut_id': 'cut-1',
                    'boundary_frame': 75,
                    'wav_path': str(native_wav.resolve()),
                    'wav_sha256': sha(native_wav),
                }],
            })
            native_man_p = build_expected_from_native_followup_plans(run)
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(native_man_p)
            # Consumer _load_verified_local_obs also rejects because latest native replay-expected disagrees with obs!
            with self.assertRaises(ObservationIntegrityError):
                ba._load_verified_local_obs(run, 'onset-review', 'obs-onset-*.json')

    def test_positive_3_and_4_stage3_shared_media_and_multi_round_recut_replay_plus_all_7_zero_network(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            course_p = self._course_doc(root)
            run = root / 'run'
            perc = run / 'evidence' / 'perception'
            res_dir = run / 'evidence' / 'residual'
            anc_dir = run / 'evidence' / 'anchors'
            jr_dir = run / 'evidence' / 'join-review'
            for d in (perc, res_dir, anc_dir, jr_dir):
                d.mkdir(parents=True, exist_ok=True)

            w_wav = perc / 'w000.wav'
            w_png = perc / 'w000.png'
            w_wav.write_bytes(self.sample_wav.read_bytes())
            w_png.write_bytes(self.sample_png.read_bytes())

            write(run / '01.sdk.json', {'fingerprint': 'fp-01-base'})
            edit_p = run / 'edit.json'
            write(edit_p, {'deleted': [[0, 25]], 'retained': [[25, 150, 0, 1]], 'frames': 125})
            edit_sha_r0 = sha(edit_p)

            write(perc / 'plan.json', {
                'baseline_fingerprint': 'fp-01-base',
                'scenes_sha256': 'scenes-sha',
                'fps': '25',
                'total_frames': 150,
                'windows': [{
                    'window_id': 'w000',
                    'source_frames': [0, 150],
                    'core_frames': [0, 150],
                    'duration_s': 6.0,
                    'core_rel_s': [0.0, 6.0],
                    'wav_path': str(w_wav.resolve()),
                    'wav_sha256': sha(w_wav),
                    'strip_path': str(w_png.resolve()),
                    'strip_sha256': sha(w_png),
                    'cues': [],
                }],
            })

            # Stage 2 prepare-only (zero network) + stage Round 0 obs-w000.json
            audit_p = run / 'replay-three-way-audit.json'
            ns_base = dict(course=course_p, run=run, prepare_only=True, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1)
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                s2_prep = abr.cmd_stage2(Namespace(**ns_base))
            obs_w000 = perc / 'obs-w000.json'
            write(obs_w000, {
                'media_files': [
                    {'path': str(w_wav.resolve()), 'sha256': sha(w_wav)},
                    {'path': str(w_png.resolve()), 'sha256': sha(w_png)},
                ],
                'result': {'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': [{'start_s': 0.0, 'end_s': 6.0, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'r0'}], 'events': [], 'dialogue_transitions': [], 'uncertainties': []},
            })
            verify_stage_observations_against_expected(s2_prep['expected_manifest'], audit_log_path=audit_p)

            # Positive 3: Stage 3 shared WAV across TWO candidates (c1 & c2)!
            shared_res_wav = res_dir / 'shared_win.wav'
            shared_res_wav.write_bytes(self.sample_wav.read_bytes())
            write(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cand-fp-r0',
                'candidates': [
                    {'id': 'cand-1', 'source_frames': [30, 55], 'timeline_frames': [5, 30], 'reasons': ['gap']},
                    {'id': 'cand-2', 'source_frames': [60, 85], 'timeline_frames': [35, 60], 'reasons': ['gap']},
                ],
            })
            write(run / 'residual-evidence-windows.json', {
                'windows': [{
                    'candidate_ids': ['cand-1', 'cand-2'],
                    'source_frames': [25, 95],
                    'wav_path': str(shared_res_wav.resolve()),
                }],
            })
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                s3_r0_prep = abr.cmd_stage3(Namespace(**ns_base))

            # Round 0 obs-res-cand-1 flags residual_interpretation=True -> triggers stage3-recut!
            for cid, leak in (('cand-1', True), ('cand-2', False)):
                write(res_dir / f'obs-res-{cid}.json', {
                    'media_files': [{'path': str(shared_res_wav.resolve()), 'sha256': sha(shared_res_wav)}],
                    'result': {
                        'candidate_id': cid, 'audio_observed': True, 'picture_observed': True,
                        'residual_interpretation': leak, 'boundary_clear': not leak,
                        'decision': 'review' if leak else 'keep', 'exception_type': None,
                        'issues': ['leak'] if leak else [], 'reason': 'r0 check',
                        'source_frames': [30, 55] if cid == 'cand-1' else [60, 85],
                        'timeline_frames': [5, 30] if cid == 'cand-1' else [35, 60],
                        'baseline_fingerprint': 'fp-01-base',
                        'candidate_fingerprint': 'cand-fp-r0',
                        'edit_sha256': edit_sha_r0,
                    },
                })
            verify_stage_observations_against_expected(s3_r0_prep['expected_manifest'], audit_log_path=audit_p)

            # Orphan obs-res-extra.json in res_dir MUST fail 1:1 check before we remove it!
            orphan_p = res_dir / 'obs-res-orphan.json'
            write(orphan_p, {'media_files': [{'path': str(shared_res_wav.resolve()), 'sha256': sha(shared_res_wav)}], 'result': {'candidate_id': 'orphan'}})
            with self.assertRaisesRegex(ObservationIntegrityError, 'orphan observation'):
                verify_stage_observations_against_expected(s3_r0_prep['expected_manifest'])
            orphan_p.unlink()

            # Positive 4: stage3-recut --prepare-only (zero network!) backs up pre-recut obs-w000.json,
            # writes stage3-recut-r01.json & stage3-recut-pending.json, and is idempotent without deleting
            # active obs-res-* or consuming a round in stage3-recut-history.json prematurely!
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                recut_prep = abr.cmd_stage3_recut(Namespace(**ns_base))
                recut_prep_retry = abr.cmd_stage3_recut(Namespace(**ns_base))
            self.assertTrue(recut_prep['recut_needed'])
            self.assertTrue(recut_prep_retry['recut_needed'])
            self.assertEqual(recut_prep['round'], 1)
            self.assertEqual(recut_prep_retry['round'], 1)
            self.assertTrue((res_dir / 'archive/round-01/pre-recut-obs/obs-w000.json').is_file())
            self.assertTrue((res_dir / 'obs-res-cand-1.json').is_file())
            self.assertTrue((run / 'evidence/stage3-recut-pending.json').is_file())
            self.assertFalse((run / 'evidence/stage3-recut-history.json').exists())
            # Clean up prior-round obs-res-* before staging round 1 residual verification
            (res_dir / 'obs-res-cand-1.json').unlink()

            # Stage Round 1 updated obs-w000.json and verify against stage3-recut-r01.json!
            write(obs_w000, {
                'media_files': [
                    {'path': str(w_wav.resolve()), 'sha256': sha(w_wav)},
                    {'path': str(w_png.resolve()), 'sha256': sha(w_png)},
                ],
                'result': {'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': [{'start_s': 1.2, 'end_s': 2.2, 'speaker': 'interpreter', 'language': 'zh', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'overlaps_with_retained': False, 'summary': 'r1 fixed'}], 'events': [], 'dialogue_transitions': [], 'uncertainties': []},
            })
            verify_stage_observations_against_expected(recut_prep['expected_manifest'], audit_log_path=audit_p)

            # Simulate post-recut updated edit.json + new candidate_fingerprint (`cand-fp-r1`)
            write(edit_p, {'deleted': [[0, 25], [30, 55]], 'retained': [[25, 30, 0, 1], [55, 150, 5, 1]], 'frames': 100})
            edit_sha_r1 = sha(edit_p)
            write(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cand-fp-r1',
                'candidates': [{'id': 'cand-2', 'source_frames': [60, 85], 'timeline_frames': [10, 35], 'reasons': ['gap']}],
            })
            write(run / 'residual-evidence-windows.json', {
                'windows': [{'candidate_ids': ['cand-2'], 'source_frames': [55, 95], 'wav_path': str(shared_res_wav.resolve())}],
            })
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                s3_r1_prep = abr.cmd_stage3(Namespace(**{**ns_base, 'round': 1}))
            write(res_dir / 'obs-res-cand-2.json', {
                'media_files': [{'path': str(shared_res_wav.resolve()), 'sha256': sha(shared_res_wav)}],
                'result': {
                    'candidate_id': 'cand-2', 'audio_observed': True, 'picture_observed': True,
                    'residual_interpretation': False, 'boundary_clear': True,
                    'decision': 'keep', 'exception_type': None, 'issues': [], 'reason': 'clean in r1',
                    'source_frames': [60, 85], 'timeline_frames': [10, 35],
                    'baseline_fingerprint': 'fp-01-base',
                    'candidate_fingerprint': 'cand-fp-r1',
                    'edit_sha256': edit_sha_r1,
                },
            })
            verify_stage_observations_against_expected(s3_r1_prep['expected_manifest'], audit_log_path=audit_p)
            loaded_r1 = dc._load_residual_observations(run, 'fp-01-base', json.loads((run / 'residual-candidates.json').read_text()))
            self.assertIn('cand-2', loaded_r1)

            # Also verify stage4 --prepare-only and stage6 --prepare-only with zero network!
            sheet_png = anc_dir / 'sheet_000.png'
            sheet_png.write_bytes(self.sample_png.read_bytes())
            write(anc_dir / 'visual-browse-plan.json', {
                'baseline_fingerprint': 'fp-02', 'edit_sha256': edit_sha_r1,
                'sheets': [{'sheet_id': 'sheet-000', 'path': str(sheet_png.resolve()), 'output_frames': [0, 100], 'sampled_output_frames': [0, 50, 99]}],
            })
            j_wav = jr_dir / 'join0.wav'
            j_png = jr_dir / 'join0.png'
            j_wav.write_bytes(self.sample_wav.read_bytes())
            j_png.write_bytes(self.sample_png.read_bytes())
            write(jr_dir / 'manifest.json', {
                'edit_sha256': edit_sha_r1, 'rate': '25',
                'items': [{'item_id': 'opening:0', 'key': 'opening-0', 'output_range': [0, 25], 'wav_path': str(j_wav.resolve()), 'wav_sha256': sha(j_wav), 'strip_path': str(j_png.resolve()), 'strip_sha256': sha(j_png)}],
            })
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                s4_prep = abr.cmd_stage4(Namespace(run=run, prepare_only=True, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
                s6_prep = abr.cmd_stage6(Namespace(run=run, prepare_only=True, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
            self.assertTrue(Path(s4_prep['expected_manifest']).is_file())
            self.assertTrue(Path(s6_prep['expected_manifest']).is_file())

            audit_doc = json.loads(audit_p.read_text())
            self.assertEqual([s['stage'] for s in audit_doc['stages']], ['stage2', 'stage3', 'stage3-recut', 'stage3'])
            self.assertTrue(all(s['two_way_degraded_count'] == 0 for s in audit_doc['stages']))

            # Multi-round stage2-followups (--round 0 conflict + --round 1 onset) preserves cumulative active entries!
            write(run / 'evidence/pending-reviews.json', {
                'baseline_fingerprint': 'fp-01-base',
                'items': [{'kind': 'observation_conflict', 'source_frames': [20, 35], 'windows': ['w000', 'w001']}],
            })
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                f_r0 = abr.cmd_stage2_followups(Namespace(**{**ns_base, 'round': 0}))
            c_ent = json.loads(Path(f_r0['expected_manifest']).read_text())['entries'][0]
            write(Path(c_ent['obs_path']), {
                'media_files': c_ent['expected_media'],
                'result': {'audio_observed': True, 'picture_observed': True, 'source_frames': [20, 35], 'resolved_speaker': 'lecturer', 'resolved_language': 'zh', 'resolved_content_type': 'speech', 'resolved_repeat_interpretation': False, 'overlaps_with_retained': False, 'reason': 'clean'},
            })
            verify_stage_observations_against_expected(f_r0['expected_manifest'])
            write(run / 'evidence/pending-reviews.json', {
                'baseline_fingerprint': 'fp-01-base',
                'items': [{'kind': 'onset_unresolved', 'boundary_frame': 25, 'cut_id': 'cut-25'}],
            })
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                f_r1 = abr.cmd_stage2_followups(Namespace(**{**ns_base, 'round': 1}))
            self.assertEqual(f_r1['entries_count'], 2)
            o_ent = [e for e in json.loads(Path(f_r1['expected_manifest']).read_text())['entries'] if e['task_id'] == 'onset-f000025'][0]
            write(Path(o_ent['obs_path']), {
                'media_files': o_ent['expected_media'],
                'result': {'audio_observed': True, 'onset_verified': True, 'cut_id': 'cut-25', 'boundary_frame': 25, 'onset_frame': 26, 'audible_speech_ranges': [[26, 40]], 'reason': 'onset ok'},
            })
            r1_audit = verify_stage_observations_against_expected(f_r1['expected_manifest'])
            self.assertEqual(r1_audit['observations_verified'], 2)
            self.assertEqual(r1_audit['two_way_degraded_count'], 0)

    def test_stage4_layer2_event_verify_live_vs_prepare_parity_and_tamper_rejection(self):
        """F-001: Live cmd_stage4 and cmd_stage4 --prepare-only consume identical browse + Layer-2 event-verify media."""
        from stage4_visual_coverage import compute_verified_visual_coverage

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            run = root / 'run'
            anc_dir = run / 'evidence' / 'anchors'
            (anc_dir / 'verify').mkdir(parents=True, exist_ok=True)

            sheet_png = anc_dir / 'sheet_000.png'
            evt_png = anc_dir / 'verify' / 'evt_000_20_60.png'
            sheet_png.write_bytes(self.sample_png.read_bytes())
            # Give evt_png distinct valid PNG bytes by appending harmless trailing comment or re-encoding
            subprocess.run(
                ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(self.video), '-ss', '1.0', '-frames:v', '1', str(evt_png)],
                check=True,
                timeout=30,
            )

            write(anc_dir / 'visual-browse-plan.json', {
                'baseline_fingerprint': 'fp-02-l2',
                'edit_sha256': 'edit-sha-l2',
                'sheets': [{
                    'sheet_id': 'sheet-000',
                    'path': str(sheet_png.resolve()),
                    'output_frames': [0, 100],
                    'sampled_output_frames': [0, 35, 70, 99],
                }],
            })
            write(anc_dir / 'event-verify-plan.json', {
                'schema': 'stage4-event-verify-v1',
                'baseline_fingerprint': 'fp-02-l2',
                'edit_sha256': 'edit-sha-l2',
                'candidate_count': 1,
                'candidates': [{
                    'event_candidate_id': 'vevt-000',
                    'output_frames': [30, 50],
                    'verify_window': [20, 60],
                    'sources': ['stage2_visual'],
                    'hints': ['book'],
                    'sampled_output_frames': [20, 30, 38, 45, 59],
                    'path': str(evt_png.resolve()),
                    'sha256': sha(evt_png),
                }],
                'media_files': [{
                    'path': str(evt_png.resolve()),
                    'sha256': sha(evt_png),
                    'event_candidate_id': 'vevt-000',
                }],
            })

            def fake_run_api_batch(tasks, cfg, max_workers=1):
                recs = []
                for t in tasks:
                    kind = (t.get('meta') or {}).get('kind')
                    mfs = [{'path': str(Path(p).resolve()), 'sha256': sha(Path(p))} for p in t['media_paths']]
                    if kind == 'browse_sheet':
                        res = {'event_anchors': [{'frame': 35, 'kind': 'display', 'name': '粗略举书', 'reason': 'coarse browse'}]}
                    elif kind == 'verify_event':
                        res = {'event_anchors': [{'frame': 38, 'kind': 'display', 'name': '精确举书', 'reason': 'dense strip out:38'}]}
                    else:
                        res = {}
                    recs.append({'task_id': t['task_id'], 'meta': t.get('meta'), 'media_files': mfs, 'result': res, 'cached': False, 'elapsed_s': 0.01})
                return recs

            ns_live = Namespace(run=run, prepare_only=False, round=0, provider='gemini', model='gemini-2.5-flash', thinking_budget=None, thinking_level=None, max_workers=1)
            with patch('api_batch_runner.run_api_batch', side_effect=fake_run_api_batch):
                live_summary = abr.cmd_stage4(ns_live)
            self.assertEqual(live_summary['verify_candidates'], 1)

            obs_vis_p = anc_dir / 'obs-anchors-visual.json'
            obs_vis = json.loads(obs_vis_p.read_text())
            # Layer-2 frame 38 inside [20, 60) supersedes coarse Layer-1 frame 35 of the same kind
            self.assertEqual([a['frame'] for a in obs_vis['result']['event_anchors']], [38])

            # Now rebuild expected manifest via --prepare-only (zero network) and verify 3-way parity!
            ns_prep = Namespace(run=run, prepare_only=True, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1)
            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                prep = abr.cmd_stage4(ns_prep)
            audit = verify_stage_observations_against_expected(prep['expected_manifest'])
            self.assertEqual(audit['observations_verified'], 1)
            self.assertEqual(audit['two_way_degraded_count'], 0)
            cov = compute_verified_visual_coverage(obs_vis, 0, 100, obs_path=obs_vis_p, run_dir=run)
            self.assertTrue(cov['complete'])

            # Negative A: Omitting Layer-2 evt_png from obs-anchors-visual.json MUST fail 3-way check!
            omitted_doc = json.loads(obs_vis_p.read_text())
            omitted_doc['media_files'] = [m for m in omitted_doc['media_files'] if Path(m['path']).name != evt_png.name]
            write(obs_vis_p, omitted_doc)
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(prep['expected_manifest'])
            write(obs_vis_p, obs_vis)

            # Negative B: Tampering evt_png bytes on disk MUST fail 3-way check!
            evt_png.write_bytes(evt_png.read_bytes() + b'tamper')
            with self.assertRaises(ObservationIntegrityError):
                verify_stage_observations_against_expected(prep['expected_manifest'])

    def test_positive_4_real_end_to_end_cross_round_adjudicate_recut_and_compile_residual(self):
        """F-003: Real cross-round adjudicate -> compile_decisions -> rebuild_02 -> stage3-recut -> re-adjudicate -> compile_residual loop."""
        import numpy as np
        from course_workflow import compile_decisions as native_compile_decisions
        import headless_timeline
        from interpretation_review import candidate_index
        from local_acoustics import compute_silence_valleys, extract_pcm_and_rms
        from recut_reconcile import build_dual_axis_residual_windows, recut_reconcile
        import scene_detection as scene
        from speech_evidence import audio_binding

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            clip = root / 'lecture_24s.mp4'
            subprocess.run(
                [
                    'ffmpeg', '-nostdin', '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=25:d=24',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=16000:d=24',
                    '-frames:v', '600', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                    '-c:a', 'aac', '-ac', '2', str(clip),
                ],
                check=True,
                timeout=60,
            )
            srt = root / 'lecture_24s.srt'
            srt.write_text(
                '1\n00:00:00,400 --> 00:00:07,600\n主讲第一句。\n\n'
                '2\n00:00:16,400 --> 00:00:23,600\n主讲第二句。\n',
                encoding='utf-8',
            )
            course_p = root / 'course.json'
            course_doc = {
                'schema': 1, 'project': 'recut-e2e', 'course': 'recut-e2e',
                'date': '2026-12-05', 'date_reference': 'unit-test',
                'content': '演讲', 'language': '蒙古语', 'root': str(root),
                'source': {'path': str(clip), 'rate': '25', 'frames': 600, 'identity': scene.identity(clip)},
                'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's01', '02': 's02', '03': 's03'},
                'source_languages': {
                    'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'fixture'},
                    'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'fixture'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'fixture'},
                },
            }
            write(course_p, course_doc)

            run = root / 'run'
            run.mkdir()
            write(run / 'state.json', {'course_path': str(course_p)})
            write(run / 'scenes.json', {
                'course_sha256': sha(course_p), 'scan_sha256': 'scan-e2e',
                'shots': [
                    {'start': 0, 'end': 600, 'class': 'lecturer', 'evidence': 's0'},
                ],
            })
            headless_timeline.stage(Namespace(stage='resolve_01', course=course_p, run=run), run, course_doc)
            snap01 = json.loads((run / '01.sdk.json').read_text())

            # Voiced intervals: [10, 190) cue1, [205, 258) interp1, [272, 310) lecturer interjection, [322, 392) interp2, [410, 590) cue2
            iv_samples = [
                [10 * 640, 190 * 640],
                [205 * 640, 258 * 640],
                [272 * 640, 310 * 640],
                [322 * 640, 392 * 640],
                [410 * 640, 590 * 640],
            ]
            write(run / 'speech.json', {
                'course_sha256': sha(course_p), 'audio_binding': audio_binding(course_doc),
                'source_frames': 600, 'sample_rate': 16000,
                'channels': {ch: {'samples': 24 * 16000, 'interval_samples': iv_samples} for ch in ('mix', 'left', 'right')},
            })
            write(run / 'interpretation-candidates.json', candidate_index(course_p, run))
            _pcm, rms, fps, tf = extract_pcm_and_rms(course_doc, run)
            rms[192:205] = 0.001
            rms[258:272] = 0.001
            rms[310:322] = 0.001
            rms[392:408] = 0.001
            np.save(run / 'evidence/acoustics/source-frame-rms.npy', rms)
            write(run / 'evidence/acoustics/silence-valleys.json', {
                'fps': fps, 'total_frames': tf, 'valleys': compute_silence_valleys(rms, fps),
            })
            (run / 'evidence/decisions').mkdir(parents=True, exist_ok=True)
            write(run / 'evidence/decisions/same-course-voice-scores.json', {
                'course_sha256': sha(course_p), 'baseline_fingerprint': snap01['fingerprint'],
                'model': 'campplus-test', 'references': {'lecturer': [[15, 110]], 'interpreter': [[210, 250], [330, 385]]},
                'voice_matches': [
                    {'start': 120, 'end': 192, 'scores': [['lecturer', 0.92], ['interpreter', 0.08]], 'best_margin': 0.84},
                    {'start': 205, 'end': 258, 'scores': [['interpreter', 0.92], ['lecturer', 0.08]], 'best_margin': 0.84},
                    {'start': 272, 'end': 310, 'scores': [['lecturer', 0.90], ['interpreter', 0.10]], 'best_margin': 0.80},
                    {'start': 322, 'end': 392, 'scores': [['interpreter', 0.60], ['lecturer', 0.40]], 'best_margin': 0.20},
                    {'start': 408, 'end': 590, 'scores': [['lecturer', 0.92], ['interpreter', 0.08]], 'best_margin': 0.84},
                ],
            })

            plan = ba.plan_perception(course_p, run, core_seconds=25.0, pad_seconds=1.5)
            audit_p = run / 'replay-three-way-audit.json'
            ns_base = dict(
                course=course_p, run=run, prepare_only=True, round=0,
                provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1,
            )

            with patch('api_batch_runner.run_api_batch', side_effect=AssertionError('network forbidden')):
                # 1. Stage 2 --prepare-only + stage Round 0 observations (cutting [200, 265) only, missing interp2 [318, 398)!)
                s2_prep = abr.cmd_stage2(Namespace(**ns_base))
                for w in plan['windows']:
                    lo, hi = w['source_frames']
                    segs = []
                    for a, b, spk, ct, rep in [
                        (0, 200, 'lecturer', 'speech', False),
                        (200, 265, 'interpreter', 'repeat_interpretation', True),
                        (265, 600, 'lecturer', 'speech', False),
                    ]:
                        sa, sb = max(lo, a), min(hi, b)
                        if sb > sa:
                            segs.append({
                                'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                                'speaker': spk, 'language': 'en' if rep else 'bo',
                                'content_type': ct, 'repeat_interpretation': rep,
                                'overlaps_with_retained': False, 'summary': f'r0-{ct}',
                            })
                    write(run / 'evidence/perception' / f'obs-{w["window_id"]}.json', {
                        'media_files': [
                            {'path': str(Path(w['wav_path']).resolve()), 'sha256': w['wav_sha256']},
                            {'path': str(Path(w['strip_path']).resolve()), 'sha256': w['strip_sha256']},
                        ],
                        'result': {
                            'window_id': w['window_id'], 'audio_observed': True, 'boundary_clear': True,
                            'subtitle_audio_consistent': True, 'segments': segs, 'events': [],
                            'dialogue_transitions': [], 'uncertainties': [],
                        },
                    })
                for pt in plan.get('packaging_tasks') or []:
                    if pt['task_id'] == 'intro':
                        continue
                    write(run / 'evidence/perception' / f'obs-{pt["task_id"]}.json', {
                        'media_files': [
                            {'path': str(Path(pt['wav_path']).resolve()), 'sha256': pt['wav_sha256']},
                            {'path': str(Path(pt['strip_path']).resolve()), 'sha256': pt['strip_sha256']},
                        ],
                        'result': {'decision': 'retain', 'audio_observed': True, 'frame_accurate_observed': True, 'summary': 'speech cut handles s1'},
                    })
                verify_stage_observations_against_expected(s2_prep['expected_manifest'], audit_log_path=audit_p)

                # 2. Real Round 0 adjudication + compile_decisions + rebuild_02 + residual candidate extraction!
                ba.adjudicate(course_p, run)
                dc.compile_decisions(course_p, run)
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
                r0_res = build_dual_axis_residual_windows(course_p, run)
                edit_sha_r0 = sha(run / 'edit.json')
                cand_fp_r0 = r0_res['residual_candidates']['candidate_fingerprint']
                r0_cands = r0_res['residual_candidates']['candidates']
                self.assertGreaterEqual(len(r0_cands), 1)

                # 3. Round 0 stage3 --prepare-only + stage Round 0 obs-res-* flagging leak on first residual candidate!
                s3_r0_prep = abr.cmd_stage3(Namespace(**ns_base))
                s3_r0_entries = json.loads(Path(s3_r0_prep['expected_manifest']).read_text())['entries']
                cand_by_id_r0 = {str(c['id']): c for c in r0_cands}
                for ent in s3_r0_entries:
                    cid = ent['primary_keys']['candidate_id']
                    c_obj = cand_by_id_r0[cid]
                    is_leak = (250 <= c_obj['source_frames'][0] < 450)
                    write(Path(ent['obs_path']), {
                        'media_files': ent['expected_media'],
                        'result': {
                            'candidate_id': cid, 'audio_observed': True, 'picture_observed': True,
                            'residual_interpretation': is_leak, 'boundary_clear': not is_leak,
                            'decision': 'review' if is_leak else 'keep',
                            'exception_type': None if is_leak else 'substantive_speech',
                            'issues': ['interpreter leak at [350,392)'] if is_leak else [],
                            'reason': 'r0 residual check',
                            'source_frames': c_obj['source_frames'],
                            'timeline_frames': c_obj['timeline_frames'],
                            'baseline_fingerprint': snap01['fingerprint'],
                            'candidate_fingerprint': cand_fp_r0,
                            'edit_sha256': edit_sha_r0,
                        },
                    })
                verify_stage_observations_against_expected(s3_r0_prep['expected_manifest'], audit_log_path=audit_p)

                # 4. stage3-recut --prepare-only -> writes stage3-recut-r01.json and archives r0 obs-res-*!
                recut_prep = abr.cmd_stage3_recut(Namespace(**ns_base))
                self.assertTrue(recut_prep['recut_needed'])
                self.assertEqual(recut_prep['round'], 1)
                recut_man = json.loads(Path(recut_prep['expected_manifest']).read_text())
                self.assertGreaterEqual(len(recut_man['entries']), 1)

                # Stage Round 1 updated window observations (now cutting full [200, 398) repeat_interpretation!)
                win_by_id = {w['window_id']: w for w in plan['windows']}
                for ent in recut_man['entries']:
                    wid = str(ent['task_id']).removeprefix('recut-')
                    if wid not in win_by_id:
                        continue
                    w = win_by_id[wid]
                    lo, hi = w['source_frames']
                    segs_r1 = []
                    for a, b, spk, ct, rep in [
                        (0, 200, 'lecturer', 'speech', False),
                        (200, 265, 'interpreter', 'repeat_interpretation', True),
                        (265, 316, 'lecturer', 'speech', False),
                        (316, 400, 'interpreter', 'repeat_interpretation', True),
                        (400, 600, 'lecturer', 'speech', False),
                    ]:
                        sa, sb = max(lo, a), min(hi, b)
                        if sb > sa:
                            segs_r1.append({
                                'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                                'speaker': spk, 'language': 'en' if rep else 'bo',
                                'content_type': ct, 'repeat_interpretation': rep,
                                'overlaps_with_retained': False, 'summary': f'r1-{ct}',
                            })
                    write(Path(ent['obs_path']), {
                        'media_files': ent['expected_media'],
                        'result': {
                            'window_id': wid, 'audio_observed': True, 'boundary_clear': True,
                            'subtitle_audio_consistent': True, 'segments': segs_r1, 'events': [],
                            'dialogue_transitions': [], 'uncertainties': [],
                        },
                    })
                verify_stage_observations_against_expected(recut_prep['expected_manifest'], audit_log_path=audit_p)

                # 5. Real Round 1 adjudicate() + recut_reconcile() -> new edit_sha256 & candidate_fingerprint -> stage3 --round 1 -> real compile_residual()!
                app1 = ba.adjudicate(course_p, run)

                def _stage3_r1_and_compile_residual(cp: Path, rd: Path) -> dict:
                    edit_sha_r1 = sha(rd / 'edit.json')
                    rc_r1 = json.loads((rd / 'residual-candidates.json').read_text())
                    cand_fp_r1 = rc_r1['candidate_fingerprint']
                    self.assertNotEqual(edit_sha_r1, edit_sha_r0)
                    self.assertNotEqual(cand_fp_r1, cand_fp_r0)

                    s3_r1_prep = abr.cmd_stage3(Namespace(**{**ns_base, 'round': 1}))
                    s3_r1_entries = json.loads(Path(s3_r1_prep['expected_manifest']).read_text())['entries']
                    cand_by_id_r1 = {str(c['id']): c for c in rc_r1.get('candidates') or []}
                    for ent in s3_r1_entries:
                        cid = ent['primary_keys']['candidate_id']
                        c_obj = cand_by_id_r1[cid]
                        write(Path(ent['obs_path']), {
                            'media_files': ent['expected_media'],
                            'result': {
                                'candidate_id': cid, 'audio_observed': True, 'picture_observed': True,
                                'residual_interpretation': False, 'boundary_clear': True,
                                'decision': 'keep', 'exception_type': 'substantive_speech',
                                'issues': [], 'reason': 'r1 clean after recut',
                                'source_frames': c_obj['source_frames'],
                                'timeline_frames': c_obj['timeline_frames'],
                                'baseline_fingerprint': snap01['fingerprint'],
                                'candidate_fingerprint': cand_fp_r1,
                                'edit_sha256': edit_sha_r1,
                            },
                        })
                    verify_stage_observations_against_expected(s3_r1_prep['expected_manifest'], audit_log_path=audit_p)
                    return dc.compile_residual(cp, rd)

                def _stage4_stub_and_rebuild_anchors(cp: Path, rd: Path) -> dict:
                    snap02_r1 = json.loads((rd / '02.sdk.json').read_text())
                    vis_png = rd / 'evidence/anchors/browse_r1.png'
                    vis_png.parent.mkdir(parents=True, exist_ok=True)
                    vis_png.write_bytes(self.sample_png.read_bytes())
                    write(rd / 'evidence/anchors/obs-anchors-visual.json', {
                        'media_files': [{'path': str(vis_png.resolve()), 'sha256': sha(vis_png), 'output_frames': [0, snap02_r1['end']]}],
                        'result': {'event_anchors': []},
                    })
                    res_a = dc.compile_anchors(cp, rd)
                    from course_workflow import prepare_anchors
                    prepare_anchors(rd)
                    headless_timeline.stage(Namespace(stage='anchors', course=cp, run=rd), rd, load(cp))
                    return res_a

                from course_plan import load
                rec_out = recut_reconcile(
                    course_p, run, new_approved=app1, reason='round-1 residual leak fix',
                    include_downstream=False,
                    step_hooks={
                        'compile_residual': _stage3_r1_and_compile_residual,
                        'rebuild_anchors': _stage4_stub_and_rebuild_anchors,
                    },
                )
                self.assertEqual(rec_out['status'], 'completed')
                self.assertTrue((run / 'reviews' / 'residual.json').is_file())
                audit_doc = json.loads(audit_p.read_text())
                self.assertEqual([s['stage'] for s in audit_doc['stages']], ['stage2', 'stage3', 'stage3-recut', 'stage3'])
                self.assertEqual([s['round'] for s in audit_doc['stages']], [0, 0, 1, 1])
                self.assertTrue(all(s['two_way_degraded_count'] == 0 for s in audit_doc['stages']))


if __name__ == '__main__':
    unittest.main()
