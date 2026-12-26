#!/usr/bin/env python3
"""Unit and integration tests for the 5.8_cuts ultra-short cross-camera flash-frame hard guard."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPTS = Path(__file__).resolve().parent
VENDOR_FINE = SCRIPTS.parent / 'vendor' / 'long-video-resolve-fine-edit' / 'scripts'
VENDOR_RESOLVE = SCRIPTS.parent / 'vendor' / 'long-video-resolve' / 'scripts'
for p in (SCRIPTS, VENDOR_FINE, VENDOR_RESOLVE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from fine_cut_evidence import (
    FLASH_FRAME_MIN_EDGE_MAE,
    build_cut_evidence,
    detect_flash_frame_alerts,
)
from fine_headless import cut_stage
from fine_runtime import Pending, Runtime, load, obs
from fine_timeline import PROVENANCE, apply_cut_review, cut_items, rebind, track_meta


def _make_color_clip(path: Path, color: str, seconds: float = 2.0, fps: int = 50):
    subprocess.run(
        [
            'ffmpeg', '-nostdin', '-v', 'error', '-y',
            '-f', 'lavfi', '-i', f'color=c={color}:s=320x180:r={fps}:d={seconds}',
            '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={seconds}',
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(path),
        ],
        check=True,
    )


def _snapshot(v1_clips, *, main_frames, fps=50, markers=None):
    a1 = [
        {
            'path': c['path'],
            'name': c['name'],
            'start': c['start'],
            'end': c['end'],
            'src': c['src'],
            'track': 1,
            'gain_db': 0,
            'channel_mapping': {'track_mapping': {'1': {'channel_idx': [1, 2], 'mute': False}}},
        }
        for c in v1_clips
    ]
    snap = {
        'schema': 2,
        'provenance': PROVENANCE,
        'project_id': 'proj-flash',
        'project_name': 'FlashFixture',
        'timeline_id': 'tl-flash',
        'name': 'FlashFixture_过程',
        'start': 0,
        'end': main_frames,
        'main_frames': main_frames,
        'settings': {
            'timelineFrameRate': str(fps),
            'timelineResolutionWidth': '320',
            'timelineResolutionHeight': '180',
        },
        'track_meta': track_meta(),
        'tracks': {'video': list(v1_clips), 'audio': a1, 'subtitle': []},
        'sources': {},
        'markers': dict(markers or {}),
        'target_line_counts': {},
    }
    return rebind(snap)


class FlashFrameGuardTests(unittest.TestCase):
    def test_ultra_short_cross_camera_flash_triggers_alert_and_blocks_keep_and_yellow(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dark = root / 'dark.mp4'
            bright = root / 'bright.mp4'
            _make_color_clip(dark, 'black', seconds=4.0, fps=50)
            _make_color_clip(bright, 'white', seconds=2.0, fps=50)
            dp, bp = str(dark.resolve()), str(bright.resolve())

            # [0, 100) dark -> [100, 105) 5f bright flash (0.10s) -> [105, 200) dark
            v1 = [
                {'path': dp, 'name': dark.name, 'start': 0, 'end': 100, 'src': 0, 'track': 1},
                {'path': bp, 'name': bright.name, 'start': 100, 'end': 105, 'src': 0, 'track': 1},
                {'path': dp, 'name': dark.name, 'start': 105, 'end': 200, 'src': 100, 'track': 1},
            ]
            snap = _snapshot(v1, main_frames=200, fps=50)
            short_shots = [{'path': bp, 'scene': 0, 'frames': [100, 105], 'source_frames': [0, 5], 'duration_frames': 5}]
            items = cut_items(snap, short_shots)
            rt = Runtime(root / 'run', {'handoff_id': 'ho-flash'})
            handoff = {'audience': []}

            enriched = build_cut_evidence(rt, snap, handoff, items)
            short_item = next(row for row in enriched if row['id'] == 'short-100')
            self.assertEqual(short_item['duration_frames'], 5)
            self.assertAlmostEqual(short_item['duration_seconds'], 0.1, places=3)
            self.assertGreaterEqual(short_item['in_mae'], FLASH_FRAME_MIN_EDGE_MAE)
            self.assertGreaterEqual(short_item['out_mae'], FLASH_FRAME_MIN_EDGE_MAE)
            self.assertFalse(short_item['overlaps_green_marker'])
            self.assertTrue(short_item['flash_frame_alert'])
            self.assertIn('pink', short_item['flash_frame_reason'])

            # HTML report highlights the flash alert
            html_text = Path(short_item['evidence_page'].split('#', 1)[0]).read_text(encoding='utf-8')
            self.assertIn('flash-alert', html_text)

            # Both keep and yellow are rejected via enriched items OR flash_alerts dict
            for bad_decision in ('keep', 'yellow'):
                bad_review = {
                    'decisions': {
                        'cut-100': {'decision': 'keep', 'evidence': 'cross-camera join'},
                        'cut-105': {'decision': 'keep', 'evidence': 'cross-camera join'},
                        'short-100': {'decision': bad_decision, 'evidence': 'attempted override'},
                    }
                }
                with self.assertRaisesRegex(ValueError, 'flash_frame_alert'):
                    apply_cut_review(snap, bad_review, enriched)
                alerts = detect_flash_frame_alerts(rt, snap, handoff, items)
                self.assertIn('short-100', alerts)
                with self.assertRaisesRegex(ValueError, 'flash_frame_alert'):
                    apply_cut_review(snap, bad_review, items, flash_alerts=alerts)

            # Pink succeeds and creates the Pink marker on the timeline
            good_review = {
                'decisions': {
                    'cut-100': {'decision': 'keep', 'evidence': 'cross-camera join'},
                    'cut-105': {'decision': 'keep', 'evidence': 'cross-camera join'},
                    'short-100': {'decision': 'pink', 'evidence': '5f cross-camera flash shot'},
                }
            }
            after = apply_cut_review(snap, good_review, enriched)
            self.assertIn('100', after['markers'])
            self.assertEqual(after['markers']['100']['color'], 'Pink')
            self.assertEqual(after['markers']['100']['duration'], 5)

    def test_exemptions_for_same_camera_green_protected_and_longer_shots(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dark = root / 'dark.mp4'
            bright = root / 'bright.mp4'
            _make_color_clip(dark, 'black', seconds=6.0, fps=50)
            _make_color_clip(bright, 'white', seconds=4.0, fps=50)
            dp, bp = str(dark.resolve()), str(bright.resolve())

            # 1) [100, 105): 5f same-camera dark->dark->dark (low MAE)
            # 2) [160, 165): 5f cross-camera bright flash, BUT overlapped by Green marker [158, 170)
            # 3) [220, 245): 25f (0.50s > 0.30s) cross-camera bright shot
            v1 = [
                {'path': dp, 'name': dark.name, 'start': 0, 'end': 100, 'src': 0, 'track': 1},
                {'path': dp, 'name': dark.name, 'start': 100, 'end': 105, 'src': 110, 'track': 1},
                {'path': dp, 'name': dark.name, 'start': 105, 'end': 160, 'src': 125, 'track': 1},
                {'path': bp, 'name': bright.name, 'start': 160, 'end': 165, 'src': 0, 'track': 1},
                {'path': dp, 'name': dark.name, 'start': 165, 'end': 220, 'src': 180, 'track': 1},
                {'path': bp, 'name': bright.name, 'start': 220, 'end': 245, 'src': 10, 'track': 1},
                {'path': dp, 'name': dark.name, 'start': 245, 'end': 300, 'src': 200, 'track': 1},
            ]
            markers = {
                '158': {'color': 'Green', 'name': 'chanting', 'duration': 12, 'note': 'restored chanting'},
            }
            snap = _snapshot(v1, main_frames=300, fps=50, markers=markers)
            short_shots = [
                {'path': dp, 'scene': 0, 'frames': [100, 105], 'source_frames': [110, 115], 'duration_frames': 5},
                {'path': bp, 'scene': 0, 'frames': [160, 165], 'source_frames': [0, 5], 'duration_frames': 5},
                {'path': bp, 'scene': 0, 'frames': [220, 245], 'source_frames': [10, 35], 'duration_frames': 25},
            ]
            items = cut_items(snap, short_shots)
            rt = Runtime(root / 'run', {'handoff_id': 'ho-exempt'})
            handoff = {'audience': []}

            enriched = build_cut_evidence(rt, snap, handoff, items)
            by_id = {row['id']: row for row in enriched}

            # Same-camera 5f: low MAE -> no alert
            self.assertLess(by_id['short-100']['in_mae'], FLASH_FRAME_MIN_EDGE_MAE)
            self.assertFalse(by_id['short-100']['flash_frame_alert'])

            # Green-protected 5f: high MAE, but overlaps Green -> no alert
            self.assertTrue(by_id['short-160']['overlaps_green_marker'])
            self.assertGreaterEqual(by_id['short-160']['in_mae'], FLASH_FRAME_MIN_EDGE_MAE)
            self.assertFalse(by_id['short-160']['flash_frame_alert'])

            # 25f (0.50s > 0.30s): high MAE, but exceeds 0.30s -> no alert
            self.assertGreaterEqual(by_id['short-220']['in_mae'], FLASH_FRAME_MIN_EDGE_MAE)
            self.assertGreaterEqual(by_id['short-220']['out_mae'], FLASH_FRAME_MIN_EDGE_MAE)
            self.assertFalse(by_id['short-220']['flash_frame_alert'])

            self.assertEqual(detect_flash_frame_alerts(rt, snap, handoff, items), {})

            # All three can cleanly pass with decision="keep"
            keep_all = {'decisions': {i['id']: {'decision': 'keep', 'evidence': 'verified'} for i in items}}
            after = apply_cut_review(snap, keep_all, enriched)
            self.assertNotIn('100', after['markers'])
            self.assertNotIn('160', after['markers'])
            self.assertNotIn('220', after['markers'])

    def test_cut_stage_end_to_end_blocks_keep_on_flash_frame_and_passes_after_pink(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dark = root / 'dark.mp4'
            bright = root / 'bright.mp4'
            _make_color_clip(dark, 'black', seconds=8.0, fps=50)
            _make_color_clip(bright, 'white', seconds=2.0, fps=50)
            dp, bp = str(dark.resolve()), str(bright.resolve())

            # [0, 180) 3.6s dark -> [180, 185) 5f bright flash -> [185, 365) 3.6s dark
            v1 = [
                {'path': dp, 'name': dark.name, 'start': 0, 'end': 180, 'src': 0, 'track': 1},
                {'path': bp, 'name': bright.name, 'start': 180, 'end': 185, 'src': 0, 'track': 1},
                {'path': dp, 'name': dark.name, 'start': 185, 'end': 365, 'src': 180, 'track': 1},
            ]
            snap = _snapshot(v1, main_frames=365, fps=50)
            handoff = {
                'handoff_id': 'ho-stage',
                'language': '希伯来语',
                'binding': {'project_id': 'proj-flash'},
                'segments': [
                    {'ordinal': 1, 'video': {'path': dp}, 'video_frames': 400},
                    {'ordinal': 2, 'video': {'path': bp}, 'video_frames': 100},
                ],
                'audience': [],
            }
            process = {
                'project_id': 'proj-flash',
                'timeline_id': 'tl-flash',
                'handoff_id': 'ho-stage',
                'main_frames': 365,
                'placements': [
                    {'media': {'path': dp}, 'cuts': [], 'range': [0, 400]},
                    {'media': {'path': bp}, 'cuts': [], 'range': [0, 100]},
                ],
            }
            run = root / 'run'
            rt = Runtime(run, {'handoff_id': 'ho-stage'})
            review_path = run / 'reviews' / 'cuts.json'

            # Even if reviews/cuts.json is submitted directly BEFORE evidence.json exists,
            # cut_stage MUST detect the 5f flash frame and raise Pending with enriched items.
            obs.atomic(review_path, {
                'handoff_id': 'ho-stage',
                'candidate_fingerprint': snap['fingerprint'],
                'decisions': {
                    'cut-180': {'decision': 'keep', 'evidence': 'cross-camera'},
                    'cut-185': {'decision': 'keep', 'evidence': 'cross-camera'},
                    'short-180': {'decision': 'keep', 'evidence': 'missed flash shot'},
                },
            })
            with rt.invocation():
                rt.attempt = {}
                with self.assertRaises(Pending) as ctx:
                    cut_stage(rt, snap, handoff, process, {'entries': []}, review_path)
            self.assertIn('flash_frame_alert', str(ctx.exception))
            short_pending = next(row for row in ctx.exception.items if row['id'] == 'short-180')
            self.assertTrue(short_pending['flash_frame_alert'])

            # Updating short-180 to pink passes cut_stage cleanly and writes the Pink marker
            obs.atomic(review_path, {
                'handoff_id': 'ho-stage',
                'candidate_fingerprint': snap['fingerprint'],
                'decisions': {
                    'cut-180': {'decision': 'keep', 'evidence': 'cross-camera'},
                    'cut-185': {'decision': 'keep', 'evidence': 'cross-camera'},
                    'short-180': {'decision': 'pink', 'evidence': '5f cross-camera flash shot'},
                },
            })
            with rt.invocation():
                rt.attempt = {}
                res = cut_stage(rt, snap, handoff, process, {'entries': []}, review_path)
            after_snap = load(res['snapshot']['path'])
            self.assertEqual(after_snap['markers']['180']['color'], 'Pink')
            self.assertEqual(after_snap['markers']['180']['duration'], 5)


if __name__ == '__main__':
    unittest.main()
