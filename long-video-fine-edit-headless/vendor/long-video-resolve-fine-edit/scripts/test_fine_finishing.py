"""Offline geometry, protection and sync checks; no Resolve or real listening claims."""
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import fine_finishing as f
from delivery_plan import record
from resolve_revision import fingerprint


def fixture(root, rate='25'):
    asset = root / 'audience.mov'
    asset.write_bytes(b'offline asset fixture')
    handoff = {'handoff_id': 'h', 'language': '希伯来语', 'binding': {'project_id': 'p'},
               'audience': [{'media': record(asset), 'source_frames': [900, 1100], 'source_rate': rate}]}
    process = {'handoff_id': 'h', 'project_id': 'p', 'timeline_id': 't'}
    audio = {'track': 1, 'path': 'native-applause.mov', 'src': 12, 'start': 1000, 'end': 1040}
    snap = {'project_id': 'p', 'timeline_id': 't', 'start': 1000, 'end': 1400,
            'provenance': 'resolve-sdk-live', 'settings': {'timelineFrameRate': rate}, 'track_meta': {},
            'tracks': {'audio': [audio], 'video': [], 'subtitle': [
                {'track': 1, 'name': '目标语\n中文', 'start': 1080, 'end': 1124},
                {'track': 1, 'name': '第二句', 'start': 1180, 'end': 1220},
                {'track': 2, 'name': '旧稿不应采用', 'start': 1101, 'end': 1159}]}, 'markers': {}}
    snap['fingerprint'] = fingerprint(snap)
    review = {'binding': {'handoff_id': 'h', 'language': '希伯来语', 'project_id': 'p', 'timeline_id': 't',
                          'timeline_revision': snap['fingerprint']}, 'main_frames': [1000, 1400],
              'subtitle_track': 1, 'final_subtitle_track_verified': True,
              'all_final_subtitle_clips_enabled': True,
              'subtitle_track_evidence': 'Synthetic enabled-track readback, not live playback.',
              'fades': [{'id': 'applause', 'clip': deepcopy(audio), 'safe_in': [1000, 1008],
                         'safe_out': [1032, 1040], 'protected': [[1008, 1032]],
                         'evidence': 'Synthetic safe handles, not acoustic verification.'}],
              'cutaways': [{'id': 'audience-1', 'media': record(asset), 'frames': [1100, 1160],
                            'source_frames': [30, 90], 'safe_source_frames': [0, 200],
                            'safe_timeline_frames': [1080, 1200], 'cover_frames': [1130, 1140],
                            'evidence': 'Synthetic verified cover window, not visual review.'}]}
    return handoff, process, snap, review


