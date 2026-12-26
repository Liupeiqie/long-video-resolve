"""Offline Resolve import regressions: source S1 identity, rollback and 04 preflight."""
import json
from contextlib import redirect_stdout
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import headless_timeline as ht
import review_report as rr
from course_plan import sha
from test_resolve_gap_guards import _FakeItem, _FakeTimeline


def write(path, doc):
    path.write_text(json.dumps(doc), encoding='utf-8')


class ResolveImportSafetyTests(unittest.TestCase):
    def test_source_manifest_fallback_hash_and_current_category_override_cached_state(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / '临时' / '演讲' / 'rough-cut'
            run.mkdir(parents=True)
            srt = root / 'original.srt'
            srt.write_text('1\n00:00:00,100 --> 00:00:00,500\n正文\n', encoding='utf-8-sig')
            cp = root / '演讲.course.json'
            write(cp, {'video_category': 'speech', 'srt': 'original.srt', 'srt_sha256': sha(srt)})
            write(run / 'state.json', {'video_category': 'qa', 'srt_sha256': sha(srt)})
            self.assertEqual(ht._find_source_srt(run), srt.resolve())
            self.assertEqual(rr.detect_course_category(run), 'speech')
            self.assertFalse(rr.should_build_qa_hierarchy(True, run))
            for cat, label in [('speech', '演讲正文'), ('course', '课程正文'), ('qa', '堪布与提问')]:
                self.assertEqual(ht._scene01_v1_name(cat), f'V1 保留正片（{label}）')
            self.assertEqual(ht._scene01_v1_name(None), 'V1 保留正片')
            write(run / 'state.json', {'srt_sha256': 'wrong'})
            with self.assertRaisesRegex(ValueError, '字幕哈希不一致'):
                ht._find_source_srt(run)
            write(cp, {'srt': 'missing-original.srt'})
            with self.assertRaisesRegex(ValueError, '原字幕不存在'):
                ht._find_source_srt(run)
            write(run / 'state.json', {})
            write(cp, {'srt': str(srt), 'srt_sha256': 'wrong'})
            with self.assertRaisesRegex(ValueError, '字幕哈希不一致'):
                ht._find_source_srt(run)

    def _subtitle_case(self, root, *, spans=None, fail=None, offset=0):
        srt = root / 'original.srt'
        srt.write_text('1\n00:00:00,100 --> 00:00:00,300\n第一句\n\n2\n00:00:00,400 --> 00:00:00,700\n第二句\n', encoding='utf-8-sig')
        items = []
        tl = _FakeTimeline('01', 1000, 1100, '50', [])
        tl.GetTrackCount = Mock(return_value=1)
        tl.GetItemListInTrack = Mock(side_effect=lambda kind, n: list(items))
        tl.MoveItems = Mock()
        def move(its, target, ripple):
            if fail == 'move':
                return False
            delta = target['startFrame'] - its[0]._start
            for it in its:
                it._start += delta
                it._end += delta
            return True
        tl.MoveItems.side_effect = move
        restore = object()
        proj = SimpleNamespace(SetCurrentTimeline=Mock(return_value=True))
        def append(specs):
            if fail == 'append':
                return False
            for i, (a, b) in enumerate(spans if spans is not None else [(5, 15), (20, 35)]):
                items.append(_FakeItem(str(i), str(srt), 1000 + offset + a, 1000 + offset + b))
            return True
        mp = SimpleNamespace(ImportMedia=Mock(return_value=[] if fail == 'import' else [object()]),
                             AppendToTimeline=Mock(side_effect=append))
        return srt, tl, restore, proj, mp

    def test_01_source_subtitles_parse_bom_move_and_read_back_every_frame(self):
        with TemporaryDirectory() as tmp:
            srt, tl, restore, proj, mp = self._subtitle_case(Path(tmp), offset=100)
            self.assertEqual(ht._attach_source_subtitles(proj, mp, tl, restore, srt, '50', 100), 2)
            tl.MoveItems.assert_called_once()
            self.assertIs(proj.SetCurrentTimeline.call_args.args[0], restore)
            self.assertEqual(mp.AppendToTimeline.call_args.args[0][0]['recordFrame'], 1000)

    def test_01_source_subtitles_failures_raise_and_always_restore_02(self):
        cases = [({'fail': 'import'}, 'ImportMedia'), ({'fail': 'append'}, 'AppendToTimeline'),
                 ({'fail': 'move', 'offset': 100}, 'MoveItems'), ({'spans': [(5, 15)]}, '条数不符'),
                 ({'spans': [(5, 15), (21, 35)]}, '第 2 条帧位错位'),
                 ({'spans': [(5, 15), (20, 36)]}, '第 2 条帧位错位')]
        for kwargs, message in cases:
            with self.subTest(kwargs=kwargs), TemporaryDirectory() as tmp:
                srt, tl, restore, proj, mp = self._subtitle_case(Path(tmp), **kwargs)
                with self.assertRaisesRegex(ValueError, message):
                    ht._attach_source_subtitles(proj, mp, tl, restore, srt, '50', 100)
                self.assertIs(proj.SetCurrentTimeline.call_args.args[0], restore)

    def test_01_parse_failure_and_failed_restore_are_visible(self):
        with TemporaryDirectory() as tmp:
            srt, tl, restore, proj, mp = self._subtitle_case(Path(tmp))
            srt.write_text('invalid srt')
            with self.assertRaisesRegex(ValueError, '非标准UTF-8 SRT'):
                ht._attach_source_subtitles(proj, mp, tl, restore, srt, '50', 100)
            self.assertIs(proj.SetCurrentTimeline.call_args.args[0], restore)
            srt, tl, restore, proj, mp = self._subtitle_case(Path(tmp))
            proj.SetCurrentTimeline.side_effect = [True, False]
            with self.assertRaisesRegex(ValueError, '恢复 02 当前时间线失败'):
                ht._attach_source_subtitles(proj, mp, tl, restore, srt, '50', 100)

    def _import_case(self, root, *, mode='length', cleanup=True):
        # Import boundary is mocked; every post-import gate runs against an actual fake timeline.
        run = root / 'run'
        run.mkdir()
        (run / '02.otio').write_text('{}')
        write(run / '02.sdk.json', {'end': 200, 'settings': {'timelineFrameRate': '50'}})
        old = _FakeTimeline('02', 0, 200, '50', [])
        clip = _FakeItem('online', '/tmp/source.mp4', 0, 200)
        candidate = _FakeTimeline('candidate', 0, 199 if mode == 'length' else 200,
                                  '50', [] if mode == 'empty' else [clip])
        if mode == 'offline':
            candidate._v1 = [_FakeItem('offline', '', 0, 200)]
        timelines = [old]
        def _unique_set_name(target_tl):
            def _set(name):
                if any(t is not target_tl and t.GetName() == name for t in timelines):
                    return False
                target_tl._name = name
                return True
            return Mock(side_effect=_set)
        old.SetName = _unique_set_name(old)
        candidate.SetName = _unique_set_name(candidate)
        deleted = []
        def delete(tls):
            deleted.extend(tls)
            if cleanup:
                timelines[:] = [t for t in timelines if t not in tls]
            return cleanup
        def import_tl(path, opts):
            candidate._name = opts['timelineName']
            timelines.append(candidate)
            return candidate
        mp = SimpleNamespace(ImportTimelineFromFile=Mock(side_effect=import_tl), DeleteTimelines=Mock(side_effect=delete))
        proj = SimpleNamespace(GetName=lambda: 'P', SetSetting=Mock(return_value=True), GetMediaPool=lambda: mp,
                               GetTimelineCount=lambda: len(timelines), GetTimelineByIndex=lambda n: timelines[n - 1],
                               SetCurrentTimeline=Mock(return_value=True))
        pm = SimpleNamespace(LoadProject=lambda name: proj, SaveProject=Mock(return_value=True))
        app = SimpleNamespace(GetProjectManager=lambda: pm)
        return run, app, mp, old, candidate, timelines, deleted

    def test_import_frame_count_empty_video_and_offline_failures_clean_candidate_keep_old(self):
        for mode in ('length', 'empty', 'offline'):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                run, app, mp, old, candidate, tls, deleted = self._import_case(Path(tmp), mode=mode)
                with patch.object(ht, 'export_resolve_compatible', return_value={}), patch.object(ht, '_ensure_resolve_bin', return_value=None):
                    with self.assertRaises(ValueError):
                        ht.import_to_resolve(run, project_name='P', timeline_name='02', overwrite_timeline=True,
                                             include_scene_01=False, include_aux=False, resolve_app=app)
                self.assertEqual(tls, [old])
                self.assertEqual(deleted, [candidate])
                self.assertIn('__candidate_', mp.ImportTimelineFromFile.call_args.args[1]['timelineName'])

    def test_cleanup_failure_is_reported(self):
        with TemporaryDirectory() as tmp:
            run, app, *_ = self._import_case(Path(tmp), cleanup=False)
            with patch.object(ht, 'export_resolve_compatible', return_value={}), patch.object(ht, '_ensure_resolve_bin', return_value=None):
                with self.assertRaisesRegex(ValueError, 'DeleteTimelines 清理失败'):
                    ht.import_to_resolve(run, project_name='P', timeline_name='02', overwrite_timeline=True,
                                         include_scene_01=False, include_aux=False, resolve_app=app)

    def test_overwrite_replaces_old_only_after_candidate_passes(self):
        with TemporaryDirectory() as tmp:
            run, app, mp, old, candidate, tls, deleted = self._import_case(Path(tmp), mode='good')
            with patch.object(ht, 'export_resolve_compatible', return_value={'source_headless_receipt': {'otio_sha256': 'test'}}), patch.object(ht, '_ensure_resolve_bin', return_value=None):
                res = ht.import_to_resolve(run, project_name='P', timeline_name='02', overwrite_timeline=True,
                    include_scene_01=False, include_aux=False, generate_report=False, resolve_app=app)
            self.assertTrue(res['continuity_verified'])
            self.assertEqual(tls, [candidate])
            self.assertEqual(deleted, [old])
            self.assertEqual(candidate.GetName(), '02')

    def test_export_cli_detects_category_and_rejects_media_overrun(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'source.mp4'
            src.write_bytes(b'fake')
            original = root / '02.otio'
            receipt = root / '02.sdk.json'
            output = root / '02.resolve-review.otio'
            manifest = {'project': 'P', 'source': {'path': str(src), 'rate': '50', 'frames': 200,
                         'identity': {'size': 4, 'mtime_ns': 1}}, 'resolution': [1920, 1080], 'timelines': {'02': 'rough'}}
            markers = {10: {'color': 'Blue', 'name': '堪布开始回答', 'note': '堪布开始回答（源帧 10）：取证正文', 'duration': 1},
                       20: {'color': 'Yellow', 'name': '【Q01】', 'customData': 'review:qa-section-Q01', 'duration': 1}}
            snap = ht.make_snapshot(manifest, original, [[0, 200, 0, 1]], None, stage='02', markers=markers)
            ht.publish_timeline(original, receipt, snap, None)
            write(root / 'course.json', {'video_category': 'speech'})
            probe = {'start_frame': 0, 'total_frames': 199, 'path': str(src), 'rate': '50', 'audio_channels': 2}
            with patch.object(ht, 'probe_source_timecode', return_value=probe), redirect_stdout(io.StringIO()):
                ht.main(['export-resolve', '--timeline', str(original), '--snapshot', str(receipt), '--output', str(output)])
            import opentimelineio as otio
            exported = otio.adapters.read_from_file(str(output))
            self.assertEqual([m.name for m in exported.tracks.markers], ['堪布继续演讲'])
            self.assertEqual(exported.tracks.markers[0].comment, '堪布继续演讲（源帧 10）：取证正文')
            previous = output.read_bytes()
            with patch.object(ht, 'probe_source_timecode', return_value={**probe, 'total_frames': 197}):
                with self.assertRaisesRegex(ValueError, 'available_range 越界'):
                    ht.export_resolve_compatible(original, receipt, output, overwrite=True)
            self.assertEqual(output.read_bytes(), previous)
            # 01 builder enforces exactly the same available_range limit and names V1 by category.
            write(root / '01.sdk.json', snap)
            write(root / 'edit.json', {'deleted': []})
            write(root / 'scenes.json', {})
            with patch.object(ht, 'probe_source_timecode', return_value={**probe, 'total_frames': 197}):
                with self.assertRaisesRegex(ValueError, 'available_range 越界'):
                    ht.build_scene01_multitrack_otio(root, root / '01.review.otio')
            with patch.object(ht, 'probe_source_timecode', return_value=probe):
                ht.build_scene01_multitrack_otio(root, root / '01.review.otio')
            self.assertEqual(otio.adapters.read_from_file(str(root / '01.review.otio')).tracks[0].name,
                             'V1 保留正片（演讲正文）')

    def test_04_invalid_existing_timeline_not_mutated_and_new_invalid_one_deleted(self):
        for created in (False, True):
            with self.subTest(created=created), TemporaryDirectory() as tmp:
                root = Path(tmp)
                write(root / 'anchored.sdk.json', {'start': 0, 'end': 200, 'settings': {'timelineFrameRate': '50'}})
                srt = root / 'master.srt'
                srt.write_text('1\n00:00:00,000 --> 00:00:01,000\n正文\n')
                manifest = root / 'manifest.json'
                write(manifest, {'st1_chinese_srt': str(srt), 'languages': [{'code': 'en'}]})
                clip = _FakeItem('c', '/tmp/source', 0, 200)
                tl = _FakeTimeline('04', 0, 200, '25', [clip])
                tl.DeleteTrack = Mock()
                tl.DeleteMarkerAtFrame = Mock()
                tl.DeleteClips = Mock()
                mp = SimpleNamespace(GetRootFolder=lambda: object(), SetCurrentFolder=Mock(return_value=True),
                                     ImportTimelineFromFile=Mock(return_value=tl), DeleteTimelines=Mock(return_value=True))
                proj = SimpleNamespace(GetName=lambda: 'P', GetMediaPool=lambda: mp,
                    GetTimelineCount=lambda: 0 if created else 1, GetTimelineByIndex=lambda n: tl,
                    SetCurrentTimeline=Mock(return_value=True))
                app = SimpleNamespace(GetProjectManager=lambda: SimpleNamespace(GetCurrentProject=lambda: proj))
                with patch.object(ht, 'export_resolve_compatible', return_value={}):
                    with self.assertRaisesRegex(ValueError, '帧率不符'):
                        ht.import_merged_subtitles_to_resolve(root, manifest, timeline_name='04', resolve_app=app)
                tl.DeleteTrack.assert_not_called()
                tl.DeleteMarkerAtFrame.assert_not_called()
                tl.DeleteClips.assert_not_called()
                self.assertEqual(mp.DeleteTimelines.call_count, int(created))


if __name__ == '__main__':
    unittest.main()
