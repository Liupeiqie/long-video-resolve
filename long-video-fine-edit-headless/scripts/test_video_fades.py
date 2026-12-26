"""Offline media and Resolve fader tests."""
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
import shutil

import numpy as np

from fine_runtime import Runtime
from fine_video_fades import detect_fade, fit_fades, frames, resolve_fades, title_fades, video_fade_plan


class VideoFadesTest(TestCase):
    def test_existing_fade_checked_per_visible_edge(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = Runtime(root, {})
            ffmpeg = shutil.which('ffmpeg')
            path = root / 'source.mkv'
            runtime.command([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                             'testsrc2=size=320x180:duration=4:rate=25',
                             '-vf', 'fade=t=in:s=0:n=12,fade=t=out:s=87:n=12',
                             '-c:v', 'ffv1', path])
            row = {'track': 1, 'start': 0, 'end': 75, 'src': 0, 'path': str(path)}
            snapshot = {'settings': {'timelineFrameRate': '25'}, 'main_frames': 75, 'end': 300,
                        'tracks': {'video': [row, dict(row, track=2), dict(row, track=3, start=225, end=300)]}}
            for src, expected in [(0, (0, 13)), (25, (13, 0)), (12, (13, 13))]:
                row['src'] = src
                items = video_fade_plan(runtime, ffmpeg, snapshot, [])['items']
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]['fades'], dict(zip(('FadeIn', 'FadeOut'), expected)))
                self.assertEqual(items[0]['checks']['FadeOut']['source_frames'], [src + 50, src + 75])
            row.update(src=0, end=100)
            snapshot['main_frames'] = 100
            both = video_fade_plan(runtime, ffmpeg, snapshot, [])['items'][0]
            self.assertEqual(both['fades'], {'FadeIn': 0, 'FadeOut': 0})
            self.assertEqual(both['checks']['FadeOut']['baked_fade'], 'black')

    def test_hard_cut_dark_frame_and_white_fade(self):
        for levels, color in [([0, 0, 0, 180, 182, 183, 188], None), ([10]*25, None),
                              ([254, 244, 236, 220, 210], 'white')]:
            pixels = np.array(levels, dtype=np.uint8)[:, None]
            self.assertEqual(detect_fade(pixels), color)

    def test_switches_and_short_spans(self):
        self.assertEqual(frames(Fraction(30000, 1001), 2), 15)
        self.assertEqual(frames(50, 2), 25)
        spans = [(0, 50, 'a'), (50, 55, 'b'), (55, 90, 'a'), (90, 140, 'a'), (160, 200, 'b')]
        result = title_fades(spans, 50)
        self.assertEqual([r['fades'] for r in result], [
            {'FadeIn': 0, 'FadeOut': 13}, {'FadeIn': 2, 'FadeOut': 2}, {'FadeIn': 13, 'FadeOut': 0}])
        self.assertEqual(title_fades(spans, 25)[0]['fades']['FadeOut'], 6)
        self.assertEqual(fit_fades(1, {'FadeIn': 25}, {}), {'FadeIn': 0, 'FadeOut': 0})
        self.assertEqual(fit_fades(10, {'FadeIn': 25}, {'FadeOut': 6}), {'FadeIn': 3, 'FadeOut': 6})

    def test_resolve_readback_preserves_manual_handles(self):
        timeline, item = Mock(), Mock()
        timeline.GetItemListInTrack.return_value = [item]
        item.GetStart.return_value, item.GetEnd.return_value = 0, 100
        item.GetFades.return_value = {'FadeIn': 8, 'FadeOut': 0}
        rows = [{'track': 1, 'frames': [0, 100], 'fades': {'FadeIn': 25, 'FadeOut': 25}}]
        with self.assertRaisesRegex(ValueError, '缺少预定淡化'):
            resolve_fades(timeline, rows, apply=False)
        item.SetFades.assert_not_called()
        with self.assertRaisesRegex(ValueError, '回读不符'):
            resolve_fades(timeline, rows, apply=True)

        def update(value):
            item.GetFades.return_value = value
            return True

        item.SetFades.reset_mock()
        item.SetFades.side_effect = update
        saved = resolve_fades(timeline, rows, apply=True)
        self.assertEqual(saved, resolve_fades(timeline, rows, apply=False))
        self.assertEqual(saved, resolve_fades(timeline, rows, apply=True))
        item.SetFades.assert_called_once_with({'FadeIn': 8, 'FadeOut': 25})
        timeline.GetItemListInTrack.assert_called_with('video', 1)
