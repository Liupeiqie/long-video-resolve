"""Borrow guards reuse source-bound audio without loosening real-frame evidence."""
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
import unittest
from unittest.mock import patch

from delivery_plan import _borrow_guard
from interpretation_review import voiced_windows
from speech_evidence import RATE, audio_binding


class BorrowCacheGuardTests(unittest.TestCase):
    def setUp(self):
        self.run = Path('/offline/run')
        self.course = Path('/offline/course.json')
        self.fps = Fraction(25)
        self.manifest = {'source': {'path': '/offline/original.mov', 'identity': {'sha256': 'fixture'},
                                    'rate': '25', 'frames': 2500}, 'srt': 'aligned-current.srt'}
        self.signal = {'course_sha256': 'older-subtitle-version', 'audio_binding': audio_binding(self.manifest),
                       'sample_rate': RATE, 'source_frames': 2500,
                       'channels': {name: {'samples': RATE * 100, 'interval_samples': [[0, RATE * 100]]}
                                    for name in ('mix', 'left', 'right')}}
        self.shots = {'course_sha256': 'current-course',
                      'shots': [{'class': 'lecturer', 'start': 0, 'end': 2500}]}
        self.edit = {'deleted': [], 'retained': [[0, 2500, 0, 1]]}
        row = {'track': 1, 'path': '/offline/original.mov', 'src': 0, 'start': 0, 'end': 2500}
        self.snapshot = {'tracks': {'video': [deepcopy(row)], 'audio': [deepcopy(row)]}}
        self.constraints = {'picture_windows_by_role': {'lecturer': {
            'mode': 'on_screen', 'evidence_ref': 'verified-synthetic',
            'allowed_ranges_ms': [[0, 100000]], 'forbidden_ranges_ms': []}}}
        self.turns = [{'start': 0, 'end': 2500, 'role_confirmed': True, 'actual_speakers': ['lecturer'],
                       'action': 'keep', 'purpose': 'lecture'}]
        self.protected = {'points': {0}, 'regions': []}
        self.anchors = {}

    def guard(self, cache=None, group='2'):
        return _borrow_guard(self.run, self.course, self.edit, self.snapshot, self.fps,
                             self.constraints, self.turns, self.protected,
                             [{'role': 'lecturer', 'cue_ids': [group]}], self.anchors,
                             evidence_cache=cache)

    def load(self, path):
        return {self.run / 'scenes.json': self.shots, self.run / 'speech.json': self.signal,
                self.course: self.manifest}[path]

    def check(self, start=4000, old=6000):
        with patch('delivery_plan.load', side_effect=self.load), patch('delivery_plan.sha', return_value='current-course'):
            return self.guard()(0, start, old, {'evidence': 'reviewed same-role source window'})

    def test_subtitle_version_change_reuses_same_original_audio(self):
        self.assertIsNone(self.check())

    def test_changed_physical_source_rejects_old_audio_binding(self):
        self.manifest['source']['identity'] = {'sha256': 'changed'}
        self.assertIsNotNone(self.check())

    def test_source_frame_count_must_match_even_with_audio_binding(self):
        self.signal['source_frames'] -= 1
        self.assertIsNotNone(self.check())

    def test_scene_classification_still_needs_current_course(self):
        self.shots['course_sha256'] = 'older-subtitle-version'
        self.assertIsNotNone(self.check())

    def test_unbound_legacy_cache_needs_exact_course_hash(self):
        self.signal.pop('audio_binding')
        self.assertIsNotNone(self.check())
        self.signal['course_sha256'] = 'current-course'
        self.assertIsNone(self.check())

    def test_all_actual_audio_channels_are_required(self):
        self.signal['channels'].pop('right')
        self.assertIsNotNone(self.check())

    def test_invalid_non_mix_sample_range_is_not_ignored(self):
        self.signal['channels']['right']['interval_samples'] = [[0, RATE * 100 + 1]]
        self.assertIsNotNone(self.check())

    def test_subframe_voice_start_is_not_rounded_outward_for_borrowing(self):
        self.signal['channels']['mix']['interval_samples'] = [[1, RATE * 100]]
        # Shared inventory intentionally covers touched frames; borrowing must
        # retain its stricter ceil-start rule so no silence edge qualifies.
        self.assertEqual(voiced_windows(self.signal, self.manifest, 'current-course')['mix'][0][0], 0)
        self.assertIsNotNone(self.check(0, 80))

    def test_subframe_voice_end_is_not_rounded_outward_for_borrowing(self):
        self.signal['channels']['mix']['interval_samples'] = [[0, 1279]]
        self.assertEqual(voiced_windows(self.signal, self.manifest, 'current-course')['mix'][0][1], 2)
        self.assertIsNotNone(self.check(0, 80))

    def test_audio_source_frame_mapping_must_match_the_actual_axis(self):
        self.snapshot['tracks']['audio'][0]['src'] = 1
        self.assertIsNotNone(self.check())

    def test_v2_covering_the_borrowed_range_still_rejects(self):
        self.snapshot['tracks']['video'].append({'track': 2, 'start': 100, 'end': 150})
        self.assertIsNotNone(self.check())

    def test_multiple_candidate_groups_share_only_one_physical_read(self):
        cache = {}
        with patch('delivery_plan.load', side_effect=self.load) as load, \
                patch('delivery_plan.sha', return_value='current-course') as sha, \
                patch('interpretation_review.voiced_windows', wraps=voiced_windows) as validate:
            self.assertIsNone(self.guard(cache, '2')(0, 4000, 6000, {}))
            self.assertIsNone(self.guard(cache, '3')(0, 6000, 8000, {}))
        self.assertEqual(load.call_count, 3)
        self.assertEqual(sha.call_count, 1)
        self.assertEqual(validate.call_count, 1)

    def test_a_new_axis_context_cannot_reuse_the_old_physical_guard(self):
        cache = {}
        with patch('delivery_plan.load', side_effect=self.load) as load, \
                patch('delivery_plan.sha', return_value='current-course'):
            self.assertIsNone(self.guard(cache)(0, 4000, 6000, {}))
            self.snapshot = deepcopy(self.snapshot)
            self.snapshot['tracks']['audio'][0]['src'] = 1
            self.assertIsNotNone(self.guard(cache)(0, 4000, 6000, {}))
        self.assertEqual(load.call_count, 6)

    def test_failed_physical_binding_is_read_only_once_for_local_candidates(self):
        cache = {}
        self.manifest['source']['identity'] = {'sha256': 'different-source'}
        with patch('delivery_plan.load', side_effect=self.load) as load, \
                patch('delivery_plan.sha', return_value='current-course'), \
                patch('interpretation_review.voiced_windows', wraps=voiced_windows) as validate:
            first = self.guard(cache, '2')(0, 4000, 6000, {})
            self.assertIsNotNone(first)
            self.assertEqual(self.guard(cache, '3')(0, 6000, 8000, {}), first)
        self.assertEqual(load.call_count, 3)
        self.assertEqual(validate.call_count, 1)

    def test_declared_protected_picture_rejects_before_reading_audio(self):
        self.protected['regions'] = [[4000, 5000]]
        with patch('delivery_plan.load', side_effect=AssertionError('protected input must not load media evidence')):
            self.assertIsNotNone(self.guard()(0, 4000, 6000, {}))


if __name__ == '__main__':
    unittest.main()
