"""One deterministic shared padding map from reviewed subtitle text; offline only."""
from copy import deepcopy
from fractions import Fraction
import hashlib
import json
import unittest

import shared_padding as p
from subtitles import Cue, serialize, parse


class SharedPaddingTests(unittest.TestCase):
    def setUp(self):
        self.binding = {'timeline_id': 'adopted-02', 'source_srt_sha256': 'same-approved-source'}
        self.cues = {'1': [0, 100], '2': [100, 200], '3': [200, 300]}
        self.points = [self.point('end-1', 100, '1'), self.point('end-2', 200, '2')]

    def point(self, name, frame, cid):
        return {'id': name, 'frame': frame, 'kind': 'lecture_sentence_end',
                'role': 'lecturer', 'confirmed': True, 'evidence_ref': 'reviewed-sentence:' + cid,
                'source_cue_ids': [cid], 'binding': self.binding}

    def request(self, language='id', units=75, interval=(0, 100), point='end-1', cid='1', **group_extra):
        return {'binding': self.binding, 'language_code': language,
                'interval_frames': list(interval), 'safe_point_id': point,
                'groups': [{'source_cue_ids': [cid], 'target_lines': ['a' * units], **group_extra}]}

    def build(self, requests=(), **extra):
        kwargs = {'safe_points': self.points, 'cue_ranges': self.cues}
        kwargs.update(extra)
        return p.build_plan(self.binding, '25', 300, list(requests), **kwargs)

    def test_multilanguage_same_point_uses_maximum_not_sum(self):
        value = self.build([self.request('id', 75), self.request('mg', 91)])
        self.assertEqual([(r['language_code'], r['deficit_frames']) for r in value['requests']], [('id', 50), ('mg', 75)])
        self.assertEqual(value['entries'], [{'before_frame': 100, 'frames': 75,
                                           'languages': ['id', 'mg'], 'safe_point_ids': ['end-1'],
                                           'derived_frames': [100, 175]}])
        self.assertEqual(value['source_frames'], 300)
        self.assertEqual(value['frames'], 375)
        self.assertEqual(p.validate_plan(value, self.binding), value)

    def test_actual_onset_release_is_not_treated_as_free_earlier_time(self):
        cues = {'1': [50, 100]}
        value = self.build([self.request('id', 30)], cue_ranges=cues, safe_points=[self.points[0]])
        self.assertEqual(value['requests'][0]['speech_frames'], 60)
        self.assertEqual(value['requests'][0]['deficit_frames'], 10)

    def test_overlapping_language_intervals_with_different_grouping_are_allowed(self):
        first = self.request('id', 75, interval=(0, 200), point='end-2', cid='2')
        first['groups'] = [{'source_cue_ids': ['1'], 'target_lines': ['a' * 75]},
                           {'source_cue_ids': ['2'], 'target_lines': ['b' * 50]}]
        second = self.request('mg', 91, interval=(100, 200), point='end-2', cid='2')
        value = self.build([first, second])
        self.assertEqual(value['entries'][0]['frames'], 75)
        self.assertEqual(value['entries'][0]['before_frame'], 200)

    def test_fractional_frame_deficit_rounds_up(self):
        value = p.build_plan(self.binding, '30000/1001', 10, [
            self.request('id', 1, interval=(0, 1))],
            cue_ranges={'1': [0, 1]}, safe_points=[self.point('end-1', 1, '1')])
        self.assertEqual(value['requests'][0]['required_frames'], 3)
        self.assertEqual(value['entries'][0]['frames'], 2)

    def test_multiple_entries_use_original_coordinates_and_accumulated_derived_ranges(self):
        value = self.build([self.request('id', 75),
                            self.request('id', 60, interval=(100, 200), point='end-2', cid='2')])
        self.assertEqual([e['derived_frames'] for e in value['entries']], [[100, 150], [250, 270]])
        self.assertEqual(p.map_frame(value, 100, 'before'), 100)
        self.assertEqual(p.map_frame(value, 100, 'after'), 150)
        self.assertEqual(p.map_frame(value, 200, 'before'), 250)
        self.assertEqual(p.map_frame(value, 200, 'after'), 270)
        self.assertEqual(p.map_frame(value, 300), 370)

    def test_half_open_ranges_exclude_insertion_at_each_cue_boundary(self):
        value = self.build([self.request()])
        self.assertEqual(p.map_ranges(value, [[0, 100], [100, 200]]), [[0, 100], [150, 250]])
        self.assertEqual(p.map_range(value, [100, 200]), [150, 250])
        self.assertEqual(p.map_ranges(value, [[0, 200]], split=True), [[0, 100], [150, 250]])

    def test_identity_map_preserves_exact_milliseconds_and_input_range_order(self):
        value = self.build([], safe_points=[])
        self.assertEqual(value['entries'], [])
        self.assertEqual(p.map_frame(value, 23), 23)
        self.assertEqual(p.map_ms(value, 1001), 1001)
        self.assertEqual(p.map_ranges(value, [[100, 200], [0, 100]]), [[100, 200], [0, 100]])
        raw = serialize([Cue('7', 1, 1001, ('原文。',))])
        self.assertEqual(p.remap_srt(value, raw), raw)

    def test_remap_srt_keeps_original_ids_text_and_gaps_without_covering_black(self):
        value = self.build([self.request()])
        raw = serialize([Cue('7', 0, 4000, ('原文。',)), Cue('9', 4000, 8000, ('next line', '中文'))])
        result = parse(p.remap_srt(value, raw)).cues
        self.assertEqual([(c.id, c.start, c.end, c.lines) for c in result],
                         [('7', 0, 4000, ('原文。',)), ('9', 6000, 10000, ('next line', '中文'))])

    def test_remap_rejects_subtitle_that_would_cover_inserted_black(self):
        value = self.build([self.request()])
        with self.assertRaisesRegex(ValueError, '字幕内部'):
            p.remap_srt(value, serialize([Cue('1', 0, 8000, ('not safely split',))]))

    def test_hash_is_reproducible_and_input_order_independent(self):
        a = self.request('id', 75); b = self.request('mg', 91)
        first = self.build([a, b]); second = self.build([b, a], safe_points=list(reversed(self.points)))
        self.assertEqual(first, second)

    def test_negative_duplicate_out_of_range_and_manual_deficit_are_rejected(self):
        invalid = []
        request = self.request(); request['frames'] = 10; invalid.append(request)
        request = self.request(); request['interval_frames'] = [-1, 100]; invalid.append(request)
        request = self.request(); request['interval_frames'] = [0, 301]; invalid.append(request)
        request = self.request(); request['groups'][0]['start_frame'] = -1; invalid.append(request)
        for request in invalid:
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.build([request])
        with self.assertRaisesRegex(ValueError, '重复'):
            self.build([self.request(), self.request()])

    def test_wrong_binding_and_unknown_source_cue_are_rejected(self):
        request = self.request(); request['binding'] = {'timeline_id': 'wrong'}
        with self.assertRaisesRegex(ValueError, '来源版本'):
            self.build([request])
        points = deepcopy(self.points); points[0]['binding'] = {'timeline_id': 'wrong'}
        with self.assertRaisesRegex(ValueError, '来源版本'):
            self.build([self.request()], safe_points=points)
        request = self.request(); request['groups'][0]['source_cue_ids'] = ['999']
        with self.assertRaisesRegex(ValueError, '未知原cue'):
            self.build([request])

    def test_nonreviewed_or_nonlecture_safe_point_is_rejected(self):
        for key, replacement in [('confirmed', False), ('kind', 'ordinary_scene_cut'), ('evidence_ref', ''), ('role', '')]:
            points = deepcopy(self.points); points[0][key] = replacement
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.build([self.request()], safe_points=points)

    def test_padding_point_inside_cue_protection_or_insert_is_rejected(self):
        for extra in ({'protected_ranges': [[90, 110]]}, {'insert_ranges': [[90, 110]]},
                      {'cue_ranges': {**self.cues, '4': [90, 110]}}):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, '内部'):
                self.build([self.request()], **extra)

    def test_request_cannot_cross_fixed_anchor(self):
        request = self.request(interval=(0, 200), point='end-2', cid='2')
        request['groups'] = [{'source_cue_ids': ['1', '2'], 'target_lines': ['a' * 150]}]
        with self.assertRaisesRegex(ValueError, '固定锚点'):
            self.build([request], anchors=[100])

    def test_long_group_does_not_bypass_existing_duration_rule(self):
        with self.assertRaisesRegex(ValueError, '分组时长'):
            self.build([self.request('id', 2000)])

    def test_group_coverage_and_order_cannot_be_changed(self):
        request = self.request(interval=(0, 200), point='end-2', cid='2')
        with self.assertRaisesRegex(ValueError, '完整覆盖'):
            self.build([request])
        request['groups'] = [{'source_cue_ids': ['2', '1'], 'target_lines': ['a' * 100]}]
        with self.assertRaisesRegex(ValueError, '顺序'):
            self.build([request])

    def test_mapping_rejects_modified_hash_and_recomputed_but_forged_entries(self):
        value = self.build([self.request()]); changed = deepcopy(value)
        changed['entries'][0]['frames'] += 1
        with self.assertRaisesRegex(ValueError, '内容校验'):
            p.map_frame(changed, 200)
        body = {k: v for k, v in changed.items() if k != 'plan_sha256'}
        changed['plan_sha256'] = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                                         separators=(',', ':')).encode()).hexdigest()
        with self.assertRaisesRegex(ValueError, '需求最大值'):
            p.validate_plan(changed)

    def test_validate_plan_binds_current_source_and_checks_demand_arithmetic(self):
        value = self.build([self.request()])
        with self.assertRaisesRegex(ValueError, '来源版本'):
            p.validate_plan(value, {'timeline_id': 'another'})
        value['requests'][0]['deficit_frames'] += 1
        body = {k: v for k, v in value.items() if k != 'plan_sha256'}
        value['plan_sha256'] = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                                       separators=(',', ':')).encode()).hexdigest()
        with self.assertRaisesRegex(ValueError, '计算证明'):
            p.validate_plan(value)

    def test_map_side_and_original_bounds_are_strict(self):
        value = self.build([self.request()])
        for frame in (-1, 301, True):
            with self.subTest(frame=frame), self.assertRaises(ValueError):p.map_frame(value, frame)
        with self.assertRaisesRegex(ValueError, 'before或after'):p.map_frame(value, 100, 'middle')


if __name__ == '__main__':
    unittest.main()
