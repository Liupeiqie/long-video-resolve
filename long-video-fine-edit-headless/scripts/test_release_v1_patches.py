"""Focused regression tests for v1.0.0 release patches across fine-edit modules."""
import inspect
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import fine_runtime
import environment_check
import fine_handoff_notes
import fine_headless
import fine_headless_integrity as integrity
import fine_sound_level
import observability as obs
import sync_vendor


class ReleaseV1PatchTests(unittest.TestCase):
    def test_handoff_notes_dedup_and_full_green_containment(self):
        with TemporaryDirectory() as tmp:
            vid = Path(tmp) / 'ret1.mp4'
            vid.write_bytes(b'fake')
            handoff = {
                'segments': [{'ordinal': 1, 'video': {'path': str(vid)}}],
                'protected_audio_events': [
                    {'event_id': 'ev-1', 'ordinal': 1, 'kind': 'chanting', 'protected_audio_kind': 'mantra', 'segment_frames': [100, 200]},
                    # Same event_id but different segment_frames must NOT be silently dropped.
                    {'event_id': 'ev-1', 'ordinal': 1, 'kind': 'chanting', 'protected_audio_kind': 'mantra', 'segment_frames': [300, 400]},
                    # Exact duplicate IS deduplicated.
                    {'event_id': 'ev-1', 'ordinal': 1, 'kind': 'chanting', 'protected_audio_kind': 'mantra', 'segment_frames': [100, 200]},
                ],
            }
            snapshot = {
                'settings': {'timelineFrameRate': '25'},
                'tracks': {'video': [{'track': 1, 'path': str(vid), 'start': 0, 'end': 500, 'src': 0}]},
                'markers': {
                    # Partial overlap only [150, 250) -> must NOT mark [100, 200) covered!
                    '150': {'color': 'Green', 'duration': 100},
                    # Full containment [290, 410) -> MUST mark [300, 400) covered!
                    '290': {'color': 'Green', 'duration': 120},
                },
            }
            notes = fine_handoff_notes.extract_handoff_review_notes(handoff, snapshot)
            self.assertEqual(notes['protected_audio_count'], 2)
            hints = notes['protected_audio_hints']
            self.assertFalse(hints[0]['covered_by_green_marker'])
            self.assertTrue(hints[1]['covered_by_green_marker'])
            self.assertEqual(len(notes['unprotected_audio_hints']), 1)

    def test_fine_headless_wires_handoff_notes_in_all_three_stages(self):
        self.assertIs(fine_headless.extract_handoff_review_notes, fine_handoff_notes.extract_handoff_review_notes)
        self.assertIs(fine_headless.write_fine_review_report, fine_handoff_notes.write_fine_review_report)
        self.assertIn('extract_handoff_review_notes', inspect.getsource(fine_headless.volume_stage))
        self.assertIn('extract_handoff_review_notes', inspect.getsource(fine_headless.silence_stage))
        idx_src = inspect.getsource(fine_headless.index_current_edit)
        self.assertIn('extract_handoff_review_notes', idx_src)
        self.assertIn('write_fine_review_report', idx_src)

    def test_sound_level_ebur128_single_pass_parser_and_bisect_equivalence(self):
        sample_stderr = """
[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:         -21.4 LUFS
    Threshold: -31.5 LUFS

  Loudness range:
    LRA:         6.2 LU
    Threshold: -41.5 LUFS
    LRA low:   -25.1 LUFS
    LRA high:  -18.9 LUFS

  True peak:
    Peak:       -4.2 dBFS
"""
        parsed = fine_sound_level._parse_ebur128_summary(sample_stderr)
        self.assertEqual(parsed['input_i'], '-21.4')
        self.assertEqual(parsed['input_lra'], '6.2')
        self.assertEqual(parsed['input_tp'], '-4.2')
        self.assertEqual(parsed['source'], 'ebur128-single-pass')
        self.assertIsNone(fine_sound_level._parse_ebur128_summary('no summary here'))

        # Verify bisect window/joint calculation against known inputs.
        windows = [
            {'start_ms': i * 100.0, 'lavfi.r128.M': str(-22.0 + (i % 5) * 0.5), 'lavfi.astats.Overall.Peak_level': '-6.0'}
            for i in range(40)
        ]
        metrics = {'integrated_lufs': -21.0, 'lra_lu': 4.0, 'sample_peak_dbfs': -6.0, 'true_peak_dbtp': -5.8}
        snapshot = {
            'settings': {'timelineFrameRate': '25'},
            'tracks': {'audio': [
                {'track': 1, 'start': 0, 'end': 50},
                {'track': 1, 'start': 50, 'end': 100},
            ]},
        }
        with TemporaryDirectory() as tmp:
            meta_file = Path(tmp) / '400ms-metadata.txt'
            meta_file.write_text('ok', encoding='utf-8')
            with patch.object(fine_sound_level, 'measure', return_value=(windows, metrics)):
                report = fine_sound_level.analyze_pcm(
                    Path(tmp), snapshot, [0, 100], Path(tmp) / 'a1.wav', [[0, 48], [52, 98]],
                )
        self.assertEqual(len(report['speech_segments']), 2)
        self.assertEqual(len(report['cut_joints']), 1)
        self.assertEqual(report['cut_joints'][0]['frame'], 50)

    def test_integrity_bisect_conservation_and_speech_axis(self):
        spans = [
            {'span_id': 's1', 'ordinal': 1, 'key': [1, 'sha-a'], 'rate': '25', 'src': [10, 30]},
            {'span_id': 's2', 'ordinal': 1, 'key': [1, 'sha-a'], 'rate': '25', 'src': [50, 80]},
        ]
        placements = [
            {'key': [1, 'sha-a'], 'rate': '25', 'axis_rate': '25', 'src': [0, 40], 'axis': [0, 40]},
            {'key': [1, 'sha-a'], 'rate': '25', 'axis_rate': '25', 'src': [45, 90], 'axis': [40, 85]},
        ]
        res = integrity.check_source_conservation(spans, placements)
        self.assertEqual(res['status'], 'pass')

        with TemporaryDirectory() as tmp:
            v = Path(tmp) / 'seg1.mov'
            v.write_bytes(b'x')
            handoff = {'segments': [{'ordinal': 1, 'video': {'path': str(v)}}]}
            snapshot = {'tracks': {'video': [
                {'track': 1, 'path': str(v), 'src': 0, 'start': 0, 'end': 40},
                {'track': 1, 'path': str(v), 'src': 45, 'start': 40, 'end': 85},
            ]}}
            guard = integrity.speech_axis({'spans': spans}, snapshot, handoff)
            self.assertEqual(guard, [[10, 30], [45, 75]])

    def test_observability_runtime_metadata_preserves_stage_cache_signatures(self):
        meta1 = obs.runtime_metadata()
        meta2 = obs.runtime_metadata()
        self.assertEqual(meta1['code_signature'], meta2['code_signature'])
        self.assertIn('stage_cache_signatures', meta1)
        self.assertEqual(meta1['stage_cache_signatures'], meta2['stage_cache_signatures'])
        self.assertIn('core', meta1['stage_cache_signatures'])
        self.assertIn('overlay', meta1['stage_cache_signatures'])

    def test_media_resolution_and_environment_check_fields(self):
        info = fine_runtime.media_resolution_info('ffmpeg')
        self.assertTrue(Path(info['ffmpeg']).is_file())
        env_rep = environment_check.check()
        self.assertIn('flying_titles', env_rep)
        self.assertIn('font_payload', env_rep)
        self.assertIn('dylib_fallback_dirs', env_rep)
        self.assertIn('recommended_env', env_rep)
        self.assertIn('ready_for_render', env_rep)

    def test_sync_vendor_font_payload_classifier(self):
        self.assertTrue(sync_vendor.is_font_payload('vendor/long-video-resolve-fine-edit/assets/fonts/payload/Arial.ttf'))
        self.assertTrue(sync_vendor.is_font_payload('vendor/long-video-resolve-fine-edit/assets/fonts/payload/PingFang.ttc'))
        self.assertFalse(sync_vendor.is_font_payload('vendor/long-video-resolve-fine-edit/assets/fonts/manifest.json'))
        self.assertFalse(sync_vendor.is_font_payload('scripts/fine_headless.py'))


if __name__ == '__main__':
    unittest.main()
