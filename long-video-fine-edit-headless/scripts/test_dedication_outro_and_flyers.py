#!/usr/bin/env python3
"""Regression tests for course/kaishi dedication outro and speaker-only 5m/1m flyer schedule."""
from fractions import Fraction
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fine_runtime import Pending, Runtime, obs, record
from fine_content_category import canonical, policy, resolve, seconds
from fine_dedication_outro import (
    OUTRO_POLICY,
    append_outro_to_snapshot,
    is_legacy_lotus_outro_insert,
    is_outro_required,
    legacy_lotus_outro_insert_ids,
    resolve_legacy_outro_deletion_spans,
    resolve_outro_dir,
    resolve_outro_file,
    save_course_outro_config,
    save_user_outro_config,
)
from fine_field_audio import final_a1_readback
from fine_flying_titles import schedule
from fine_headless import execute
from fine_timeline import PROVENANCE, media_row, rebind
from fine_video_fades import title_fades


class DedicationOutroAndFlyerTests(unittest.TestCase):
    def test_video_category_controls_speaker_only_5m_1m_schedule_and_outro_without_kaishi_category(self):
        # Strictly follow video_category (speech/qa/course); informal '开示' is NOT a separate category
        self.assertEqual(canonical('课程'), 'course')
        self.assertIsNone(canonical('开示'))
        self.assertEqual(
            resolve({'content_route': {'video_category': 'course', 'video_subprofile': 'course.standard'}},
                    {'content': '开示'})['category'],
            'course',
        )
        self.assertEqual(
            resolve({'content_route': {'video_category': 'speech', 'video_subprofile': 'speech.solo_direct'}},
                    {'content': '开示'})['category'],
            'lecture',
        )
        self.assertTrue(is_outro_required('course'))
        self.assertTrue(is_outro_required(None, handoff={'content_route': {'video_category': 'course'}}, course={'content': '开示'}))
        self.assertFalse(is_outro_required(None, handoff={'content_route': {'video_category': 'speech'}}, course={'content': '开示'}))
        self.assertFalse(is_outro_required('lecture'))
        self.assertFalse(is_outro_required('演讲'))
        self.assertFalse(is_outro_required('qa'))
        self.assertFalse(is_outro_required('问答'))
        self.assertFalse(is_outro_required('开示'))

        # Course cadence: 300s empty-left (target_course corner-only) -> 60s speaker, looping
        self.assertEqual(seconds('course'), (('target_course', 300), ('speaker', 60)))
        self.assertEqual(policy()['categories']['course']['visible_left_roles'], ['speaker'])
        # Lecture & QA remain 5m / 1m / 2m unchanged
        self.assertEqual(seconds('lecture'), (('target_course', 300), ('speaker', 60), ('chinese_course', 120)))
        self.assertEqual(seconds('qa'), (('target_course', 300), ('speaker', 60), ('chinese_course', 120)))

        # Verify schedule at 50 fps for 13 minutes (39000 frames): stops strictly at main_end
        clips = schedule(0, 39000, Fraction(50), 'course')
        self.assertEqual(
            clips,
            [
                {'kind': 'target_course', 'frames': [0, 15000]},      # 00:00–05:00 empty left
                {'kind': 'speaker', 'frames': [15000, 18000]},        # 05:00–06:00 speaker
                {'kind': 'target_course', 'frames': [18000, 33000]},  # 06:00–11:00 empty left
                {'kind': 'speaker', 'frames': [33000, 36000]},        # 11:00–12:00 speaker
                {'kind': 'target_course', 'frames': [36000, 39000]},  # 12:00–13:00 empty left -> stops at main_end
            ],
        )
        # With fade_out_last=True (dedication outro follows), last V4 clip fades out cleanly at main_end
        fades = title_fades([(*c['frames'], c['kind']) for c in clips], Fraction(50), fade_out_last=True)
        self.assertEqual(fades[-1]['frames'], [36000, 39000])
        self.assertEqual(fades[-1]['fades'], {'FadeIn': 13, 'FadeOut': 13})

    def test_resolve_outro_file_matches_all_11_languages_and_ignores_appledouble(self):
        names = [
            '德语莲师片尾16-9.mp4',
            '法语莲师片尾16-9.mp4',
            '马尔加什语莲师片尾16-9.mp4',
            '蒙古语莲师片尾16-9.mp4',
            '缅甸语莲师片尾16-9.mp4',
            '泰米尔语莲师片尾16-9.mp4',
            '土耳其语莲师片尾16-9.mp4',
            '乌克兰语莲师片尾16-9.mp4',
            '希伯来语莲师片尾16-9.mp4',
            '意大利语莲师片尾16-9.mp4',
            '印尼语莲师片尾16-9.mp4',
        ]
        with TemporaryDirectory() as td:
            d = Path(td)
            for name in names:
                (d / name).write_bytes(b'video')
                (d / ('._' + name)).write_bytes(b'appledouble')
            for lang, code, expected in [
                ('印尼语', 'id', '印尼语莲师片尾16-9.mp4'),
                ('蒙语', 'mn', '蒙古语莲师片尾16-9.mp4'),
                ('蒙古语', 'mn', '蒙古语莲师片尾16-9.mp4'),
                ('缅语', 'my', '缅甸语莲师片尾16-9.mp4'),
                ('马达语', 'mg', '马尔加什语莲师片尾16-9.mp4'),
                ('德语', 'de', '德语莲师片尾16-9.mp4'),
                ('法语', 'fr', '法语莲师片尾16-9.mp4'),
                ('意大利语', 'it', '意大利语莲师片尾16-9.mp4'),
                ('希伯来语', 'he', '希伯来语莲师片尾16-9.mp4'),
                ('泰米尔语', 'ta', '泰米尔语莲师片尾16-9.mp4'),
                ('土耳其语', 'tr', '土耳其语莲师片尾16-9.mp4'),
                ('乌克兰语', 'uk', '乌克兰语莲师片尾16-9.mp4'),
            ]:
                got = resolve_outro_file(d, lang, code)
                self.assertEqual(got.name, expected)

    def test_legacy_lotus_outro_insert_detection_skips_tail_mantra_only(self):
        mid_chant = {
            'event_id': 'protected-tibetan-in-chinese-lecture-220644',
            'asset_id': '念咒005',
            'protected_audio_kind': 'tibetan-in-chinese-lecture',
            'before': {'frame': 220644, 'cue_id': '1256'},
            'after': {'frame': 220926, 'cue_id': '1257'},
            'reason': 'Uncaptioned Tibetan verse recitation',
        }
        tail_lotus = {
            'event_id': 'protected-mantra-226616',
            'asset_id': '念咒006',
            'protected_audio_kind': 'mantra',
            'before': {'frame': 226616, 'cue_id': '1286'},
            'after': {'frame': 227668, 'cue_id': None},
            'reason': 'Guru Rinpoche mantra animation 嗡啊吽 班匝格热巴玛色德吽',
        }
        self.assertFalse(is_legacy_lotus_outro_insert(mid_chant))
        self.assertTrue(is_legacy_lotus_outro_insert(tail_lotus))
        self.assertEqual(
            legacy_lotus_outro_insert_ids({'inserts': [mid_chant, tail_lotus]}),
            ['protected-mantra-226616'],
        )
        # final_a1_readback allows skipped_legacy_outro_inserts recorded by 5.7
        snap = {'tracks': {'audio': []}}
        restoration = {'entries': [], 'component_readback': {}, 'skipped_legacy_outro_inserts': ['protected-mantra-226616']}
        marker_audit = [{'events': [{'event_id': 'protected-mantra-226616'}]}]
        rb = final_a1_readback(snap, restoration, marker_audit)
        self.assertEqual(rb['skipped_legacy_outro_inserts'], ['protected-mantra-226616'])

    def test_pre_start_outro_gate_prompts_before_alignment_and_reuses_course_config(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            fine_dir = root / '临时' / '课程' / 'fine-edit'
            lang_dir = fine_dir / '印尼语'
            lang_dir.mkdir(parents=True)
            handoff_path = lang_dir / 'handoff.json'
            handoff = {
                'handoff_id': 'h-course-01',
                'language': '印尼语',
                'language_code': 'id',
                'binding': {
                    'content': '课程',
                    'project_id': 'p1',
                    'content_route': {'video_category': 'course', 'video_subprofile': 'course.standard'},
                },
                'shared_plan': {'path': str(root / 'shared.json'), 'sha256': 's1'},
                'segments': [],
                'audience': [],
                'inserts': [],
            }
            handoff_path.write_text(json.dumps(handoff), encoding='utf-8')
            course = {'content': '开示', 'resolution': [1920, 1080], 'source': {'rate': '50'}}
            rt = Runtime(lang_dir / 'run1', {'handoff_id': 'h-course-01', 'handoff': str(handoff_path), 'handoff_sha256': 'x'})
            args = SimpleNamespace(
                reviews=None, silence_preferences=None, auto_apply_preferences=False,
                outro_dir=None, full_package_cache_key=False, subtitle_selection=None,
                probe_cache=None, probe_workers=1, stop_after='check',
            )
            with patch.dict(os.environ, {'LV_DEDICATION_OUTRO_CONFIG': ''}):
                with self.assertRaises(Pending) as ctx:
                    execute(rt, handoff, course, args)
            self.assertEqual(ctx.exception.kind, 'waiting-human')
            self.assertIn('多语种莲师片尾16-9', str(ctx.exception))

            # Once saved at course level, sibling languages resolve automatically without asking
            outro_dir = root / '多语种莲师片尾16-9'
            outro_dir.mkdir()
            (outro_dir / '印尼语莲师片尾16-9.mp4').write_bytes(b'id')
            (outro_dir / '法语莲师片尾16-9.mp4').write_bytes(b'fr')
            save_course_outro_config(handoff_path, outro_dir)

            fr_handoff_path = fine_dir / '法语' / 'handoff.json'
            fr_handoff_path.parent.mkdir(parents=True)
            with patch.dict(os.environ, {'LV_DEDICATION_OUTRO_CONFIG': ''}):
                found_dir, src = resolve_outro_dir({}, {}, handoff_path=fr_handoff_path)
            self.assertEqual(found_dir.resolve(), outro_dir.resolve())
            self.assertEqual(src, 'course-outro-config')
            self.assertEqual(resolve_outro_file(found_dir, '法语', 'fr').name, '法语莲师片尾16-9.mp4')

            # Once saved at machine/user level, even a brand-new unrelated course reuses it without asking
            user_cfg_file = root / 'user-home' / 'dedication-outro.json'
            with patch.dict(os.environ, {'LV_DEDICATION_OUTRO_CONFIG': str(user_cfg_file)}):
                save_user_outro_config(outro_dir)
                new_course_handoff = root / '另一个新课程' / '临时' / '课程' / 'fine-edit' / '德语' / 'handoff.json'
                new_course_handoff.parent.mkdir(parents=True)
                found_global, src_global = resolve_outro_dir({}, {}, handoff_path=new_course_handoff)
            self.assertEqual(found_global.resolve(), outro_dir.resolve())
            self.assertEqual(src_global, 'user-outro-config')

    def test_legacy_replace_outro_tail_is_marked_for_deletion_preventing_double_outro(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            ret = root / 'seg05.mp4'
            ret.write_bytes(b'seg05')
            handoff = {
                'segments': [{'ordinal': 5, 'video': record(ret)}],
                'inserts': [{
                    'event_id': 'protected-mantra-226616',
                    'asset_id': '念咒006',
                    'mode': 'replace',
                    'protected_audio_kind': 'mantra',
                    'before': {'frame': 226616, 'cue_id': '1286'},
                    'after': {'frame': 227668, 'cue_id': None},
                }],
            }
            source_ref = {
                'restoration_required': [{
                    'event_id': 'protected-mantra-226616',
                    'ordinal': 5,
                    'return_frames': [4000, 5052],
                }]
            }
            snap = {
                'tracks': {
                    'video': [media_row(ret, 10000, 15052, 0, 1)],
                }
            }
            spans = resolve_legacy_outro_deletion_spans(handoff, source_ref, snap)
            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0]['event_id'], 'protected-mantra-226616')
            self.assertEqual(spans[0]['frames'], [14000, 15052])

    def test_append_outro_to_snapshot_keeps_main_frames_for_flyers_and_subtitles(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            main_v = root / 'main.mp4'
            outro_v = root / 'outro_50fps.mov'
            main_v.write_bytes(b'main')
            outro_v.write_bytes(b'outro')
            snap = rebind({
                'schema': 2, 'provenance': PROVENANCE, 'project_id': 'p', 'timeline_id': 't',
                'name': '课程_印尼语 过程', 'start': 0, 'end': 36000, 'main_frames': 36000,
                'settings': {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'},
                'track_meta': {}, 'sources': {}, 'markers': {}, 'target_line_counts': {},
                'tracks': {
                    'video': [media_row(main_v, 0, 36000, 0, 1)],
                    'audio': [media_row(main_v, 0, 36000, 0, 1)],
                    'subtitle': [{'track': 1, 'cue_id': '1', 'start': 0, 'end': 35900, 'name': 'Halo\n你好'}],
                },
            })
            outro_meta = {
                'policy': OUTRO_POLICY,
                'language': '印尼语',
                'language_code': 'id',
                'source': record(outro_v),
                'media': record(outro_v),
                'conformed': True,
                'frames': 1868,
                'rate': '50',
                'resolution': [1920, 1080],
                'gain_db': 0.0,
            }
            after = append_outro_to_snapshot(snap, outro_meta)
            # main_frames stays 36000 (flyers & subtitles end here); timeline end extends to 37868
            self.assertEqual(after['main_frames'], 36000)
            self.assertEqual(after['end'], 37868)
            v1 = [r for r in after['tracks']['video'] if r['track'] == 1]
            a1 = [r for r in after['tracks']['audio'] if r['track'] == 1]
            self.assertEqual([(r['start'], r['end']) for r in v1], [(0, 36000), (36000, 37868)])
            self.assertEqual([(r['start'], r['end']) for r in a1], [(0, 36000), (36000, 37868)])
            self.assertEqual(v1[-1]['audio_links'], [[36000, 37868]])
            self.assertTrue(v1[-1]['is_dedication_outro'])
            self.assertEqual(after['tracks']['subtitle'][-1]['end'], 35900)
            # Idempotent re-application does not duplicate the outro clip
            after2 = append_outro_to_snapshot(after, outro_meta)
            self.assertEqual(after2['end'], 37868)
            self.assertEqual(len([r for r in after2['tracks']['video'] if r['track'] == 1]), 2)

    def test_verify_source_row_accepts_informal_kaishi_label_when_category_locked(self):
        import zipfile
        from hashlib import sha256
        from fine_title_source import select, verify_source_row, chinese_fields
        from fine_content_category import validate_category_source

        def build_minimal_xlsx(path, sheet_name, rows_data):
            col_letters = 'ABCDEFGHIJKLMN'
            row_xml = []
            for r_idx, row in enumerate(rows_data, start=1):
                cells = []
                for c_idx, val in enumerate(row):
                    ref = f'{col_letters[c_idx]}{r_idx}'
                    esc = str(val).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
                row_xml.append(f'<row r="{r_idx}">' + ''.join(cells) + '</row>')
            sheet_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetData>' + ''.join(row_xml) + '</sheetData></worksheet>'
            )
            wb_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>'
            )
            rels_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                'Target="worksheets/sheet1.xml"/></Relationships>'
            )
            with zipfile.ZipFile(path, 'w') as zf:
                zf.writestr('xl/workbook.xml', wb_xml)
                zf.writestr('xl/_rels/workbook.xml.rels', rels_xml)
                zf.writestr('xl/worksheets/sheet1.xml', sheet_xml)

        with TemporaryDirectory() as td:
            wb_path = Path(td) / 'titles.xlsx'
            headers = ['场次', '语种', '内容类型', '中文完整标题', '主标题短译', '地点短译', '日期飞标', '讲者飞标', '中文讲者']
            row_kaishi = ['殊胜的加持', '土耳其语', '开示', '殊胜的加持——《莲师七句祈祷文》浅释', 'Olağanüstü Kutsama', 'Dünya çapında canlı yayın', '24 Eyl 2017', 'Öğreti: Khenpo Sodargye', '索达吉堪布宣讲']
            row_lecture = ['殊胜的加持', '土耳其语', '演讲', '殊胜的加持——《莲师七句祈祷文》浅释', 'Other Title', 'Venue', '24 Eyl 2017', 'Other Speaker', '索达吉堪布宣讲']
            build_minimal_xlsx(wb_path, '66份飞标翻译', [headers, row_kaishi, row_lecture])
            digest = sha256(wb_path.read_bytes()).hexdigest()

            # Without category_override, informal '开示' is still rejected
            with self.assertRaises(ValueError):
                select(wb_path, digest, '66份飞标翻译', '殊胜的加持', '土耳其语', '殊胜的加持——《莲师七句祈祷文》浅释', '开示')

            # With locked category_override='course', '开示' matches ONLY the '开示' row (not '演讲')
            selected = select(
                wb_path, digest, '66份飞标翻译', '殊胜的加持', '土耳其语',
                '殊胜的加持——《莲师七句祈祷文》浅释', '开示', category_override='course',
            )
            self.assertEqual(selected['row'], 2)
            self.assertEqual(selected['fields']['speaker'], 'Öğreti: Khenpo Sodargye')
            self.assertEqual(verify_source_row(selected, category_override='course')['row'], 2)
            zh, missing = chinese_fields(selected, {}, category_override='course')
            self.assertEqual(missing, [])
            self.assertEqual(zh['speaker'], '索达吉堪布宣讲')

            review = {
                'content_category': 'course',
                'text': {'speaker': {'target_name': 'Öğreti: Khenpo Sodargye', 'chinese_name': '索达吉堪布宣讲'}},
            }
            res = validate_category_source('course', selected, review, require_complete=True)
            self.assertEqual(res['status'], 'source-verified')


if __name__ == '__main__':
    unittest.main()
