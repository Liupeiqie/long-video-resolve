#!/usr/bin/env python3
# coding: utf-8
"""Regression tests for fine-edit vendor sync gate and rough-cut handoff review notes."""
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fine_handoff_notes import extract_handoff_review_notes, write_fine_review_report
from sync_vendor import check_sync


class VendorSyncAndHandoffNotesTests(unittest.TestCase):
    def test_extract_handoff_review_notes_maps_across_ripple_cuts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seg1 = root / 'seg01.mp4'
            seg1.write_bytes(b'dummy')
            handoff = {
                'handoff_id': 'h-test-001',
                'language': '蒙古语',
                'language_code': 'mn',
                'timing_policy': {'mode': 'no-black-escalate'},
                'segments': [{'ordinal': 1, 'video': {'path': str(seg1)}}],
                'fine_edit_rate_review_items': [
                    {
                        'group': 7,
                        'ordinal': 1,
                        'tier': 'forced_fit_for_fine_edit',
                        'speedup_ratio': 1.48,
                        'resolve_clip_color': 'Chocolate',
                        'segment_start_ms': 10000,   # src frame 500
                        'segment_end_ms': 12000,     # src frame 600
                        'segment_timecode': '00:00:10,000',
                        'needs_fine_edit_review': True,
                    }
                ],
                'protected_audio_events': [
                    {
                        'event_id': 'axis02-mantra-200',
                        'ordinal': 1,
                        'kind': 'chanting',
                        'protected_audio_kind': 'mantra',
                        'segment_frames': [200, 300],
                        'source': 'axis02-cyan-marker',
                        'name': '藏文念诵',
                    },
                    {
                        'event_id': 'axis02-applause-800',
                        'ordinal': 1,
                        'kind': 'applause',
                        'protected_audio_kind': 'applause',
                        'segment_frames': [800, 900],
                        'source': 'axis02-cyan-marker',
                        'name': '掌声',
                    },
                ],
                'inserts': [],
            }
            # Simulate a 5.6 ripple cut that removed src frames [400, 450) (so src 500..600 moved to timeline 450..550)
            snapshot = {
                'name': '测试精剪_蒙古语 过程',
                'fingerprint': 'fp-123',
                'main_frames': 1000,
                'settings': {'timelineFrameRate': '50'},
                'tracks': {
                    'video': [
                        {'track': 1, 'path': str(seg1), 'src': 0, 'start': 0, 'end': 400},
                        {'track': 1, 'path': str(seg1), 'src': 450, 'start': 400, 'end': 950},
                    ]
                },
                'markers': {
                    '200': {'color': 'Green', 'duration': 100, 'name': '保护现场内容', 'note': 'chanting'},
                },
            }

            notes = extract_handoff_review_notes(handoff, snapshot)
            self.assertEqual(notes['rate_review_count'], 1)
            self.assertEqual(notes['rate_review_items'][0]['timeline_frames'], [450, 550])
            self.assertEqual(notes['rate_review_items'][0]['speedup_ratio'], 1.48)
            self.assertEqual(notes['protected_audio_count'], 2)
            by_id = {h['event_id']: h for h in notes['protected_audio_hints']}
            self.assertTrue(by_id['axis02-mantra-200']['covered_by_green_marker'])
            self.assertFalse(by_id['axis02-applause-800']['covered_by_green_marker'])
            self.assertEqual(by_id['axis02-applause-800']['timeline_frames'], [750, 850])

            paths = write_fine_review_report(handoff, snapshot, notes, root / 'report')
            for k in ('json', 'markdown', 'html'):
                self.assertTrue(Path(paths[k]).is_file())
            self.assertIn('1.48x', Path(paths['markdown']).read_text(encoding='utf-8'))

    def test_vendor_sync_and_package_manifest_are_in_sync(self):
        report = check_sync()
        self.assertTrue(report['ok'], f'Vendor or PACKAGE.json drift detected: {report}')
        self.assertEqual(report['vendor_vs_source_drift'], [])
        self.assertEqual(report['package_integrity']['drifted'], [])

    def test_review_templates_never_prefill_true_and_runtime_rejects_placeholders(self):
        import json
        from fine_review_templates import build_review_template
        from fine_runtime import Pending, Runtime, find_template_placeholders

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snap_path = root / 'snap.json'
            snap = {'fingerprint': 'fp-p0', 'tracks': {'subtitle': []}, 'markers': {}}
            snap_path.write_text(json.dumps(snap), encoding='utf-8')
            handoff_path = root / 'handoff.json'
            handoff_path.write_text(json.dumps({'handoff_id': 'hid-p0', 'language': '德语'}), encoding='utf-8')
            rt = Runtime(root / 'run', {'handoff_id': 'hid-p0', 'handoff': str(handoff_path), 'handoff_sha256': 'x'})

            # Approval & playback templates must never pre-fill approved/verified booleans to True
            exp_tpl = build_review_template('pre_render_approval', root / 'run' / 'reviews' / 'export-approval.json',
                                            [{'id': 'pre-render-approval', 'edit_index': {'sha256': 'psha'}}], state=rt.state)
            self.assertIsNone(exp_tpl['approved'])
            self.assertIn('<', exp_tpl['review_choice'])
            self.assertTrue(find_template_placeholders(exp_tpl))

            pb_tpl = build_review_template('6.3_acceptance', root / 'run' / 'reviews' / 'delivery-playback.json',
                                           [{'id': 'delivery-playback', 'delivery': {'sha256': 'dsha'}}], state=rt.state)
            self.assertIsNone(pb_tpl['hd_video_opened'])
            self.assertIsNone(pb_tpl['hd_has_titles_and_captions'])
            self.assertIsNone(pb_tpl['external_srt_sync'])

            # Verbatim placeholder submission must be rejected by Runtime.review()
            bad_review = root / 'bad-review.json'
            bad_review.write_text(json.dumps({
                'handoff_id': 'hid-p0',
                'candidate_fingerprint': 'fp-p0',
                'evidence': '<FILL_OVERALL_A1_AUDITION_SUMMARY>',
            }), encoding='utf-8')
            with self.assertRaises(Pending) as ctx:
                rt.review(bad_review, snap)
            self.assertIn('占位符', str(ctx.exception))

    def test_finishing_rejects_partial_yellow_cutaway_coverage(self):
        import json
        from delivery_plan import record
        from fine_headless import finishing_stage
        from fine_runtime import Pending, Runtime
        from fine_timeline import PROVENANCE
        from resolve_revision import fingerprint

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            aud_file = root / 'master.mp4'
            aud_file.write_bytes(b'fake-master-video')
            aud_ref = record(aud_file)
            handoff = {
                'handoff_id': 'hid-yel',
                'audience': [
                    {'media': aud_ref, 'source_frames': [0, 300], 'asset_frames': [0, 300], 'source_rate': '50'},
                ],
            }
            snap = {
                'provenance': PROVENANCE,
                'name': 'test',
                'project_id': 'p1',
                'timeline_id': 't1',
                'start': 0,
                'end': 1000,
                'main_frames': 1000,
                'track_meta': {},
                'sources': {},
                'settings': {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'},
                'tracks': {
                    'video': [{'track': 1, 'path': str(aud_file), 'src': 0, 'start': 0, 'end': 1000}],
                    'audio': [{'track': 1, 'path': str(aud_file), 'src': 0, 'start': 0, 'end': 1000}],
                    'subtitle': [{'track': 1, 'start': 150, 'end': 260, 'name': 'cue1'}],
                },
                'markers': {
                    '200': {'color': 'Yellow', 'duration': 1, 'name': '跳接1', 'note': 'same-cam'},
                    '600': {'color': 'Yellow', 'duration': 1, 'name': '跳接2', 'note': 'same-cam'},
                },
            }
            snap['fingerprint'] = fingerprint(snap)
            handoff_path = root / 'handoff.json'
            handoff_path.write_text(json.dumps(handoff), encoding='utf-8')
            rt = Runtime(root / 'run', {'handoff_id': 'hid-yel', 'handoff': str(handoff_path), 'handoff_sha256': 'y'})
            rev_path = root / 'run' / 'reviews' / 'finishing.json'
            rev_path.parent.mkdir(parents=True, exist_ok=True)
            # Cover ONLY Yellow @ 200, leave Yellow @ 600 uncovered with no exception!
            rev_path.write_text(json.dumps({
                'handoff_id': 'hid-yel',
                'candidate_fingerprint': snap['fingerprint'],
                'fades': {},
                'cutaways': [{
                    'id': 'cutaway-01',
                    'media': aud_ref,
                    'asset_source_frames': [0, 300],
                    'frames': [150, 260],
                    'source_frames': [10, 120],
                    'safe_timeline_frames': [120, 300],
                    'safe_source_frames': [0, 300],
                    'cover_frames': [199, 201],
                    'picture_verified': True,
                    'evidence': '真实观众镜头遮盖第 200 帧跳接',
                }],
                'evidence': '局部补镜测试',
            }), encoding='utf-8')
            with self.assertRaises(Pending) as ctx:
                finishing_stage(rt, snap, handoff, {'restored_audio': {}}, rev_path)
            self.assertIn('600', str(ctx.exception))

    def test_verify_resolve_project_handles_headless_64char_project_id(self):
        from unittest.mock import Mock
        from fine_review_resolve import verify_resolve_project

        headless_id = 'a' * 64
        resolve_uuid = '12345678-1234-1234-1234-123456789abc'
        other_uuid = '99999999-1234-1234-1234-123456789abc'

        proj = Mock()
        proj.GetUniqueId.return_value = resolve_uuid
        proj.GetName.return_value = '2025.06.01. 哥廷根大学【演讲】'

        # 1. Exact Resolve UUID match preserves legacy mode
        res = verify_resolve_project(proj, {'project_id': resolve_uuid, 'project_name': 'ignored'})
        self.assertEqual(res['mode'], 'resolve-project-id')

        # 2. Different 36-char Resolve UUID is STILL rejected even with --target-project
        with self.assertRaises(ValueError):
            verify_resolve_project(
                proj,
                {'project_id': other_uuid, 'project_name': '2025.06.01. 哥廷根大学【演讲】'},
                target_project='2025.06.01. 哥廷根大学【演讲】',
            )

        # 3. 64-char headless project_id automatically binds when Resolve project name matches
        res = verify_resolve_project(
            proj,
            {'project_id': headless_id, 'project_name': '2025.06.01. 哥廷根大学【演讲】'},
        )
        self.assertEqual(res['mode'], 'headless-project-name')
        self.assertEqual(res['headless_project_id'], headless_id)
        self.assertEqual(res['project_name'], '2025.06.01. 哥廷根大学【演讲】')

        # 4. 64-char headless project_id rejects mismatched project name without --target-project
        with self.assertRaises(ValueError) as ctx:
            verify_resolve_project(proj, {'project_id': headless_id, 'project_name': '另一工程名'})
        self.assertIn('--target-project', str(ctx.exception))

        # 5. 64-char headless project_id accepts explicit --target-project matching current open project
        res = verify_resolve_project(
            proj,
            {'project_id': headless_id, 'project_name': '另一工程名'},
            target_project='2025.06.01. 哥廷根大学【演讲】',
        )
        self.assertEqual(res['mode'], 'headless-explicit-target-project')
        self.assertEqual(res['headless_project_id'], headless_id)

        # 6. Explicit --target-project that does not match currently open Resolve project is rejected
        with self.assertRaises(ValueError):
            verify_resolve_project(
                proj,
                {'project_id': headless_id, 'project_name': '2025.06.01. 哥廷根大学【演讲】'},
                target_project='错误工程名',
            )

        # 7. --target-current-project binds headless project_id even when project name differs (e.g. suffix '演讲')
        proj.GetName.return_value = '2014.10.19. 澳大利亚 墨尔本大学【藏传佛教的慈悲幸福观】演讲'
        proj.GetSetting.side_effect = {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}.get
        res = verify_resolve_project(
            proj,
            {'project_id': headless_id, 'project_name': '2014.10.19. 澳大利亚 墨尔本大学【藏传佛教的慈悲幸福观】',
             'settings': {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}},
            target_current_project=True,
        )
        self.assertEqual(res['mode'], 'headless-current-project')
        self.assertEqual(res['headless_project_id'], headless_id)

        # 8. --target-current-project STILL rejects mismatched 36-char Resolve UUID
        with self.assertRaises(ValueError):
            verify_resolve_project(
                proj,
                {'project_id': other_uuid, 'project_name': 'ignored'},
                target_current_project=True,
            )

        # 9. Project frame rate / resolution mismatch is rejected before binding
        proj.GetSetting.side_effect = {'timelineFrameRate': '25', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}.get
        with self.assertRaisesRegex(ValueError, 'timelineFrameRate'):
            verify_resolve_project(
                proj,
                {'project_id': headless_id, 'project_name': 'ignored',
                 'settings': {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}},
                target_current_project=True,
            )

        # 10. Existing receipt for the same Resolve UUID + headless_project_id auto-binds without flags
        proj.GetSetting.side_effect = {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}.get
        res = verify_resolve_project(
            proj,
            {'project_id': headless_id, 'project_name': '2014.10.19. 澳大利亚 墨尔本大学【藏传佛教的慈悲幸福观】',
             'settings': {'timelineFrameRate': '50'}},
            prior={'project_id': resolve_uuid, 'headless_project_id': headless_id,
                   'project_binding_mode': 'headless-current-project'},
        )
        self.assertEqual(res['mode'], 'headless-current-project')

    def test_cross_cut_audio_links_producer_and_legacy_importer(self):
        from fine_review_resolve import planned_audio_links
        from fine_timeline import PROVENANCE, apply_inserts, contained_audio_links, media_row, rebind

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dub = root / 'dub.mp4'
            base = root / 'base.mov'
            dub.write_bytes(b'dub')
            base.write_bytes(b'base')

            # 1:N shot [0, 100) with two A1 clips, 1:1 shot [100, 150), and cross-cut A1 [150, 300) over V1 [150, 200) + [200, 300)
            v_rows = [
                media_row(dub, 0, 100, 0, 1),
                media_row(dub, 100, 150, 100, 1),
                media_row(dub, 150, 200, 150, 1),
                media_row(dub, 200, 300, 200, 1),
            ]
            a_rows = [
                media_row(dub, 0, 40, 0, 1),
                media_row(base, 40, 100, 40, 1),
                media_row(dub, 100, 150, 100, 1),
                media_row(base, 150, 300, 150, 1),
            ]
            self.assertEqual(contained_audio_links(v_rows[0], a_rows), [[0, 40], [40, 100]])
            self.assertEqual(contained_audio_links(v_rows[1], a_rows), [[100, 150]])
            self.assertEqual(contained_audio_links(v_rows[2], a_rows), [])
            self.assertEqual(contained_audio_links(v_rows[3], a_rows), [])

            snap = rebind({
                'schema': 2, 'provenance': PROVENANCE, 'project_id': 'p', 'project_name': 'demo',
                'timeline_id': 't', 'name': 'demo', 'start': 0, 'end': 300, 'main_frames': 300,
                'settings': {'timelineFrameRate': '50'}, 'track_meta': {}, 'sources': {},
                'markers': {}, 'target_line_counts': {},
                'tracks': {'video': v_rows, 'audio': a_rows, 'subtitle': []},
            })
            applied = apply_inserts(snap, {'after': snap})
            links_by_start = {r['start']: r['audio_links'] for r in applied['tracks']['video']}
            self.assertEqual(links_by_start, {0: [[0, 40], [40, 100]], 100: [[100, 150]], 150: [], 200: []})

            # Legacy snapshot with clipped cross-cut spans [150, 200] & [200, 300] resolves cleanly to []
            audio_spans = [(a['start'], a['end']) for a in a_rows]
            self.assertEqual(planned_audio_links({'start': 0, 'end': 100, 'audio_links': [[0, 40], [40, 100]]}, audio_spans),
                             [[0, 40], [40, 100]])
            self.assertEqual(planned_audio_links({'start': 150, 'end': 200, 'audio_links': [[150, 200]]}, audio_spans), [])
            self.assertEqual(planned_audio_links({'start': 200, 'end': 300, 'audio_links': [[200, 300]]}, audio_spans), [])
            # Dangling / non-cross-cut corrupted span still raises loudly
            with self.assertRaisesRegex(ValueError, '缺少对应的完整音频片段'):
                planned_audio_links({'start': 100, 'end': 150, 'audio_links': [[100, 120]]}, audio_spans)

    def test_merged_groups_protects_interior_pauses_and_blocks_unguarded_per_sentence_handoff(self):
        from copy import deepcopy
        import json
        from zipfile import ZipFile
        from delivery_plan import record
        from fine_headless_integrity import require_merged_cue_protection, rough_cue_audio
        from fine_merged_groups import attach_merged_groups, load_merged_groups
        from fine_speech_silence import silence_plan
        from fine_timeline import PROVENANCE, apply_blue, media_row, rebind

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            video = root / 'seg01.mp4'
            video.write_bytes(b'seg01')
            srt = root / 'per_sentence.srt'
            zh_lines = [f'第{i}句中文内容' for i in range(1, 13)]
            srt.write_text(
                '\n\n'.join(f'{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},500\nLine {i}\n{zh_lines[i-1]}' for i in range(1, 13)) + '\n',
                encoding='utf-8',
            )
            seg = {
                'ordinal': 1,
                'video': record(video),
                'video_rate': '50',
                'srt': record(srt),
                'target_line_counts': {str(i): 1 for i in range(1, 13)},
                'source_ids_by_cue': {str(i): [str(i)] for i in range(1, 13)},
            }
            handoff = {'segments': [seg]}

            # 1. Per-sentence handoff (>10 cues, all 1:1) without merged_groups is blocked
            with self.assertRaisesRegex(ValueError, '逐条单句稿.*merged_groups'):
                require_merged_cue_protection(handoff)

            # 2. Explicit allow_unmerged_cue_silence=True bypasses only when explicitly opted in
            require_merged_cue_protection({**handoff, 'allow_unmerged_cue_silence': True})

            # 3. Loaders: direct JSON, segments receipt, source_merge groups receipt, and .drp
            direct_json = root / 'direct.json'
            direct_json.write_text(json.dumps({'1': {'1': [str(i) for i in range(1, 7)], '2': [str(i) for i in range(7, 13)]}}), encoding='utf-8')
            self.assertEqual(load_merged_groups(direct_json, handoff)[1]['1'], ['1', '2', '3', '4', '5', '6'])

            segs_receipt = root / 'segments-receipt.json'
            segs_receipt.write_text(json.dumps({'segments': [{'ordinal': 1, 'source_ids_by_cue': {'1': [str(i) for i in range(1, 7)], '2': [str(i) for i in range(7, 13)]}}]}), encoding='utf-8')
            self.assertEqual(load_merged_groups(segs_receipt, handoff)[1]['2'], ['7', '8', '9', '10', '11', '12'])

            merge_receipt = root / 'source-merge.json'
            merge_receipt.write_text(json.dumps({'groups': [{'cue_ids': [str(i) for i in range(1, 7)]}, {'cue_ids': [str(i) for i in range(7, 13)]}]}), encoding='utf-8')
            self.assertEqual(load_merged_groups(merge_receipt, handoff)[1]['1'], ['1', '2', '3', '4', '5', '6'])

            drp = root / 'project.drp'
            block1 = ' '.join(zh_lines[:6])
            block2 = ' '.join(zh_lines[6:])
            drp_xml = (
                '<Sm2SequenceContainer><SubtitleTrackVec><Element><Sm2TiTrack>'
                '<UserDefinedName>中文合并源稿 (zh)</UserDefinedName><Items>'
                f'<Element><Sm2TiGenerator><Start>0</Start><Duration>500</Duration><Name>{block1}</Name></Sm2TiGenerator></Element>'
                f'<Element><Sm2TiGenerator><Start>600</Start><Duration>500</Duration><Name>{block2}</Name></Sm2TiGenerator></Element>'
                '</Items></Sm2TiTrack></Element></SubtitleTrackVec></Sm2SequenceContainer>'
            )
            with ZipFile(drp, 'w') as zf:
                zf.writestr('SeqContainer/merged.xml', drp_xml.encode('utf-8'))
            bound_handoff = attach_merged_groups(handoff, drp)
            self.assertEqual(bound_handoff['segments'][0]['merged_groups'],
                             {'1': ['1', '2', '3', '4', '5', '6'], '2': ['7', '8', '9', '10', '11', '12']})

            # 4. Incomplete merged_groups is rejected
            bad_handoff = {'segments': [{**seg, 'merged_groups': {'1': ['1', '2', '3']}}]}
            with self.assertRaisesRegex(ValueError, '未完整覆盖'):
                require_merged_cue_protection(bad_handoff)

            # 5. End-to-end silence protection: interior pause inside merged block 1 (between cue 5 & cue 6)
            #    must NOT be cut, while inter-block pause between block 1 (cue 6) and block 2 (cue 7) IS cut.
            key = [1, seg['video']['sha256']]
            # Place cues 1..5 at [10,20)..[90,100), leave a 60-frame interior pause [100,160), cue 6 at [160,180),
            # leave a 60-frame inter-block pause [180,240), cues 7..12 at [240,250)..[340,350).
            spans_frames = [(10 + 20 * i, 20 + 20 * i) for i in range(5)] + [(160, 180)] + [(240 + 20 * i, 250 + 20 * i) for i in range(6)]
            ledger = {'spans': [], 'caption_templates': []}
            for idx, (a, b) in enumerate(spans_frames, 1):
                ledger['spans'].append({'span_id': f's1-r{idx}', 'ordinal': 1, 'key': key, 'src': [a, b]})
                ledger['caption_templates'].append({'row_id': f's1-r{idx}', 'tgt_parts': [[f's1-c{idx}', 0, 1]]})
            clip = media_row(video, 0, 360, 0, 1)
            snapshot = rebind({
                'settings': {'timelineFrameRate': '50'}, 'start': 0, 'end': 360, 'main_frames': 360,
                'track_meta': {}, 'markers': {}, 'sources': {}, 'provenance': PROVENANCE,
                'tracks': {'video': [clip], 'audio': [deepcopy(clip)],
                           'subtitle': [{'start': a, 'end': b, 'track': 1} for a, b in spans_frames]},
            })
            speech = [{'start': a * 320, 'end': b * 320} for a, b in spans_frames]
            groups = rough_cue_audio(ledger, bound_handoff, snapshot)
            self.assertEqual([(g['cue_id'], g['frames']) for g in groups],
                             [('s1-m1', [10, 180]), ('s1-m2', [240, 350])])
            marked, plan = silence_plan(snapshot, speech, {'protected': []}, [], rough_groups=groups)
            # Interior pause [100, 160) inside s1-m1 MUST NOT appear in remove_frames
            self.assertFalse(any(a < 160 and 100 < b for a, b in plan['remove_frames']))
            # Inter-block pause between s1-m1 (end 180 + 6 tail = 186) and s1-m2 (start 240 - 3 onset = 237) IS cut
            self.assertIn([186, 237], plan['remove_frames'])
            after = apply_blue(marked, plan)
            readback = rough_cue_audio(ledger, bound_handoff, after)
            self.assertEqual([g['src'] for g in readback], [[10, 180], [240, 350]])

    def test_content_category_resolves_v9_content_route_without_kaishi_conflict(self):
        from fine_content_category import resolve

        # Follow video_category strictly; informal '开示' has no separate category and defers to content_route
        r_speech = resolve(
            {'content_route': {'video_category': 'speech', 'video_subprofile': 'speech.solo_direct'}},
            {'content': '开示'},
        )
        self.assertEqual(r_speech['status'], 'ready')
        self.assertEqual(r_speech['category'], 'lecture')

        r_course = resolve(
            {'content_route': {'video_category': 'course', 'video_subprofile': 'course.standard'}},
            {'content': '开示'},
        )
        self.assertEqual(r_course['status'], 'ready')
        self.assertEqual(r_course['category'], 'course')

        # Explicit contradiction between locked content_route and formal content is still flagged
        r_conflict = resolve(
            {'content_route': {'video_category': 'speech', 'video_subprofile': 'speech.solo_direct'}},
            {'content': '问答'},
        )
        self.assertEqual(r_conflict['status'], 'category-conflict')

        # Strict rough-cut aliases like 答疑/讲座/video_category work cleanly
        r_qa = resolve({'video_category': 'qa'}, {'content': '答疑'})
        self.assertEqual(r_qa['status'], 'ready')
        self.assertEqual(r_qa['category'], 'qa')

        # Legacy handoff without video_category/content_route and only informal '开示' requires explicit category
        r_legacy = resolve({'binding': {'content': '开示'}})
        self.assertEqual(r_legacy['status'], 'needs-category')

    def test_insert_restore_components_allows_protected_audio_chanting_inserts(self):
        from fine_source_reference import insert_restore_components

        chanting_event = {
            'event_id': 'protected-audio-1000-1100',
            'kind': 'chanting',
            'source_frames': [200, 300],
            'rough_frames': [200, 300],
            'restore_components': ['video', 'audio'],
            'audio_source_frames': [200, 300],
        }
        reference = {'restoration_required': [chanting_event]}
        item = {
            'event_id': 'protected-audio-1000-1100',
            'kind': 'protected_audio',
            'protected_audio_kind': 'mantra',
            'mode': 'replace',
            'source_frames': [1000, 1100],
            'asset_frames': [0, 100],
            'before': {'frame': 200},
            'after': {'frame': 300},
            'components': ['video', 'audio'],
        }
        proof = {
            'restore_components': ['video', 'audio'],
            'audio_source_frames': [200, 300],
            'source_audio_content_checked': True,
            'unrelated_source_speech_excluded': True,
        }
        self.assertEqual(insert_restore_components(reference, item, proof), ['video', 'audio'])

        # Chanting audio-only must be rejected (must restore both V1 and A1 to avoid closed-mouth audio)
        audio_only_event = {
            **chanting_event,
            'restore_original_audio': True,
            'restore_components': ['audio'],
        }
        with self.assertRaisesRegex(ValueError, '严禁仅恢复音频'):
            insert_restore_components(
                {'restoration_required': [audio_only_event]},
                item,
                {**proof, 'restore_components': ['audio']},
            )

        # Off-camera applause audio-only IS allowed only with explicit off_camera_audio_only + mouth_sync_evidence
        applause_event = {
            **chanting_event,
            'kind': 'applause',
            'restore_original_audio': True,
            'restore_components': ['audio'],
        }
        with self.assertRaisesRegex(ValueError, 'off_camera_audio_only'):
            insert_restore_components(
                {'restoration_required': [applause_event]},
                item,
                {**proof, 'restore_components': ['audio']},
            )
        applause_event_ok = {
            **applause_event,
            'off_camera_audio_only': True,
            'mouth_sync_evidence': 'Audience cutaway on V1; speaker mouth not shown',
        }
        self.assertEqual(
            insert_restore_components(
                {'restoration_required': [applause_event_ok]},
                item,
                {**proof, 'restore_components': ['audio'],
                 'off_camera_audio_only': True,
                 'mouth_sync_evidence': 'Audience cutaway on V1; speaker mouth not shown'},
            ),
            ['audio'],
        )

        # Ordinary insert (not marked as protected_audio) still rejects non-'insert' event kind
        plain_item = {
            'event_id': 'protected-audio-1000-1100',
            'mode': 'replace',
            'source_frames': [200, 300],
            'asset_frames': [0, 100],
            'components': ['video', 'audio'],
        }
        with self.assertRaises(ValueError):
            insert_restore_components(reference, plain_item, proof)

        # Mismatched rough_frames on mode='replace' protected audio insert is rejected
        bad_item = {**item, 'before': {'frame': 201}, 'after': {'frame': 301}}
        with self.assertRaises(ValueError):
            insert_restore_components(reference, bad_item, proof)

    def test_post_chanting_and_insert_silence_preserved_without_duration_threshold(self):
        from tempfile import TemporaryDirectory
        from fine_speech_silence import silence_plan
        from fine_timeline import rebind

        # 30 fps timeline, 1200 frames (40s):
        # - subtitle 1: [0, 60) (speech 0..60)
        # - pre-chanting silence: [66, 148) -> SHOULD be cut
        # - restored chanting span: [150, 300) (speech inside chanting 150..300)
        # - post-chanting silence: [306, 898) (592 frames = 19.7s, NO duration threshold!) -> MUST be preserved!
        # - subtitle 2: [900, 960) (speech 900..960)
        # - post-subtitle-2 silence: [966, 1138) -> SHOULD be cut
        # - subtitle 3: [1140, 1200) (speech 1140..1200)
        with TemporaryDirectory() as tmp:
            ret = Path(tmp) / 'ret.mp4'
            ret.write_bytes(b'fixture')
            snapshot = rebind({
                'project_id': 'p', 'timeline_id': 't', 'name': 'test',
                'start': 0, 'end': 1200, 'main_frames': 1200,
                'settings': {'timelineFrameRate': '30'},
                'provenance': 'headless-file-readback',
                'sources': {}, 'markers': {}, 'track_meta': {},
                'tracks': {
                    'video': [{'track': 1, 'path': str(ret), 'start': 0, 'end': 1200, 'src': 0}],
                    'audio': [{'track': 1, 'path': str(ret), 'start': 0, 'end': 1200, 'src': 0}],
                    'subtitle': [
                        {'track': 1, 'cue_id': '1', 'start': 0, 'end': 60, 'name': 'Bonjour\n你好'},
                        {'track': 1, 'cue_id': '2', 'start': 900, 'end': 960, 'name': 'Suite\n继续'},
                        {'track': 1, 'cue_id': '3', 'start': 1140, 'end': 1200, 'name': 'Fin\n结束'},
                    ],
                },
            })
            # 16000 Hz sample rate at 30 fps -> 16000/30 samples per frame
            def s(frame):
                return round(frame * 16000 / 30)
            speech = [
                {'start': s(0), 'end': s(60)},
                {'start': s(150), 'end': s(300)},
                {'start': s(900), 'end': s(960)},
                {'start': s(1140), 'end': s(1200)},
            ]
            review = {'protected': [], 'pending_sounds': []}
            marked, plan = silence_plan(
                snapshot, speech, review, events=[], rough_groups=[],
                restored_spans=[{'event_id': 'chant-1', 'kind': 'chanting', 'frames': [150, 300]}],
            )
            # Pre-chanting silence [66, 148) and post-subtitle-2 silence [966, 1138) are still cut
            self.assertIn([66, 148], plan['remove_frames'])
            self.assertIn([966, 1138], plan['remove_frames'])
            # Post-chanting 19.7s silence [306, 898) is completely preserved (no duration threshold)
            self.assertFalse(any(a < 900 and b > 300 for a, b in plan['remove_frames']), plan['remove_frames'])
            preserved = plan['checks']['preserved_post_insert_silence']
            self.assertEqual(len(preserved), 1)
            self.assertEqual(preserved[0]['after_kind'], 'chanting')
            self.assertEqual(preserved[0]['frames'], [306, 898])
            # No Blue marker should exist inside [300, 900)
            self.assertFalse(any(300 <= int(f) < 900 and m['color'] == 'Blue' for f, m in marked['markers'].items()))


if __name__ == '__main__':
    unittest.main()
