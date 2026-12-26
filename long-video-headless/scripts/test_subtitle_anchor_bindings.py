"""Fixed adopted-axis cue/event identity and frame regressions; no media or SDK."""
from fractions import Fraction
import unittest

from subtitles import Cue, serialize, parse, sha, merge
from merge_policy import anchor_binding_errors, language_policy
from check_merge_constraints import check


def plan_for(cues, groups, **extra):
    policy = language_policy('mn')
    plan = {'source_sha256': sha(serialize(cues)), 'target_language': 'mn',
            'layout': {'mode': 'mono'}, 'language_policy': policy, **policy,
            'mode': 'rate', 'groups': [{'cue_ids': ids, 'sentence_reviewed': True} for ids in groups],
            'anchors_ms': {}, 'fixed_anchor_points_ms': [], 'end_limit_ms': cues[-1].end + 10000,
            'merge_constraints': {'speakers_by_cue': {c.id: 'lecturer' for c in cues},
                                  'protected_ranges_ms': []}}
    plan.update(extra)
    return plan


def checker_manifest(source, target, plan, report=None):
    result = {'source_sha256': sha(source), 'target_sha256': sha(target), 'target_language': 'mn',
              'language_policy': plan['language_policy'], 'groups': plan['groups'],
              'anchors_ms': plan.get('anchors_ms', {}),
              'fixed_anchor_points_ms': plan.get('fixed_anchor_points_ms', []),
              'anchor_bindings': plan.get('anchor_bindings', []), 'duration_ms': plan['end_limit_ms'],
              **plan['merge_constraints']}
    if 'frame_rate' in plan:
        result['frame_rate'] = plan['frame_rate']
    if report is not None:
        result['target_line_counts'] = report['layout']['target_line_counts']
    return result