class FinishingPlans(unittest.TestCase):
    def test_one_edge_is_enough_and_all_other_sync_inputs_are_unchanged(self):
        with TemporaryDirectory() as tmp:
            args = fixture(Path(tmp)); before = deepcopy(args)
            plan = f.make_plan(*args)
            self.assertFalse(plan['applied'])
            self.assertEqual(args, before)
            cut = plan['cutaways'][0]
            self.assertEqual(cut['frames'], [1080, 1160])
            self.assertEqual(cut['source_frames'], [10, 90])
            self.assertEqual(cut['aligned_edges'], ['start'])
            self.assertTrue(cut['video_only'])
            self.assertEqual(plan['audio_fades'][0]['fade_in_frames'], 8)
            self.assertEqual(plan['audio_fades'][0]['fade_out_frames'], 8)

    def test_end_only_alignment_and_protected_cover_not_trimmed(self):
        with TemporaryDirectory() as tmp:
            h, p, s, r = fixture(Path(tmp))
            r['cutaways'][0]['safe_timeline_frames'] = [1100, 1200]
            plan = f.make_plan(h, p, s, r)
            self.assertEqual(plan['cutaways'][0]['frames'], [1100, 1180])
            self.assertEqual(plan['cutaways'][0]['source_frames'], [30, 110])
            self.assertEqual(plan['cutaways'][0]['aligned_edges'], ['end'])

    def test_already_aligned_edge_does_not_force_the_other_edge(self):
        with TemporaryDirectory() as tmp:
            h, p, s, r = fixture(Path(tmp))
            r['cutaways'][0].update(frames=[1080, 1140], source_frames=[30, 90])
            result = f.make_plan(h, p, s, r)['cutaways'][0]
            self.assertEqual(result['frames'], [1080, 1140])
            self.assertEqual(result['aligned_edges'], ['start'])

    def test_no_safe_caption_edge_keeps_a_valid_visual_exception(self):
        with TemporaryDirectory() as tmp:
            h, p, s, r = fixture(Path(tmp))
            r['cutaways'][0]['safe_source_frames'] = [30, 90]
            r['cutaways'][0]['cover_frames'] = [1100, 1160]
            result = f.make_plan(h, p, s, r)['cutaways'][0]
            self.assertEqual(result['status'], 'retained-exception')
            self.assertEqual(result['frames'], [1100, 1160])
            self.assertEqual(result['aligned_edges'], [])

    def test_8_frames_is_native_frame_count_at_different_rates(self):
        for rate in ('25', '50', '30000/1001'):
            with self.subTest(rate=rate), TemporaryDirectory() as tmp:
                plan = f.make_plan(*fixture(Path(tmp), rate))
                self.assertEqual(plan['audio_fades'][0]['fade_in_frames'], 8)
        self.assertEqual(f.silence_bounds(100, 150, Fraction(25)), (109, 147))
        self.assertEqual(f.silence_bounds(100, 150, Fraction(50)), (111, 145))

    def test_insufficient_fade_handles_or_speech_are_reported_without_faking_8(self):
        with TemporaryDirectory() as tmp:
            h, p, s, r = fixture(Path(tmp))
            for update in ({'safe_in': [1000, 1007]}, {'protected': [[1007, 1032]]}):
                review = deepcopy(r); review['fades'][0].update(update)
                result = f.make_plan(h, p, s, review)['audio_fades'][0]
                self.assertEqual(result['status'], 'needs-review')
                self.assertIsNone(result['fade_in_frames'])

    def test_bad_assets_revision_or_unverified_final_subtitle_track_are_rejected(self):
        with TemporaryDirectory() as tmp:
            h, p, s, r = fixture(Path(tmp))
            cases = [('binding', {**r['binding'], 'timeline_revision': 'old'}),
                     ('final_subtitle_track_verified', False), ('all_final_subtitle_clips_enabled', False)]
            for key, value in cases:
                review = deepcopy(r); review[key] = value
                with self.assertRaises(ValueError): f.make_plan(h, p, s, review)
            r['cutaways'][0]['media']['sha256'] = 'bad'
            with self.assertRaises(ValueError): f.make_plan(h, p, s, r)

    def test_overlapping_cutaways_and_wrong_asset_rate_are_rejected(self):
        with TemporaryDirectory() as tmp:
            h, p, s, r = fixture(Path(tmp))
            r['cutaways'].append({**deepcopy(r['cutaways'][0]), 'id': 'overlap'})
            with self.assertRaisesRegex(ValueError, '重叠'): f.make_plan(h, p, s, r)
            r['cutaways'].pop(); h['audience'][0]['source_rate'] = '50'
            with self.assertRaisesRegex(ValueError, '帧率'): f.make_plan(h, p, s, r)

    def test_unified_entry_writes_same_offline_plan_on_rerun_without_sdk(self):
        from contextlib import redirect_stdout
        import io
        import json
        from unittest.mock import patch
        import fine_edit
        with TemporaryDirectory() as tmp:
            root = Path(tmp); h, p, s, r = fixture(root)
            for name, value in (('process', p), ('snapshot', s), ('review', r)):
                (root / (name + '.json')).write_text(json.dumps(value))
            argv = ['fine_edit.py', 'finishing-plan', '--handoff', str(root / 'handoff.json'),
                    '--snapshot', str(root / 'snapshot.json'), '--review', str(root / 'review.json')]
            outputs = []
            for _ in range(2):
                stream = io.StringIO()
                with patch.object(fine_edit, 'read_handoff', return_value=(h, {})), \
                     patch.object(fine_edit, 'sdk_lock', side_effect=AssertionError('must not connect SDK')), \
                     patch.object(sys, 'argv', argv), redirect_stdout(stream):
                    fine_edit.main()
                outputs.append(json.loads(stream.getvalue()))
            self.assertEqual(outputs[0], outputs[1])
            self.assertFalse(outputs[0]['applied'])
            saved = json.loads(Path(outputs[0]['path']).read_text())
            self.assertEqual(saved['policy'], f.POLICY)
            self.assertEqual(saved['cutaways'][0]['aligned_edges'], ['start'])
            self.assertEqual(len(list((root / 'finishing').glob('*.json'))), 1)
