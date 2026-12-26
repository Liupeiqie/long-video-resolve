"""Tests for zero-black, zero-video-slowdown 3-tier rate escalation and handoff metadata."""
import io
import json
from fractions import Fraction
from pathlib import Path
import sys
import unittest
import zipfile

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from borrow_timing import resolve_no_black_escalation, coalesce_reviewed_groups
from merge_policy import verify_rate_floor, language_policy
from merged_workbook import workbook
import subtitles


class NoBlackEscalationTests(unittest.TestCase):
    def test_01_tier1_gap_compression_fits_without_speedup(self):
        # Two groups in [0, 10000ms]: group 1 needs 5000ms (starts at 0),
        # group 2 needs 4000ms (starts at 7000ms -> overflows 10000ms by 1000ms).
        # There is a 2000ms inter-subtitle gap [5000, 7000] that can be compressed at 1.00x!
        rows = [
            {'cue_ids': ['1'], 'start_ms': 0, 'units': 50, 'rate': 600, 'role': 'lecturer'},
            {'cue_ids': ['2'], 'start_ms': 7000, 'units': 40, 'rate': 600, 'role': 'lecturer'},
        ]
        starts, eff_rates, tiers, adjs = resolve_no_black_escalation(
            rows, [0, 7000], {}, [0], [], 10000, Fraction(50), moderate_max_ratio=1.25
        )
        self.assertEqual(starts[0], 0)
        self.assertLessEqual(starts[1], 6000)
        self.assertGreaterEqual(starts[1], 5000)
        self.assertEqual(eff_rates, [None, None])
        self.assertEqual(tiers[1], 'gap_compressed')
        self.assertEqual(len(adjs), 1)
        self.assertEqual(adjs[0]['speedup_ratio'], 1.0)
        self.assertFalse(adjs[0]['needs_fine_edit_review'])

    def test_02_tier2_moderate_rate_up_within_threshold(self):
        # 10s window [0, 10000ms], base_rate=600 (10 chars/s), units=120 -> needs 12s -> 1.20x (<= 1.25x)
        rows = [
            {'cue_ids': ['1', '2'], 'start_ms': 0, 'units': 120, 'rate': 600, 'role': 'lecturer'},
        ]
        starts, eff_rates, tiers, adjs = resolve_no_black_escalation(
            rows, [0], {}, [0], [], 10000, Fraction(50), moderate_max_ratio=1.25
        )
        self.assertEqual(starts, [0])
        self.assertIsNotNone(eff_rates[0])
        self.assertGreaterEqual(eff_rates[0], 720)
        self.assertLessEqual(eff_rates[0], 725)
        self.assertEqual(tiers[0], 'moderate_rate_up')
        self.assertEqual(len(adjs), 1)
        self.assertFalse(adjs[0]['needs_fine_edit_review'])
        self.assertEqual(adjs[0]['resolve_clip_color'], 'Apricot')
        self.assertIsNone(adjs[0]['resolve_marker_color'])

    def test_03_tier3_forced_fit_flags_fine_edit_and_darker_color(self):
        # 2s window [1000, 3000ms] bounded by protected region [3000, 4000ms],
        # base_rate=450 (ta), units=30 -> needs 4000ms -> 2.00x (> 1.25x)
        rows = [
            {'cue_ids': ['1'], 'start_ms': 1000, 'units': 30, 'rate': 450, 'role': 'lecturer'},
        ]
        starts, eff_rates, tiers, adjs = resolve_no_black_escalation(
            rows, [1000], {}, [1000], [[3000, 4000]], 10000, Fraction(50), moderate_max_ratio=1.25
        )
        self.assertEqual(starts, [1000])
        self.assertGreaterEqual(eff_rates[0], 900)
        self.assertEqual(tiers[0], 'forced_fit_for_fine_edit')
        self.assertTrue(adjs[0]['needs_fine_edit_review'])
        self.assertEqual(adjs[0]['resolve_clip_color'], 'Chocolate')
        self.assertIsNone(adjs[0]['resolve_marker_color'])
        self.assertLessEqual(adjs[0]['end_ms'], 3000)

    def test_04_subtitles_merge_accepts_higher_effective_rate_and_rejects_slowdown(self):
        # Build a bilingual SRT where target text needs 2.0x in a 2.0s window
        target_text = 'A' * 30  # 30 unicode letters
        src_srt = (
            '1\n00:00:00,000 --> 00:00:02,000\n'
            f'{target_text}\n中文原句\n\n'
        ).encode('utf-8')
        policy = language_policy('ta')  # base rate 450
        plan_base = {
            'source_sha256': subtitles.sha(src_srt),
            'target_language': 'ta',
            'mode': 'rate',
            'layout': {'mode': 'bilingual', 'target_line_counts': {'1': 1}},
            'language_policy': policy,
            'counter': policy['counter'],
            'rate_unit': policy['rate_unit'],
            'rate': policy['rate'],
            'end_limit_ms': 2000,
            'frame_rate': '50',
            'anchors_ms': {'1': 0},
            'fixed_anchor_points_ms': [0],
            'anchor_bindings': [{'cue_id': '1', 'frame': 0, 'event_id': 'axis02:0'}],
            'merge_constraints': {
                'speakers_by_cue': {'1': 'lecturer'},
                'protected_ranges_ms': [],
                'single_sentence_cue_ids': [],
                'sentence_ids_by_cue': {},
            },
        }
        # Slowdown (< 450) MUST be rejected
        bad_plan = {**plan_base, 'groups': [{'cue_ids': ['1'], 'sentence_reviewed': True, 'role': 'lecturer', 'effective_rate': 400}]}
        with self.assertRaisesRegex(ValueError, '禁止降速'):
            subtitles.merge(src_srt, bad_plan)

        # Speedup (900 >= 450) MUST succeed, preserve text verbatim, and pass verify_rate_floor
        good_plan = {**plan_base, 'groups': [{'cue_ids': ['1'], 'sentence_reviewed': True, 'role': 'lecturer', 'effective_rate': 900, 'rate_tier': 'forced_fit_for_fine_edit'}]}
        out_bytes, report = subtitles.merge(src_srt, good_plan)
        cues = subtitles.parse(out_bytes).cues
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0].lines, (target_text, '中文原句'))
        self.assertLessEqual(cues[0].end, 2000)
        self.assertTrue(verify_rate_floor(cues, policy, report['layout']['target_line_counts'], Fraction(50), '泰米尔语'))
        self.assertEqual(report['groups'][0]['effective_rate'], 900)
        self.assertEqual(report['groups'][0]['rate_tier'], 'forced_fit_for_fine_edit')

        # Workbook Notes column must contain the fine-edit warning tag
        xlsx_bytes = workbook(out_bytes, report['layout'], rate_adjustments=[{
            'group': '1', 'tier': 'forced_fit_for_fine_edit',
            'speedup_ratio': 2.0, 'base_rate': 450, 'applied_rate': 900,
        }])
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
            xml = zf.read('xl/worksheets/sheet1.xml').decode('utf-8')
        self.assertIn('强行塞回·精剪必查 2.00x', xml)
        self.assertIn('450→900', xml)

    def test_10_team_merge_protocol_b_early_onset_and_prev_tail_overlap_remove_stale_cue_start_from_points(self):
        # Multi-speaker QA regression: when Protocol B replaces a speaker-switch cue.start
        # (or cue 1 start) with an earlier onset_ms (early_onset / prev_tail_overlap),
        # team_merge must NOT keep the stale cue.start in hard_points, otherwise the entire
        # speaker group is trapped inside [onset_ms, cue.start] (~0.1s -> >100x fake speedup).
        from contextlib import ExitStack
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import delivery_plan as d

        proof_sha = '2' * 64
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            def dump(name, obj):
                p = root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(obj), encoding='utf-8')
                return p

            # Cue 1 (host): [400, 9500], Protocol B early_onset at 200ms (frame 10 @ 50fps)
            # Cue 2 (lecturer): [9660, 20000], Protocol B prev_tail_overlap at 9400ms (frame 470 @ 50fps)
            # Cue 3 (host): [21000, 30000], Protocol B early_onset at 20500ms (frame 1025 @ 50fps)
            src_cues = [
                subtitles.Cue('1', 400, 9500, ('主持提问',)),
                subtitles.Cue('2', 9660, 20000, ('讲者回答',)),
                subtitles.Cue('3', 21000, 30000, ('主持追问',)),
            ]
            source = root / 'source.srt'
            source.write_bytes(subtitles.serialize(src_cues))
            movie = root / 'movie.mp4'
            movie.write_bytes(b'synthetic')
            binding = {'source_srt_sha256': subtitles.sha(source.read_bytes()), 'fingerprint': 'adopted-qa-02'}
            manifest = {'root': str(root), 'course': '问答测试', 'content': '问答', 'source': {'rate': '50', 'path': str(movie), 'frames': 1600}}
            course = dump('course.json', manifest)
            run = root / 'run'
            run.mkdir()
            scene = dump('run/scenes.json', {'course_sha256': d.sha(course), 'shots': [{'start': 0, 'end': 1600}]})
            edit = {'frames': 1600, 'scenes_sha256': d.sha(scene)}
            dump('run/edit.json', edit)
            snap = {
                'fingerprint': binding['fingerprint'],
                'markers': {
                    '10': {'customData': 'long-video-resolve:anchor:s1'},
                    '470': {'customData': 'long-video-resolve:anchor:s2'},
                    '1025': {'customData': 'long-video-resolve:anchor:s3'},
                },
                'tracks': {'video': [{'track': 1, 'start': 0, 'end': 1600, 'src': 0, 'path': str(movie)}]},
            }
            stack.enter_context(patch('delivery_plan.context', return_value=(manifest, {}, edit, snap, source, binding)))
            stack.enter_context(patch('delivery_plan.subtitle_boundaries', return_value=([10, 470, 1025], [])))
            stack.enter_context(patch('delivery_plan._grouping_speech', return_value=([], [])))
            stack.enter_context(patch('delivery_plan._borrow_guard', return_value=lambda *a: None))
            dump('run/anchor-report.json', {'dialogue_mode_coverage_verified': True})

            # Mongolian base rate = 780 chars/min (13 chars/s).
            # Cue 2 window is [9400ms, 20500ms] = 11.1s (~144 chars capacity at 1.0x).
            # Give Cue 2 160 chars (~12.3s needed -> ~1.11x moderate speedup, NOT trapped in [9400, 9660] = 0.26s!).
            target = root / 'mn.srt'
            target.write_bytes(subtitles.serialize([
                subtitles.Cue('1', 400, 9500, ('а' * 80,)),
                subtitles.Cue('2', 9660, 20000, ('б' * 160,)),
                subtitles.Cue('3', 21000, 30000, ('в' * 130,)),
            ]))
            team = dump('mn-team.json', {
                'binding': binding, 'status': 'approved-final', 'version': 'v1',
                'language': '蒙古语', 'language_code': 'mn', 'srt': d.record(target),
            })
            ac_bindings = [
                {
                    'event_id': 'adopted-axis:speaker:1:10', 'cue_id': '1',
                    'source_frame': 10, 'axis02_frame': 10, 'onset_ms': 200,
                    'relation': 'early_onset', 'evidence_ref': 'anc-10', 'evidence_sha256': proof_sha,
                },
                {
                    'event_id': 'adopted-axis:speaker:2:470', 'cue_id': '2',
                    'source_frame': 470, 'axis02_frame': 470, 'onset_ms': 9400,
                    'relation': 'prev_tail_overlap', 'display_overlap_evidence_ref': 'ov-1-2',
                    'evidence_ref': 'anc-470', 'evidence_sha256': proof_sha,
                },
                {
                    'event_id': 'adopted-axis:speaker:3:1025', 'cue_id': '3',
                    'source_frame': 1025, 'axis02_frame': 1025, 'onset_ms': 20500,
                    'relation': 'early_onset', 'evidence_ref': 'anc-1025', 'evidence_sha256': proof_sha,
                },
            ]
            groups = [
                {'cue_ids': ['1'], 'sentence_reviewed': True},
                {'cue_ids': ['2'], 'sentence_reviewed': True},
                {'cue_ids': ['3'], 'sentence_reviewed': True},
            ]
            review = dump('mn-review.json', {
                'team_manifest_sha256': d.sha(team),
                'groups': groups,
                'anchors_ms': {'1': 200, '2': 9400, '3': 20500},
                'acoustic_anchor_bindings': ac_bindings,
                'merge_constraints': {
                    'speakers_by_cue': {'1': 'host', '2': 'lecturer', '3': 'host'},
                    'protected_ranges_ms': [],
                },
            })

            receipt_path = d.team_merge(course, run, team, review, timing_mode='no-black-escalate')
            self.assertIsInstance(receipt_path, Path)
            receipt = d.load(receipt_path)
            merged_cues = subtitles.parse(d.bound_file(receipt['srt']).read_bytes()).cues
            self.assertEqual([c.start for c in merged_cues], [200, 9400, 20500])
            self.assertGreater(merged_cues[0].end, 400)
            self.assertLessEqual(merged_cues[0].end, 9400)
            self.assertGreater(merged_cues[1].end, 9660)
            self.assertLessEqual(merged_cues[1].end, 20500)
            self.assertGreater(merged_cues[2].end, 21000)
            self.assertLessEqual(receipt['rate_adjustment_summary']['max_speedup_ratio'], 1.25)

            # Independent constraint checker (used by merge-jobs-record) must accept escalated effective_rate
            from check_merge_constraints import check
            chk = check(source.read_bytes(), d.bound_file(receipt['srt']).read_bytes(), {
                'source_sha256': d.sha(source),
                'target_sha256': d.sha(d.bound_file(receipt['srt'])),
                'target_language': 'mn',
                'language_policy': receipt['speech_policy'],
                'groups': receipt['groups'],
                'speakers_by_cue': {'1': 'host', '2': 'lecturer', '3': 'host'},
                'anchors_ms': {'1': 200, '2': 9400, '3': 20500},
                'fixed_anchor_points_ms': receipt['fixed_anchor_points_ms'],
                'anchor_bindings': receipt['anchor_bindings'],
                'acoustic_anchor_bindings': receipt['acoustic_anchor_bindings'],
                'protected_ranges_ms': [],
                'duration_ms': 32000,
                'target_line_counts': receipt['target_line_counts'],
                'frame_rate': '50',
            })
            self.assertEqual(chk['status'], 'pass', chk['errors'])

    def test_05_coalesce_reviewed_groups_merges_same_speaker_and_stops_at_hard_bounds(self):
        # First questioner cues 5, 6, 7 split into two tiny groups [5] and [6, 7]
        # with no anchor or protected zone between them -> MUST merge into 1 group [5, 6, 7],
        # while stopping at speaker change / fixed anchor for cue 8.
        cues = {
            '5': subtitles.Cue('5', 17680, 20560, ('Thank you for coming', '感谢您的到来')),
            '6': subtitles.Cue('6', 20560, 24480, ('I am curious about enlightenment', '我很好奇')),
            '7': subtitles.Cue('7', 24480, 28680, ('What is enlightenment?', '请问什么是证悟')),
            '8': subtitles.Cue('8', 39160, 41160, ('Awakening and realization', '开悟和证悟')),
        }
        layout = {'mode': 'bilingual', 'target_line_counts': {k: 1 for k in cues}}
        groups = [
            {'cue_ids': ['5'], 'sentence_reviewed': True},
            {'cue_ids': ['6', '7'], 'sentence_reviewed': True},
            {'cue_ids': ['8'], 'sentence_reviewed': True},
        ]
        speakers = {'5': 'audience', '6': 'audience', '7': 'audience', '8': 'lecturer'}
        merged = coalesce_reviewed_groups(
            groups, cues, layout, language_policy('mn'), speakers,
            hard_points=[15360, 28680, 39160], protected_regions=[[33220, 37220]],
        )
        self.assertEqual([g['cue_ids'] for g in merged], [['5', '6', '7'], ['8']])


    def test_06_detect_protected_tibetan_and_mantra_events(self):
        from boundary_adjudicator import (
            detect_protected_tibetan_and_mantra_events,
            detect_explicit_language_switch_cues,
        )
        cues = [
            {'id': '12', 'start': 2735, 'end': 2993, 'lines': ['因为著名的月称论师也是说过']},
            {'id': '13', 'start': 3267, 'end': 3445, 'lines': ['我们人就像是做梦一样的']},
            {'id': '84', 'start': 16898, 'end': 17214, 'lines': ['我用藏语来回答']},
            {'id': '85', 'start': 17214, 'end': 17500, 'lines': ['一般来说在我们喇荣佛学院']},
        ]
        raw_segments = [
            # Uncaptioned Tibetan quote inside Chinese lecture -> MUST detect
            {'start': 2993, 'end': 3267, 'speaker': 'lecturer', 'language': 'bo',
             'content_type': 'speech', 'repeat_interpretation': False,
             'summary': 'Lecturer quotes Chandrakirti in Tibetan'},
            # Captioned normal Tibetan answer -> MUST NOT trigger non-dub protection
            {'start': 17214, 'end': 17500, 'speaker': 'lecturer', 'language': 'bo',
             'content_type': 'speech', 'repeat_interpretation': False,
             'summary': 'Lecturer answers in Tibetan'},
            # Uncaptioned mantra inside Tibetan lecture -> MUST detect as mantra
            {'start': 18000, 'end': 18250, 'speaker': 'lecturer', 'language': 'bo',
             'content_type': 'speech', 'repeat_interpretation': False,
             'summary': 'Lecturer recites Om Mani Padme Hum mantra'},
        ]
        found = detect_protected_tibetan_and_mantra_events(raw_segments, cues, 50.0)
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0]['kind'], 'tibetan_recitation')
        self.assertEqual(found[0]['protected_audio_kind'], 'tibetan-in-chinese-lecture')
        self.assertEqual(found[0]['source_frames'], [2993, 3267])
        self.assertEqual(found[1]['kind'], 'mantra')
        self.assertEqual(found[1]['protected_audio_kind'], 'mantra')
        self.assertEqual(found[1]['source_frames'], [18000, 18250])

        switches = detect_explicit_language_switch_cues(cues)
        self.assertEqual(len(switches), 1)
        self.assertEqual(switches[0]['cue_id'], '84')

    def test_07_build_chinese_master_groups_balanced_and_protects_tibetan(self):
        from borrow_timing import build_chinese_master_groups
        from subtitles import Cue
        # 107s continuous lecturer run (cues 1..10) after a 5.5s Tibetan recitation at [6000, 11500]
        cues = [
            Cue('1', 0, 5800, ('因为著名的月称论师也是说过',)),
            # Tibetan recitation gap [6000, 11500]
            Cue('2', 11500, 41500, ('第一段30秒',)),
            Cue('3', 41500, 71500, ('第二段30秒',)),
            Cue('4', 71500, 101500, ('第三段30秒',)),
            Cue('5', 101500, 121500, ('第四段20秒',)),
        ]
        speakers = {c.id: 'lecturer' for c in cues}
        groups = build_chinese_master_groups(
            cues, speakers, hard_points_ms=[0, 6000, 11500],
            protected_regions_ms=[(6000, 11500)], max_duration_ms=90000,
        )
        # Cue 1 MUST stay isolated before Tibetan recitation; cues 2..5 (110s total) split evenly into 60s + 50s (not 90s + 20s)!
        self.assertEqual([g['cue_ids'] for g in groups], [['1'], ['2', '3'], ['4', '5']])

    def test_08_lock_starts_preserves_exact_master_starts(self):
        from borrow_timing import resolve_no_black_escalation
        rows = [
            {'cue_ids': ['1'], 'start_ms': 0, 'units': 120, 'rate': 600, 'role': 'lecturer'},
            {'cue_ids': ['2'], 'start_ms': 10000, 'units': 100, 'rate': 600, 'role': 'lecturer'},
        ]
        # Block 1 needs 12s in a 10s slot -> MUST escalate block 1 to 1.2x WITHOUT shifting block 2 start_ms=10000!
        starts, rates, tiers, adjs = resolve_no_black_escalation(
            rows, [0, 10000], {}, [0], [], 30000, 50, lock_starts=True,
        )
        self.assertEqual(starts, [0, 10000])
        self.assertEqual(tiers[0], 'moderate_rate_up')
        self.assertIsNone(tiers[1])
        self.assertEqual(len(adjs), 1)
        self.assertEqual(adjs[0]['resolve_clip_color'], 'Apricot')

    def test_09_verify_drp_subtitle_colors_reads_lockable_blobs(self):
        import zipfile
        from tempfile import TemporaryDirectory
        from headless_timeline import verify_drp_subtitle_colors
        with TemporaryDirectory() as td:
            drp = Path(td) / 'sample.drp'
            proj_xml = (
                '<Project>'
                '<Sm2TiItemLockableBlob><FieldsBlob>00000003802810</FieldsBlob><BlobOwner>id-1</BlobOwner></Sm2TiItemLockableBlob>'
                '<Sm2TiItemLockableBlob><FieldsBlob>00000003802814</FieldsBlob><BlobOwner>id-2</BlobOwner></Sm2TiItemLockableBlob>'
                '</Project>'
            )
            seq_xml = (
                '<Seq>'
                '<Sm2TiGenerator DbId="id-1"/><Sm2TiGenerator DbId="id-2"/><Sm2TiGenerator DbId="id-3"/>'
                '</Seq>'
            )
            with zipfile.ZipFile(drp, 'w') as zf:
                zf.writestr('project.xml', proj_xml)
                zf.writestr('SeqContainer/seq04.xml', seq_xml)
            res = verify_drp_subtitle_colors(drp, expected_blocks=3, expected_apricot=1, expected_chocolate=1)
            self.assertTrue(res['ok'])
            self.assertEqual(res['xml_apricot'], 1)
            self.assertEqual(res['xml_chocolate'], 1)


if __name__ == '__main__':
    unittest.main()