class SubtitleAnchorBindingTests(unittest.TestCase):
    def test_generator_and_checker_keep_absolute_anchor_frame_at_supported_rates(self):
        for rate in ('25', '50', '24000/1001', '30000/1001'):
            with self.subTest(rate=rate):
                frame = 123
                start = round(Fraction(frame * 1000) / Fraction(rate))
                cues = [Cue('7', start, start + 800, ('a' * 10,))]
                plan = plan_for(cues, [['7']], frame_rate=rate,
                                anchors_ms={'7': start}, fixed_anchor_points_ms=[start],
                                anchor_bindings=[{'cue_id': '7', 'frame': frame,
                                                  'event_id': 'adopted-axis:speech-onset'}])
                source = serialize(cues)
                target, report = merge(source, plan)
                self.assertEqual(parse(target).cues[0].start, start)
                result = check(source, target, checker_manifest(source, target, plan, report))
                self.assertEqual(result['errors'], [])

    def test_declared_anchor_cannot_rebind_original_cue_start(self):
        cues = [Cue('1', 0, 800, ('a' * 10,)), Cue('2', 2000, 2800, ('b' * 10,))]
        groups = [{'cue_ids': ['1']}, {'cue_ids': ['2']}]
        output = [cues[0], Cue('2', 2100, 2900, cues[1].lines)]
        errors = anchor_binding_errors(cues, groups, output, {'2': 2100}, [], '25')
        self.assertIn('anchor_source_rebound:2', errors)
        plan = plan_for(cues, [['1'], ['2']], anchors_ms={'2': 2100})
        with self.assertRaises(ValueError):
            merge(serialize(cues), plan)

    def test_matching_time_on_another_group_does_not_preserve_anchor_identity(self):
        cues = [Cue('1', 0, 1000, ('a',)), Cue('2', 2000, 3000, ('b',)),
                Cue('3', 4000, 5000, ('c',))]
        groups = [{'cue_ids': ['1']}, {'cue_ids': ['2']}, {'cue_ids': ['3']}]
        output = [cues[0], Cue('2', 4000, 4500, ('b',)), Cue('3', 5000, 5500, ('c',))]
        errors = anchor_binding_errors(cues, groups, output, [4000], [], '25')
        self.assertIn('anchor_start_moved:3:4000', errors)
        self.assertIn('anchor_frame_moved:3', errors)

    def test_anchor_source_cue_must_remain_its_own_group_start(self):
        cues = [Cue('1', 0, 1000, ('a',)), Cue('2', 2000, 3000, ('b',))]
        errors = anchor_binding_errors(cues, [{'cue_ids': ['1', '2']}],
                                       [Cue('1', 2000, 3000, ('a', 'b'))], [2000])
        self.assertIn('anchor_source_not_group_start:2', errors)

    def test_explicit_frame_binding_cannot_be_shifted_one_frame(self):
        cues = [Cue('1', 1000, 1800, ('a' * 10,))]
        plan = plan_for(cues, [['1']], frame_rate='25',
                        anchor_bindings=[{'cue_id': '1', 'frame': 26, 'event_id': 'onset'}])
        with self.assertRaisesRegex(ValueError, 'anchor_source_frame_mismatch:1:26'):
            merge(serialize(cues), plan)

    def test_duplicate_event_id_cannot_name_two_source_events(self):
        cues = [Cue('1', 0, 1000, ('a',)), Cue('2', 2000, 3000, ('b',))]
        errors = anchor_binding_errors(cues, [{'cue_ids': ['1']}, {'cue_ids': ['2']}], cues,
                                       {}, [], '25', [{'cue_id': '1', 'frame': 0, 'event_id': 'same'},
                                                      {'cue_id': '2', 'frame': 50, 'event_id': 'same'}])
        self.assertIn('anchor_event_rebound:same', errors)

    def test_hard_point_in_subtitle_gap_does_not_invent_group_start(self):
        cues = [Cue('1', 0, 800, ('a' * 10,)), Cue('2', 1200, 2000, ('b' * 10,))]
        plan = plan_for(cues, [['1'], ['2']], fixed_anchor_points_ms=[1000])
        source = serialize(cues)
        target, report = merge(source, plan)
        for anchors in ({}, [1000]):
            manifest = checker_manifest(source, target, plan, report)
            manifest['anchors_ms'] = anchors
            self.assertEqual(check(source, target, manifest)['errors'], [])

    def test_independent_checker_reads_fixed_anchor_points_not_just_legacy_list(self):
        cues = [Cue('1', 0, 1800, ('a' * 25,)), Cue('2', 2200, 4000, ('b' * 25,))]
        plan = plan_for(cues, [['1', '2']], fixed_anchor_points_ms=[2000])
        source = serialize(cues)
        target = serialize([Cue('1', 0, 4000, ('a' * 25, 'b' * 25))])
        result = check(source, target, checker_manifest(source, target, plan))
        self.assertEqual(result['status'], 'fail')
        self.assertTrue(any('crosses_fixed_boundary:2000' in e for e in result['errors']))

    def test_unanchored_safe_movement_is_not_promoted_to_new_anchor(self):
        cues = [Cue('1', 0, 800, ('a' * 10,)), Cue('2', 2000, 2800, ('b' * 10,))]
        plan = plan_for(cues, [['1'], ['2']], frame_rate='25')
        plan['groups'][1]['start_ms'] = 1800
        source = serialize(cues)
        target, report = merge(source, plan)
        self.assertEqual(parse(target).cues[1].start, 1800)
        self.assertEqual(check(source, target, checker_manifest(source, target, plan, report))['errors'], [])

    def test_independent_checker_preserves_reviewed_special_sentence_boundaries(self):
        cues = [Cue('1', 0, 800, ('a' * 10,)), Cue('2', 1000, 1800, ('b' * 10,))]
        plan = plan_for(cues, [['1', '2']])
        plan['merge_constraints'].update(single_sentence_cue_ids=['1', '2'],
                                          sentence_ids_by_cue={'1': 'sentence-a', '2': 'sentence-b'})
        source = serialize(cues)
        target = serialize([Cue('1', 0, 1600, ('a' * 10, 'b' * 10))])
        result = check(source, target, checker_manifest(source, target, plan))
        self.assertTrue(any(e.startswith('sentence_group_boundary:') for e in result['errors']))

    def test_explicit_frame_binding_requires_frame_rate(self):
        cues = [Cue('1', 0, 800, ('a' * 10,))]
        errors = anchor_binding_errors(cues, [{'cue_ids': ['1']}], cues, {}, [], None,
                                       [{'cue_id': '1', 'frame': 0}])
        self.assertIn('anchor_binding_requires_frame_rate', errors)


if __name__ == '__main__':
    unittest.main()
