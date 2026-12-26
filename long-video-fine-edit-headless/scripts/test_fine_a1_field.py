from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import wave

import numpy as np

from fine_a1_field import apply_field_audio, field_clip_kinds, plan_field_groups
from fine_a1_join import gain_values, render_join_pcm
from fine_runtime import record
from fine_timeline import PROVENANCE, rebind


class A1FieldAudioTest(TestCase):
    def _write_wav(self, path, frames, amplitude, *, rate=50):
        samples = frames * (48000 // rate)
        data = np.full((samples, 2), int(amplitude * (2**31 - 1)), dtype='<i4')
        with wave.open(str(path), 'wb') as wav:
            wav.setparams((2, 4, 48000, 0, 'NONE', 'not compressed'))
            wav.writeframes(data.tobytes())
        return record(path)

    def test_field_clip_kinds_reads_restoration_and_green_markers(self):
        snapshot = {
            'tracks': {
                'audio': [
                    {'track': 1, 'start': 0, 'end': 100, 'src': 0, 'path': 'ret.mp4', 'gain_db': 0.},
                    {'track': 1, 'start': 100, 'end': 160, 'src': 500, 'path': 'orig.mp4', 'gain_db': 0.},
                    {'track': 1, 'start': 160, 'end': 240, 'src': 560, 'path': 'orig.mp4', 'gain_db': 0.},
                    {'track': 1, 'start': 240, 'end': 300, 'src': 240, 'path': 'ret.mp4', 'gain_db': 0.},
                ]
            },
            'markers': {
                '240': {'color': 'Green', 'duration': 60, 'note': '保护声音；chanting'},
            },
        }
        restored = {
            'ev-laugh': {'path': 'orig.mp4', 'src': 500, 'start': 100, 'end': 160},
            'ev-clap': {'path': 'orig.mp4', 'src': 560, 'start': 160, 'end': 240},
        }
        reference = {
            'restoration_required': [
                {'event_id': 'ev-laugh', 'kind': 'laughter'},
                {'event_id': 'ev-clap', 'kind': 'applause'},
            ]
        }
        kinds = field_clip_kinds(snapshot, restored_audio=restored, source_reference=reference)
        self.assertEqual(kinds, {100: 'laughter', 160: 'applause', 240: 'chanting'})

    def test_ending_laughter_and_applause_share_conservative_group_gain_and_keep_fades(self):
        media = str(Path(__file__).resolve())
        snapshot = rebind({
            'provenance': PROVENANCE, 'settings': {'timelineFrameRate': '50'}, 'sources': {},
            'start': 0, 'end': 200, 'main_frames': 200,
            'tracks': {
                'audio': [
                    {'track': 1, 'start': 0, 'end': 100, 'src': 0, 'path': media, 'gain_db': 0.},
                    {'track': 1, 'start': 100, 'end': 140, 'src': 100, 'path': media, 'gain_db': 0.},
                    {'track': 1, 'start': 140, 'end': 200, 'src': 140, 'path': media, 'gain_db': 0., 'fade_out_frames': 10},
                ],
                'video': [{'track': 1, 'start': 0, 'end': 200, 'src': 0, 'path': media}],
                'subtitle': [],
            },
        })
        report = {
            'a1_speech_reference_lufs': -21.5,
            'standard': {'max_sample_peak_dbfs': -3.0, 'adjusted_true_peak_ceiling_dbtp': -3.0},
            'a1_clip_measurements': [
                {'frames': [0, 100], 'level_lufs': -21.5},
                {'frames': [100, 140], 'level_lufs': -13.4},   # ending laughter (way too loud)
                {'frames': [140, 200], 'level_lufs': -17.2},   # ending applause
            ],
        }
        kinds = {100: 'laughter', 140: 'applause'}
        peaks = np.full(200, .10)
        plans = plan_field_groups(snapshot, report, kinds, peaks, -3.3)
        self.assertEqual(len(plans), 1)
        self.assertEqual([c['start'] for c in plans[0]['clips']], [100, 140])
        self.assertEqual(plans[0]['delta_db'], -8.0)

        with TemporaryDirectory() as tmp:
            pcm_ref = self._write_wav(Path(tmp) / 'A1.wav', 200, .05)
            def fake_measure(candidate, pcm, *, comparison_basis=None):
                return {'sha256': 'ok'}, {'sample_peak_pass': True, 'adjusted_true_peak_pass': True}
            with patch('fine_a1_field.true_peak_frames', return_value=peaks):
                after, _, changes, history = apply_field_audio(
                    snapshot, (pcm_ref, {'sha256': 'init'}, report), fake_measure,
                    lambda _: Path(tmp) / 'A1-field.wav',
                    field_kinds=kinds, ffmpeg='ffmpeg', click_check=lambda *a: [],
                )
        self.assertTrue(history[-1]['accepted'])
        self.assertEqual(len(changes), 2)
        clips = {c['start']: c for c in after['tracks']['audio'] if c['track'] == 1}
        # Both grouped clips receive identical static gain and preserve fades.
        self.assertEqual(clips[100]['gain_db'], -8.0)
        self.assertEqual(clips[140]['gain_db'], -8.0)
        self.assertNotIn('gain_keyframes', clips[100])
        self.assertNotIn('gain_keyframes', clips[140])
        self.assertEqual(clips[140]['fade_out_frames'], 10)

    def test_chanting_and_laughter_tier_relative_to_speech_and_silence_locks_zero(self):
        snapshot = {
            'tracks': {
                'audio': [
                    {'track': 1, 'start': 0, 'end': 50, 'gain_db': 0.},    # chanting
                    {'track': 1, 'start': 100, 'end': 150, 'gain_db': 0.},  # quiet laughter
                    {'track': 1, 'start': 200, 'end': 250, 'gain_db': 0.},  # silent buffer
                ]
            }
        }
        report = {
            'a1_speech_reference_lufs': -21.0,
            'a1_clip_measurements': [
                {'frames': [0, 50], 'level_lufs': -24.5},
                {'frames': [100, 150], 'level_lufs': -27.5},
                {'frames': [200, 250], 'level_lufs': -58.0},
            ],
        }
        kinds = {0: 'chanting', 100: 'laughter', 200: 'insert'}
        peaks = np.full(250, .05)
        plans = plan_field_groups(snapshot, report, kinds, peaks, -3.3)
        by_start = {p['clips'][0]['start']: p['delta_db'] for p in plans}
        self.assertAlmostEqual(by_start[0], 3.0)     # target -21.5 vs -24.5 -> +3.0
        self.assertAlmostEqual(by_start[100], 4.0)   # target -23.5 vs -27.5 -> +4.0
        self.assertNotIn(200, by_start)              # < -45 LUFS locked at 0 dB

    def test_hot_field_clip_uses_peak_envelope_to_stay_under_ceiling(self):
        media = str(Path(__file__).resolve())
        snapshot = rebind({
            'provenance': PROVENANCE, 'settings': {'timelineFrameRate': '50'}, 'sources': {},
            'start': 0, 'end': 100, 'main_frames': 100,
            'tracks': {
                'audio': [{'track': 1, 'start': 0, 'end': 100, 'src': 0, 'path': media, 'gain_db': 0.}],
                'video': [{'track': 1, 'start': 0, 'end': 100, 'src': 0, 'path': media}],
                'subtitle': [],
            },
        })
        report = {
            'a1_speech_reference_lufs': -21.0,
            'standard': {'max_sample_peak_dbfs': -3.0, 'adjusted_true_peak_ceiling_dbtp': -3.0},
            'a1_clip_measurements': [{'frames': [0, 100], 'level_lufs': -26.5}],
        }
        peaks = np.full(100, .05)
        peaks[50] = .55  # sharp spike inside quiet laughter
        with TemporaryDirectory() as tmp:
            pcm_ref = self._write_wav(Path(tmp) / 'A1.wav', 100, .03)
            def fake_measure(candidate, pcm, *, comparison_basis=None):
                return {'sha256': 'ok'}, {'sample_peak_pass': True, 'adjusted_true_peak_pass': True}
            with patch('fine_a1_field.true_peak_frames', return_value=peaks):
                after, _, changes, _ = apply_field_audio(
                    snapshot, (pcm_ref, {'sha256': 'init'}, report), fake_measure,
                    lambda _: Path(tmp) / 'A1-field.wav',
                    field_kinds={0: 'laughter'}, ffmpeg='ffmpeg', click_check=lambda *a: [],
                )
        clip = after['tracks']['audio'][0]
        self.assertIn('gain_keyframes', clip)
        self.assertLessEqual(20 * np.log10(.55) + gain_values(clip, 50), -3.29)
        self.assertAlmostEqual(gain_values(clip, 5), 3.0, places=2)

    def test_render_join_pcm_handles_static_gain_db_changes(self):
        media = str(Path(__file__).resolve())
        before = rebind({
            'provenance': PROVENANCE, 'settings': {'timelineFrameRate': '50'}, 'sources': {},
            'start': 0, 'end': 40, 'main_frames': 40,
            'tracks': {
                'audio': [{'track': 1, 'start': 0, 'end': 40, 'src': 0, 'path': media, 'gain_db': 0.}],
                'video': [{'track': 1, 'start': 0, 'end': 40, 'src': 0, 'path': media}],
                'subtitle': [],
            },
        })
        after = rebind({**before, 'tracks': {**before['tracks'], 'audio': [{**before['tracks']['audio'][0], 'gain_db': -6.0}]}})
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / 'src.wav'
            dst = Path(tmp) / 'dst.wav'
            self._write_wav(src, 40, .20)
            render_join_pcm(src, before, after, dst)
            with wave.open(str(src), 'rb') as a, wave.open(str(dst), 'rb') as b:
                s0 = np.frombuffer(a.readframes(a.getnframes()), dtype='<i4')
                s1 = np.frombuffer(b.readframes(b.getnframes()), dtype='<i4')
            ratio = float(np.abs(s1).mean() / np.abs(s0).mean())
            self.assertAlmostEqual(ratio, 10 ** (-6.0 / 20), places=3)

    def test_adjacent_chanting_with_divergent_levels_are_not_dragged_down_together(self):
        # Real past mistake (Indonesian Seg 5 #51 + ending 念咒006): quiet chanting (-23.8 LUFS)
        # immediately preceding loud musical mantra (-13.3 LUFS) was dragged down to -8.0 dB
        # (-31.8 LUFS) because group_field_clips took min(desired) across divergent levels.
        snapshot = {
            'tracks': {
                'audio': [
                    {'track': 1, 'start': 0, 'end': 100, 'gain_db': 0.},    # speech
                    {'track': 1, 'start': 100, 'end': 244, 'gain_db': 0.},  # #51 quiet chanting
                    {'track': 1, 'start': 244, 'end': 1296, 'gain_db': 0.}, # 念咒006 loud musical mantra
                ]
            }
        }
        report = {
            'a1_speech_reference_lufs': -27.8,
            'a1_clip_measurements': [
                {'frames': [0, 100], 'level_lufs': -27.8},
                {'frames': [100, 244], 'level_lufs': -23.8},
                {'frames': [244, 1296], 'level_lufs': -13.3},
            ],
        }
        kinds = {100: 'chanting', 244: 'chanting'}
        peaks = np.full(1296, .10)
        plans = plan_field_groups(snapshot, report, kinds, peaks, -3.3)
        by_start = {c['start']: p['delta_db'] for p in plans for c in p['clips']}
        # #51 chanting targets -28.3 vs -23.8 -> ~ -4.5 dB, NOT dragged to -8.0 dB!
        self.assertAlmostEqual(by_start[100], -4.5, places=1)
        # Loud ending mantra still gets full -8.0 dB attenuation.
        self.assertEqual(by_start[244], -8.0)
