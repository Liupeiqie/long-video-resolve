"""Protocol B explicit proof-bound acoustic anchor binding regressions."""
from fractions import Fraction
import unittest

from subtitles import Cue, serialize, parse, sha, merge
from merge_policy import language_policy, resolve_acoustic_anchor_bindings, anchor_binding_errors
from check_merge_constraints import check
from regroup import regroup_failed


PROOF_SHA = '1' * 64


def make_plan(cues, groups, *, speakers=None, protected=None, mode='rate', **extra):
    policy = language_policy('mn')
    speakers = speakers or {c.id: 'lecturer' for c in cues}
    plan = {
        'source_sha256': sha(serialize(cues)),
        'target_language': 'mn',
        'layout': {'mode': 'mono'},
        'language_policy': policy,
        **policy,
        'mode': mode,
        'frame_rate': '25',
        'groups': [{'cue_ids': ids, 'sentence_reviewed': True} for ids in groups],
        'anchors_ms': {},
        'fixed_anchor_points_ms': [],
        'end_limit_ms': cues[-1].end + 10000,
        'merge_constraints': {
            'speakers_by_cue': speakers,
            'protected_ranges_ms': protected if protected is not None else [],
        },
    }
    plan.update(extra)
    return plan


def make_manifest(source, target, plan, report):
    return {
        'source_sha256': sha(source),
        'target_sha256': sha(target),
        'target_language': plan['target_language'],
        'language_policy': plan['language_policy'],
        'frame_rate': plan['frame_rate'],
        'groups': plan['groups'],
        'anchors_ms': plan.get('anchors_ms', {}),
        'fixed_anchor_points_ms': plan.get('fixed_anchor_points_ms', []),
        'anchor_bindings': plan.get('anchor_bindings', []),
        'acoustic_anchor_bindings': plan.get('acoustic_anchor_bindings', []),
        'duration_ms': plan['end_limit_ms'],
        'target_line_counts': report['layout']['target_line_counts'],
        **plan['merge_constraints'],
    }


def binding(cid, onset_ms, relation, *, rate='25', event_id=None, source_frame=None, extra=None):
    fps = Fraction(rate)
    ax_frame = round(Fraction(onset_ms) * fps / 1000)
    row = {
        'event_id': event_id or f'adopted-axis:speaker:{cid}:{ax_frame}',
        'cue_id': cid,
        'source_frame': ax_frame if source_frame is None else source_frame,
        'axis02_frame': ax_frame,
        'onset_ms': onset_ms,
        'relation': relation,
        'evidence_ref': f'anchor-{ax_frame}',
        'evidence_sha256': PROOF_SHA,
    }
    if extra:
        row.update(extra)
    return row


