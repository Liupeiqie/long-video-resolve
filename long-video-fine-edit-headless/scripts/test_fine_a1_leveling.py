from struct import pack
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

import numpy as np

from fine_a1_leveling import (
    affected_clips, apply_clip_curve, clip_points, drift_envelope, feasible_reference,
    peak_envelope, project_offsets, rollback_dips, simplify_curve_points, speech_offsets, widen_peak_dips,
)
from fine_a1_dynamics import InternalSpeechWindows, speech_support
from fine_resolve_a1_curves import merge_volume_fades, verify_points, volume_controls
from fine_resolve_subtitle_regions import data, effect_array, scalar


class A1LevelingTest(TestCase):
    def test_peak_envelope_keeps_speech_gain_outside_hot_word(self):
        peaks = np.full(100, .025)
        peaks[49:52] = .31
        result = peak_envelope(peaks, 9., 50., -3.3)
        for frame, peak in enumerate(peaks):
            self.assertLessEqual(20*np.log10(peak) + max(result[frame:frame+2]), -3.299)
        self.assertAlmostEqual(result[5], 9.)
        self.assertAlmostEqual(result[95], 9.)
        self.assertLess(result[50], 7.)
        self.assertLessEqual(max(np.abs(np.diff(result))), .700001)
        points = clip_points({'start':0,'end':100,'gain_db':0.}, result)
        reconstructed = np.interp(np.arange(100), *zip(*points))
        np.testing.assert_allclose(reconstructed, result[:-1], atol=.001)

    def test_a_failed_cut_only_identifies_clips_in_its_two_windows(self):
        audit = SimpleNamespace(clips={0:{'end':80},80:{'end':100},100:{'end':107},
                                      107:{'end':110},110:{'end':150},150:{'end':240}},
                                pairs={100:(80,100)}, seams={},
                                cuts={100:{'windows':[(92,100),(100,108)]}})
        self.assertEqual(affected_clips(audit,100), {80,100,107})

    def test_projection_preserves_unrelated_gain_and_manual_override(self):
        audit = SimpleNamespace(whole_pairs={100:(0,100),300:(200,300)},seams={},
                                energy=None,gap=Mock(return_value=0.))
        offsets = {0:0.,100:6.,200:7.,300:7.}
        project_offsets(audit,offsets,{0})
        self.assertEqual(offsets[0],0.)
        self.assertAlmostEqual(offsets[100],.9)
        self.assertEqual([offsets[200],offsets[300]],[7.,7.])

    def test_reports_a_sustained_dip_inside_the_same_turn(self):
        first = np.full(450, .01)
        voiced = np.ones(len(first), dtype=bool)
        support = speech_support(voiced, voiced, ~voiced)
        audit = SimpleNamespace(rate=50., voiced=voiced, turns=[{'frames':[0,450]}],
                                interior=InternalSpeechWindows(first,support,[],50.))
        after = first.copy()
        after[150:225] *= .4
        dip, = rollback_dips(audit,first,after)
        self.assertLessEqual(abs(dip['frames'][0]-150),18)
        self.assertGreater(dip['loss_lu'],3.5)
        self.assertFalse(rollback_dips(audit,first,first*.4))

    def test_native_peak_curve_preserves_existing_fade_controls(self):
        def effect(*controls):
            payload = scalar(1, 124) + scalar(7, 0) + b''.join(data(9, c) for c in controls)
            return effect_array(data(1, payload)).hex()

        old_gain = scalar(1, 95) + data(3, b'old gain')
        fade = scalar(1, 97) + data(3, b'existing fade')
        points = pack('>i', -32) + pack('<IIdIId', 20, 0, 0., 29, 0, -2.)
        gain = scalar(1, 95) + data(10, points)
        saved = merge_volume_fades(effect(old_gain, fade), effect(gain))
        spec = volume_controls(saved)
        self.assertEqual([value for key,value in spec if key == 9], [gain, fade])
        payload = b''.join(data(k, v) if k == 9 else scalar(k, v) for k,v in spec)
        verify_points(payload, {'src':20, 'gain_keyframes':[[0,0.],[9,-2.]]})

    def test_feasible_reference_shifts_down_for_high_plr_turn_and_lowers_loud_turn(self):
        rate = 50.
        voiced = np.ones(600, dtype=bool)
        protected = np.zeros(600, dtype=bool)
        audit = SimpleNamespace(
            rate=rate, voiced=voiced, protected=protected,
            clips={
                0: {'start': 0, 'end': 350, 'gain_db': 0.},
                350: {'start': 350, 'end': 600, 'gain_db': 0.},
            },
        )
        windows = (
            [{'frames': [f, f + 20], 'lufs': -16.0} for f in range(0, 330, 10)]
            + [{'frames': [f, f + 20], 'lufs': -23.0} for f in range(350, 580, 10)]
        )
        report = {
            'a1_speech_reference_lufs': -16.0,
            'speech_400ms_windows': windows,
            'a1_clip_measurements': [
                {'frames': [0, 350], 'speech_lufs': -16.0, 'speech_frames': 350, 'level_lufs': -16.0},
                {'frames': [350, 600], 'speech_lufs': -23.0, 'speech_frames': 250, 'level_lufs': -23.0},
            ],
            'a1_turn_measurements': [
                {'id': 'a1-turn:0-350', 'frames': [0, 350], 'source': 'verified-a1-range',
                 'sections': {'whole': {'frames': [0, 350], 'lufs': -16.0, 'voiced_seconds': 7.0}},
                 'automatic_scopes': []},
                {'id': 'a1-turn:350-600', 'frames': [350, 600], 'source': 'verified-a1-range',
                 'sections': {'whole': {'frames': [350, 600], 'lufs': -23.0, 'voiced_seconds': 5.0}},
                 'automatic_scopes': [{'frames': [350, 600], 'direction': 1, 'target_lufs': -17.5}]},
            ],
        }
        peaks = np.full(600, .20)
        # High-PLR quiet turn has strong 98th-percentile peaks near -2 dBTP.
        peaks[350:600] = .15
        peaks[350:360] = 10 ** (-2.0 / 20)
        ref = feasible_reference(report, audit, peaks, -3.3)
        self.assertLess(ref, -20.5)
        self.assertGreaterEqual(ref, -23.0)
        offsets = speech_offsets(report, audit, peaks=peaks, ceiling=-3.3)
        # Loud turn is brought down instead of crushing the spiky quiet turn into the ceiling.
        self.assertLess(offsets[0][0], -3.0)
        self.assertGreater(offsets[350][0], 0.0)
        self.assertLess(offsets[350][0], 3.0)

    def test_short_clip_obeys_turn_gain_and_silence_stays_untouched(self):
        rate = 50.
        voiced = np.zeros(300, dtype=bool)
        voiced[:200] = True
        voiced[250:300] = True
        protected = np.zeros(300, dtype=bool)
        audit = SimpleNamespace(
            rate=rate, voiced=voiced, protected=protected,
            clips={
                0: {'start': 0, 'end': 160, 'gain_db': 0.},
                160: {'start': 160, 'end': 200, 'gain_db': 0.},   # 0.8s short clip inside turn
                200: {'start': 200, 'end': 250, 'gain_db': 0.},   # pure silence buffer
                250: {'start': 250, 'end': 300, 'gain_db': 0.},   # silent floor < -45 LUFS
            },
        )
        windows = [{'frames': [f, f + 20], 'lufs': -22.0} for f in range(0, 180, 10)]
        report = {
            'a1_speech_reference_lufs': -22.0,
            'speech_400ms_windows': windows,
            'a1_clip_measurements': [
                {'frames': [0, 160], 'speech_lufs': -22.0, 'speech_frames': 160, 'level_lufs': -22.0},
                {'frames': [160, 200], 'speech_lufs': -27.5, 'speech_frames': 40, 'level_lufs': -27.5},
                {'frames': [200, 250], 'speech_lufs': None, 'speech_frames': 0, 'level_lufs': -60.0},
                {'frames': [250, 300], 'speech_lufs': -50.0, 'speech_frames': 20, 'level_lufs': -52.0},
            ],
            'a1_turn_measurements': [
                {'id': 'a1-turn:0-200', 'frames': [0, 200], 'source': 'verified-a1-range',
                 'sections': {'whole': {'frames': [0, 200], 'lufs': -22.0, 'voiced_seconds': 4.0}},
                 'automatic_scopes': [{'frames': [0, 200], 'direction': 1, 'target_lufs': -20.0}]},
            ],
        }
        offsets = speech_offsets(report, audit)
        # Short clip deviates at most +1.0 dB from its turn gain (+2.0 dB -> <= +3.0 dB).
        self.assertAlmostEqual(offsets[0][0], 2.0, places=2)
        self.assertLessEqual(offsets[160][0] - offsets[0][0], 1.001)
        self.assertNotIn(200, offsets)
        self.assertNotIn(250, offsets)

    def test_widen_peak_dips_only_broadens_local_dip_without_flattening_clip(self):
        peaks = np.full(500, .03)
        peaks[250] = .45
        curve = peak_envelope(peaks, 6., 50., -3.3)
        widened = widen_peak_dips(curve, {250}, 50.)
        # Nearby dip is broadened to ease 160 ms contrast...
        self.assertLess(widened[240], curve[240])
        # ...while distant speech in the 10s clip keeps its full +6 dB gain.
        self.assertAlmostEqual(widened[20], 6.)
        self.assertAlmostEqual(widened[480], 6.)

    def test_apply_clip_curve_uses_static_gain_when_flat_and_keyframes_when_varying(self):
        flat_clip = {'start': 0, 'end': 100, 'gain_db': -1.0}
        apply_clip_curve(flat_clip, np.full(101, 3.5))
        self.assertEqual(flat_clip['gain_db'], 2.5)
        self.assertNotIn('gain_keyframes', flat_clip)

        curved_clip = {'start': 0, 'end': 100, 'gain_db': 0.0}
        peaks = np.full(100, .025)
        peaks[50] = .35
        apply_clip_curve(curved_clip, peak_envelope(peaks, 6., 50., -3.3))
        self.assertIn('gain_keyframes', curved_clip)
        self.assertEqual(curved_clip['gain_db'], 0.0)

    def test_drift_envelope_flattens_monotonic_fade_in_long_clip_and_skips_short_clips(self):
        rate = 50.
        n = 2500  # 50 seconds
        voiced = np.ones(n, dtype=bool)
        # Gradual 5 dB downward drift from -21 LUFS to -26 LUFS.
        db_profile = np.linspace(-21.0, -26.0, n)
        energy = 10 ** ((db_profile + .691) / 10)
        drift = drift_envelope(energy, voiced, rate)
        self.assertEqual(len(drift), n + 1)
        # Front is gently lowered, back is gently lifted, closing most of the 5 dB drift.
        self.assertLess(drift[100], -.8)
        self.assertGreater(drift[2200], 1.0)
        self.assertGreater(drift[2400] - drift[100], 2.5)
        # Short clip (< 6s) gets zero drift.
        short = drift_envelope(energy[:200], voiced[:200], rate)
        self.assertTrue(np.allclose(short, 0.0))

    def test_simplify_curve_points_thins_smooth_curve_without_overshooting_peak_dips(self):
        peaks = np.full(1000, .03)
        peaks[500] = .50
        base_drift = np.linspace(-1.5, 2.0, 1001)
        curve = peak_envelope(peaks, base_drift, 50., -3.3)
        kept = simplify_curve_points(curve[:-1], set(), tolerance=.15)
        self.assertLess(len(kept), 25)
        reconstructed = np.interp(np.arange(1000), kept, curve[kept])
        # Never overshoots peak dip by more than 0.05 dB.
        self.assertLessEqual(float((reconstructed - curve[:-1]).max()), .0501)
        self.assertLessEqual(float(np.abs(reconstructed - curve[:-1]).max()), .16)

    def test_anchorless_very_quiet_clip_is_not_capped_at_6db_or_diluted_by_neighbor(self):
        # Real past mistake (Indonesian Seg 5 #140/#141 & #87): single-speaker lecture
        # without turns had very quiet clips (-39.7 LUFS vs -27.8 LUFS ref) stuck at +6.0 dB
        # and moderately quiet clips (-30.0 LUFS next to -26.5 LUFS neighbor) diluted across cuts.
        rate = 50.
        voiced = np.ones(600, dtype=bool)
        protected = np.zeros(600, dtype=bool)
        audit = SimpleNamespace(
            rate=rate, voiced=voiced, protected=protected,
            clips={
                0: {'start': 0, 'end': 200, 'gain_db': 0.},       # normal neighbor (-26.5 LUFS)
                200: {'start': 200, 'end': 350, 'gain_db': 0.},   # moderately quiet (-30.0 LUFS, -2.2 LU)
                350: {'start': 350, 'end': 600, 'gain_db': 0.},   # very quiet (-39.7 LUFS, -11.9 LU)
            },
        )
        windows = (
            [{'frames': [f, f + 20], 'lufs': -26.5} for f in range(0, 185, 10)]
            + [{'frames': [f, f + 20], 'lufs': -30.0} for f in range(200, 335, 10)]
            + [{'frames': [f, f + 20], 'lufs': -39.7} for f in range(350, 585, 10)]
        )
        report = {
            'a1_speech_reference_lufs': -27.8,
            'speech_400ms_windows': windows,
            'a1_clip_measurements': [
                {'frames': [0, 200], 'speech_lufs': -26.5, 'speech_frames': 200, 'level_lufs': -26.5},
                {'frames': [200, 350], 'speech_lufs': -30.0, 'speech_frames': 150, 'level_lufs': -30.0},
                {'frames': [350, 600], 'speech_lufs': -39.7, 'speech_frames': 250, 'level_lufs': -39.7},
            ],
            'a1_turn_measurements': [],
        }
        offsets = speech_offsets(report, audit)
        # Very quiet clip must not be stuck at +6.0 dB when peak headroom allows up to +10 dB.
        self.assertIn(350, offsets)
        self.assertGreater(offsets[350][0], 8.5)
        # Moderately quiet clip (-2.2 LU) must be lifted meaningfully rather than masked by loud neighbor.
        self.assertIn(200, offsets)
        self.assertGreaterEqual(offsets[200][0], 1.4)

    def test_drift_envelope_with_global_target_does_not_attenuate_normal_sentences_in_quiet_clip(self):
        # Real past mistake (Indonesian Seg 1 #7): a 60s clip whose median is -30.5 LUFS
        # (2.7 LU below global ref -27.8 LUFS) had its normal -27.5 LUFS sentences pulled
        # DOWN by -2 to -3 dB to match the clip's own quiet median.
        rate = 50.
        n = 2500  # 50 seconds
        voiced = np.ones(n, dtype=bool)
        db_profile = np.full(n, -31.0)
        db_profile[500:1000] = -27.5  # normal-loudness passage matching global ref
        energy = 10 ** ((db_profile + .691) / 10)
        drift = drift_envelope(energy, voiced, rate, target_lufs=-27.8)
        # Normal-level sentences must NOT be dragged down below -0.5 dB.
        self.assertGreater(float(drift[600:900].min()), -.5)
        # Quiet body should be lifted toward the global target.
        self.assertGreater(float(np.median(drift[1500:2200])), 1.5)

    def test_unresolved_quiet_speech_clips_surfaces_remaining_over_4lu_deficits(self):
        from fine_a1_leveling import unresolved_quiet_speech_clips
        report = {
            'a1_speech_reference_lufs': -27.84,
            'a1_clip_measurements': [
                {'frames': [0, 500], 'content': 'speech', 'speech_frames': 450, 'speech_lufs': -27.0, 'gain_db': 0.0},
                {'frames': [187228, 187868], 'content': 'speech', 'speech_frames': 500, 'speech_lufs': -31.95, 'gain_db': 0.0},
                {'frames': [187868, 189059], 'content': 'speech', 'speech_frames': 900, 'speech_lufs': -33.02, 'gain_db': 6.0},
                {'frames': [189059, 189240], 'content': 'speech', 'speech_frames': 150, 'speech_lufs': -35.69, 'gain_db': 6.0},
                {'frames': [190000, 190020], 'content': 'speech', 'speech_frames': 15, 'speech_lufs': -34.0, 'gain_db': 0.0},  # too short (< 1.2s)
                {'frames': [191000, 192000], 'content': 'ambient', 'speech_frames': 0, 'speech_lufs': None, 'gain_db': -8.0},
            ],
        }
        flagged = unresolved_quiet_speech_clips(report, rate=50.)
        self.assertEqual([row['frames'] for row in flagged],
                         [[187228, 187868], [187868, 189059], [189059, 189240]])
        self.assertTrue(all(row['deficit_lu'] > 4.0 for row in flagged))
