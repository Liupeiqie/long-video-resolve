"""Regression tests for zero-black-frame cut continuity guards in headless_timeline.py."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import opentimelineio as otio

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import headless_timeline as ht


class _FakeMPI:
    def __init__(self, fp: str):
        self._fp = fp

    def GetClipProperty(self, key: str):
        return self._fp if key == 'File Path' else ''


class _FakeItem:
    def __init__(self, name: str, fp: str, start: int, end: int, left_offset: int = 0):
        self._name = name
        self._mpi = _FakeMPI(fp)
        self._start = start
        self._end = end
        self._lo = left_offset

    def GetName(self):
        return self._name

    def GetMediaPoolItem(self):
        return self._mpi

    def GetStart(self):
        return self._start

    def GetEnd(self):
        return self._end

    def GetDuration(self):
        return self._end - self._start

    def GetLeftOffset(self):
        return self._lo


class _FakeTimeline:
    def __init__(self, name: str, start_frame: int, end_frame: int, fps: str, v1: list, a1: list | None = None):
        self._name = name
        self._start = start_frame
        self._end = end_frame
        self._fps = fps
        self._v1 = list(v1)
        self._a1 = list(a1 if a1 is not None else v1)

    def GetName(self):
        return self._name

    def GetStartFrame(self):
        return self._start

    def GetEndFrame(self):
        return self._end

    def GetSetting(self, key: str):
        return self._fps if key == 'timelineFrameRate' else ''

    def GetItemListInTrack(self, kind: str, idx: int):
        if idx != 1:
            return []
        if kind == 'video':
            return list(self._v1)
        if kind == 'audio':
            return list(self._a1)
        return []

    def GetTrackCount(self, kind: str):
        return 1 if kind in ('video', 'audio') else 0

    def GetMarkers(self):
        return {}


class ResolveCutGapGuardTests(unittest.TestCase):
    def test_01_detects_and_diagnoses_1f_append_endframe_off_by_one_gap(self):
        # Simulates 33's exact bug: 50fps, clip 1 truncated by 1 frame (dur=99 instead of 100, left_offset=0),
        # clip 2 starts at frame 100 (left_offset=100) -> 1-frame black gap at [99, 100)!
        v1 = [
            _FakeItem('c1', '/tmp/a.mp4', 0, 99, left_offset=0),
            _FakeItem('c2', '/tmp/a.mp4', 100, 200, left_offset=100),
        ]
        tl = _FakeTimeline('【粗剪·演讲】墨尔本大学', 0, 200, '50', v1)
        gaps = ht._scan_resolve_track_gaps(tl, 'video', 1, fps=50.0, expected_start=0, expected_end=200)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['gap_frames'], 1)
        self.assertEqual(gaps[0]['gap_start_frame'], 99)
        self.assertEqual(gaps[0]['gap_end_frame'], 100)
        self.assertEqual(gaps[0]['diagnosis'], 'append_endframe_off_by_one')

        with self.assertRaises(ValueError) as ctx:
            ht._verify_resolve_timeline_continuity(tl, expected_frames=200, expected_rate_str='50', context='02')
        self.assertIn('黑帧空洞', str(ctx.exception))

    def test_02_rejects_audio_only_gap_and_fps_mismatch(self):
        v1 = [_FakeItem('c1', '/tmp/a.mp4', 0, 100, 0), _FakeItem('c2', '/tmp/a.mp4', 100, 200, 100)]
        a1_gap = [_FakeItem('a1', '/tmp/a.mp4', 0, 99, 0), _FakeItem('a2', '/tmp/a.mp4', 100, 200, 100)]
        tl_agap = _FakeTimeline('02_agap', 0, 200, '50', v1, a1_gap)
        with self.assertRaises(ValueError) as ctx:
            ht._verify_resolve_timeline_continuity(tl_agap, expected_frames=200, expected_rate_str='50', context='02')
        self.assertIn('A1=1', str(ctx.exception))

        tl_fps = _FakeTimeline('02_fps', 0, 200, '25', v1, v1)
        with self.assertRaises(ValueError) as ctx2:
            ht._verify_resolve_timeline_continuity(tl_fps, expected_frames=200, expected_rate_str='50', context='02')
        self.assertIn('帧率不符', str(ctx2.exception))

        tl_ok = _FakeTimeline('02_ok', 0, 200, '50', v1, v1)
        res = ht._verify_resolve_timeline_continuity(tl_ok, expected_frames=200, expected_rate_str='50', context='02')
        self.assertTrue(res['continuity_verified'])
        self.assertTrue(res['fps_verified'])
        self.assertEqual(res['audio_tracks_scanned'], [1])

    def test_03_check_resolve_gaps_audits_clean_and_broken_timelines(self):
        v_clean = [_FakeItem('c1', '/tmp/a.mp4', 0, 100, 0), _FakeItem('c2', '/tmp/a.mp4', 100, 200, 100)]
        v_broken = [_FakeItem('c1', '/tmp/a.mp4', 0, 99, 0), _FakeItem('c2', '/tmp/a.mp4', 100, 200, 100)]
        tl_clean = _FakeTimeline('clean_tl', 0, 200, '50', v_clean)
        tl_broken = _FakeTimeline('broken_tl', 0, 200, '50', v_broken)

        class _Proj:
            def GetName(self):
                return 'Melbourne'
            def GetTimelineCount(self):
                return 2
            def GetTimelineByIndex(self, idx):
                return [tl_clean, tl_broken][idx - 1]
            def GetCurrentTimeline(self):
                return tl_broken

        class _PM:
            def GetCurrentProject(self):
                return _Proj()
            def LoadProject(self, _n):
                return _Proj()

        class _App:
            def GetProjectManager(self):
                return _PM()

        rep_bad = ht.check_resolve_gaps(resolve_app=_App())
        self.assertFalse(rep_bad['ok'])
        self.assertEqual(rep_bad['v1_gaps_count'], 1)
        self.assertEqual(rep_bad['a1_gaps_count'], 1)
        self.assertEqual(rep_bad['v1_gaps'][0]['diagnosis'], 'append_endframe_off_by_one')

        rep_ok = ht.check_resolve_gaps(timeline_name='clean_tl', resolve_app=_App())
        self.assertTrue(rep_ok['ok'])
        self.assertEqual(rep_ok['v1_gaps_count'], 0)

    def test_04_export_resolve_compatible_guards_available_range_underestimate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'src.mp4'
            src.write_bytes(b'fake-mp4-data')
            otio_p = root / '02.otio'
            snap_p = root / 'anchored.sdk.json'
            out_p = root / '02.resolve-review.otio'
            manifest = {
                'project': 'TestProj',
                'source': {'path': str(src), 'rate': '50', 'frames': 200, 'identity': {'size': 13, 'mtime_ns': 1}},
                'resolution': [1920, 1080],
                'timelines': {'02': '【粗剪·演讲】Test'},
            }
            snap = ht.make_snapshot(manifest, otio_p, [[0, 100, 0, 1], [100, 200, 100, 1]], None, stage='02')
            ht.publish_timeline(otio_p, snap_p, snap, None)

            # Simulate ffprobe rounding total_frames 1 frame short (199 instead of 200)
            short_probe = {
                'path': str(src.resolve()),
                'uri': src.resolve().as_uri(),
                'timecode': '00:00:00:00',
                'start_frame': 0,
                'total_frames': 199,
                'rate': '50',
                'audio_channels': 2,
            }
            with patch.object(ht, 'probe_source_timecode', return_value=short_probe):
                ht.export_resolve_compatible(otio_p, snap_p, out_p, overwrite=True)

            exported_tl = otio.adapters.read_from_file(str(out_p))
            for clip in exported_tl.find_clips():
                self.assertGreaterEqual(round(clip.media_reference.available_range.duration.value), 200)


class ResolveAdditionalGapTests(unittest.TestCase):
    def test_empty_required_video_or_audio_fails(self):
        clip = _FakeItem('c', '/tmp/a.mp4', 1000, 1200)
        for video, audio in [([], [clip]), ([clip], []), ([], [])]:
            tl = _FakeTimeline('empty', 1000, 1200, '50', video, audio)
            with self.assertRaisesRegex(ValueError, 'missing_required_track'):
                ht._verify_resolve_timeline_continuity(tl, expected_frames=200, expected_rate_str='50')

    def test_nested_overlap_uses_running_max_end(self):
        clips = [_FakeItem('long', '/tmp/a', 1000, 1300), _FakeItem('nested', '/tmp/a', 1050, 1100),
                 _FakeItem('next', '/tmp/a', 1200, 1400)]
        tl = _FakeTimeline('overlap', 1000, 1400, '50', clips)
        self.assertEqual(ht._scan_resolve_track_gaps(tl, 'video', expected_end=1400), [])

    def test_all_audio_tracks_including_empty_a2_are_required(self):
        clip = _FakeItem('c', '/tmp/a', 0, 200)
        class Multi(_FakeTimeline):
            def GetTrackCount(self, kind):
                return 2 if kind == 'audio' else 1
        for a2 in ([], [_FakeItem('short', '/tmp/a', 0, 199)]):
            tl = Multi('a2', 0, 200, '50', [clip])
            original = tl.GetItemListInTrack
            tl.GetItemListInTrack = lambda k, n: a2 if k == 'audio' and n == 2 else original(k, n)
            with self.assertRaisesRegex(ValueError, 'A2'):
                ht._verify_resolve_timeline_continuity(tl, expected_frames=200, expected_rate_str='50')

    def test_fps_aliases_and_unknown_fps(self):
        clip = _FakeItem('c', '/tmp/a', 0, 200)
        for label, expected in [('23.98', '24000/1001'), ('29.97 DF', '30000/1001'),
                                ('59.94 NDF', '60000/1001'), ('25', '25')]:
            tl = _FakeTimeline('fps', 0, 200, label, [clip])
            self.assertTrue(ht._verify_resolve_timeline_continuity(tl, expected_frames=200,
                                expected_rate_str=expected)['fps_verified'])
        for label in ('', 'bad', '0', '1/0'):
            tl = _FakeTimeline('fps', 0, 200, label, [clip])
            with self.assertRaisesRegex(ValueError, 'fps_verified=False'):
                ht._verify_resolve_timeline_continuity(tl, expected_frames=200, expected_rate_str='50')

    def test_multitrack_composite_01_and_03_cover_without_lane_gap_false_positives(self):
        class Multi(_FakeTimeline):
            def GetItemListInTrack(self, kind, n):
                bounds = {1: (1000, 1050), 2: (1050, 1100), 3: (1100, 1200)}
                if n not in bounds:
                    return []
                a, b = bounds[n]
                return [_FakeItem('c', '/tmp/a', a, b)]
        tl = Multi('01', 1000, 1200, '50', [])
        self.assertTrue(ht._verify_resolve_timeline_continuity(tl, expected_frames=200,
                        expected_rate_str='50', video_tracks=(1, 2, 3), multitrack=True)['continuity_verified'])
        with self.assertRaisesRegex(ValueError, '黑帧空洞'):
            ht._verify_resolve_timeline_continuity(tl, expected_frames=200, expected_rate_str='50',
                                                  video_tracks=(1, 2), multitrack=True)

    def test_available_range_rejects_real_overrun_but_tolerates_two_frames(self):
        self.assertEqual(ht._safe_available_frames({'total_frames': 198}, 200), 200)
        with self.assertRaisesRegex(ValueError, 'available_range 越界'):
            ht._safe_available_frames({'total_frames': 197}, 200)

    def test_audit_reports_a2_missing_unknown_fps_and_absolute_coordinates(self):
        from types import SimpleNamespace
        clip = _FakeItem('c', '/tmp/a', 1000, 1200)
        tl = _FakeTimeline('audit', 1000, 1200, '50', [clip])
        tl.GetTrackCount = lambda kind: 2 if kind == 'audio' else 1
        proj = SimpleNamespace(GetName=lambda: 'P', GetCurrentTimeline=lambda: tl)
        pm = SimpleNamespace(GetCurrentProject=lambda: proj, LoadProject=lambda name: proj)
        app = SimpleNamespace(GetProjectManager=lambda: pm)
        report = ht.check_resolve_gaps(project_name='P', resolve_app=app)
        self.assertFalse(report['ok'])
        self.assertEqual(report['audio_tracks_scanned'], [1, 2])
        self.assertEqual(report['audio_gaps'][0]['absolute_frame_range'], [1000, 1200])
        self.assertEqual(report['audio_gaps'][0]['diagnosis'], 'missing_required_track')
        tl._fps = ''
        report = ht.check_resolve_gaps(resolve_app=app)
        self.assertFalse(report['fps_verified'])
        self.assertFalse(report['ok'])


if __name__ == '__main__':
    unittest.main()