class AcousticAnchorProtocolTests(unittest.TestCase):
    def test_early_onset_1600_to_1400_passes_merge_and_checker(self):
        cues = [Cue('1', 0, 1000, ('a' * 10,)), Cue('2', 1600, 2800, ('b' * 10,))]
        src = serialize(cues)
        b = binding('2', 1400, 'early_onset')
        plan = make_plan(
            cues, [['1'], ['2']],
            speakers={'1': 'host', '2': 'lecturer'},
            protected=[[1000, 1400]],
            anchors_ms={'2': 1400},
            fixed_anchor_points_ms=[1000, 1400],
            acoustic_anchor_bindings=[b],
        )
        out, report = merge(src, plan)
        parsed = parse(out).cues
        self.assertEqual([c.start for c in parsed], [0, 1400])
        checked = check(src, out, make_manifest(src, out, plan, report))
        self.assertEqual(checked['errors'], [])

    def test_late_onset_preroll_1600_to_1800_passes_without_crosses_fixed_boundary(self):
        cues = [Cue('1', 0, 1000, ('a' * 10,)), Cue('2', 1600, 3200, ('b' * 10,))]
        src = serialize(cues)
        b = binding('2', 1800, 'late_onset_preroll')
        plan = make_plan(
            cues, [['1'], ['2']],
            speakers={'1': 'host', '2': 'lecturer'},
            anchors_ms={'2': 1800},
            fixed_anchor_points_ms=[1800],
            acoustic_anchor_bindings=[b],
        )
        out, report = merge(src, plan)
        parsed = parse(out).cues
        self.assertEqual([c.start for c in parsed], [0, 1800])
        checked = check(src, out, make_manifest(src, out, plan, report))
        self.assertEqual(checked['errors'], [])

        # Merging cue 1 and cue 2 across late_onset_preroll must still fail.
        bad_plan = make_plan(
            cues, [['1', '2']],
            speakers={'1': 'lecturer', '2': 'lecturer'},
            fixed_anchor_points_ms=[1800],
            acoustic_anchor_bindings=[b],
        )
        with self.assertRaises(ValueError):
            merge(src, bad_plan)

    def test_prev_tail_overlap_truncates_previous_group_when_display_overlap_proved(self):
        cues = [Cue('1', 0, 1500, ('a' * 10,)), Cue('2', 1600, 3200, ('b' * 10,))]
        src = serialize(cues)
        b = binding('2', 1400, 'prev_tail_overlap', extra={'display_overlap_evidence_ref': 'align-cue-1'})
        # Inherit mode clamps cue 1 end to 1400ms
        inherit_plan = make_plan(
            cues, [['1'], ['2']],
            speakers={'1': 'host', '2': 'lecturer'},
            mode='inherit',
            anchors_ms={'2': 1400},
            fixed_anchor_points_ms=[1400],
            acoustic_anchor_bindings=[b],
        )
        out_inh, _ = merge(src, inherit_plan)
        parsed_inh = parse(out_inh).cues
        self.assertEqual([(c.start, c.end) for c in parsed_inh], [(0, 1400), (1400, 3200)])

        # Rate mode enforces cue 1 end <= 1400ms and passes checker
        rate_plan = make_plan(
            cues, [['1'], ['2']],
            speakers={'1': 'host', '2': 'lecturer'},
            mode='rate',
            anchors_ms={'2': 1400},
            fixed_anchor_points_ms=[1400],
            acoustic_anchor_bindings=[b],
        )
        out_rate, report = merge(src, rate_plan)
        parsed_rate = parse(out_rate).cues
        self.assertEqual([c.start for c in parsed_rate], [0, 1400])
        self.assertLessEqual(parsed_rate[0].end, 1400)
        checked = check(src, out_rate, make_manifest(src, out_rate, rate_plan, report))
        self.assertEqual(checked['errors'], [])

    def test_prev_tail_overlap_without_display_overlap_evidence_is_rejected(self):
        cues = [Cue('1', 0, 1500, ('a' * 10,)), Cue('2', 1600, 3200, ('b' * 10,))]
        src = serialize(cues)
        b = binding('2', 1400, 'prev_tail_overlap')  # Missing display_overlap_evidence_ref!
        plan = make_plan(
            cues, [['1'], ['2']],
            speakers={'1': 'host', '2': 'lecturer'},
            anchors_ms={'2': 1400},
            acoustic_anchor_bindings=[b],
        )
        with self.assertRaisesRegex(ValueError, 'anchor_overlap_requires_review:2'):
            merge(src, plan)

    def test_unverified_bare_anchor_rebind_still_rejected(self):
        cues = [Cue('1', 0, 1000, ('a' * 10,)), Cue('2', 1600, 2800, ('b' * 10,))]
        src = serialize(cues)
        plan = make_plan(
            cues, [['1'], ['2']],
            speakers={'1': 'host', '2': 'lecturer'},
            anchors_ms={'2': 1400},
        )
        with self.assertRaises(ValueError):
            merge(src, plan)

    def test_anchor_outside_cue_and_bad_evidence_and_frame_mismatch_rejected(self):
        cues = [Cue('1', 0, 1000, ('a' * 10,)), Cue('2', 1600, 2800, ('b' * 10,))]
        # onset >= cue.end
        r1 = resolve_acoustic_anchor_bindings(cues, [binding('2', 2800, 'late_onset_preroll')], '25')
        self.assertIn('anchor_outside_bound_cue:2', r1['errors'])
        # bad evidence sha
        bad_sha = binding('2', 1400, 'early_onset', extra={'evidence_sha256': 'not-a-sha'})
        r2 = resolve_acoustic_anchor_bindings(cues, [bad_sha], '25')
        self.assertIn('acoustic_anchor_missing_evidence:2', r2['errors'])
        # axis02_frame mismatch against frame_rate
        bad_frame = binding('2', 1400, 'early_onset', extra={'axis02_frame': 99})
        r3 = resolve_acoustic_anchor_bindings(cues, [bad_frame], '25')
        self.assertIn('acoustic_anchor_frame_ms_mismatch:2', r3['errors'])
        # early_onset colliding with prev cue end must require prev_tail_overlap
        cues_ov = [Cue('1', 0, 1500, ('a' * 10,)), Cue('2', 1600, 2800, ('b' * 10,))]
        r4 = resolve_acoustic_anchor_bindings(cues_ov, [binding('2', 1400, 'early_onset')], '25')
        self.assertIn('acoustic_anchor_requires_prev_tail_overlap:2', r4['errors'])

    def test_regroup_preserves_late_onset_preroll_and_prev_tail_overlap(self):
        # Cue 2 has late_onset_preroll at 1800ms; cues 2 & 3 belong to lecturer and cue 2 overflows into cue 3.
        cues = [
            Cue('1', 0, 1000, ('a' * 8,)),
            Cue('2', 1600, 2600, ('b' * 20,)),
            Cue('3', 2800, 6000, ('c' * 5,)),
        ]
        src = serialize(cues)
        b = binding('2', 1800, 'late_onset_preroll')
        policy = language_policy('mn')
        common = {
            'layout': {'mode': 'mono'},
            'frame_rate': '25',
            'anchors_ms': {'2': 1800},
            'fixed_anchor_points_ms': [1800],
            'acoustic_anchor_bindings': [b],
            'merge_constraints': {
                'speakers_by_cue': {'1': 'host', '2': 'lecturer', '3': 'lecturer'},
                'protected_ranges_ms': [],
            },
            'groups': [
                {'cue_ids': ['1'], 'sentence_reviewed': True},
                {'cue_ids': ['2'], 'sentence_reviewed': True},
                {'cue_ids': ['3'], 'sentence_reviewed': True},
            ],
        }
        regrouped, audit = regroup_failed(src, common, policy, {}, 12000)
        self.assertEqual(audit['unresolved'], [])
        self.assertEqual([g['cue_ids'] for g in regrouped], [['1'], ['2', '3']])
        plan = make_plan(
            cues, [g['cue_ids'] for g in regrouped],
            speakers=common['merge_constraints']['speakers_by_cue'],
            anchors_ms=common['anchors_ms'],
            fixed_anchor_points_ms=common['fixed_anchor_points_ms'],
            acoustic_anchor_bindings=[b],
        )
        out, report = merge(src, plan)
        self.assertEqual([c.start for c in parse(out).cues], [0, 1800])
        self.assertEqual(check(src, out, make_manifest(src, out, plan, report))['errors'], [])

    def test_anchor_binding_errors_detects_unclamped_prev_tail(self):
        cues = [Cue('1', 0, 1500, ('a' * 10,)), Cue('2', 1600, 3200, ('b' * 10,))]
        b = binding('2', 1400, 'prev_tail_overlap', extra={'display_overlap_evidence_ref': 'align-cue-1'})
        groups = [{'cue_ids': ['1']}, {'cue_ids': ['2']}]
        bad_output = [Cue('1', 0, 1500, ('a' * 10,)), Cue('2', 1400, 2400, ('b' * 10,))]
        errs = anchor_binding_errors(cues, groups, bad_output, {'2': 1400}, [1400], '25', (), [b])
        self.assertIn('anchor_prev_tail_not_clamped:2', errs)


if __name__ == '__main__':
    unittest.main()
