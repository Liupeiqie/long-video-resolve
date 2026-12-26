#!/usr/bin/env python3
"""L2 real-course deterministic replay, Golden equivalence, input-immutability, and property tests.

Exercises REAL SHA256-locked acoustic/media fixtures (including real source-mix.npy PCM and
real CAM++ ONNX inference, ZERO silent fallbacks) across Cambridge Lecture, Waseda Lecture,
and Waseda Q&A (Stage 1-2), verifying 0 normalized diffs against Clean Post-Fix Golden.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

import boundary_adjudicator as ba
import deterministic_compiler as dc
import migrate_observations as mo
from obs_contracts import ContractViolationError, atomic_write_json
import replay_harness as rh


CLEAN_GOLDEN_ROOT = rh.DEFAULT_FIXTURES_ROOT / '_baselines_phase1_clean'


def _prepare_migrated_sandbox(course_id: str, tmp_dir: Path) -> tuple[Path, Path]:
    course_p, run_dir = rh.materialize_replay_sandbox(course_id, tmp_dir)
    mig = mo.migrate_run_observations(run_dir)
    assert mig['api_calls'] == 0
    if course_id == 'cambridge_lecture':
        # Raw legacy Cambridge windows omit subtitle_audio_consistent -> must fail closed first!
        try:
            ba.adjudicate(course_p, run_dir)
            raise AssertionError('Legacy Cambridge obs-w* missing subtitle_audio_consistent must fail closed')
        except ContractViolationError:
            pass
        # Mark honest False (NEVER fabricate True) to verify full 5-stage geometry equivalence
        for wp in sorted((run_dir / 'evidence' / 'perception').glob('obs-w*.json')):
            d = json.loads(wp.read_text(encoding='utf-8'))
            res = d.get('result')
            if isinstance(res, dict) and 'subtitle_audio_consistent' not in res:
                res['subtitle_audio_consistent'] = False
                atomic_write_json(wp, d)
    return course_p, run_dir


def _assert_stage_matches_golden(
    tc: unittest.TestCase, course_id: str, stage_name: str, actual_doc: dict, run_dir: Path,
) -> None:
    golden_p = CLEAN_GOLDEN_ROOT / course_id / f'{stage_name}.norm.json'
    tc.assertTrue(golden_p.is_file(), f'Missing Clean Post-Fix Golden file: {golden_p}')
    expected = json.loads(golden_p.read_text(encoding='utf-8'))
    actual = rh.normalize_for_golden_diff(actual_doc, run_root=run_dir, verify_proof_files=True)
    diffs = rh.diff_normalized(expected, actual, max_diffs=20)
    tc.assertEqual(diffs, [], f'Golden diff in {course_id}/{stage_name}:\n' + '\n'.join(diffs[:10]))


class RealSnapshotReplayAndPropertyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = rh.load_manifest()
        cls.env_info = rh.check_locked_environment(cls.manifest)
        cls.fixtures_present = (rh.DEFAULT_FIXTURES_ROOT / 'waseda_lecture').is_dir() and CLEAN_GOLDEN_ROOT.is_dir()

    def test_ast_adjudicator_decomposed_functions_under_220_lines(self):
        p = Path(__file__).resolve().parent / 'boundary_adjudicator.py'
        tree = ast.parse(p.read_text(encoding='utf-8'))
        targets = {
            '_load_adjudication_context', '_covering_windows', '_load_verified_local_obs',
            '_resolve_local_onset', '_phase1a_load_window_observations', '_phase1b_resolve_window_conflicts',
            '_phase2_adjudicate_packaging', '_phase3_collect_protected_and_candidates',
            '_coalesce_touching_speech_cuts', '_phase4_refine_and_coalesce_cuts',
            '_verify_packaging_or_opening_onset', '_phase5_verify_outer_onsets',
            '_phase6a_build_retained_roles_and_events', '_phase6b_route_short_clips',
            '_phase7_build_and_refine_anchors', 'adjudicate',
        }
        lengths = {
            n.name: n.end_lineno - n.lineno + 1
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name in targets
        }
        self.assertEqual(set(lengths.keys()), targets)
        over = {k: v for k, v in lengths.items() if v > 220}
        self.assertEqual(over, {}, f'Functions exceeded 220-line limit: {over}')

    def test_ast_compiler_decomposed_functions_under_220_lines(self):
        p = Path(__file__).resolve().parent / 'deterministic_compiler.py'
        tree = ast.parse(p.read_text(encoding='utf-8'))
        targets = {
            '_cap_in_range', '_subjects_in_range', '_local_win_for', '_make_turn',
            '_prepare_compiler_context', '_register_voice_scores_proof', '_compile_window_proofs',
            '_compile_repeat_interpretation_cut', '_compile_cut_turns', '_apply_local_delete_onsets',
            '_resolve_keep_span_proofs', '_compile_keep_onset_proof', '_compile_keep_span',
            '_compile_findings', '_compile_laughter_entries', '_compile_local_keeps',
            '_compile_local_deletes', '_build_decisions_or_residual',
        }
        lengths = {
            n.name: n.end_lineno - n.lineno + 1
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name in targets
        }
        self.assertEqual(set(lengths.keys()), targets)
        over = {k: v for k, v in lengths.items() if v > 220}
        self.assertEqual(over, {}, f'Compiler functions exceeded 220-line limit: {over}')

    def test_property_refine_left_edge_never_invades_protected_spans_for_any_valley_width(self):
        """Property test: regardless of silence valley width, _refine_left_edge never crosses protected_spans."""
        fps = 50.0
        total = 2000
        for valley_frames in (10, 75, 200, 400):
            db = np.full(total, -18.0, dtype=np.float32)
            va = max(100, 1000 - valley_frames)
            vb = 1040
            db[va:vb] = -58.0
            db.setflags(write=False)
            valleys = [(va, vb)]
            # Protected span ends inside the wide silence valley at 950!
            prot_end = min(980, va + max(10, valley_frames // 2))
            protected = [[prot_end - 80, prot_end]]
            release_f, cut_a = ba._refine_left_edge(
                1000, 1300, 'repeat_interpretation',
                db=db, valleys=valleys, ctc_tokens=[], shot_cuts=[],
                cues=[], protected_spans=protected, fps=fps, total_frames=total,
            )
            self.assertGreaterEqual(
                cut_a, prot_end,
                f'valley_frames={valley_frames}: cut_a={cut_a} invaded protected span ending at {prot_end}',
            )
            self.assertLessEqual(release_f, cut_a)

    def test_waseda_lecture_full_6_stage_golden_immutability_and_idempotency(self):
        if not self.fixtures_present:
            self.skipTest('External replay fixtures not present on this host')
        with TemporaryDirectory(prefix='l2_wl_') as td:
            course_p, run_dir = _prepare_migrated_sandbox('waseda_lecture', Path(td))

            # 1. Verify phase-by-phase input immutability via canonical_deep_hash + ndarray writeable=False!
            ctx = ba._load_adjudication_context(course_p, run_dir)
            self.assertFalse(ctx.pcm.flags.writeable)
            self.assertFalse(ctx.rms.flags.writeable)
            self.assertFalse(ctx.db.flags.writeable)
            ctx_hash_before = rh.canonical_deep_hash(ctx)

            win_raw = ba._phase1a_load_window_observations(ctx)
            h_win_raw = rh.canonical_deep_hash(win_raw)
            win_res = ba._phase1b_resolve_window_conflicts(ctx, win_raw)
            self.assertEqual(rh.canonical_deep_hash(win_raw), h_win_raw, 'Phase 1b mutated Phase 1a output')

            pkg_res = ba._phase2_adjudicate_packaging(ctx)
            h_pkg = rh.canonical_deep_hash(pkg_res)
            inter_obs = ba._load_verified_local_obs(run_dir, 'interaction-review', 'obs-inter-*.json')
            onset_obs = ba._load_verified_local_obs(run_dir, 'onset-review', 'obs-onset-*.json')
            short_obs = ba._load_verified_local_obs(run_dir, 'short-review', 'obs-short-*.json')

            h_win_res = rh.canonical_deep_hash(win_res)
            cand_res = ba._phase3_collect_protected_and_candidates(ctx, win_res, pkg_res['opening_end'], inter_obs)
            self.assertEqual(rh.canonical_deep_hash(win_res), h_win_res, 'Phase 3 mutated Phase 1b output')

            h_cand = rh.canonical_deep_hash(cand_res)
            refined_res = ba._phase4_refine_and_coalesce_cuts(ctx, win_res, pkg_res, cand_res)
            self.assertEqual(rh.canonical_deep_hash(cand_res), h_cand, 'Phase 4 mutated Phase 3 output')
            self.assertEqual(rh.canonical_deep_hash(pkg_res), h_pkg, 'Phase 4 mutated Phase 2 output')

            h_ref = rh.canonical_deep_hash(refined_res)
            onset_res = ba._phase5_verify_outer_onsets(ctx, win_res, pkg_res, cand_res, refined_res, onset_obs)
            self.assertEqual(rh.canonical_deep_hash(refined_res), h_ref, 'Phase 5 mutated Phase 4 output')

            h_on = rh.canonical_deep_hash(onset_res)
            role_res = ba._phase6a_build_retained_roles_and_events(ctx, cand_res, onset_res)
            self.assertEqual(rh.canonical_deep_hash(onset_res), h_on, 'Phase 6a mutated Phase 5 output')

            h_role = rh.canonical_deep_hash(role_res)
            _short_res = ba._phase6b_route_short_clips(ctx, win_res, onset_res, role_res, short_obs)
            self.assertEqual(rh.canonical_deep_hash(role_res), h_role, 'Phase 6b mutated Phase 6a output')

            _anchor_res = ba._phase7_build_and_refine_anchors(ctx, cand_res, pkg_res, onset_res)
            self.assertEqual(rh.canonical_deep_hash(ctx), ctx_hash_before, 'AdjudicationContext was mutated!')

            # 2. Full adjudicate() + idempotency + all 6 stages against Clean Post-Fix Golden!
            ab1 = ba.adjudicate(course_p, run_dir)
            ab2 = ba.adjudicate(course_p, run_dir)
            self.assertEqual(
                rh.diff_normalized(
                    rh.normalize_for_golden_diff(ab1, run_root=run_dir),
                    rh.normalize_for_golden_diff(ab2, run_root=run_dir),
                ),
                [],
                'adjudicate() is not idempotent across repeated calls',
            )
            _assert_stage_matches_golden(self, 'waseda_lecture', 'approved-boundaries', ab1, run_dir)

            for st, fn, out_name in (
                ('scenes', dc.compile_scenes, 'scenes.json'),
                ('decisions', dc.compile_decisions, 'decisions.json'),
                ('residual', dc.compile_residual, 'residual.json'),
                ('anchors', dc.compile_anchors, 'anchors.json'),
                ('finish', dc.compile_finish, 'finish.json'),
            ):
                fn(course_p, run_dir)
                doc = json.loads((run_dir / 'reviews' / out_name).read_text(encoding='utf-8'))
                _assert_stage_matches_golden(self, 'waseda_lecture', st, doc, run_dir)

            # 3. Verify CompilerContext deep-hash immutability + compile_decisions() idempotency!
            cctx = dc._prepare_compiler_context(course_p, run_dir, 'decisions')
            cctx_hash_before = rh.canonical_deep_hash(cctx)
            reg_tmp: dict = {}
            proof_tmp = dc._make_proofer(cctx.pdir, reg_tmp, cctx.fp, expected_version=cctx.ver_bind)
            vref = dc._register_voice_scores_proof(cctx, proof_tmp)
            wps = dc._compile_window_proofs(cctx, proof_tmp)
            wps_hash = rh.canonical_deep_hash(wps)
            cuts_tmp, junc_tmp = dc._compile_cut_turns(cctx, proof_tmp, wps, vref)
            self.assertEqual(rh.canonical_deep_hash(wps), wps_hash, '_compile_cut_turns mutated win_proofs')
            self.assertEqual(rh.canonical_deep_hash(cctx), cctx_hash_before, 'CompilerContext was mutated!')

            dec1 = json.loads((run_dir / 'reviews' / 'decisions.json').read_text(encoding='utf-8'))
            dc.compile_decisions(course_p, run_dir)
            dec2 = json.loads((run_dir / 'reviews' / 'decisions.json').read_text(encoding='utf-8'))
            self.assertEqual(
                rh.diff_normalized(
                    rh.normalize_for_golden_diff(dec1, run_root=run_dir),
                    rh.normalize_for_golden_diff(dec2, run_root=run_dir),
                ),
                [],
                'compile_decisions() is not idempotent across repeated calls',
            )

    def test_waseda_qa_stage1_stage2_golden_equivalence(self):
        if not self.fixtures_present:
            self.skipTest('External replay fixtures not present on this host')
        with TemporaryDirectory(prefix='l2_wqa_') as td:
            course_p, run_dir = _prepare_migrated_sandbox('waseda_qa', Path(td))
            ab = ba.adjudicate(course_p, run_dir)
            _assert_stage_matches_golden(self, 'waseda_qa', 'approved-boundaries', ab, run_dir)
            dc.compile_scenes(course_p, run_dir)
            sc = json.loads((run_dir / 'reviews' / 'scenes.json').read_text(encoding='utf-8'))
            _assert_stage_matches_golden(self, 'waseda_qa', 'scenes', sc, run_dir)

    def test_cambridge_lecture_5_stage_golden_equivalence(self):
        if not self.fixtures_present:
            self.skipTest('External replay fixtures not present on this host')
        with TemporaryDirectory(prefix='l2_cam_') as td:
            course_p, run_dir = _prepare_migrated_sandbox('cambridge_lecture', Path(td))
            ab = ba.adjudicate(course_p, run_dir)
            _assert_stage_matches_golden(self, 'cambridge_lecture', 'approved-boundaries', ab, run_dir)
            for st, fn, out_name in (
                ('scenes', dc.compile_scenes, 'scenes.json'),
                ('decisions', dc.compile_decisions, 'decisions.json'),
                ('anchors', dc.compile_anchors, 'anchors.json'),
                ('finish', dc.compile_finish, 'finish.json'),
            ):
                fn(course_p, run_dir)
                doc = json.loads((run_dir / 'reviews' / out_name).read_text(encoding='utf-8'))
                _assert_stage_matches_golden(self, 'cambridge_lecture', st, doc, run_dir)


if __name__ == '__main__':
    unittest.main()
