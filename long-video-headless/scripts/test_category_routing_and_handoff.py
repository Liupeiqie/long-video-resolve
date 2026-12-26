"""Regression tests for 3-category / 8-subprofile routing, subtitled Tibetan recitation,
rough-to-fine handoff reuse, and HeyGen OAuth onboarding + single-download Excel gate.
"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
FINE_SCRIPTS_DIR = SCRIPTS_DIR.parent.parent / 'long-video-fine-edit-headless' / 'scripts'
for p in (SCRIPTS_DIR, FINE_SCRIPTS_DIR):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.append(str(p))

import category_router as cr
import course_workflow as cw
import heygen_return as hr
import heygen_upload as hu
from subtitles import Cue


class CategoryRoutingAndHandoffTests(unittest.TestCase):
    def test_01_all_8_subprofiles_load_and_have_valid_tiers(self):
        self.assertEqual(len(cr.ALL_SUBPROFILES), 8)
        tiers = {}
        for sp in cr.ALL_SUBPROFILES:
            prof = cr.load_profile(sp)
            self.assertEqual(prof['subprofile'], sp)
            self.assertIn(prof['difficulty_tier'], ('H', 'M', 'L'))
            self.assertTrue(prof['tibetan_recitation_policy']['detect_subtitled'])
            self.assertEqual(prof['tibetan_recitation_policy']['subtitled_restore_mode'], 'replace_av_keep_subtitle')
            tiers[sp] = prof['difficulty_tier']
        self.assertEqual(tiers['speech.interpreted'], 'H')
        self.assertEqual(tiers['qa.interpreted'], 'H')
        self.assertEqual(tiers['speech.hosted_direct'], 'M')
        self.assertEqual(tiers['course.standard'], 'L')
        self.assertEqual(tiers['course.ppt_heavy'], 'L')

    def test_02_legacy_course_manifest_backward_compatible_routing(self):
        self.assertEqual(cr.resolve_profile({'content': '问答', 'interpretation': 'present'})['subprofile'], 'qa.interpreted')
        self.assertEqual(cr.resolve_profile({'content': '问答', 'interpretation': 'absent'})['subprofile'], 'qa.direct_dialogue')
        self.assertEqual(cr.resolve_profile({'content': '演讲', 'interpretation': 'present'})['subprofile'], 'speech.interpreted')
        self.assertEqual(cr.resolve_profile({'content': '演讲', 'interpretation': 'absent'})['subprofile'], 'speech.hosted_direct')
        self.assertEqual(cr.resolve_profile({'content': '课程', 'interpretation': 'absent'})['subprofile'], 'course.standard')

    def test_03_course_profile_prunes_interpretation_stage3_and_optional_preview(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            movie = root / 'lesson01.mp4'
            movie.write_bytes(b'fake')
            course = root / '课程.course.json'
            course.write_text(json.dumps({
                'root': str(root),
                'content': '课程',
                'video_category': 'course',
                'video_subprofile': 'course.standard',
                'source': {'path': str(movie), 'rate': '50', 'frames': 1000},
            }), encoding='utf-8')
            wf = cw.profile(course, 'absent', 1, {})
            ids = {s['id'] for s in wf['stages']}
            self.assertEqual(wf['video_category'], 'course')
            self.assertEqual(wf['video_subprofile'], 'course.standard')
            self.assertEqual(wf['difficulty_tier'], 'L')
            self.assertNotIn('interpretation_candidates', ids)
            self.assertNotIn('residual_review', ids)
            self.assertNotIn('review_preview', ids)

            # Explicit override --render-review-mp4 brings review_preview back
            wf_mp4 = cw.profile(course, 'absent', 1, {}, render_review_mp4=True)
            self.assertIn('review_preview', {s['id'] for s in wf_mp4['stages']})

    def test_04_subtitled_tibetan_recitation_and_course_clues(self):
        cues = [
            Cue('1', 0, 3000, ('顶礼本师释迦牟尼佛',)),
            Cue('2', 3000, 6000, ('嗡班杂萨埵吽',)),
            Cue('3', 6000, 9000, ('大家看这张图上的第一条',)),
            Cue('4', 9000, 12000, ('你们觉得是不是这样？',)),
        ]
        tib = cr.detect_subtitled_tibetan_recitation_clues(cues)
        self.assertEqual([x['cue_id'] for x in tib], ['1', '2'])
        self.assertTrue(all(x['has_subtitle'] and x['restore_mode'] == 'replace_av_keep_subtitle' for x in tib))
        self.assertEqual([x['cue_id'] for x in cr.detect_deictic_gesture_clues(cues)], ['3'])
        self.assertEqual([x['cue_id'] for x in cr.detect_audio_interaction_clues(cues)], ['4'])

    def test_05_rough_to_fine_handoff_reuse_roundtrip(self):
        with TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / 'edit.json').write_text(json.dumps({'frames': 1000, 'deleted': []}), encoding='utf-8')
            (run / 'scenes.json').write_text(json.dumps({
                'shots': [
                    {'start': 0, 'end': 400, 'class': 'lecturer'},
                    {'start': 400, 'end': 700, 'class': 'insert'},
                    {'start': 700, 'end': 1000, 'class': 'lecturer'},
                ]
            }), encoding='utf-8')
            (run / 'scope.json').write_text(json.dumps({
                'turns': [
                    {'start': 0, 'end': 400, 'action': 'keep', 'actual_speakers': ['host']},
                    {'start': 400, 'end': 1000, 'action': 'keep', 'actual_speakers': ['lecturer']},
                ]
            }), encoding='utf-8')
            (run / 'protected-inserts.json').write_text(json.dumps({
                'inserts': [{
                    'protected_audio_kind': 'tibetan_recitation',
                    'axis02_frames': [100, 250],
                    'source_frames': [100, 250],
                    'has_subtitle': True,
                    'source_cue_ids': ['1', '2'],
                    'evidence_ref': 'obs-tib-1',
                }]
            }), encoding='utf-8')
            root=run.parent
            media=root/'protected.mov';media.write_bytes(b'synthetic protected media')
            snapshot=root/'anchor-snapshot.json';snapshot.write_text(json.dumps({'fingerprint':'fp'}))
            protected=run/'protected-inserts.json'
            receipt=json.loads(protected.read_text())
            receipt.update(timeline_fingerprint='fp',edit_sha256=hr.sha(run/'edit.json'))
            receipt['inserts'][0].update(event_id='protected',asset_frames=[0,150],
                before={'frame':100},after={'frame':250},media={'path':str(media),'sha256':hr.sha(media)})
            protected.write_text(json.dumps(receipt))
            manifest = {'content': '课程', 'video_category': 'course', 'video_subprofile': 'course.standard'}
            rough = {'anchor_snapshot':str(snapshot),'no_dub_gaps': [{'timeline_frames': [850, 980], 'kind': 'applause', 'evidence_ref': 'obs-end'}]}
            base = {'segments': [{'ordinal': 1, 'frames': [0, 1000]}]}

            reuse = hr.build_rough_cut_reuse(run, manifest, rough, base)
            self.assertEqual(reuse['schema'], 'rough-cut-reuse-v1')
            self.assertEqual(len(reuse['segments']), 1)
            self.assertEqual(reuse['segments'][0]['scene_cuts'], [400, 700])
            events = reuse['protected_audio_events']
            self.assertEqual(len(events), 2)
            sub_tib = [e for e in events if e['kind'] == 'tibetan_recitation' and e['has_subtitle']]
            self.assertEqual(len(sub_tib), 1)
            self.assertEqual(sub_tib[0]['restore_mode'], 'replace_av_keep_subtitle')
            self.assertEqual(reuse['content_profile']['video_category'], 'course')
            self.assertEqual(reuse['content_profile']['ending_applause']['status'], 'applause')
            self.assertEqual([c['segment_frame'] for c in reuse['speaker_change_frames']], [400])

            # Cross-skill verification against the active v1.0.0 fine-edit handoff consumer
            import fine_handoff_notes as fhn
            handoff = {
                'segments': [{'ordinal': 1, 'video': {'path': str(media)}}],
                'protected_audio_events': [
                    {'event_id': 'ev-tib-1', 'ordinal': 1, 'kind': 'chanting',
                     'protected_audio_kind': 'tibetan-in-chinese-lecture', 'segment_frames': [100, 250]},
                ],
                'rough_cut_reuse': reuse,
            }
            snap = {
                'settings': {'timelineFrameRate': '50'},
                'tracks': {'video': [{'track': 1, 'path': str(media), 'start': 0, 'end': 1000, 'src': 0}]},
                'markers': {},
            }
            notes = fhn.extract_handoff_review_notes(handoff, snap)
            self.assertEqual(notes['protected_audio_count'], 1)
            self.assertEqual(notes['protected_audio_hints'][0]['timeline_frames'], [100, 250])

    def test_06_heygen_onboarding_manual_track_speaker_gate_and_single_download(self):
        guide = hu.onboarding_guide()
        self.assertEqual(guide['schema'], 'heygen-onboarding-v1')
        self.assertTrue(any('OAuth' in s for s in guide['steps']))

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course = {'root': str(root), 'content': '问答'}
            key = hu.media_key('acct', 'ws', 'a' * 64)
            xlsx = root / 'downloaded.xlsx'
            xlsx.write_bytes(b'PK-fake-xlsx-v1')
            rec = root / 'downloaded.json'
            rec.write_text(json.dumps({
                'saved_version': 3,
                'settings': [{'speaker': 'S1', 'track': 'T1', 'voice': 'V1'}],
            }), encoding='utf-8')

            # Must refuse before manual Track/Speaker confirmation
            with self.assertRaisesRegex(ValueError, 'await-manual-track-speaker-setup'):
                hu.register_shared_master_excel(course, key, 1, xlsx, rec, track_speaker_manually_confirmed=False)

            # First registration succeeds and caches master-proofread.xlsx
            first = hu.register_shared_master_excel(course, key, 1, xlsx, rec, track_speaker_manually_confirmed=True)
            self.assertEqual(first['status'], 'registered-shared-master-excel')
            self.assertFalse(first['download_skipped'])

            # Subsequent languages reuse the single downloaded workbook without re-downloading
            second = hu.register_shared_master_excel(course, key, 1, xlsx, rec, track_speaker_manually_confirmed=True)
            self.assertEqual(second['status'], 'reused-existing-master-excel')
            self.assertTrue(second['download_skipped'])
            self.assertTrue(hu.get_shared_master_excel(course, key, 1)['exists'])


if __name__ == '__main__':
    unittest.main()
