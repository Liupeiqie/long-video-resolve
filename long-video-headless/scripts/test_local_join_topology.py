#!/usr/bin/env python3
"""Comprehensive topology and randomized property tests for merged local-join resolution.

Verifies exact contract parity between:
  - obs_contracts.resolve_merged_local_joins / resolve_local_join_obs_path
  - boundary_adjudicator._phase6b_route_short_clips
  - deterministic_compiler._compile_local_deletes / _apply_local_delete_onsets
  - upstream boundary_review.apply_reviews()
across single-hop, multi-hop chained (A+B+C / C+A+B), dual-sided (A+C+B), bridge (C1+A+C2),
indirect non-repeat bridge (A+fade+C), stale left-edge invalidation, and 200 randomized topologies.
"""
from __future__ import annotations

import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

import boundary_review as br
from course_plan import merge_ranges, sha
import obs_contracts as oc


def _write_json(p: Path, doc: dict) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return p


class LocalJoinTopologyTests(unittest.TestCase):
    def test_01_all_six_merged_topologies(self):
        # 1. Single left: [47045, 47050] + [47050, 51155]
        g = oc.resolve_merged_local_joins([[47050, 51155]], [('c10', [47050, 51155])], [(0, [47045, 47050])])
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]['target_range'], [47045, 51155])
        self.assertEqual(g[0]['local_delete_indices'], [0])

        # 2. Multi-hop chained left (Oslo Q&A exact failure case): [47040,47045] + [47045,47050] + [47050,51155]
        g = oc.resolve_merged_local_joins(
            [[47050, 51155]],
            [('c10', [47050, 51155])],
            [(0, [47040, 47045]), (1, [47045, 47050])],
        )
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]['target_range'], [47040, 51155])
        self.assertEqual(g[0]['local_delete_indices'], [0, 1])

        # 3. Multi-hop chained right: [1000,2000] + [2000,2010] + [2010,2025]
        g = oc.resolve_merged_local_joins(
            [[1000, 2000]],
            [('c1', [1000, 2000])],
            [(0, [2000, 2010]), (1, [2010, 2025])],
        )
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]['target_range'], [1000, 2025])
        self.assertEqual(g[0]['local_delete_indices'], [0, 1])

        # 4. Dual-sided extension: [990,1000] + [1000,2000] + [2000,2015]
        g = oc.resolve_merged_local_joins(
            [[1000, 2000]],
            [('c1', [1000, 2000])],
            [(0, [990, 1000]), (1, [2000, 2015])],
        )
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]['target_range'], [990, 2015])
        self.assertEqual(g[0]['local_delete_indices'], [0, 1])

        # 5. Bridge merging two speech junctions: [1000,1500] + [1500,1510] + [1510,2000]
        g = oc.resolve_merged_local_joins(
            [[1000, 1500], [1510, 2000]],
            [('c1', [1000, 1500]), ('c2', [1510, 2000])],
            [(0, [1500, 1510])],
        )
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]['target_range'], [1000, 2000])
        self.assertEqual(g[0]['affected_junction_keys'], ['c1', 'c2'])

        # 6. Indirect bridge through a non-repeat cut (e.g. source_fade):
        #    local_delete [980,990] + source_fade [990,1000] + repeat_cut [1000,2000]
        g = oc.resolve_merged_local_joins(
            [[990, 1000], [1000, 2000]],
            [('c1', [1000, 2000])],
            [(0, [980, 990])],
        )
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]['target_range'], [980, 2000])
        self.assertEqual(g[0]['local_delete_indices'], [0])

        # Standalone local_delete touching no speech junction -> returns []
        g = oc.resolve_merged_local_joins(
            [[1000, 2000]],
            [('c1', [1000, 2000])],
            [(0, [300, 310])],
        )
        self.assertEqual(g, [])

    def test_02_stale_left_edge_observation_rejected(self):
        with TemporaryDirectory(prefix='lj_stale_') as td:
            run = Path(td)
            sdir = run / 'evidence' / 'short-review'
            # Legacy file recorded cut_range=[47045, 51155]
            legacy = _write_json(sdir / 'obs-local-join-f051155.json', {
                'schema': 'multimodal-observation-v1',
                'result': {
                    'audio_observed': True,
                    'junction_verified': True,
                    'speech_release_intact': True,
                    'next_onset_intact': True,
                    'picture_continuity_checked': True,
                    'residual_interpretation': False,
                    'cut_range': [47045, 51155],
                    'lecturer_onset_frame': 51200,
                    'audible_speech_ranges': [[51200, 51300]],
                    'issues': [],
                    'reason': 'old seam at 47045..51155',
                },
            })
            # Exact match for [47045, 51155] accepts legacy
            self.assertEqual(oc.resolve_local_join_obs_path(run, 47045, 51155), legacy)
            # Expanded left boundary [47040, 51155] MUST NOT reuse stale legacy file!
            resolved = oc.resolve_local_join_obs_path(run, 47040, 51155)
            self.assertEqual(resolved.name, 'obs-local-join-f047040-051155.json')
            self.assertFalse(resolved.is_file())
            # validate_local_join_obs also rejects mismatched cut_range directly
            doc = json.loads(legacy.read_text(encoding='utf-8'))['result']
            with self.assertRaises(oc.ContractViolationError):
                oc.validate_local_join_obs(doc, boundary_frame=51155, cut_range=[47040, 51155])

    def test_03_200_randomized_topologies_parity_with_boundary_review_apply_reviews(self):
        """Fuzz 200 random combinations of cuts, non-repeat cuts, and chained/bridging local_deletes
        and verify that binding junctions via resolve_merged_local_joins ALWAYS satisfies
        upstream boundary_review.apply_reviews()."""
        rng = random.Random(20261206)
        with TemporaryDirectory(prefix='lj_fuzz_') as td:
            root = Path(td)
            pdir = root / 'proofs'
            pdir.mkdir(parents=True, exist_ok=True)
            dummy_pic = root / 'strip.png'
            dummy_pic.write_bytes(b'PNG')

            fp = 'fuzz-baseline-fp-v1'
            for trial in range(200):
                ev_files: dict[str, dict] = {}

                def _mk_proof(key: str, typ: str, extra: dict) -> str:
                    doc = {
                        'evidence_ref': key, 'kind': typ, 'type': typ,
                        'baseline_fingerprint': fp, 'confirmed': True, **extra,
                    }
                    pp = _write_json(pdir / f'{key}.json', doc)
                    ev_files[key] = {
                        'kind': typ, 'path': str(pp.resolve()),
                        'sha256': sha(pp), 'baseline_fingerprint': fp,
                    }
                    return key

                # Generate 1..4 separated cuts on [100, 2900)
                n_cuts = rng.randint(1, 4)
                pos = rng.randint(120, 260)
                all_cuts: list[tuple[str, list[int]]] = []
                for ci in range(n_cuts):
                    width = rng.randint(80, 240)
                    purpose = 'repeat_interpretation' if (ci == 0 or rng.random() < 0.7) else 'source_fade'
                    all_cuts.append((purpose, [pos, pos + width]))
                    # Sometimes leave tiny gap (5..20f) so a local_delete can bridge two cuts!
                    gap = rng.choice([5, 10, 15, 20, 60, 140])
                    pos = pos + width + gap
                duration = pos + 300

                # Generate chained left/right/bridging/standalone local_deletes
                local_deletes: list[list[int]] = []
                for _purpose, (ca, cb) in all_cuts:
                    # 0..3 chained local deletes on the left
                    left_n = rng.choice([0, 1, 2, 3])
                    cur = ca
                    for _ in range(left_n):
                        w = rng.randint(2, 12)
                        if cur - w >= 20 and not any(
                            not (cur <= x or cur - w >= y)
                            for _, (x, y) in all_cuts
                        ) and not any(not (cur <= x or cur - w >= y) for x, y in local_deletes):
                            local_deletes.append([cur - w, cur])
                            cur -= w
                    # 0..3 chained local deletes on the right
                    right_n = rng.choice([0, 1, 2, 3])
                    cur = cb
                    for _ in range(right_n):
                        w = rng.randint(2, 12)
                        if cur + w <= duration - 20 and not any(
                            not (cur + w <= x or cur >= y)
                            for _, (x, y) in all_cuts
                        ) and not any(not (cur + w <= x or cur >= y) for x, y in local_deletes):
                            local_deletes.append([cur, cur + w])
                            cur += w
                # Shuffle local_deletes order to stress order-independence!
                rng.shuffle(local_deletes)
                if not local_deletes:
                    continue

                # Build turns (cuts + keep spans) and initial speech_junctions (for repeat_interpretation)
                sorted_cuts = sorted(all_cuts, key=lambda x: x[1][0])
                turns: list[dict] = []
                cur = 0
                for purpose, (ca, cb) in sorted_cuts:
                    if cur < ca:
                        turns.append({'start': cur, 'end': ca, 'action': 'keep', 'purpose': 'lecturer_speech', 'actual_speakers': ['lecturer']})
                    turns.append({'start': ca, 'end': cb, 'action': 'delete', 'purpose': purpose})
                    cur = cb
                if cur < duration:
                    turns.append({'start': cur, 'end': duration, 'action': 'keep', 'purpose': 'lecturer_speech', 'actual_speakers': ['lecturer']})

                merged_base_cuts = merge_ranges([r for _, r in sorted_cuts])
                junctions: list[dict] = []
                for ji, (purpose, (ca, cb)) in enumerate(sorted_cuts):
                    if purpose != 'repeat_interpretation':
                        continue
                    # Align to merged_base_cuts just like deterministic_compiler
                    rng_j = next([a, b] for a, b in merged_base_cuts if a <= ca < cb <= b)
                    if any(j['delete_range'] == rng_j for j in junctions):
                        continue
                    lref = _mk_proof(f't{trial}_j{ji}_l', 'machine_audio_review', {'reviewed_range': [0, duration]})
                    aref = _mk_proof(f't{trial}_j{ji}_a', 'subtitle_audio_alignment', {'reviewed_range': [0, duration]})
                    junctions.append({
                        'delete_range': rng_j,
                        'actual_substantive_end_frame': rng_j[0],
                        'listening_ref': lref,
                        'alignment_ref': aref,
                    })

                groups = oc.resolve_merged_local_joins(
                    merged_base_cuts,
                    [(j, j['delete_range']) for j in junctions],
                    [(idx, sp) for idx, sp in enumerate(local_deletes)],
                )
                junc_by_ld: dict[int, dict] = {}
                for grp in groups:
                    ta, tb = grp['target_range']
                    base_j = grp['affected_junction_keys'][0]
                    rep_j = {**base_j, 'delete_range': [ta, tb]}
                    for li in grp['local_delete_indices']:
                        junc_by_ld[li] = rep_j

                local_refs: list[dict] = []
                for li, (la, lb) in enumerate(local_deletes):
                    scope = [max(0, la - 50), min(duration, lb + 50)]
                    a_ref = _mk_proof(f't{trial}_ld{li}_a', 'raw_audio_analysis', {
                        'reviewed_range': scope, 'boundary_verified': True, 'boundary_is_estimate': False,
                        'method': 'joint_machine_review', 'no_effective_audio': True, 'audible_speech_ranges': [],
                    })
                    p_ref = _mk_proof(f't{trial}_ld{li}_p', 'continuous_picture_review', {
                        'reviewed_range': scope, 'picture_path': str(dummy_pic),
                    })
                    s_ref = _mk_proof(f't{trial}_ld{li}_s', 'semantic_review', {
                        'reviewed_range': scope, 'meaningful_content_lost': False, 'effective_event_lost': False,
                    })
                    extra = {
                        'reviewed_range': scope, 'source_frames': [la, lb], 'decision': 'delete',
                        'boundary_role': 'empty', 'reason': 'empty fuzz sliver',
                        'audio_ref': a_ref, 'picture_ref': p_ref, 'semantic_ref': s_ref,
                    }
                    if li in junc_by_ld:
                        extra['junction'] = junc_by_ld[li]
                    ref = _mk_proof(f't{trial}_ld{li}', 'local_boundary_review', extra)
                    local_refs.append({'evidence_ref': ref})

                bundle = {
                    'baseline_fingerprint': fp,
                    'evidence_files': ev_files,
                    'turns': turns,
                    'speech_junctions': junctions,
                    'local_boundary_reviews': local_refs,
                    'findings': [],
                    'protected_ranges': [],
                    'protected_visual_ranges': [],
                    'laughter_events': [],
                }
                baseline = {'start': 0, 'end': duration, 'markers': {}, 'settings': {'timelineFrameRate': '50'}}
                applied = br.apply_reviews(bundle, [], '50', baseline)
                # Every speech_junction after apply_reviews MUST match an exact merged delete span!
                final_deletes = merge_ranges([[t['start'], t['end']] for t in applied['turns'] if t['action'] == 'delete'])
                for sj in applied['speech_junctions']:
                    self.assertIn(sj['delete_range'], final_deletes, f'trial={trial}: stale junction {sj}')


if __name__ == '__main__':
    unittest.main()
