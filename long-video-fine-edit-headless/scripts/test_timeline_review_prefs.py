"""Tests for cross-language timeline review preferences (shared_timeline_review_edits)."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fine_silence_preferences import (
    PREFERENCES_POLICY,
    apply_preferences_to_cuts,
    load_course_preferences,
    save_preferences,
    validate_preferences,
)
from fine_timeline_review_prefs import (
    TIMELINE_REVIEW_EDITS_POLICY,
    apply_timeline_review_edits,
)


class TestTimelineReviewPreferences(unittest.TestCase):
    def test_cross_language_review_edits_adapt_to_different_target_language_pacing(self):
        """Edits recorded from Indonesian apply cleanly to German even with completely different TTS durations."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dub4 = root / 'seg04_de.mp4'
            orig4 = root / 'orig04.mov'
            dub5 = root / 'seg05_de.mp4'
            orig5 = root / 'orig05.mov'
            ins3 = root / 'chant003.mov'
            ins6 = root / 'chant006.mov'
            title_png = root / 'title.png'
            for p in (dub4, orig4, dub5, orig5, ins3, ins6, title_png):
                p.write_bytes(b'stub')

            # Synthetic German timeline (1000 frames total) where German TTS speaks SLOWER than Indonesian:
            #   Seg 4: [0, 350):
            #     cue 1027 [10, 100)  ("Before prayer")
            #     cue 1028 [100, 220) ("Prayer line 1" - German spoke 120f)
            #     cue 1029 [220, 350) ("Prayer line 2" - German spoke 130f) -> total dubbed prayer = 250f
            #   Seg 5: [350, 900):
            #     cue 1052 [350, 420) ("Mantra" - German 70f)
            #     cue 1053 [420, 520) ("Dedication" - German 100f) -> total [350, 520) = 170f
            #     cue 1057 [520, 620) ("After dedication")
            #     ins3 (念咒003): [620, 700) (80f)
            #     cue 1278 [700, 800) ("Before closing")
            #     cue 1279 [800, 900) ("Closing prayer" - German 100f)
            #   ins6 (念咒006): [900, 1000) (100f)
            snapshot = {
                'main_frames': 1000, 'start': 0, 'end': 1000,
                'settings': {'timelineFrameRate': '50'},
                'markers': {'750': {'color': 'Yellow', 'name': 'join', 'duration': 1, 'note': 'test', 'customData': ''}},
                'tracks': {
                    'video': [
                        {'track': 1, 'start': 0, 'end': 350, 'src': 0, 'path': str(dub4), 'name': dub4.name, 'audio_links': [[0, 350]]},
                        {'track': 1, 'start': 350, 'end': 620, 'src': 0, 'path': str(dub5), 'name': dub5.name, 'audio_links': [[350, 620]]},
                        {'track': 1, 'start': 620, 'end': 700, 'src': 0, 'path': str(ins3), 'name': ins3.name, 'audio_links': [[620, 700]]},
                        {'track': 1, 'start': 700, 'end': 900, 'src': 270, 'path': str(dub5), 'name': dub5.name, 'audio_links': [[700, 900]]},
                        {'track': 1, 'start': 900, 'end': 1000, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'audio_links': [[900, 1000]]},
                        {'track': 2, 'start': 0, 'end': 350, 'src': 0, 'path': str(orig4), 'name': orig4.name, 'audio_links': [[0, 350]]},
                        {'track': 2, 'start': 350, 'end': 620, 'src': 0, 'path': str(orig5), 'name': orig5.name, 'audio_links': [[350, 620]]},
                        {'track': 2, 'start': 620, 'end': 700, 'src': 0, 'path': str(ins3), 'name': ins3.name, 'audio_links': [[620, 700]]},
                        {'track': 2, 'start': 700, 'end': 900, 'src': 270, 'path': str(orig5), 'name': orig5.name, 'audio_links': [[700, 900]]},
                        {'track': 2, 'start': 900, 'end': 1000, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'audio_links': [[900, 1000]]},
                    ],
                    'audio': [
                        {'track': 1, 'start': 0, 'end': 350, 'src': 0, 'path': str(dub4), 'name': dub4.name, 'gain_db': 0, 'gain_keyframes': [[0, 1.0], [349, 2.0]]},
                        {'track': 1, 'start': 350, 'end': 620, 'src': 0, 'path': str(dub5), 'name': dub5.name, 'gain_db': 0, 'gain_keyframes': [[0, 0.5], [269, 1.5]]},
                        {'track': 1, 'start': 620, 'end': 700, 'src': 0, 'path': str(ins3), 'name': ins3.name, 'gain_db': -3.0},
                        {'track': 1, 'start': 700, 'end': 900, 'src': 270, 'path': str(dub5), 'name': dub5.name, 'gain_db': 1.0},
                        {'track': 1, 'start': 900, 'end': 1000, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'gain_db': -8.0},
                        {'track': 2, 'start': 0, 'end': 350, 'src': 0, 'path': str(orig4), 'name': orig4.name, 'gain_db': 0},
                        {'track': 2, 'start': 350, 'end': 620, 'src': 0, 'path': str(orig5), 'name': orig5.name, 'gain_db': 0},
                        {'track': 2, 'start': 620, 'end': 700, 'src': 0, 'path': str(ins3), 'name': ins3.name, 'gain_db': 0},
                        {'track': 2, 'start': 700, 'end': 900, 'src': 270, 'path': str(orig5), 'name': orig5.name, 'gain_db': 0},
                        {'track': 2, 'start': 900, 'end': 1000, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'gain_db': 0},
                    ],
                    'subtitle': [
                        {'track': 1, 'cue_id': '1027', 'start': 5, 'end': 100, 'name': 'DE before\n前句'},
                        {'track': 1, 'cue_id': '1028', 'start': 100, 'end': 220, 'name': 'DE prayer 1\n祈祷1'},
                        {'track': 1, 'cue_id': '1029', 'start': 220, 'end': 350, 'name': 'DE prayer 2\n祈祷2'},
                        {'track': 1, 'cue_id': '1052', 'start': 350, 'end': 420, 'name': 'DE mantra\n心咒'},
                        {'track': 1, 'cue_id': '1053', 'start': 420, 'end': 520, 'name': 'DE ded\n回向'},
                        {'track': 1, 'cue_id': '1057', 'start': 520, 'end': 620, 'name': 'DE after\n后句'},
                        {'track': 1, 'cue_id': '1278', 'start': 700, 'end': 800, 'name': 'DE pre-end\n尾前'},
                        {'track': 1, 'cue_id': '1279', 'start': 800, 'end': 900, 'name': 'DE closing\n尾回向'},
                    ],
                },
            }
            cues = [{'cue_id': s['cue_id'], 'start': s['start'], 'end': s['end'], 'lines': [[s['name'].splitlines()[0]], [s['name'].splitlines()[1]]]}
                    for s in snapshot['tracks']['subtitle']]
            overlays = {4: [(0, 500, title_png), (500, 1000, title_png)]}
            video_fades = [
                {'track': 1, 'frames': [0, 350], 'fades': {'FadeIn': 25, 'FadeOut': 0}},
                {'track': 1, 'frames': [900, 1000], 'fades': {'FadeIn': 0, 'FadeOut': 25}},
                {'track': 4, 'frames': [0, 500], 'fades': {'FadeIn': 0, 'FadeOut': 13}},
                {'track': 4, 'frames': [500, 1000], 'fades': {'FadeIn': 13, 'FadeOut': 0}},
            ]
            handoff = {
                'segments': [
                    {'ordinal': 4, 'video': {'path': str(dub4)}},
                    {'ordinal': 5, 'video': {'path': str(dub5)}},
                ],
                'inserts': [
                    {'event_id': 'ins-3', 'asset_id': '念咒003', 'media': {'path': str(ins3)}},
                    {'event_id': 'ins-6', 'asset_id': '念咒006', 'media': {'path': str(ins6)}},
                ],
            }
            source_reference = {
                'original': {
                    'segments': {
                        '4': {'path': str(orig4), 'rough_frames': [0, 500]},
                        '5': {'path': str(orig5), 'rough_frames': [500, 1200]},
                    },
                },
            }
            prefs = {
                'policy': PREFERENCES_POLICY,
                'course_binding': {'project_id': 'p1', 'shared_plan_sha256': 's1'},
                'approved_by_human': True,
                'slot_rules': {},
                'shared_restore_events': [],
                'shared_timeline_review_edits': {
                    'policy': TIMELINE_REVIEW_EDITS_POLICY,
                    'approved_by_human': True,
                    'first_cue_snap_to_zero': {'enabled': True, 'approved_by_human': True, 'max_start_frames': 10},
                    'replace_dub_with_original': [
                        {
                            'edit_id': 'prayer-s4', 'ordinal': 4,
                            'approved_by_human': True,
                            'original_source_frames': [100, 400],  # 300f (+50f vs German's 250f!)
                            'anchor_after_cue_id': '1027', 'extend_to_segment_end': True,
                            'gain_db': -7.0, 'fade_in_frames': 8, 'fade_out_frames': 0,
                            'cue_offsets': [
                                {'cue_id': '1028', 'offset_frames': [10, 150]},
                                {'cue_id': '1029', 'offset_frames': [150, 300]},
                            ],
                        },
                        {
                            'edit_id': 'mantra-s5', 'ordinal': 5,
                            'approved_by_human': True,
                            'original_source_frames': [0, 220],  # 220f (+50f vs German's 170f!)
                            'starts_at_segment_start': True, 'anchor_before_cue_id': '1057',
                            'gain_db': -8.0, 'fade_in_frames': 0, 'fade_out_frames': 8,
                            'cue_offsets': [
                                {'cue_id': '1052', 'offset_frames': [0, 50]},
                                {'cue_id': '1053', 'offset_frames': [120, 220]},
                            ],
                        },
                        {
                            'edit_id': 'closing-s5', 'ordinal': 5,
                            'approved_by_human': True,
                            'original_source_frames': [400, 550],  # 150f (+50f vs German's 100f!)
                            'anchor_after_cue_id': '1278', 'extend_to_segment_end': True,
                            'gain_db': -9.0, 'fade_in_frames': 8, 'fade_out_frames': 0,
                            'cue_offsets': [
                                {'cue_id': '1279', 'offset_frames': [0, 150]},
                            ],
                        },
                    ],
                    'insert_overrides': [
                        {'event_id': 'ins-3', 'asset_id': '念咒003', 'action': 'trim_head', 'frames': 22, 'approved_by_human': True},
                        {'event_id': 'ins-6', 'asset_id': '念咒006', 'action': 'delete', 'approved_by_human': True},
                    ],
                },
            }
            validate_preferences(prefs)
            model, new_ov, new_cues, new_fades, applied = apply_timeline_review_edits(
                snapshot, overlays, cues, video_fades,
                handoff=handoff, source_reference=source_reference, preferences=prefs,
            )
            # Net delta = +50 (prayer) +50 (mantra) +50 (closing) -22 (ins3) -100 (ins6) = +28 => 1028 frames!
            self.assertEqual(model['main_frames'], 1028)
            self.assertEqual(len(applied), 6)
            # First cue snapped 5 -> 0
            self.assertEqual(new_cues[0]['start'], 0)
            # Prayer cues aligned to [110, 250), [250, 400)
            self.assertEqual((new_cues[1]['start'], new_cues[1]['end']), (110, 250))
            self.assertEqual((new_cues[2]['start'], new_cues[2]['end']), (250, 400))
            # Mantra + dedication aligned to [400, 450), [520, 620), followed by 1057 at 620!
            self.assertEqual((new_cues[3]['start'], new_cues[3]['end']), (400, 450))
            self.assertEqual((new_cues[4]['start'], new_cues[4]['end']), (520, 620))
            self.assertEqual((new_cues[5]['start'], new_cues[5]['end']), (620, 720))
            # Closing prayer aligned to [878, 1028)
            self.assertEqual((new_cues[7]['start'], new_cues[7]['end']), (878, 1028))
            # Marker shifted by +50 +50 -22 = +78 => 828
            self.assertIn('828', model['markers'])
            # Final V4 flyer ends at 1028, and deleted ins6 tail V1 fade was dropped!
            self.assertEqual(new_ov[4][-1][1], 1028)
            self.assertEqual(len([f for f in new_fades if f['track'] == 1]), 1)

    def test_unconfirmed_preferences_and_items_fall_back_to_standard_rules(self):
        """Unconfirmed preference files, unconfirmed blocks, and unconfirmed items are NEVER auto-applied."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lang_dir = root / 'de'
            lang_dir.mkdir()
            handoff_path = lang_dir / 'handoff.json'
            handoff_path.write_text('{}', encoding='utf-8')
            dub4 = root / 'seg04.mp4'
            orig4 = root / 'orig04.mov'
            ins6 = root / 'chant006.mov'
            title_png = root / 'title.png'
            for p in (dub4, orig4, ins6, title_png):
                p.write_bytes(b'stub')
            handoff = {
                'binding': {'project_id': 'p1', 'content': '课程'},
                'shared_plan': {'sha256': 's1'},
                'segments': [{'ordinal': 4, 'video': {'path': str(dub4)}}],
                'inserts': [{'event_id': 'ins-6', 'asset_id': '念咒006', 'media': {'path': str(ins6)}}],
            }
            source_reference = {'original': {'segments': {'4': {'path': str(orig4), 'rough_frames': [0, 300]}}}}

            # 1. Auto-discovered unconfirmed silence-preferences.json -> cleanly ignored (returns None, None)
            import json
            pref_file = root / 'silence-preferences.json'
            unconfirmed_file = {
                'policy': PREFERENCES_POLICY,
                'course_binding': {'project_id': 'p1', 'shared_plan_sha256': 's1'},
                'approved_by_human': False,
                'slot_rules': {'a -> b': {'action': 'keep', 'approved_by_human': False}},
                'shared_restore_events': [],
            }
            pref_file.write_text(json.dumps(unconfirmed_file), encoding='utf-8')
            p_found, p_data = load_course_preferences(handoff, handoff_path)
            self.assertIsNone(p_found)
            self.assertIsNone(p_data)

            # 2. apply_preferences_to_cuts ignores unconfirmed file AND unconfirmed per-item slot rule
            cuts_in = [{'number': 1, 'frames': [10, 50], 'slot': 'a -> b', 'base_slot': 'a -> b'}]
            res, excl, acts = apply_preferences_to_cuts(cuts_in, unconfirmed_file)
            self.assertEqual(res, [[10, 50]])
            self.assertEqual(excl, [])
            self.assertEqual(acts, [])
            partial_file = {**unconfirmed_file, 'approved_by_human': True}
            res2, excl2, acts2 = apply_preferences_to_cuts(cuts_in, partial_file)
            self.assertEqual(res2, [[10, 50]])
            self.assertEqual(acts2, [])

            # 3. apply_timeline_review_edits skips unconfirmed block AND unconfirmed individual items
            snapshot = {
                'main_frames': 200, 'start': 0, 'end': 200,
                'settings': {'timelineFrameRate': '50'}, 'markers': {},
                'tracks': {
                    'video': [
                        {'track': 1, 'start': 0, 'end': 100, 'src': 0, 'path': str(dub4), 'name': dub4.name, 'audio_links': [[0, 100]]},
                        {'track': 1, 'start': 100, 'end': 200, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'audio_links': [[100, 200]]},
                        {'track': 2, 'start': 0, 'end': 100, 'src': 0, 'path': str(orig4), 'name': orig4.name, 'audio_links': [[0, 100]]},
                        {'track': 2, 'start': 100, 'end': 200, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'audio_links': [[100, 200]]},
                    ],
                    'audio': [
                        {'track': 1, 'start': 0, 'end': 100, 'src': 0, 'path': str(dub4), 'name': dub4.name, 'gain_db': 0},
                        {'track': 1, 'start': 100, 'end': 200, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'gain_db': -8.0},
                        {'track': 2, 'start': 0, 'end': 100, 'src': 0, 'path': str(orig4), 'name': orig4.name, 'gain_db': 0},
                        {'track': 2, 'start': 100, 'end': 200, 'src': 0, 'path': str(ins6), 'name': ins6.name, 'gain_db': 0},
                    ],
                    'subtitle': [{'track': 1, 'cue_id': '1', 'start': 5, 'end': 90, 'name': 'Hi\n你好'}],
                },
            }
            cues = [{'cue_id': '1', 'start': 5, 'end': 90, 'lines': [['Hi'], ['你好']]}]
            overlays = {4: [(0, 200, title_png)]}
            fades = [{'track': 4, 'frames': [0, 200], 'fades': {'FadeIn': 0, 'FadeOut': 0}}]
            # Confirmed file + confirmed block, but individual items lack approved_by_human=True -> nothing applied!
            mixed_prefs = {
                'policy': PREFERENCES_POLICY,
                'course_binding': {'project_id': 'p1', 'shared_plan_sha256': 's1'},
                'approved_by_human': True,
                'slot_rules': {},
                'shared_restore_events': [],
                'shared_timeline_review_edits': {
                    'policy': TIMELINE_REVIEW_EDITS_POLICY,
                    'approved_by_human': True,
                    'first_cue_snap_to_zero': {'enabled': True, 'max_start_frames': 10},  # missing approved_by_human!
                    'insert_overrides': [{'event_id': 'ins-6', 'asset_id': '念咒006', 'action': 'delete', 'approved_by_human': False}],
                },
            }
            m, ov, nc, nf, applied = apply_timeline_review_edits(
                snapshot, overlays, cues, fades,
                handoff=handoff, source_reference=source_reference, preferences=mixed_prefs,
            )
            self.assertEqual(applied, [])
            self.assertEqual(m['main_frames'], 200)
            self.assertEqual(nc[0]['start'], 5)

    def test_preserves_v1_scene_cuts_and_marks_sky_duplicate_overlaps(self):
        """V1 scene cuts from 5.2_scene_scan must NEVER be merged, and duplicate source overlaps get Sky markers."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dub5 = root / 'seg05_ta.mp4'
            orig5 = root / 'orig05.mov'
            title_png = root / 'title.png'
            for p in (dub5, orig5, title_png):
                p.write_bytes(b'stub')

            # Scene cut at src 41399 (timeline 500) splits dub5 into [300, 500) and [500, 700).
            # Cue 1278 ends at timeline 625 (src 41524), overrunning past orig5 start src 41400 by 125 frames!
            # Also orig5 [0, 220) followed by dub5 starting at src 170 -> 50-frame overlap at join 220!
            snapshot = {
                'main_frames': 700, 'start': 0, 'end': 700,
                'settings': {'timelineFrameRate': '50'},
                'markers': {},
                'tracks': {
                    'video': [
                        {'track': 1, 'start': 0, 'end': 170, 'src': 0, 'path': str(dub5), 'name': dub5.name, 'audio_links': [[0, 170]]},
                        {'track': 1, 'start': 170, 'end': 300, 'src': 170, 'path': str(dub5), 'name': dub5.name, 'audio_links': [[170, 300]]},
                        {'track': 1, 'start': 300, 'end': 500, 'src': 41199, 'path': str(dub5), 'name': dub5.name, 'audio_links': [[300, 500]]},
                        {'track': 1, 'start': 500, 'end': 700, 'src': 41399, 'path': str(dub5), 'name': dub5.name, 'audio_links': [[500, 700]]},
                        {'track': 2, 'start': 0, 'end': 170, 'src': 0, 'path': str(orig5), 'name': orig5.name, 'audio_links': [[0, 170]]},
                        {'track': 2, 'start': 170, 'end': 300, 'src': 170, 'path': str(orig5), 'name': orig5.name, 'audio_links': [[170, 300]]},
                        {'track': 2, 'start': 300, 'end': 500, 'src': 41199, 'path': str(orig5), 'name': orig5.name, 'audio_links': [[300, 500]]},
                        {'track': 2, 'start': 500, 'end': 700, 'src': 41399, 'path': str(orig5), 'name': orig5.name, 'audio_links': [[500, 700]]},
                    ],
                    'audio': [
                        {'track': 1, 'start': 0, 'end': 170, 'src': 0, 'path': str(dub5), 'name': dub5.name, 'gain_db': 0},
                        {'track': 1, 'start': 170, 'end': 300, 'src': 170, 'path': str(dub5), 'name': dub5.name, 'gain_db': 0},
                        {'track': 1, 'start': 300, 'end': 500, 'src': 41199, 'path': str(dub5), 'name': dub5.name, 'gain_db': 0},
                        {'track': 1, 'start': 500, 'end': 700, 'src': 41399, 'path': str(dub5), 'name': dub5.name, 'gain_db': 0},
                        {'track': 2, 'start': 0, 'end': 170, 'src': 0, 'path': str(orig5), 'name': orig5.name, 'gain_db': 0},
                        {'track': 2, 'start': 170, 'end': 300, 'src': 170, 'path': str(orig5), 'name': orig5.name, 'gain_db': 0},
                        {'track': 2, 'start': 300, 'end': 500, 'src': 41199, 'path': str(orig5), 'name': orig5.name, 'gain_db': 0},
                        {'track': 2, 'start': 500, 'end': 700, 'src': 41399, 'path': str(orig5), 'name': orig5.name, 'gain_db': 0},
                    ],
                    'subtitle': [
                        {'track': 1, 'cue_id': '1052', 'start': 0, 'end': 170, 'name': 'TA mantra\n心咒'},
                        {'track': 1, 'cue_id': '1057', 'start': 170, 'end': 300, 'name': 'TA mid\n中段'},
                        {'track': 1, 'cue_id': '1278', 'start': 300, 'end': 625, 'name': 'TA pre-end\n尾前'},
                        {'track': 1, 'cue_id': '1279', 'start': 625, 'end': 700, 'name': 'TA closing\n尾回向'},
                    ],
                },
            }
            cues = [{'cue_id': s['cue_id'], 'start': s['start'], 'end': s['end'],
                     'lines': [[s['name'].splitlines()[0]], [s['name'].splitlines()[1]]]}
                    for s in snapshot['tracks']['subtitle']]
            overlays = {4: [(0, 700, title_png)]}
            fades = [{'track': 4, 'frames': [0, 700], 'fades': {'FadeIn': 0, 'FadeOut': 0}}]
            handoff = {'segments': [{'ordinal': 5, 'video': {'path': str(dub5)}}], 'inserts': []}
            source_reference = {'original': {'segments': {'5': {'path': str(orig5), 'rough_frames': [0, 44000]}}}}
            prefs = {
                'policy': PREFERENCES_POLICY,
                'course_binding': {'project_id': 'p1', 'shared_plan_sha256': 's1'},
                'approved_by_human': True,
                'slot_rules': {},
                'shared_restore_events': [],
                'shared_timeline_review_edits': {
                    'policy': TIMELINE_REVIEW_EDITS_POLICY,
                    'approved_by_human': True,
                    'replace_dub_with_original': [
                        {
                            'edit_id': 'mantra-s5', 'ordinal': 5, 'approved_by_human': True,
                            'original_source_frames': [0, 220],  # +50f over dub's 170f -> overlaps dub5 src 170..220
                            'starts_at_segment_start': True, 'anchor_before_cue_id': '1057',
                            'gain_db': -8.0, 'fade_in_frames': 0, 'fade_out_frames': 8,
                            'cue_offsets': [{'cue_id': '1052', 'offset_frames': [0, 100]}],
                        },
                        {
                            'edit_id': 'closing-s5', 'ordinal': 5, 'approved_by_human': True,
                            'original_source_frames': [41400, 41600],  # dub ended at src 41524 -> 124f overlap!
                            'anchor_after_cue_id': '1278', 'extend_to_segment_end': True,
                            'gain_db': -9.0, 'fade_in_frames': 8, 'fade_out_frames': 0,
                            'cue_offsets': [{'cue_id': '1279', 'offset_frames': [0, 200]}],
                        },
                    ],
                    'insert_overrides': [],
                },
            }
            model, _, _, _, applied = apply_timeline_review_edits(
                snapshot, overlays, cues, fades,
                handoff=handoff, source_reference=source_reference, preferences=prefs,
            )
            self.assertEqual(len(applied), 2)
            v1 = [r for r in model['tracks']['video'] if r['track'] == 1]
            # Scene cut at src 41399 (now shifted +50 => frame 550) MUST remain split into TWO V1 clips!
            cut_starts = [r['start'] for r in v1]
            self.assertIn(550, cut_starts)
            seg_before_cut = next(r for r in v1 if r['end'] == 550)
            seg_after_cut = next(r for r in v1 if r['start'] == 550)
            self.assertEqual(seg_before_cut['src'] + (seg_before_cut['end'] - seg_before_cut['start']), 41399)
            self.assertEqual(seg_after_cut['src'], 41399)
            self.assertEqual(seg_after_cut['end'], 675)  # 625 + 50
            # Both duplicate source-frame overlaps MUST emit Sky markers!
            sky_markers = {int(k): v for k, v in model['markers'].items() if v.get('color') == 'Sky'}
            # 1) orig5 [0, 220) -> dub5 [220, 350) src 170 => Sky marker at [220, 270) (50f)
            self.assertIn(220, sky_markers)
            self.assertEqual(sky_markers[220]['duration'], 50)
            self.assertEqual(sky_markers[220]['name'], 'duplicate')
            # 2) dub5 [550, 675) src [41399, 41524) -> orig5 [675, 875) src [41400, 41600) => Sky at [551, 675) (124f)
            self.assertIn(551, sky_markers)
            self.assertEqual(sky_markers[551]['duration'], 124)
            self.assertEqual(sky_markers[551]['name'], 'duplicate')


if __name__ == '__main__':
    unittest.main()
