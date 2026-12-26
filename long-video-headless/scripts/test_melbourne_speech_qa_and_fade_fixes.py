"""Regression tests for the 2026-12-10 Melbourne speech log root causes (M1-M5):
- M1: Speech/course must never be misclassified as Q&A (no 【Q01】/↳ 堪布回答/↳ 观众追问/发言),
      and mid-sentence '而我是来自于...' must not trigger Q&A salutation recovery.
- M2: Category-aware speaker anchor naming in boundary_adjudicator & deterministic_compiler.
- M3: Opening fade trims stop before required speech, retaining the real visual plateau measurement.
- M4: Retained dark/black-fade mid-clip packaging shots (obs-pkg-*.json) surfaced as V2 patch alerts in review report.
- M5: Demonstrative specific_gesture purple markers ('比划转转经轮', '高举手比划楼房高度') preserved while
      routine gestures stay filtered; 01 timeline source SRT helper resolves cleanly.
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
import deterministic_compiler as dc
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import numpy as np

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import boundary_adjudicator as ba
import headless_timeline as ht
import review_report as rr


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class MelbourneSpeechQaAndFadeFixesTests(unittest.TestCase):
    def test_m1_speech_never_misclassified_as_qa_even_with_audience_quip_and_wo_shi_lai_zi(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / '2014.10.19. 澳大利亚 墨尔本大学【藏传佛教的慈悲幸福观】'
            run_dir = root / '临时' / '演讲' / 'rough-cut'
            run_dir.mkdir(parents=True)
            course_p = root / '演讲.course.json'
            course_p.write_text(json.dumps({
                'content': '演讲',
                'video_category': 'speech',
                'video_subprofile': 'speech.hosted_direct',
            }, ensure_ascii=False), encoding='utf-8')
            (run_dir / 'state.json').write_text(json.dumps({
                'course_path': str(course_p),
            }, ensure_ascii=False), encoding='utf-8')

            anc = {
                'settings': {'timelineFrameRate': '50'},
                'start': 0,
                'end': 111890,
                'project_name': '澳大利亚 墨尔本大学【藏传佛教的慈悲幸福观】',
                'tracks': {
                    'subtitle': [
                        {'start': 0, 'end': 300, 'name': '女士们先生们 下午好'},
                        {'start': 18598, 'end': 18900, 'name': '而我是来自于这样的高原的一个佛教修行者'},
                        {'start': 48282, 'end': 48400, 'name': 'Why did I laugh?'},
                        {'start': 48987, 'end': 49400, 'name': '刚才这位同学问为什么笑'},
                    ],
                },
                'markers': {
                    '0': {'color': 'Blue', 'name': '主持人开场', 'duration': 1, 'note': '', 'customData': 'long-video-resolve:anchor:spk-0'},
                    '13428': {'color': 'Blue', 'name': '堪布开始讲话', 'duration': 1, 'note': '', 'customData': 'long-video-resolve:anchor:spk-13428'},
                    '48282': {'color': 'Blue', 'name': '回答结束·观众发言', 'duration': 1, 'note': '', 'customData': 'long-video-resolve:anchor:spk-48282'},
                    '48987': {'color': 'Blue', 'name': '堪布开始回答', 'duration': 1, 'note': '', 'customData': 'long-video-resolve:anchor:spk-48987'},
                    '62250': {
                        'color': 'Purple',
                        'name': '比划转转经轮',
                        'duration': 1,
                        'note': '讲者谈到藏人转转经轮及拿转经轮时，右手高举至面部一侧并竖起食指，做出模拟持握与转动转经轮的示范手势',
                        'customData': 'long-video-resolve:anchor:vis-62250',
                    },
                    '63750': {
                        'color': 'Purple',
                        'name': '比划转转经轮旋转传递',
                        'duration': 1,
                        'note': '讲者讲到用转经轮让爱不断旋转、一代代传递时，右臂抬高至肩部外侧并屈指在空中划出旋转与传递的示范手势',
                        'customData': 'long-video-resolve:anchor:vis-63750',
                    },
                    '104250': {
                        'color': 'Purple',
                        'name': '高举手比划楼房高度',
                        'duration': 1,
                        'note': '演讲者将右手高举过头顶、掌心向下平伸，明确比划高楼高度',
                        'customData': 'long-video-resolve:anchor:vis-104250',
                    },
                },
            }
            edit = {'frames': 111890, 'deleted': [[0, 1868]]}
            sdk01 = {'end': 113758}
            (run_dir / 'anchored.sdk.json').write_text(json.dumps(anc, ensure_ascii=False), encoding='utf-8')
            (run_dir / 'edit.json').write_text(json.dumps(edit, ensure_ascii=False), encoding='utf-8')
            (run_dir / '01.sdk.json').write_text(json.dumps(sdk01, ensure_ascii=False), encoding='utf-8')

            self.assertEqual(rr.detect_course_category(run_dir), 'speech')
            self.assertFalse(rr.should_build_qa_hierarchy(None, run_dir))

            rep = rr.generate_review_report(
                run_dir,
                project_name='墨尔本演讲',
                timeline_name='【粗剪·演讲】墨尔本大学',
            )
            self.assertEqual(rep['video_category'], 'speech')
            self.assertEqual(rep['marker_stats']['yellow_sections'], 0)
            self.assertEqual(rep['priority_3_qa_sections'], [])
            # M5: all 3 real demonstrative gestures preserved as Purple
            self.assertEqual(rep['marker_stats']['purple_display'], 3)
            self.assertEqual(rep['marker_stats']['hidden_gesture_purple'], 0)
            # M1+M2: legacy Q&A Blue names normalized to speech labels, zero '↳ 堪布回答' / '【Q01】'
            blue_names = [r['name'] for r in rep['priority_3_blue_speakers']]
            self.assertIn('现场观众插话/互动', blue_names)
            self.assertIn('堪布继续演讲', blue_names)
            self.assertNotIn('↳ 堪布回答', blue_names)
            self.assertNotIn('↳ 观众追问/发言', blue_names)

            md_txt = Path(rep['md_path']).read_text(encoding='utf-8')
            html_txt = Path(rep['html_path']).read_text(encoding='utf-8')
            for doc_txt in (md_txt, html_txt):
                self.assertNotIn('【Q01】', doc_txt)
                self.assertNotIn('↳ 堪布回答', doc_txt)
                self.assertNotIn('一级问答段首', doc_txt)
                self.assertIn('比划转转经轮', doc_txt)
                self.assertIn('高举手比划楼房高度', doc_txt)

    def test_m1_salutation_regex_ignores_mid_sentence_er_wo_shi_lai_zi_but_keeps_questioner_intro(self):
        self.assertIsNone(rr._SALUTATION_RE.search('而我是来自于这样的高原的一个佛教修行者'))
        self.assertIsNotNone(rr._SALUTATION_RE.search('我是来自北京的学生'))
        self.assertIsNotNone(rr._SALUTATION_RE.search('您好，我是从纽约来的同学'))
        self.assertIsNotNone(rr._SALUTATION_RE.search('上师您好 我有个问题就是'))

    def test_m2_category_aware_speaker_anchor_names(self):
        # Speech labels: zero Q&A phrasing
        self.assertEqual(ba._chinese_speaker_anchor_name('lecturer', 'audience', video_category='speech'), '现场观众插话/互动')
        self.assertEqual(ba._chinese_speaker_anchor_name('audience', 'lecturer', video_category='speech'), '堪布继续演讲')
        self.assertEqual(ba._chinese_speaker_anchor_name('host', 'lecturer', video_category='speech'), '堪布开始演讲')
        self.assertEqual(ba._chinese_speaker_anchor_name('host', 'audience', video_category='speech'), '现场观众发言')
        self.assertEqual(ba._chinese_speaker_anchor_name('lecturer', 'host', video_category='speech'), '主持人发言')
        # Course labels
        self.assertEqual(ba._chinese_speaker_anchor_name('audience', 'lecturer', video_category='course'), '堪布继续讲课')
        self.assertEqual(ba._chinese_speaker_anchor_name('host', 'lecturer', video_category='course'), '堪布开始讲课')
        # Q&A labels preserved verbatim
        self.assertEqual(ba._chinese_speaker_anchor_name('lecturer', 'audience', video_category='qa'), '回答结束·观众发言')
        self.assertEqual(ba._chinese_speaker_anchor_name('audience', 'lecturer', video_category='qa'), '堪布开始回答')
        self.assertEqual(ba._chinese_speaker_anchor_name('host', 'audience', video_category='qa'), '观众开始提问')

    def test_m3_opening_source_fade_preserves_speech_before_stable_picture(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / 'rough-cut'
            perc_dir = run_dir / 'evidence' / 'perception'
            media_dir = perc_dir / 'media'
            media_dir.mkdir(parents=True)
            wav_p = media_dir / 'intro.wav'
            png_p = media_dir / 'intro.png'
            wav_p.write_bytes(b'RIFFdemo')
            png_p.write_bytes(b'\x89PNGdemo')
            wav_sha = _sha_bytes(wav_p.read_bytes())
            png_sha = _sha_bytes(png_p.read_bytes())

            (perc_dir / 'obs-intro.json').write_text(json.dumps({
                'task_id': 'intro',
                'schema_version': '2.1',
                'media_files': [
                    {'path': str(wav_p), 'sha256': wav_sha},
                    {'path': str(png_p), 'sha256': png_sha},
                ],
                'result': {
                    'audio_observed': True,
                    'packaging_observed': True,
                    'last_packaging_frame': 1845,
                    'first_retained_frame': 1846,
                    'first_required_audio_frame': 1868,
                    'host_or_gift_in_intro': False,
                    'frame_accurate_observed': True,
                    'retained_opening_role': 'host',
                    'source_fade_observed': True,
                    'fade_start_frame': 1846,
                    'first_stable_bright_frame': 1892,
                    'stable_picture_verified': True,
                    'summary': 'Intro packaging ends at 1845; fade reaches bright plateau at 1892 while host begins at 1868.',
                },
            }, ensure_ascii=False), encoding='utf-8')

            ctx = ba.AdjudicationContext(
                course_path=Path(td) / 'course.json',
                run_dir=run_dir,
                perc_dir=perc_dir,
                course={'video_category': 'speech'},
                sdk={'fingerprint': 'fp-demo'},
                plan={
                    'intro_task': {
                        'source_frames': [0, 2068],
                        'wav_path': str(wav_p),
                        'wav_sha256': wav_sha,
                        'strip_path': str(png_p),
                        'strip_sha256': png_sha,
                    },
                    'packaging_tasks': [],
                },
                shots=[],
                shot_cuts=[],
                cues=[{'id': '1', 'start': 1868, 'end': 1950, 'text': '女士们先生们 下午好'}],
                fps=Fraction(50),
                total_frames=5000,
                pcm=np.zeros(1600, dtype=np.float32),
                rms=np.zeros(50, dtype=np.float32),
                db=np.full(50, -60.0, dtype=np.float32),
                valleys=[],
                ctc_tokens=[],
                voice_matches=[],
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 1868)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [1846, 1868])
            self.assertEqual(fade_cut['first_stable_bright_frame'], 1892)
            self.assertTrue(fade_cut['audio_preserving_cut'])
            self.assertEqual(fade_cut['retained_audio_frame'], 1868)
            self.assertFalse(fade_cut.get('crosses_first_required_audio'))
            self.assertEqual(fade_cut.get('first_required_audio_frame'), 1868)
            self.assertEqual(fade_cut['clipped_audio_frames'], 0)
            self.assertFalse(fade_cut['needs_human_review'])
            self.assertTrue(fade_cut['boundary_verified'])
            self.assertEqual(fade_cut['overlapping_subtitles'], [])

            # Compile with real proof writer/claim validation, then read the source_fade_ref from disk.
            (run_dir / 'scenes.json').write_text('{}', encoding='utf-8')
            pdir = run_dir / 'proofs'
            registry = {}
            proof = dc._make_proofer(pdir, registry, 'fp-demo')
            cctx = SimpleNamespace(approved={'cuts': [fade_cut]}, run_dir=run_dir,
                                   scenes=[], cues=[], ver_bind={'baseline_fingerprint': 'fp-demo'})
            turns, _ = dc._compile_cut_turns(cctx, proof, [], None)
            fade_proof = json.loads(Path(registry[turns[0]['source_fade_ref']]['path']).read_text())
            from course_plan import verified_source_fade
            self.assertTrue(verified_source_fade(turns[0], {'evidence_files': registry, 'baseline_fingerprint': 'fp-demo'}))
            for key in ('crosses_first_required_audio', 'first_required_audio_frame', 'clipped_audio_frames',
                        'crosses_first_subtitle', 'overlapping_subtitles', 'needs_human_review', 'boundary_verified'):
                self.assertEqual(fade_proof[key], fade_cut[key], key)
            # Old saved cuts still display their historical clipping warning.
            legacy_cut = {**fade_cut, 'source_frames': [1846, 1892],
                          'crosses_first_required_audio': True, 'clipped_audio_frames': 24,
                          'crosses_first_subtitle': True, 'needs_human_review': True,
                          'overlapping_subtitles': [{'text': '女士们先生们 下午好'}]}
            with self.assertRaisesRegex(ValueError, 'would clip speech'):
                dc._compile_cut_turns(SimpleNamespace(approved={'cuts': [legacy_cut]}), proof, [], None)
            (run_dir / 'evidence' / 'approved-boundaries.json').write_text(json.dumps({'cuts': [legacy_cut]}), encoding='utf-8')
            (run_dir / 'anchored.sdk.json').write_text(json.dumps({
                'settings': {'timelineFrameRate': '50'}, 'end': 3108, 'tracks': {}, 'markers': {}}), encoding='utf-8')
            (run_dir / 'edit.json').write_text(json.dumps({'deleted': [[0, 1892]]}), encoding='utf-8')
            rep = rr.generate_review_report(run_dir)
            alert = rep['priority_1_opening_fade_alerts'][0]
            self.assertEqual(alert['join_02_frame'], 0)
            self.assertEqual(alert['source_frames_01'], [1846, 1892])
            self.assertTrue(alert['needs_human_review'])
            for report in (rep['md_path'], rep['html_path']):
                text = Path(report).read_text()
                self.assertIn('一号必看：片头渐亮截音告警', text)
                self.assertIn('1892', text)
                self.assertNotIn('本片无待人工', text)
            # A legacy clipping approval cannot make new cuts cross speech.
            obs_path = perc_dir / 'obs-intro.json'
            obs_doc = json.loads(obs_path.read_text())
            obs_doc['result']['allow_audio_clip_confirmed'] = True
            obs_path.write_text(json.dumps(obs_doc), encoding='utf-8')
            confirmed = ba._phase2_adjudicate_packaging(ctx)['opening_cuts'][-1]
            self.assertFalse(confirmed['needs_human_review'])
            self.assertTrue(confirmed['boundary_verified'])
            self.assertEqual(confirmed['source_frames'][1], 1868)
            # Subtitle-only crossing is also an alert, even if the audio estimate is later.
            obs_doc['result']['first_required_audio_frame'] = 1940
            obs_doc['result'].pop('allow_audio_clip_confirmed')
            obs_path.write_text(json.dumps(obs_doc), encoding='utf-8')
            subtitle_crossing = ba._phase2_adjudicate_packaging(ctx)['opening_cuts'][-1]
            self.assertFalse(subtitle_crossing['crosses_first_required_audio'])
            self.assertFalse(subtitle_crossing['needs_human_review'])
            self.assertEqual(subtitle_crossing['source_frames'][1], 1868)

    def test_m4_retained_dark_fade_packaging_surfaced_as_v2_patch_alert(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / '临时' / '演讲' / 'rough-cut'
            perc_dir = run_dir / 'evidence' / 'perception'
            perc_dir.mkdir(parents=True)
            (perc_dir / 'plan.json').write_text(json.dumps({
                'packaging_tasks': [{
                    'task_id': 'pkg-03',
                    'kind': 'mid_dark_packaging',
                    'candidate_range': [17954, 18920],
                    'source_frames': [17879, 18995],
                }],
            }, ensure_ascii=False), encoding='utf-8')
            (perc_dir / 'obs-pkg-03.json').write_text(json.dumps({
                'task_id': 'pkg-03',
                'result': {
                    'decision': 'retain',
                    'audio_observed': True,
                    'frame_accurate_observed': True,
                    'summary': 'Audience cutaway [17954, 18919] cuts to black and fades up across 19.3s while lecturer speaks continuously.',
                },
            }, ensure_ascii=False), encoding='utf-8')
            (run_dir / 'anchored.sdk.json').write_text(json.dumps({
                'settings': {'timelineFrameRate': '50'},
                'start': 0,
                'end': 30000,
                'project_name': '墨尔本演讲',
                'tracks': {'subtitle': []},
                'markers': {},
            }, ensure_ascii=False), encoding='utf-8')
            (run_dir / 'edit.json').write_text(json.dumps({
                'frames': 30000,
                'deleted': [[0, 1868]],
            }, ensure_ascii=False), encoding='utf-8')

            rep = rr.generate_review_report(run_dir, project_name='墨尔本演讲', timeline_name='02')
            alerts = rep['priority_1_dark_retained_alerts']
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]['task_id'], 'pkg-03')
            self.assertEqual(alerts[0]['timeline_frames_02'], [17954 - 1868, 18920 - 1868])
            self.assertAlmostEqual(alerts[0]['duration_s'], 19.32, places=2)
            md_txt = Path(rep['md_path']).read_text(encoding='utf-8')
            html_txt = Path(rep['html_path']).read_text(encoding='utf-8')
            self.assertIn('V2 补镜提醒', md_txt)
            self.assertIn('pkg-03', md_txt)
            self.assertIn('V2 补镜提醒', html_txt)

    def test_m5_find_source_srt_from_state_course_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srt_p = root / 'source.srt'
            srt_p.write_text('1\n00:00:01,000 --> 00:00:02,000\n你好\n', encoding='utf-8')
            course_p = root / '演讲.course.json'
            course_p.write_text(json.dumps({'srt': str(srt_p)}, ensure_ascii=False), encoding='utf-8')
            run_dir = root / '临时' / '演讲' / 'rough-cut'
            run_dir.mkdir(parents=True)
            (run_dir / 'state.json').write_text(json.dumps({'course_path': str(course_p)}, ensure_ascii=False), encoding='utf-8')

            found = ht._find_source_srt(run_dir)
            self.assertEqual(found, srt_p.resolve())


if __name__ == '__main__':
    unittest.main()
