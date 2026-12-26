"""Tests for Resolve 5-color human review marker hierarchy and 1-page review summary report."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import api_batch_runner
import review_report as rr


class ReviewReportAndMarkerHierarchyTests(unittest.TestCase):
    def test_high_bar_purple_filter_keeps_physical_display_and_drops_hand_gestures(self):
        self.assertTrue(rr.is_high_bar_purple_marker({
            'name': '展示佛陀僧衣供养物',
            'note': '提问者双手捧起僧衣呈送给堪布',
            'customData': 'visual-display',
        }))
        self.assertTrue(rr.is_high_bar_purple_marker({
            'name': 'PPT翻页展示法本',
            'note': '屏幕切换至核心偈颂',
            'customData': '',
        }))
        self.assertFalse(rr.is_high_bar_purple_marker({
            'name': '手势比简短或数字',
            'note': '主讲人说话时顺手比出数字手势',
            'customData': '',
        }))
        self.assertFalse(rr.is_high_bar_purple_marker({
            'name': '提问者竖起食指强调词汇',
            'note': '观众提问时自然手势强调',
            'customData': '',
        }))

    def test_technical_pink_detection(self):
        self.assertTrue(rr.is_technical_pink_marker({
            'color': 'Pink',
            'name': '堪布开口',
            'customData': 'no-dub-1',
        }))
        self.assertFalse(rr.is_technical_pink_marker({
            'color': 'Blue',
            'name': '堪布开始讲话',
            'customData': '',
        }))

    def test_qa_hierarchy_denoise_hide_pink_strict_purple_and_red_borderline(self):
        fps = 50.0
        # Two Q&A sections separated by applause, plus opening, closing, bursty blues, short gap, pink, purple noise/display
        markers = {
            '0': {'color': 'Cyan', 'name': '开口前空档（不配音）', 'duration': 155, 'note': '堪布开口前停顿', 'customData': 'no-dub-0-155'},
            '155': {'color': 'Pink', 'name': '堪布开口', 'duration': 1, 'note': '', 'customData': 'no-dub-0-155-onset'},
            '1000': {'color': 'Blue', 'name': '观众开始提问', 'duration': 1, 'note': '', 'customData': ''},
            # 1s flip-flop blip inside Q1 -> should be denoised + post-pruned
            '1500': {'color': 'Blue', 'name': '堪布开始讲话', 'duration': 1, 'note': '', 'customData': ''},
            '1540': {'color': 'Blue', 'name': '观众开始提问', 'duration': 1, 'note': '', 'customData': ''},
            '1590': {'color': 'Blue', 'name': '堪布开始讲话', 'duration': 1, 'note': '', 'customData': ''},
            '2200': {'color': 'Purple', 'name': '手势比简短或数字', 'duration': 1, 'note': '手势比划', 'customData': ''},
            '3500': {'color': 'Cyan', 'name': '现场鼓掌', 'duration': 200, 'note': '保留原声', 'customData': 'no-dub-applause'},
            '3800': {'color': 'Blue', 'name': '回答结束·观众发言', 'duration': 1, 'note': '', 'customData': ''},
            '4600': {'color': 'Blue', 'name': '堪布开始讲话', 'duration': 1, 'note': '', 'customData': ''},
            '4800': {'color': 'Cyan', 'name': '藏文念诵（不配音·保留原声）', 'duration': 180, 'note': '藏文念诵', 'customData': 'protected-tibetan-4800'},
            '5000': {'color': 'Purple', 'name': '展示佛陀僧衣供养物', 'duration': 1, 'note': '呈送袈裟供养物', 'customData': 'visual-display'},
            '6500': {'color': 'Blue', 'name': '主持人开始发言', 'duration': 1, 'note': '', 'customData': ''},
        }
        subs = [
            {'start': 20, 'end': 150, 'name': '欢迎来到纽约问答现场'},
            # Questioner #1 actually starts speaking at frame 200 ("上师您好 我有个问题就是") even though no audience Blue marker was emitted there!
            {'start': 200, 'end': 450, 'name': '上师您好 我有个问题就是'},
            {'start': 1000, 'end': 1400, 'name': '感恩上师'},
            {'start': 1400, 'end': 1500, 'name': '第一个问题想请教如何修行'},
            # Tail overlap from previous speaker before Q2 start (3800) should NOT hijack Q2's title
            {'start': 3500, 'end': 3810, 'name': '这是上一个回答的结尾句'},
            {'start': 3815, 'end': 4100, 'name': '堪布您好'},
            {'start': 4100, 'end': 4500, 'name': '我的问题是关于如何发菩提心'},
            {'start': 6500, 'end': 6900, 'name': '感恩上师慈悲开示'},
        ]
        borderline = [{
            'timeline_frames_02': [2800, 2900],
            'duration_s': 2.0,
            'category': 'human_review_borderline',
            'verbatim_transcript': 'questions.',
            'summary': '0.4s English tail word',
            'reason': 'Residual clipped tail word across join',
        }]

        res = rr.transform_markers_for_resolve_review(
            markers, subs, 7000, fps,
            min_review_gap_seconds=0.5,
            hide_technical_pink=True,
            hide_technical_gaps=True,
            hide_ambient_applause_cyan=False,
            yellow_section_as_point=True,
            strict_purple_display_only=True,
            build_qa_hierarchy=True,
            borderline_items=borderline,
        )
        stats = res['stats']
        self.assertEqual(stats['yellow_sections'], 3)  # Q01 (recovered at frame 200!), Q02, 结语
        self.assertEqual(stats['hidden_technical_pink'], 1)
        self.assertEqual(stats['hidden_technical_gaps'], 1)  # even 3.1s 开口前空档 is hidden!
        self.assertEqual(stats['hidden_ambient_cyan'], 0)    # applause & laughter Cyan spans stay visible!
        self.assertEqual(stats['hidden_gesture_purple'], 1)
        self.assertEqual(stats['purple_display'], 1)
        self.assertEqual(stats['cyan_protected'], 2)         # Both applause AND Tibetan recitation Cyan spans kept!
        self.assertEqual(stats['red_borderline'], 1)

        # Q01 must recover start frame 200 ("上师您好 我有个问题就是") and trim metadata end right before applause at 3500
        q01 = next(s for s in res['qa_sections'] if s['id'] == 'Q01')
        self.assertEqual(q01['start_frame'], 200)
        self.assertEqual(q01['end_frame'], 3500)
        # Q02 title must NOT pick the previous speaker's tail sentence
        q02 = next(s for s in res['qa_sections'] if s['id'] == 'Q02')
        self.assertIn('菩提心', q02['name'])
        self.assertNotIn('结尾句', q02['name'])

        # Yellow markers are crisp 1-frame flags (no muddy full-ruler brown bar!)
        yellow_rows = [m for _, m in res['ordered_markers'] if m['color'] == 'Yellow']
        self.assertEqual(len(yellow_rows), 3)
        self.assertTrue(all(m['duration'] == 1 for m in yellow_rows))

    def test_generate_review_report_outputs_md_html_json(self):
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / 'rough-cut'
            out_dir = Path(td) / 'reports'
            run_dir.mkdir(parents=True)
            anc = {
                'settings': {'timelineFrameRate': '50'},
                'start': 0,
                'end': 5000,
                'project_name': '测试问答',
                'tracks': {
                    'subtitle': [
                        {'start': 500, 'end': 900, 'name': '第一个问题如何调心'},
                        {'start': 2600, 'end': 3000, 'name': '第二个问题关于戒律'},
                    ],
                },
                'markers': {
                    '500': {'color': 'Blue', 'name': '观众开始提问', 'duration': 1, 'note': '', 'customData': ''},
                    '1500': {'color': 'Blue', 'name': '堪布开始讲话', 'duration': 1, 'note': '', 'customData': ''},
                    '2300': {'color': 'Cyan', 'name': '现场鼓掌', 'duration': 150, 'note': '', 'customData': 'no-dub-applause'},
                    '2600': {'color': 'Blue', 'name': '观众开始提问', 'duration': 1, 'note': '', 'customData': ''},
                    '3200': {'color': 'Cyan', 'name': '藏文念诵', 'duration': 200, 'note': '保留原声', 'customData': 'no-dub-tibetan'},
                    '4000': {'color': 'Purple', 'name': '展示供养物', 'duration': 1, 'note': '手持法物', 'customData': 'visual-display'},
                },
            }
            edit = {'frames': 5000, 'deleted': [[0, 500], [1800, 2200]]}
            sdk01 = {'end': 5900}
            (run_dir / 'anchored.sdk.json').write_text(json.dumps(anc, ensure_ascii=False), encoding='utf-8')
            (run_dir / 'edit.json').write_text(json.dumps(edit, ensure_ascii=False), encoding='utf-8')
            (run_dir / '01.sdk.json').write_text(json.dumps(sdk01, ensure_ascii=False), encoding='utf-8')

            res = rr.generate_review_report(
                run_dir,
                project_name='测试问答工程',
                timeline_name='02_review_问答',
                output_dir=out_dir,
            )
            self.assertTrue(Path(res['md_path']).is_file())
            self.assertTrue(Path(res['html_path']).is_file())
            self.assertTrue(Path(res['json_path']).is_file())
            md = Path(res['md_path']).read_text(encoding='utf-8')
            html_txt = Path(res['html_path']).read_text(encoding='utf-8')
            self.assertIn('藏文念诵', md)
            self.assertIn('展示供养物', md)
            self.assertIn('【Q01】', html_txt)
            self.assertIn('【Q02】', html_txt)

    def test_stage4_visual_prompt_explicitly_excludes_ordinary_hand_gestures(self):
        src = Path(api_batch_runner.__file__).read_text(encoding='utf-8')
        self.assertIn('NEVER report ordinary hand gestures', src)
        self.assertIn('竖起食指', src)


class ReviewEdgeCaseTests(unittest.TestCase):
    def test_structured_gesture_edges_and_negated_display(self):
        keep = ['比划转转经轮', '比划转转经轮旋转传递', '高举手比划楼房高度',
                '双手手势比划高楼高度', '抬手模拟转经轮', '双手合十演示仪轨']
        drop = ['手势比简短或数字', '提问者竖起食指强调词汇', '举起手指强调', '现场观众挥手未展示道具']
        for name in keep + drop:
            for source in ('visual-specific_gesture', 'long-video-resolve:anchor:vis-99'):
                with self.subTest(name=name, source=source):
                    self.assertEqual(rr.is_high_bar_purple_marker({'name': name, 'customData': source}), name in keep)
        for note in ('未展示佛像', '没有展示道具', '无道具', '非展示'):
            self.assertFalse(rr.is_high_bar_purple_marker({'name': note, 'customData': 'visual-display'}))
        self.assertFalse(rr.is_high_bar_purple_marker({'name': '抬手模拟转经轮'}))

    def test_nonqa_rewrites_only_note_prefix_and_removes_stale_yellow(self):
        for cat, label in [('speech', '堪布继续演讲'), ('course', '堪布继续讲课')]:
            note = '堪布开始回答（源帧 500）: 原始取证：他说“堪布开始回答”'
            markers = {'10': {'color': 'Blue', 'name': '堪布开始回答', 'note': note},
                       '12': {'color': 'Yellow', 'name': '【Q01】旧节', 'customData': 'review:qa-section-Q01'}}
            for enabled in (True, False):
                tr = rr.transform_markers_for_resolve_review(markers, [], 1000, 50,
                    build_qa_hierarchy=enabled, video_category=cat)
                self.assertFalse(tr['qa_sections'])
                self.assertEqual(tr['markers']['10']['name'], label)
                self.assertEqual(tr['markers']['10']['note'], note.replace('堪布开始回答', label, 1))
                self.assertFalse(any('qa-section-' in m.get('customData', '') for m in tr['markers'].values()))

    def test_dark_alert_evidence_negative_keep_and_retained_intersections(self):
        with tempfile.TemporaryDirectory() as td:
            rd = Path(td)
            pd = rd / 'evidence' / 'perception'
            pd.mkdir(parents=True)
            cases = [
                ('keep-dark', {'decision': 'keep', 'summary': '正文连续', 'picture_summary': '黑场'} , {}),
                ('no-black', {'decision': 'retain', 'summary': 'no black / no dark / not dark'}, {}),
                ('bright', {'decision': 'retain', 'summary': '黑场'}, {'min_luma': 80}),
                ('low-luma', {'decision': 'keep', 'summary': '正文连续'}, {'luma_head': [{'mean_luma': 4}]}),
                ('negative', {'decision': 'keep', 'reason': '无黑场 无黑屏 非黑屏 画面正常亮'}, {}),
            ]
            tasks = []
            for tid, res, extra in cases:
                tasks.append({'task_id': tid, 'candidate_range': [10, 100], **extra})
                (pd / f'obs-pkg-{tid}.json').write_text(json.dumps({'task_id': tid, 'result': res}))
            (pd / 'plan.json').write_text(json.dumps({'packaging_tasks': tasks}))
            alerts = rr._load_retained_dark_alerts(rd, [[0, 20], [40, 60], [90, 120]], 50)
            self.assertEqual({a['task_id'] for a in alerts}, {'keep-dark', 'low-luma'})
            for a in alerts:
                self.assertEqual(a['retained_source_ranges'], [[20, 40], [60, 90]])
                self.assertEqual(a['duration_s'], 1)
                self.assertEqual(a['timeline_frames_02'], [0, 50])
            self.assertEqual(rr._load_retained_dark_alerts(rd, [[0, 120]], 50), [])


if __name__ == '__main__':
    unittest.main()
