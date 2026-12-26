"""Offline checks for the Resolve-only silence comparison axis."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import fine_review_resolve as review
from fine_runtime import load, obs, record
from fine_silence_comparison import comparison_inputs, cut_return, verify_cut_spans, original_titles
from fine_timeline import PROVENANCE, media_row, rebind
from resolve_revision import expected_media


class ComparisonTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root/'return.mov'
        self.source.write_bytes(b'synthetic')
        def media(a, b, src, track):
            return media_row(self.source, a, b, src, track)
        video = [media(0, 40, 0, 1), media(0, 100, 200, 2), media(40, 100, 40, 1)]
        tracks = {'video': video + [media(100, 125, 400, 3)], 'audio': deepcopy(video),
                  'subtitle': [{'track': 1, 'start': 15, 'end': 25, 'name': 'Bonjour\n你好', 'cue_id': '1'}]}
        self.before = rebind({'tracks': tracks, 'start': 0, 'end': 125, 'main_frames': 100,
            'settings': {'timelineFrameRate': '50'}, 'timeline_id': 't', 'project_id': 'p',
            'provenance': PROVENANCE, 'sources': {}, 'target_line_counts': {'1': 1},
            'markers': {'14': {'color': 'Green'}, '88': {'color': 'Red'}, '90': {'color': 'Blue'}}})
        self.cuts = [[0, 1], [30, 57], [99, 100]]
        from fine_video_fades import POLICY
        self.plan = {'video_fades': {'policy': POLICY, 'items': []}, 'content_category': 'qa', 'binding': {'language': '法语'}, 'clips': [],
                     'dimensions': [1920, 1080], 'caption_style': {'settings': {'caption_locale': 'fr'}}}
        self.cues = [{'cue_id': '1', 'start': 14, 'end': 24, 'lines': [['Bonjour'], ['你好']]}]
        self.packet = {'handoff_id': 'id', 'restoration': self.save('restore', {'entries': []}),
                       'active_pointer': str(self.root/'pointer.json'), 'subtitle': record(self.source)}
        self.prepare(self.cuts)

    def save(self, name, value):
        path = self.root/(name+'.json')
        obs.atomic(path, value)
        return record(path)

    def prepare(self, cuts):
        self.final = deepcopy(self.before)
        self.final['name'] = '正式过程轴'
        removed = sum(b-a for a, b in cuts)
        for key in ('main_frames', 'end'):
            self.final[key] -= removed
        for kind in ('audio', 'video'):
            self.final['tracks'][kind] = expected_media(self.before['tracks'][kind], cuts)
        rebind(self.final)
        self.packet['silence'] = self.save('applied', {'applied': True, 'remove_frames': cuts,
            'marked_snapshot': self.save('before', self.before),
            'post_edit_snapshot': self.save('after', self.final)})

    def inputs(self):
        return comparison_inputs(self.packet, self.final, self.plan, self.cues, {'titles': {}})

    def test_actual_cuts_and_independent_track_colors(self):
        original = deepcopy(self.final)
        axis, _, aligned, cuts = self.inputs()
        self.assertEqual(axis['name'], '【对齐与静音刀口对照·问答】_法语')
        self.assertEqual(axis['comparison_tracks']['video'][2], '观众')
        self.assertEqual((axis['main_frames'], axis['end']), (100, 125))
        self.assertEqual((aligned[0]['start'], aligned[0]['end']), (15, 25))
        self.assertEqual(self.final, original)
        self.assertEqual(cuts, self.cuts)
        self.assertEqual(set(axis['markers']), {'0', '14', '30', '88', '99'})
        self.assertEqual(axis['markers']['30']['name'], '#2 待删静音 (0.54s)')
        self.assertEqual(axis['markers']['30']['duration'], 27)
        self.assertEqual(axis['markers']['99']['duration'], 1)
        self.assertEqual(axis['markers']['0']['color'], 'Blue')
        timeline = Mock()
        labels, items = {}, {}
        timeline.SetTrackName.side_effect = lambda k, i, n: labels.setdefault((k,i), n)
        timeline.GetTrackName.side_effect = lambda k, i: labels[k,i]
        timeline.GetItemListInTrack.side_effect = lambda k, i: items[k,i]
        for kind in ('video', 'audio'):
            rows = axis['tracks'][kind]
            self.assertEqual([r for r in rows if r['track'] != 1],
                             [r for r in self.before['tracks'][kind] if r['track'] != 1])
            self.assertEqual([(r['start'],r['end']) for r in rows if r.get('clip_color') == 'Orange'],
                             [(0,1), (30,40), (40,57), (99,100)])
            items[kind,1] = []
            for row in (r for r in rows if r['track'] == 1):
                item = Mock()
                item.GetStart.return_value, item.GetEnd.return_value = row['start'], row['end']
                item.GetLeftOffset.return_value = row['src']
                item.GetMediaPoolItem().GetClipProperty.return_value = row['path']
                item.GetClipColor.return_value = ''
                item.SetClipColor.side_effect = lambda color, it=item: setattr(it.GetClipColor,'return_value',color) or True
                items[kind,1].append(item)
        review.comparison_tracks(timeline, axis, apply=True)
        review.comparison_tracks(timeline, axis)
        items['audio',1][0].GetClipColor.return_value = ''
        with self.assertRaisesRegex(ValueError, '橘黄色'):
            review.comparison_tracks(timeline, axis)

    def test_preserve_existing_audio_gain_splits_within_a_shot(self):
        audio = self.before['tracks']['audio']
        audio[:1] = [dict(audio[0], end=35), dict(audio[0], start=35, src=35, gain_db=2)]
        rebind(self.before)
        self.prepare(self.cuts)
        axis, _, _, _ = self.inputs()
        shot = next(r for r in axis['tracks']['video'] if r['start'] == 30)
        self.assertEqual(shot['audio_links'], [[30,35], [35,40]])
        gain = next(r for r in axis['tracks']['audio'] if r['start'] == 35)
        self.assertEqual((gain['clip_color'], gain['gain_db']), ('Orange', 2))
        self.assertEqual(axis['markers']['30']['duration'], 27)

    def test_no_removals_and_mismatched_deletion_list(self):
        with self.assertRaisesRegex(ValueError, '源帧'):
            verify_cut_spans(cut_return(self.before, [[0,1], [31,58], [99,100]]), self.final)
        self.prepare([])
        axis, _, _, cuts = self.inputs()
        self.assertFalse(cuts)
        self.assertEqual(set(axis['markers']), {'14','88'})
        self.assertFalse(any('clip_color' in r for r in axis['tracks']['audio']))

    def test_title_schedule_undoes_restoration_then_silence(self):
        clips = [{'kind':'a','frames':[0,35]}, {'kind':'b','frames':[35,80]}]
        entries = [{'frame':10, 'end':10, 'asset_frames':[0,10]}]
        titles = dict.fromkeys(('a','b'), record(self.source))
        rows = original_titles(clips, entries, [[15,45]], 70, 80, titles)
        self.assertEqual([r[:2] for r in rows[4]], [(0,55),(55,100)])

    def test_import_twice_reuses_both_and_preserves_main_selection(self):
        project, resolve, pool = Mock(), Mock(), Mock()
        resolve.GetProjectManager().GetCurrentProject.return_value = project
        resolve.GetVersionString.return_value = 'test'
        project.GetMediaPool.return_value = pool
        project.GetUniqueId.return_value = 'p'
        current, timelines = [None], []
        def create(name):
            t = Mock()
            t.GetUniqueId.return_value = str(id(t))
            t.GetName.return_value = name
            t.SetName.side_effect = lambda s: setattr(t.GetName, 'return_value', s) or True
            timelines.append(t)
            return t
        pool.CreateEmptyTimeline.side_effect = create
        pool.DeleteTimelines.side_effect = lambda rows: [timelines.remove(t) for t in rows] or True
        project.GetTimelineCount.side_effect = lambda: len(timelines)
        project.GetTimelineByIndex.side_effect = lambda i: timelines[i-1]
        project.SetCurrentTimeline.side_effect = lambda t: current.__setitem__(0,t) or True
        project.GetCurrentTimeline.side_effect = lambda: current[0]
        with ExitStack() as stack:
            def mock(name, **kw):
                return stack.enter_context(patch(name, **kw))
            mock('resolve_course.sdk', return_value=resolve)
            mock('resolve_course.sdk_lock', side_effect=lambda **kw: nullcontext())
            mock('resolve_course.box')
            for name in ('load_sdk_runtime', 'check_active_review', 'insert_items', 'verify_native_timeline',
                         'restore_audio_properties', 'comparison_tracks'):
                mock('fine_review_resolve.'+name)
            mock('fine_review_resolve.native_inputs',return_value=(self.packet,self.final,self.plan,'sha',self.cues,[]))
            mock('fine_review_resolve.verify_fonts',return_value=[])
            mock('fine_review_resolve.build_assets',return_value={'titles': {}})
            mock('fine_review_resolve.subtitle_preview_checks',return_value={})
            mock('fine_review_resolve.record_subtitle_editor_checks',return_value={})
            imported = mock('fine_review_resolve.import_regions',side_effect=lambda *a: create('new'))
            for _ in range(2):
                report = load(review.open_review(self.root/'index.json',self.root/'review')['path'])
                self.assertEqual(report['silence_comparison']['cut_count'],3)
                self.assertEqual(current[0].GetName(), self.final['name'])
                self.assertEqual([t.GetName() for t in timelines], ['正式过程轴','【对齐与静音刀口对照·问答】_法语'])
            self.assertEqual(imported.call_count,2)

    def test_open_review_imports_headless_64char_project_id_into_named_resolve_project(self):
        headless_id = 'b' * 64
        resolve_uuid = '11111111-2222-3333-4444-555555555555'
        self.before['project_id'] = headless_id
        self.before['project_name'] = '2025.06.01. 哥廷根大学【演讲】'
        rebind(self.before)
        self.prepare(self.cuts)
        project, resolve, pool = Mock(), Mock(), Mock()
        resolve.GetProjectManager().GetCurrentProject.return_value = project
        resolve.GetVersionString.return_value = 'test'
        project.GetMediaPool.return_value = pool
        project.GetUniqueId.return_value = resolve_uuid
        project.GetName.return_value = '2025.06.01. 哥廷根大学【演讲】'
        project.GetSetting.side_effect = {'timelineFrameRate': '50'}.get
        current, timelines = [None], []
        def create(name):
            t = Mock()
            t.GetUniqueId.return_value = str(id(t))
            t.GetName.return_value = name
            t.SetName.side_effect = lambda s: setattr(t.GetName, 'return_value', s) or True
            timelines.append(t)
            return t
        pool.CreateEmptyTimeline.side_effect = create
        pool.DeleteTimelines.side_effect = lambda rows: [timelines.remove(t) for t in rows] or True
        project.GetTimelineCount.side_effect = lambda: len(timelines)
        project.GetTimelineByIndex.side_effect = lambda i: timelines[i-1]
        project.SetCurrentTimeline.side_effect = lambda t: current.__setitem__(0, t) or True
        project.GetCurrentTimeline.side_effect = lambda: current[0]
        with ExitStack() as stack:
            def mock(name, **kw):
                return stack.enter_context(patch(name, **kw))
            mock('resolve_course.sdk', return_value=resolve)
            mock('resolve_course.sdk_lock', side_effect=lambda **kw: nullcontext())
            mock('resolve_course.box')
            for name in ('load_sdk_runtime', 'check_active_review', 'insert_items', 'verify_native_timeline',
                         'restore_audio_properties', 'comparison_tracks'):
                mock('fine_review_resolve.'+name)
            mock('fine_review_resolve.native_inputs', return_value=(self.packet, self.final, self.plan, 'sha', self.cues, []))
            mock('fine_review_resolve.verify_fonts', return_value=[])
            mock('fine_review_resolve.build_assets', return_value={'titles': {}})
            mock('fine_review_resolve.subtitle_preview_checks', return_value={})
            mock('fine_review_resolve.record_subtitle_editor_checks', return_value={})
            mock('fine_review_resolve.import_regions', side_effect=lambda *a: create('new'))
            report = load(review.open_review(self.root/'index.json', self.root/'review')['path'])
            self.assertEqual(report['project_id'], resolve_uuid)
            self.assertEqual(report['headless_project_id'], headless_id)
            self.assertEqual(report['project_name'], '2025.06.01. 哥廷根大学【演讲】')
            self.assertEqual(report['project_binding_mode'], 'headless-project-name')

            # Switching to a different Resolve project UUID must fail on --editor-check
            project.GetUniqueId.return_value = '99999999-2222-3333-4444-555555555555'
            with self.assertRaises(ValueError):
                review.open_review(self.root/'index.json', self.root/'review',
                                   editor_checks=[('font_r1', '10', 'pass', 'ok')])

    def test_open_review_target_current_project_and_receipt_followup(self):
        headless_id = 'c' * 64
        resolve_uuid = '2adde1ec-a9a2-4b7e-ac89-37c575585b9a'
        self.before['project_id'] = headless_id
        self.before['project_name'] = '2014.10.19. 澳大利亚 墨尔本大学【藏传佛教的慈悲幸福观】'
        rebind(self.before)
        self.prepare(self.cuts)
        project, resolve, pool = Mock(), Mock(), Mock()
        resolve.GetProjectManager().GetCurrentProject.return_value = project
        resolve.GetVersionString.return_value = '21.2.0.6'
        project.GetMediaPool.return_value = pool
        project.GetUniqueId.return_value = resolve_uuid
        project.GetName.return_value = '2014.10.19. 澳大利亚 墨尔本大学【藏传佛教的慈悲幸福观】演讲'
        project.GetSetting.side_effect = {'timelineFrameRate': '25'}.get
        current, timelines = [None], []
        def create(name):
            t = Mock()
            t.GetUniqueId.return_value = str(id(t))
            t.GetName.return_value = name
            t.SetName.side_effect = lambda s: setattr(t.GetName, 'return_value', s) or True
            timelines.append(t)
            return t
        pool.CreateEmptyTimeline.side_effect = create
        pool.DeleteTimelines.side_effect = lambda rows: [timelines.remove(t) for t in rows] or True
        project.GetTimelineCount.side_effect = lambda: len(timelines)
        project.GetTimelineByIndex.side_effect = lambda i: timelines[i-1]
        project.SetCurrentTimeline.side_effect = lambda t: current.__setitem__(0, t) or True
        project.GetCurrentTimeline.side_effect = lambda: current[0]
        with ExitStack() as stack:
            def mock(name, **kw):
                return stack.enter_context(patch(name, **kw))
            mock('resolve_course.sdk', return_value=resolve)
            mock('resolve_course.sdk_lock', side_effect=lambda **kw: nullcontext())
            mock('resolve_course.box')
            for name in ('load_sdk_runtime', 'check_active_review', 'insert_items', 'verify_native_timeline',
                         'restore_audio_properties', 'comparison_tracks'):
                mock('fine_review_resolve.'+name)
            mock('fine_review_resolve.native_inputs', return_value=(self.packet, self.final, self.plan, 'sha', self.cues, []))
            mock('fine_review_resolve.verify_fonts', return_value=[])
            mock('fine_review_resolve.build_assets', return_value={'titles': {}})
            mock('fine_review_resolve.subtitle_preview_checks', return_value={})
            mock('fine_review_resolve.record_subtitle_editor_checks', return_value={})
            mock('fine_review_resolve.import_regions', side_effect=lambda *a: create('new'))

            # Mismatched frame rate fails before creating any timeline
            with self.assertRaisesRegex(ValueError, 'timelineFrameRate'):
                review.open_review(self.root/'index.json', self.root/'review', target_current_project=True)
            self.assertEqual(timelines, [])

            # Matching frame rate with --target-current-project succeeds despite project name suffix
            project.GetSetting.side_effect = {'timelineFrameRate': '50'}.get
            report = load(review.open_review(self.root/'index.json', self.root/'review',
                                             target_current_project=True)['path'])
            self.assertEqual(report['project_id'], resolve_uuid)
            self.assertEqual(report['headless_project_id'], headless_id)
            self.assertEqual(report['project_binding_mode'], 'headless-current-project')

            # Follow-up --editor-check succeeds without repeating --target-current-project
            followup = load(review.open_review(self.root/'index.json', self.root/'review',
                                               editor_checks=[('font_r1', '10', 'pass', 'ok')])['path'])
            self.assertEqual(followup['project_id'], resolve_uuid)

    def test_open_review_does_not_fallback_to_baked_a1_on_subtitle_error(self):
        from fine_resolve_a1_curves import A1CurveError
        self.final['tracks']['audio'][0]['gain_keyframes'] = [[0, 1.0], [10, 2.0]]
        rebind(self.final)
        project, resolve, pool = Mock(), Mock(), Mock()
        resolve.GetProjectManager().GetCurrentProject.return_value = project
        resolve.GetVersionString.return_value = '21.2.0.6'
        project.GetMediaPool.return_value = pool
        project.GetUniqueId.return_value = 'p'
        current, timelines = [None], []
        def create(name):
            t = Mock()
            t.GetUniqueId.return_value = str(id(t))
            t.GetName.return_value = name
            t.SetName.side_effect = lambda s: setattr(t.GetName, 'return_value', s) or True
            timelines.append(t)
            return t
        pool.CreateEmptyTimeline.side_effect = create
        pool.DeleteTimelines.side_effect = lambda rows: [timelines.remove(t) for t in rows] or True
        project.GetTimelineCount.side_effect = lambda: len(timelines)
        project.GetTimelineByIndex.side_effect = lambda i: timelines[i-1]
        project.SetCurrentTimeline.side_effect = lambda t: current.__setitem__(0, t) or True
        project.GetCurrentTimeline.side_effect = lambda: current[0]
        with ExitStack() as stack:
            def mock(name, **kw):
                return stack.enter_context(patch(name, **kw))
            mock('resolve_course.sdk', return_value=resolve)
            mock('resolve_course.sdk_lock', side_effect=lambda **kw: nullcontext())
            mock('resolve_course.box')
            for name in ('load_sdk_runtime', 'check_active_review', 'insert_items',
                         'restore_audio_properties', 'comparison_tracks'):
                mock('fine_review_resolve.'+name)
            mock('fine_review_resolve.native_inputs', return_value=(self.packet, self.final, self.plan, 'sha', self.cues, []))
            mock('fine_review_resolve.verify_fonts', return_value=[])
            mock('fine_review_resolve.build_assets', return_value={'titles': {}})
            mock('fine_review_resolve.subtitle_preview_checks', return_value={})
            mock('fine_review_resolve.record_subtitle_editor_checks', return_value={})
            imported = mock('fine_review_resolve.import_regions', side_effect=lambda *a: create('new'))
            measured = mock('fine_review_resolve.measured_a1')
            mock('fine_review_resolve.verify_native_timeline',
                 side_effect=ValueError('R1 · 目标语 样式参数 173 与既定样式不符'))
            with self.assertRaisesRegex(ValueError, '样式参数 173'):
                review.open_review(self.root/'index.json', self.root/'review')
            # Must fail fast on attempt 0 without invoking measured_a1 fallback
            self.assertEqual(imported.call_count, 1)
            self.assertEqual(measured.call_count, 0)

        # Conversely, A1CurveError DOES trigger measured-pcm fallback on attempt 1
        with ExitStack() as stack:
            def mock(name, **kw):
                return stack.enter_context(patch(name, **kw))
            mock('resolve_course.sdk', return_value=resolve)
            mock('resolve_course.sdk_lock', side_effect=lambda **kw: nullcontext())
            mock('resolve_course.box')
            for name in ('load_sdk_runtime', 'check_active_review', 'insert_items',
                         'restore_audio_properties', 'comparison_tracks'):
                mock('fine_review_resolve.'+name)
            mock('fine_review_resolve.native_inputs', return_value=(self.packet, self.final, self.plan, 'sha', self.cues, []))
            mock('fine_review_resolve.verify_fonts', return_value=[])
            mock('fine_review_resolve.build_assets', return_value={'titles': {}})
            mock('fine_review_resolve.subtitle_preview_checks', return_value={})
            mock('fine_review_resolve.record_subtitle_editor_checks', return_value={})
            wav = self.root/'baked.wav'
            wav.write_bytes(b'wav')
            measured = mock('fine_review_resolve.measured_a1', return_value=wav)
            mock('fine_review_resolve.import_regions', side_effect=lambda *a: create('new'))
            verify_calls = [0]
            def fake_verify(*a, **kw):
                verify_calls[0] += 1
                if verify_calls[0] == 1:
                    raise A1CurveError('Resolve dropped a volume envelope')
            mock('fine_review_resolve.verify_native_timeline', side_effect=fake_verify)
            report = load(review.open_review(self.root/'index.json', self.root/'review')['path'])
            self.assertEqual(measured.call_count, 1)
            self.assertEqual(report['a1']['mode'], 'measured-pcm')

    def test_pre_ripple_comparison_import_and_human_approval_readback(self):
        from fine_silence_comparison import (
            APPROVAL_POLICY, GATE_POLICY, pre_ripple_comparison_inputs,
            validate_human_silence_approval,
        )
        from fine_speech_silence import apply_approved_cuts

        marked_path = self.root / 'marked.json'
        obs.atomic(marked_path, self.before)
        approval_path = self.root / 'reviews' / 'silence-approval.json'
        packet_path = self.root / 'silence' / 'comparison-packet.json'
        packet = {
            'policy': GATE_POLICY,
            'handoff_id': 'hid-1',
            'language': '法语',
            'language_code': 'fr',
            'content_category': 'qa',
            'axis_name': '【对齐与静音刀口对照·问答】_法语',
            'dimensions': [1920, 1080],
            'marked_snapshot': record(marked_path),
            'marked_fingerprint': self.before['fingerprint'],
            'proposed_cuts': self.cuts,
            'approval_path': str(approval_path),
        }
        obs.atomic(packet_path, packet)
        axis, overlays, cues, cuts = pre_ripple_comparison_inputs(packet)
        self.assertEqual(axis['name'], '【对齐与静音刀口对照·问答】_法语')
        self.assertEqual(overlays, {4: []})
        self.assertEqual(cuts, self.cuts)
        self.assertEqual(cues[0]['lines'], [['Bonjour'], ['你好']])

        # Build a mock Resolve project with live markers and clip colors on the imported comparison axis
        timelines = []
        current = [None]
        markers_state = {
            0: {'color': 'Blue', 'duration': 1},
            30: {'color': 'Blue', 'duration': 27},
            99: {'color': 'Blue', 'duration': 1},
            14: {'color': 'Green', 'duration': 1},
        }
        clip_colors = {
            ('video', 0, 1): 'Orange', ('audio', 0, 1): 'Orange',
            ('video', 30, 40): 'Orange', ('video', 40, 57): 'Orange',
            ('audio', 30, 40): 'Orange', ('audio', 40, 57): 'Orange',
            ('video', 99, 100): 'Orange', ('audio', 99, 100): 'Orange',
        }

        def make_clip(kind, a, b):
            item = Mock()
            item.GetStart.return_value = a
            item.GetEnd.return_value = b
            item.GetClipColor.side_effect = lambda k=kind, s=a, e=b: clip_colors.get((k, s, e), '')
            return item

        def create(name):
            tl = Mock()
            tl._name = name
            tl.GetName.side_effect = lambda: tl._name
            tl.SetName.side_effect = lambda n: setattr(tl, '_name', n) or True
            tl.GetUniqueId.return_value = f'uid-{len(timelines)+1}'
            tl.GetMarkers.side_effect = lambda: dict(markers_state)
            tl.GetItemListInTrack.side_effect = lambda kind, idx: (
                [make_clip(kind, r['start'], r['end'])
                 for r in axis['tracks'][kind] if r['track'] == 1] if idx == 1 else []
            )
            timelines.append(tl)
            return tl

        pool = Mock()
        pool.GetRootFolder.return_value = Mock()
        pool.GetCurrentFolder.return_value = pool.GetRootFolder.return_value
        pool.CreateEmptyTimeline.side_effect = create
        pool.DeleteTimelines.side_effect = lambda rows: [timelines.remove(t) for t in rows] or True
        project = Mock()
        project.GetUniqueId.return_value = self.before['project_id']
        project.GetMediaPool.return_value = pool
        project.GetTimelineCount.side_effect = lambda: len(timelines)
        project.GetTimelineByIndex.side_effect = lambda i: timelines[i - 1]
        project.GetCurrentTimeline.side_effect = lambda: current[0]
        project.SetCurrentTimeline.side_effect = lambda t: current.__setitem__(0, t) or True
        resolve = Mock()
        resolve.GetProjectManager().GetCurrentProject.return_value = project
        resolve.GetProjectManager().SaveProject.return_value = True
        resolve.OpenPage.return_value = True

        out_dir = self.root / 'resolve-review'
        with ExitStack() as stack:
            def mock(name, **kw):
                return stack.enter_context(patch(name, **kw))
            mock('resolve_course.sdk', return_value=resolve)
            mock('resolve_course.sdk_lock', side_effect=lambda **kw: nullcontext())
            mock('resolve_course.box')
            for name in ('load_sdk_runtime', 'insert_items', 'restore_audio_properties',
                         'comparison_tracks', 'verify_native_timeline'):
                mock('fine_review_resolve.' + name)
            mock('fine_review_resolve.comparison_styles', return_value=([], {}))
            mock('fine_review_resolve.import_regions', side_effect=lambda *a: create('imported'))

            # Step 1: Import comparison timeline
            comp_ref = review.open_silence_comparison(packet_path, out_dir)
            comp_receipt = load(comp_ref['path'])
            self.assertEqual(comp_receipt['readback'], 'passed')
            self.assertEqual(comp_receipt['timeline_name'], '【对齐与静音刀口对照·问答】_法语')
            self.assertEqual(comp_receipt['cut_count'], 3)

            # Step 2: Simulate human rejecting cut #2 (deleting Blue marker at frame 30)
            # and rejecting cut #3 (clearing Orange clip color on audio 99..100)
            markers_state.pop(30)
            clip_colors[('audio', 99, 100)] = ''

            approval_ref = review.approve_silence_comparison(
                packet_path, out_dir, reviewer='Alice', note='保留#2和#3停顿'
            )
            approval = load(approval_ref['path'])
            self.assertEqual(approval['policy'], APPROVAL_POLICY)
            self.assertEqual(approval['approved_cuts'], [[0, 1]])
            self.assertEqual([row['number'] for row in approval['excluded_cuts']], [2, 3])
            self.assertEqual(approval['excluded_cuts'][0]['reason'], 'human-removed-blue-marker')
            self.assertEqual(approval['excluded_cuts'][1]['reason'], 'human-cleared-orange-clip')

        # Step 3: Validate strict approval rules
        kept, dropped = validate_human_silence_approval(
            approval,
            handoff_id='hid-1',
            marked_fingerprint=self.before['fingerprint'],
            packet_ref=record(packet_path),
            proposed_cuts=self.cuts,
        )
        self.assertEqual(kept, [[0, 1]])
        self.assertEqual(len(dropped), 2)

        # Inventing a cut outside proposed_cuts must be rejected
        bad = {**approval, 'approved_cuts': [[0, 1], [10, 12]]}
        with self.assertRaisesRegex(ValueError, '未在 5.5 计划中'):
            validate_human_silence_approval(
                bad,
                handoff_id='hid-1',
                marked_fingerprint=self.before['fingerprint'],
                packet_ref=record(packet_path),
                proposed_cuts=self.cuts,
            )

        # Step 4: apply_approved_cuts keeps only approved Blue marker and updates remove_frames
        updated_marked, updated_plan = apply_approved_cuts(
            {**self.before, 'track_meta': {}}, {'remove_frames': self.cuts, 'checks': {}}, kept, dropped
        )
        self.assertEqual(updated_plan['remove_frames'], [[0, 1]])
        self.assertEqual(updated_plan['proposed_remove_frames'], self.cuts)
        blue_frames = sorted(int(f) for f, m in updated_marked['markers'].items() if m['color'] == 'Blue')
        self.assertEqual(blue_frames, [0])
