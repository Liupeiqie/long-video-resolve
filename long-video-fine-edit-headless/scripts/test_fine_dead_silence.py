"""Regression tests for 5.2 per-cue dead-silence edge retraction.

Reproduces the Indonesian production incident at 00:49:09:15 (Seg 4 #42 / cue 983):
1. CTC raw_end drifted across 11.5s of -120 dBFS digital silence (and edge-click variant).
2. A short 80ms stop-consonant closure (e.g. 'cer-dik') before a final syllable must NOT be clipped.
3. Clamping BOTH speech_ledger spans AND 5.2 assembled subtitle edges exposes group-external
   dead silence to standard 5.5 silence_plan() while keeping merged-group interior pauses 100% untouched.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import math
import unittest
import wave

import numpy as np

from fine_speech_silence import (
    POLICY,
    frame_rms_dbfs,
    silence_plan,
    trim_dead_silence_edges,
)
from fine_timeline import clamp_subtitles_to_ledger_edges


def write_pcm16_wav(path: Path, samples: np.ndarray, *, sr: int = 16000, channels: int = 1) -> Path:
    pcm = np.clip(np.round(samples * 32767.0), -32768, 32767).astype('<i2')
    if channels == 2 and pcm.ndim == 1:
        pcm = np.repeat(pcm[:, None], 2, axis=1)
    with wave.open(str(path), 'wb') as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def tone(seconds: float, *, sr: int = 16000, amp: float = 0.15, freq: float = 440.0) -> np.ndarray:
    t = np.arange(int(round(seconds * sr)), dtype=np.float64) / sr
    return amp * np.sin(2.0 * math.pi * freq * t)


def silence(seconds: float, *, sr: int = 16000) -> np.ndarray:
    return np.zeros(int(round(seconds * sr)), dtype=np.float64)


class TestDeadSilenceEdgeTrim(unittest.TestCase):
    def test_trim_dead_silence_edges_retracts_ctc_trailing_drift_and_ignores_isolated_click(self):
        """CTC raw_end drifting across 11.5s dead silence (even with a 100ms click near end) retracts cleanly."""
        rate = 50
        audio = np.concatenate([tone(2.0), silence(11.5), tone(0.1, amp=0.05), silence(0.4)])
        with TemporaryDirectory() as tmp:
            wav = write_pcm16_wav(Path(tmp) / 'seg4.wav', audio, sr=16000)
            rms = frame_rms_dbfs(wav, rate, 700)
        vad_core = np.zeros(700, dtype=bool)
        vad_core[:100] = True
        new_start, new_end, info = trim_dead_silence_edges(0, 700, rms, rate, vad_core=vad_core)
        self.assertEqual(new_start, 0)
        self.assertEqual(new_end, 106)  # 100 + 6f tail pad
        self.assertTrue(info['trimmed_end'])
        self.assertGreaterEqual(info['removed_tail_frames'], 550)

    def test_stop_consonant_closure_before_final_syllable_is_never_clipped(self):
        """A short 80ms stop-consonant closure before a final syllable must NOT be trimmed away."""
        rate = 50
        # 1.0s speech + 0.08s stop closure (4f) + 0.20s final syllable + 4.0s dead silence = 5.28s (264f)
        audio = np.concatenate([tone(1.0), silence(0.08), tone(0.20, amp=0.20), silence(4.0)])
        with TemporaryDirectory() as tmp:
            wav = write_pcm16_wav(Path(tmp) / 'seg4.wav', audio, sr=16000)
            rms = frame_rms_dbfs(wav, rate, 264)
        new_start, new_end, info = trim_dead_silence_edges(0, 264, rms, rate, min_edge_silence_ms=1000)
        self.assertEqual(new_start, 0)
        # Final syllable ends at frame 64; trimmed end must be 64 + 6 = 70 (NOT 56!)
        self.assertEqual(new_end, 70)
        self.assertTrue(info['trimmed_end'])

    def test_52_edge_clamp_exposes_group_external_silence_while_preserving_merged_group_interior_pause(self):
        """Pure 5.2 edge retraction exposes group-external tail silence to standard 5.5 without cutting interior pauses."""
        rate = 50
        # Timeline (1000 frames = 20.0s):
        #   Merged group s4-c42 has 2 sentences:
        #     cue 1: [0, 100) speech (2.0s)
        #     [100, 250): 3.0s pause INSIDE merged group s4-c42 -> MUST BE PRESERVED!
        #     cue 2: real speech [250, 350) (2.0s), but CTC raw_end drifted to 800 (9.0s group-external silence)!
        #   Merged group s4-c43:
        #     cue 3: [800, 1000) speech (4.0s)
        audio = np.concatenate([
            tone(2.0), silence(3.0), tone(2.0), silence(9.0), tone(4.0),
        ])
        with TemporaryDirectory() as tmp:
            wav = write_pcm16_wav(Path(tmp) / 'seg4.wav', audio, sr=16000)
            rms = frame_rms_dbfs(wav, rate, 1000)
        # 5.2 ledger trims cue 2 tail from [250, 800) -> [250, 356)
        ta, tb, info = trim_dead_silence_edges(250, 800, rms, rate, min_edge_silence_ms=1000)
        self.assertEqual((ta, tb), (250, 356))
        ledger = {
            'spans': [
                {'span_id': 's4-r1', 'ordinal': 4, 'src': [0, 100]},
                {'span_id': 's4-r2', 'ordinal': 4, 'src': [ta, tb]},
                {'span_id': 's4-r3', 'ordinal': 4, 'src': [800, 1000]},
            ],
            'inputs': [{
                'ordinal': 4,
                'trimmed_dead_silence_edges': [{
                    'span_id': 's4-r2', 'ordinal': 4,
                    'raw_src': [250, 800], 'trimmed_src': [ta, tb],
                    'removed_head_frames': info['removed_head_frames'],
                    'removed_tail_frames': info['removed_tail_frames'],
                }],
            }],
        }
        subtitles = [
            {'track': 1, 'cue_id': '1', 'start': 0, 'end': 100, 'name': 'One\n一'},
            {'track': 1, 'cue_id': '2', 'start': 250, 'end': 800, 'name': 'Drifted\n滑移'},
            {'track': 1, 'cue_id': '3', 'start': 800, 'end': 1000, 'name': 'Next\n下段'},
        ]
        adjusted = clamp_subtitles_to_ledger_edges(subtitles, ledger, [{'ordinal': 4, 'range': [0, 1000]}])
        self.assertEqual(adjusted, 1)
        self.assertEqual(subtitles[1]['end'], 356)

        # Now run standard UNCHANGED 5.5 silence_plan():
        #   - Group-external silence [362, 797) (after cue 2's trimmed end + 6f tail) MUST be cut!
        #   - Merged-group interior pause [100, 250) (inside s4-c42 [0, 356)) MUST be preserved!
        snapshot = {
            'main_frames': 1000, 'start': 0, 'end': 1000,
            'settings': {'timelineFrameRate': '50'},
            'track_meta': {'video': [{'index': 1}], 'audio': [{'index': 1}]},
            'markers': {},
            'tracks': {
                'video': [{'track': 1, 'start': 0, 'end': 1000, 'src': 0, 'path': 'stub.mp4', 'audio_links': [[0, 1000]]}],
                'audio': [{'track': 1, 'start': 0, 'end': 1000, 'src': 0, 'path': 'stub.mp4'}],
                'subtitle': subtitles,
            },
        }
        speech = [
            {'start': 0, 'end': 32000},          # [0, 100)
            {'start': 80000, 'end': 112000},     # [250, 350)
            {'start': 256000, 'end': 320000},    # [800, 1000)
        ]
        rough_groups = [
            {'cue_id': 's4-c42', 'frames': [0, 356], 'src': [0, 356]},
            {'cue_id': 's4-c43', 'frames': [800, 1000], 'src': [800, 1000]},
        ]
        review = {
            'policy': POLICY,
            'protection_scan_complete': True,
            'protection_evidence': 'test',
            'green_boundaries_checked': True,
            'protected': [],
            'pending_sounds': [],
        }
        _, plan = silence_plan(snapshot, speech, review, [], rough_groups=rough_groups)
        cuts = plan['remove_frames']
        # Group-external dead silence is cut cleanly
        self.assertTrue(any(a <= 365 and b >= 795 for a, b in cuts), f'Expected group-external cut, got {cuts}')
        # Interior pause [100, 250) inside merged group s4-c42 is 100% untouched!
        self.assertFalse(any(a < 250 and b > 100 for a, b in cuts), f'Interior merged pause was cut: {cuts}')


if __name__ == '__main__':
    unittest.main()
