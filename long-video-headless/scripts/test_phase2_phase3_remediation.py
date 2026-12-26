"""Phase 2 (W1, W3, W4, W5, W6) and Phase 3 (W2 caption_head_overhang) + Phase 4 performance breakdown tests."""
from __future__ import annotations

from argparse import Namespace
from dataclasses import asdict
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from boundary_adjudicator import (
    _refine_right_edge,
    adjudicate,
    plan_perception,
    prepare_followup_evidence,
)
from course_plan import sha, verified_caption_head_overhang
from course_workflow import compile_decisions as native_compile_decisions, write as _raw_write
from deterministic_compiler import compile_anchors, compile_decisions, compile_finish, compile_scenes
from evidence_integrity import ObservationIntegrityError, build_obs_claim
import headless_timeline
from interpretation_review import candidate_index
from joins_evidence import prepare_join_evidence
from local_acoustics import compute_silence_valleys, extract_pcm_and_rms
import performance_report
from recut_reconcile import RecutEscalationError, commit_boundary_revision, recut_reconcile
from resolve_revision import fingerprint
import scene_detection as scene
from speech_evidence import audio_binding
from stage1_cut_screener import detect_suspicious_confirmed_cuts, screen_stage1_cuts
from stage4_visual_coverage import build_browsing_scan, build_event_verification_plan


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _raw_write(path, data)


def _make_color_segments_mp4(dest: Path, segments: list[tuple[int, tuple[int, int, int]]], *, fps: int = 25) -> None:
    """Create a synthetic CFR MP4 with exact per-frame solid RGB colors and matching stereo audio."""
    w, h = 160, 90
    total_frames = sum(n for n, _ in segments)
    dur_s = total_frames / float(fps)
    raw = bytearray()
    for n, rgb in segments:
        frame = np.empty((h, w, 3), dtype=np.uint8)
        frame[:, :] = rgb
        raw.extend(frame.tobytes() * n)
    tmp_v = dest.with_suffix('.video.mp4')
    subprocess.run(
        [
            'ffmpeg', '-nostdin', '-v', 'error', '-y',
            '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{w}x{h}', '-r', str(fps), '-i', '-',
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-g', '10', '-bf', '0', '-crf', '10', str(tmp_v),
        ],
        input=bytes(raw), check=True, timeout=60,
    )
    subprocess.run(
        [
            'ffmpeg', '-nostdin', '-v', 'error', '-y',
            '-i', str(tmp_v),
            '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={dur_s:.3f}',
            '-ac', '2', '-map', '0:v:0', '-map', '1:a:0',
            '-c:v', 'copy', '-c:a', 'aac', '-shortest', str(dest),
        ],
        check=True, timeout=60,
    )
    tmp_v.unlink(missing_ok=True)


class Phase2AndPhase3RemediationTests(unittest.TestCase):
    def test_w1_stage1_cut_screener_and_compiler_enforcement(self):
        """W1 screens paired flash pulses & clusters in confirmed cuts without touching scene_detection.py."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'flash.mp4'
            # 200 frames @ 25fps: blue [0,40), white flash [40,44), blue [44,120), green [120,200)
            _make_color_segments_mp4(vid, [
                (40, (20, 40, 220)),
                (4, (245, 245, 245)),
                (76, (20, 40, 220)),
                (80, (20, 220, 40)),
            ], fps=25)
            source = scene.probe(vid)
            srt = root / 'clip.srt'
            srt.write_text('1\n00:00:00,400 --> 00:00:07,000\n正文\n', encoding='utf-8')
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'w1', 'course': 'w1', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
            })
            run = root / 'run'
            blocks = scene.blocks_for(source['frames'], 25, 600)
            write(run / 'scan.json', {
                'profile': scene.PROFILE, 'source': source, 'block_seconds': 600,
                'coverage': [dict(asdict(b), decoded=b.read_end - b.read_start) for b in blocks],
                'candidates': [
                    {'frame': 40, 'status': 'confirmed'},
                    {'frame': 44, 'status': 'confirmed'},
                    {'frame': 120, 'status': 'confirmed'},
                ],
            })
            screen = screen_stage1_cuts(course, run)
            self.assertEqual(screen['suspect_frames'], [40, 44])
            self.assertNotIn(120, screen['suspect_frames'])
            s40 = next(s for s in screen['suspects'] if s['frame'] == 40)
            self.assertIn('paired_short_pulse', s40['reasons'])
            self.assertTrue(s40['high_confidence_flash_pair'])
            self.assertEqual(len(screen['strips']), 2)

            # compile_scenes MUST fail if screened confirmed cuts 40/44 are omitted from cut_decisions!
            write(run / 'evidence/perception/scenes-obs.json', {
                'media_files': screen['media_files'],
                'cut_decisions': [],
                'shots': [
                    {'indices': [0, 1, 2, 3], 'class': 'lecturer', 'evidence': 'all lecturer'},
                ],
            })
            with self.assertRaises(ValueError):
                compile_scenes(course, run)

            # Explicit reject of flash pair [40, 44] + all strips verified -> succeeds and yields 2 clean shots!
            write(run / 'evidence/perception/scenes-obs.json', {
                'media_files': screen['media_files'],
                'cut_decisions': [
                    {'frame': 40, 'action': 'reject', 'reason': 'camera flash pulse entry'},
                    {'frame': 44, 'action': 'reject', 'reason': 'camera flash pulse exit'},
                ],
                'shots': [
                    {'indices': [0, 1, 2], 'class': 'lecturer', 'evidence': 'continuous blue lecturer shot'},
                    {'indices': [3], 'class': 'lecturer', 'evidence': 'green lecturer shot'},
                ],
            })
            res = compile_scenes(course, run)
            self.assertEqual(res['final_shots'], 2)
            compiled = json.loads((run / 'reviews/scenes.json').read_text())
            self.assertEqual([(s['start'], s['end']) for s in compiled['shots']], [(0, 120), (120, 200)])

    def test_w4_full_clip_mid_lecture_chapter_card_and_w3_followup_delete(self):
        """W4 detects & deletes mid-clip chapter_card passing native RC18 validation; W3 followup prepares strips & deletes."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'midpkg.mp4'
            # 24s @ 25fps = 600f: [0,200) lecturer blue, [200,310) mid-clip chapter card black, [310,600) lecturer green
            _make_color_segments_mp4(vid, [
                (200, (20, 40, 210)),
                (110, (12, 12, 12)),
                (290, (20, 200, 40)),
            ], fps=25)
            source = scene.probe(vid)
            srt = root / 'clip.srt'
            srt.write_text(
                '1\n00:00:00,400 --> 00:00:07,600\n上半段讲解。\n\n'
                '2\n00:00:12,800 --> 00:00:23,600\n下半段讲解。\n',
                encoding='utf-8',
            )
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'w4', 'course': 'w4', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
                'source_languages': {
                    'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'f'},
                    'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'f'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'f'},
                },
            })
            run = root / 'run'
            run.mkdir()
            write(run / 'state.json', {'course_path': str(course)})
            write(run / 'scenes.json', {
                'course_sha256': sha(course), 'scan_sha256': 's',
                'shots': [
                    {'start': 0, 'end': 200, 'class': 'lecturer', 'evidence': 'l1'},
                    {'start': 200, 'end': 310, 'class': 'other', 'evidence': 'mid chapter card'},
                    {'start': 310, 'end': 600, 'class': 'lecturer', 'evidence': 'l2'},
                ],
            })
            headless_timeline.stage(Namespace(stage='resolve_01', course=course, run=run), run, json.loads(course.read_text()))
            write(run / 'speech.json', {
                'course_sha256': sha(course), 'audio_binding': audio_binding(json.loads(course.read_text())),
                'source_frames': 600, 'sample_rate': 16000,
                'channels': {ch: {'samples': 24 * 16000, 'interval_samples': [[6400, 121600], [204800, 377600]]} for ch in ('mix', 'left', 'right')},
            })
            write(run / 'interpretation-candidates.json', candidate_index(course, run))
            pcm, rms, fps, tf = extract_pcm_and_rms(json.loads(course.read_text()), run)
            write(run / 'evidence/acoustics/silence-valleys.json', {'fps': fps, 'total_frames': tf, 'valleys': compute_silence_valleys(rms, fps)})

            plan = plan_perception(course, run, core_seconds=8.0, pad_seconds=1.5)
            # W4 MUST discover mid-clip `other` shot [200, 310) as a packaging_task!
            mid_pkgs = [t for t in plan['packaging_tasks'] if t['kind'] == 'other_shot']
            self.assertEqual(len(mid_pkgs), 1)
            self.assertEqual(mid_pkgs[0]['candidate_range'], [200, 310])

            # Write verified window observations
            for w in plan['windows']:
                lo, hi = w['source_frames']
                segs = []
                for a, b, spk, ct in [(0, 200, 'lecturer', 'speech'), (200, 310, 'none', 'silence'), (310, 600, 'lecturer', 'speech')]:
                    sa, sb = max(lo, a), min(hi, b)
                    if sb > sa:
                        segs.append({
                            'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                            'speaker': spk, 'language': 'bo' if spk == 'lecturer' else 'none',
                            'content_type': ct, 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': ct,
                        })
                write(run / 'evidence/perception' / f'obs-{w["window_id"]}.json', {
                    'media_files': [
                        {'path': w['wav_path'], 'sha256': w['wav_sha256']},
                        {'path': w['strip_path'], 'sha256': w['strip_sha256']},
                    ],
                    'result': {'window_id': w['window_id'], 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': segs, 'events': []},
                })

            # Missing obs-pkg-01 -> routed to pending_reviews!
            app_pending = adjudicate(course, run)
            self.assertTrue(any(it['kind'] == 'packaging_review' for it in app_pending['pending_reviews']))
            with self.assertRaises(ObservationIntegrityError):
                compile_decisions(course, run)

            # Supply verified obs-pkg-01 (decision='chapter_card') -> deletes [200, 310) & passes native RC18!
            pt = mid_pkgs[0]
            write(run / 'evidence/perception' / f'obs-{pt["task_id"]}.json', {
                'media_files': [
                    {'path': pt['wav_path'], 'sha256': pt['wav_sha256']},
                    {'path': pt['strip_path'], 'sha256': pt['strip_sha256']},
                ],
                'result': {
                    'decision': 'chapter_card', 'cut_start_frame': 200, 'cut_end_frame': 310,
                    'audio_observed': True, 'frame_accurate_observed': True,
                    'summary': '中段章节标题黑底包装卡，无现场发言',
                },
            })
            app_ok = adjudicate(course, run)
            self.assertEqual(len(app_ok['cuts']), 1)
            self.assertEqual(app_ok['cuts'][0]['purpose'], 'chapter_card')
            self.assertEqual(app_ok['cuts'][0]['source_frames'], [200, 310])

            compile_decisions(course, run)
            old_env = os.environ.get('LV_ROUGH_OFFLINE_FIXTURE')
            os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = '1'
            try:
                native_compile_decisions(course, run, no_interpretation=False, require_languages=True)
            finally:
                if old_env is None:
                    os.environ.pop('LV_ROUGH_OFFLINE_FIXTURE', None)
                else:
                    os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = old_env
            edit = json.loads((run / 'edit.json').read_text())
            self.assertEqual(edit['deleted'], [[200, 310]])

            # Exercise prepare_followup_evidence on a synthetic pending-reviews.json
            write(run / 'evidence/pending-reviews.json', {
                'schema': 'pending-reviews-v1', 'items': [
                    {'kind': 'short_clip_review', 'bucket': 'A_zero_energy_visual_check', 'source_frames': [10, 20], 'shot_range': [0, 200]},
                    {'kind': 'interactive_chain_review', 'source_frames': [50, 90], 'signals': ['audience_follows']},
                    {'kind': 'onset_unresolved', 'cut_id': 'c0', 'boundary_frame': 310},
                    {'kind': 'anchor_refinement', 'source_frame': 310, 'from_speaker': 'host', 'to_speaker': 'lecturer'},
                ],
            })
            fup = prepare_followup_evidence(course, run)
            self.assertEqual((fup['short_tasks'], fup['interaction_tasks'], fup['onset_tasks'], fup['anchor_tasks']), (1, 1, 1, 1))
            self.assertTrue((run / 'evidence/short-review/short-plan.json').is_file())
            self.assertTrue((run / 'evidence/interaction-review/interaction-plan.json').is_file())

    def test_w5_zero_artificial_4f_lead_and_resolve_review_gap_filter_13f_at_50fps(self):
        """W5 removes artificial lead=4f AND filters <13f no_dub_gap markers ONLY in Resolve review copy at 50fps."""
        fps = 50.0
        total = 500
        rms = np.full(total, 0.08, dtype=np.float32)
        rms[360:380] = 0.001
        valleys = compute_silence_valleys(rms, fps)
        db = 20.0 * np.log10(np.maximum(rms.astype(np.float64), 1e-7))
        cues = [{'id': '1', 'start': 10, 'end': 200, 'text': '甲'}, {'id': '2', 'start': 380, 'end': 490, 'text': '乙'}]

        # No valley shot cut -> cut_b aligns directly to onset 380 (NOT 376 with artificial lead=4!)
        cut_b, next_on = _refine_right_edge(
            200, 360, 'repeat_interpretation',
            db=db, valleys=valleys, ctc_tokens=[], shot_cuts=[],
            cues=cues, protected_spans=[], voice_matches=[],
            next_retained_start=380, fps=fps, total_frames=total,
        )
        self.assertEqual(cut_b, 380)
        self.assertEqual(next_on, 380)

        # Real valley shot cut at 370 -> cut_b snaps cleanly to 370 and preserves honest 10f pre_speech_gap [370, 380)!
        cut_b2, next_on2 = _refine_right_edge(
            200, 360, 'repeat_interpretation',
            db=db, valleys=valleys, ctc_tokens=[], shot_cuts=[370],
            cues=cues, protected_spans=[], voice_matches=[],
            next_retained_start=380, fps=fps, total_frames=total,
        )
        self.assertEqual(cut_b2, 370)
        self.assertEqual(next_on2, 380)

        # Decoupled review-copy filter at 50fps: 0.25s -> ceil(0.25 * 50) = 13 frames!
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'v50.mp4'
            _make_color_segments_mp4(vid, [(250, (30, 80, 160))], fps=50)
            source = scene.probe(vid)
            srt = root / 'c.srt'
            srt.write_text('1\n00:00:00,200 --> 00:00:04,500\n甲\n', encoding='utf-8')
            manifest = {
                'project': 'w5', 'source': source, 'resolution': [160, 90],
                'timelines': {'01': 's', '02': 'r', '03': 'a'},
            }
            markers = {
                '20': {'name': '不配音空档 12f', 'color': 'Cyan', 'duration': 12, 'note': 'short', 'customData': 'rc16:no_dub_gap:g1'},
                '60': {'name': '不配音空档 13f', 'color': 'Cyan', 'duration': 13, 'note': 'keep', 'customData': 'rc16:no_dub_gap:g2'},
                '120': {'name': '说话人切换', 'color': 'Blue', 'duration': 1, 'note': 'speaker', 'customData': 'rc16:anchor:spk'},
            }
            internal_otio = root / '02.otio'
            internal_snap = root / 'anchored.sdk.json'
            expected = headless_timeline.make_snapshot(manifest, internal_otio, [[0, 250, 0, 1]], srt, stage='02', markers=markers)
            headless_timeline.publish_timeline(internal_otio, internal_snap, expected, srt)

            review_otio = root / '02-resolve-review.otio'
            guide = headless_timeline.export_resolve_compatible(
                internal_otio, internal_snap, review_otio, caption_path=srt, min_review_gap_seconds=0.25,
            )
            self.assertEqual(guide['min_review_gap_frames'], 13)
            self.assertEqual(guide['filtered_short_gap_markers_count'], 1)
            self.assertEqual(guide['markers_count'], 2)  # 13f gap + speaker marker kept, 12f gap hidden!
            # Internal 02.otio MUST remain 100% lossless with all 3 markers untouched!
            re_internal = headless_timeline.read_snapshot(internal_otio)
            self.assertEqual(len(re_internal['markers']), 3)
            self.assertEqual(re_internal['fingerprint'], expected['fingerprint'])

    def test_w6_stage3_recut_reconcile_crash_idempotency_stale_rejection_and_escalation(self):
        """W6 Stage 3 full rebuild chain: crash recovery, idempotent re-run, stale obs rejection, and loop/round stop."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'recut.mp4'
            _make_color_segments_mp4(vid, [
                (200, (20, 40, 220)),
                (200, (220, 40, 20)),
                (200, (20, 220, 40)),
            ], fps=25)
            source = scene.probe(vid)
            srt = root / 'clip.srt'
            srt.write_text(
                '1\n00:00:00,400 --> 00:00:07,600\n主讲一\n\n'
                '2\n00:00:16,400 --> 00:00:23,600\n主讲二\n',
                encoding='utf-8',
            )
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'w6', 'course': 'w6', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
                'source_languages': {
                    'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'f'},
                    'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'f'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'f'},
                },
            })
            run = root / 'run'
            run.mkdir()
            write(run / 'state.json', {'course_path': str(course)})
            write(run / 'scenes.json', {
                'course_sha256': sha(course), 'scan_sha256': 's',
                'shots': [
                    {'start': 0, 'end': 200, 'class': 'lecturer', 'evidence': 'l1'},
                    {'start': 200, 'end': 400, 'class': 'other', 'evidence': 'i1'},
                    {'start': 400, 'end': 600, 'class': 'lecturer', 'evidence': 'l2'},
                ],
            })
            headless_timeline.stage(Namespace(stage='resolve_01', course=course, run=run), run, json.loads(course.read_text()))
            snap01 = json.loads((run / '01.sdk.json').read_text())
            write(run / 'speech.json', {
                'course_sha256': sha(course), 'audio_binding': audio_binding(json.loads(course.read_text())),
                'source_frames': 600, 'sample_rate': 16000,
                'channels': {ch: {'samples': 24 * 16000, 'interval_samples': [[6400, 121600], [134400, 249600], [262400, 377600]]} for ch in ('mix', 'left', 'right')},
            })
            write(run / 'interpretation-candidates.json', candidate_index(course, run))
            pcm, rms, fps, tf = extract_pcm_and_rms(json.loads(course.read_text()), run)
            # Carve clean silence valleys at [195, 208) and [392, 405)
            rms[195:208] = 0.001
            rms[392:405] = 0.001
            np.save(run / 'evidence/acoustics/source-frame-rms.npy', rms)
            write(run / 'evidence/acoustics/silence-valleys.json', {'fps': fps, 'total_frames': tf, 'valleys': compute_silence_valleys(rms, fps)})
            write(run / 'evidence/decisions/same-course-voice-scores.json', {
                'course_sha256': sha(course), 'baseline_fingerprint': snap01['fingerprint'],
                'model': 'campplus-test', 'references': {'lecturer': [[10, 120]], 'interpreter': [[210, 260], [310, 360]]},
                'voice_matches': [
                    {'start': 125, 'end': 195, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                    {'start': 210, 'end': 300, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 300, 'end': 390, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 405, 'end': 590, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                ],
            })
            plan = plan_perception(course, run, core_seconds=8.0, pad_seconds=1.5)
            for w in plan['windows']:
                lo, hi = w['source_frames']
                segs = []
                for a, b, spk, ct, rep in [(0, 200, 'lecturer', 'speech', False), (200, 395, 'interpreter', 'repeat_interpretation', True), (395, 600, 'lecturer', 'speech', False)]:
                    sa, sb = max(lo, a), min(hi, b)
                    if sb > sa:
                        segs.append({
                            'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                            'speaker': spk, 'language': 'en' if rep else 'bo',
                            'content_type': ct, 'repeat_interpretation': rep, 'overlaps_with_retained': False, 'summary': ct,
                        })
                write(run / 'evidence/perception' / f'obs-{w["window_id"]}.json', {
                    'media_files': [{'path': w['wav_path'], 'sha256': w['wav_sha256']}, {'path': w['strip_path'], 'sha256': w['strip_sha256']}],
                    'result': {'window_id': w['window_id'], 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': segs, 'events': []},
                })
            for pt in plan.get('packaging_tasks') or []:
                if pt['task_id'] == 'intro':
                    continue
                write(run / 'evidence/perception' / f'obs-{pt["task_id"]}.json', {
                    'media_files': [{'path': pt['wav_path'], 'sha256': pt['wav_sha256']}, {'path': pt['strip_path'], 'sha256': pt['strip_sha256']}],
                    'result': {'decision': 'retain', 'audio_observed': True, 'frame_accurate_observed': True, 'summary': 'interpreter shot handled by speech cut'},
                })
            app0 = adjudicate(course, run)

            # Build rev 1 boundary change (adjust cut start inside shot-0 silence valley [195,200) by -2f so onset stays at 405 and no orphan flash forms!)
            app1 = json.loads(json.dumps(app0))
            c0 = app1['cuts'][0]
            old_start = c0['source_frames'][0]
            new_start = old_start - 2
            c0['source_frames'][0] = new_start
            c0['actual_substantive_end_frame'] = min(c0['actual_substantive_end_frame'], new_start)

            # Pre-seed a STALE obs-res-00.json from rev 0 (wrong edit_sha256 & candidate_fingerprint)
            stale_wav = run / 'evidence/residual/stale.wav'
            stale_wav.parent.mkdir(parents=True, exist_ok=True)
            stale_wav.write_bytes(b'stale')
            write(run / 'evidence/residual/obs-res-00.json', {
                'media_files': [{'path': str(stale_wav), 'sha256': sha(stale_wav)}],
                'result': {
                    'candidate_id': 'stale:0:10', 'baseline_fingerprint': snap01['fingerprint'],
                    'candidate_fingerprint': 'stale-cfp', 'edit_sha256': 'stale-edit-sha',
                    'source_frames': [0, 10], 'timeline_frames': [0, 10], 'audio_observed': True,
                },
            })

            # (a) Test mid-chain crash recovery: simulate crash at `regenerate_residual_inputs`!
            def _crash_hook(_cp, _rd):
                raise RuntimeError('simulated mid-chain crash after rebuild_02')

            with self.assertRaises(RuntimeError):
                recut_reconcile(
                    course, run, new_approved=app1, reason='rev1',
                    include_downstream=False, step_hooks={'regenerate_residual_inputs': _crash_hook},
                )
            st_mid = json.loads((run / 'evidence/recut-state.json').read_text())
            self.assertEqual(st_mid['status'], 'in_progress')
            self.assertEqual(st_mid['completed_steps'], ['commit_boundary', 'compile_decisions', 'rebuild_02'])

            # Prepare Stage 4 visual coverage media for the new 02 length so rebuild_anchors succeeds on resume
            snap02_rev1 = json.loads((run / '02.sdk.json').read_text())
            vis_png = run / 'evidence/anchors/browse0.png'
            vis_png.parent.mkdir(parents=True, exist_ok=True)
            vis_png.write_bytes(b'browse-png')
            write(run / 'evidence/anchors/obs-anchors-visual.json', {
                'media_files': [{'path': str(vis_png), 'sha256': sha(vis_png), 'output_frames': [0, snap02_rev1['end']]}],
                'result': {'zero_anchor_reason': 'ok'},
            })

            # (c) Stale obs-res-00.json MUST be rejected when residual candidates exist!
            # First test resuming when residual_candidates is non-empty -> stale obs-res rejected!
            def _resume_compile_res_check(cp, rd):
                rc = json.loads((rd / 'residual-candidates.json').read_text())
                if rc.get('candidates'):
                    from deterministic_compiler import compile_residual as det_cr
                    with self.assertRaises(ObservationIntegrityError):
                        det_cr(cp, rd)
                    # Replace with fresh obs-res matching new edit_sha256 & candidate_fingerprint!
                    (rd / 'evidence/residual/obs-res-00.json').unlink(missing_ok=True)
                    rw = json.loads((rd / 'residual-evidence-windows.json').read_text())
                    for wi, wrow in enumerate(rw['windows']):
                        write(rd / 'evidence/residual' / f'obs-res-{wi:02d}.json', {
                            'media_files': [{'path': wrow['wav_path'], 'sha256': wrow['wav_sha256']}],
                            'result': {
                                'candidate_id': wrow['candidate_id'],
                                'baseline_fingerprint': wrow['baseline_fingerprint'],
                                'candidate_fingerprint': wrow['candidate_fingerprint'],
                                'edit_sha256': wrow['edit_sha256'],
                                'source_frames': wrow['source_frames'],
                                'timeline_frames': wrow['timeline_frames'],
                                'audio_observed': True, 'residual_interpretation': False, 'issues': [], 'decision': 'keep',
                                'exception_type': 'substantive_speech', 'reason': '02独立复听无残译',
                            },
                        })
                    return det_cr(cp, rd)
                from deterministic_compiler import compile_residual as det_cr
                return det_cr(cp, rd)

            res_resume = recut_reconcile(
                course, run, include_downstream=False,
                step_hooks={'compile_residual': _resume_compile_res_check},
            )
            self.assertEqual(res_resume['status'], 'completed')
            # Must NOT re-execute already-checkpointed steps 1..3!
            self.assertNotIn('compile_decisions', res_resume['executed_steps_this_call'])
            self.assertNotIn('rebuild_02', res_resume['executed_steps_this_call'])
            self.assertIn('regenerate_residual_inputs', res_resume['executed_steps_this_call'])
            self.assertIn('rebuild_anchors', res_resume['executed_steps_this_call'])
            edit_sha_1 = res_resume['edit_sha256']
            dec_sha_1 = res_resume['decisions_sha256']

            # (b) Repeated re-run MUST be 100% idempotent (zero re-executed steps, identical hashes)!
            res_idem = recut_reconcile(course, run, include_downstream=False)
            self.assertEqual(res_idem['executed_steps_this_call'], [])
            self.assertEqual(res_idem['edit_sha256'], edit_sha_1)
            self.assertEqual(res_idem['decisions_sha256'], dec_sha_1)

            # (d1) Oscillation stop: reverting from rev 1 back to rev 0 deleted_ranges -> RecutEscalationError!
            with self.assertRaises(RecutEscalationError) as osc_ctx:
                commit_boundary_revision(run, app0, reason='oscillate back to rev0')
            esc_doc = json.loads(osc_ctx.exception.escalation_path.read_text())
            self.assertEqual(esc_doc['reason'], 'recut_oscillation_detected')

            # (d2) Max rounds stop: rev 2 succeeds, attempting rev 3 (> max_rounds=2) -> RecutEscalationError!
            app2 = json.loads(json.dumps(app1))
            app2['cuts'][0]['source_frames'][0] = new_start - 1
            c2 = commit_boundary_revision(run, app2, reason='rev2')
            self.assertEqual(c2['revision'], 2)
            app3 = json.loads(json.dumps(app2))
            app3['cuts'][0]['source_frames'][0] = new_start - 2
            with self.assertRaises(RecutEscalationError) as cap_ctx:
                commit_boundary_revision(run, app3, reason='rev3 exceeds cap')
            esc_cap = json.loads(cap_ctx.exception.escalation_path.read_text())
            self.assertEqual(esc_cap['reason'], 'max_residual_recut_rounds_exceeded')

    def test_w6_stage4_two_layer_visual_browsing_and_event_verification(self):
        """Stage 4 Layer-1 browsing computes coverage from disk PNGs; Layer-2 verifies subtitle/motion visual events."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'vis.mp4'
            # 10s @ 25fps = 250f: blue [0, 125), bright yellow slide [125, 250) -> intra-shot motion spike!
            _make_color_segments_mp4(vid, [(125, (20, 40, 220)), (125, (240, 220, 30))], fps=25)
            source = scene.probe(vid)
            srt = root / 'clip.srt'
            srt.write_text('1\n00:00:01,000 --> 00:00:08,000\n请大家看这张图上的展示\n', encoding='utf-8')
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'vis', 'course': 'vis', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
            })
            run = root / 'run'
            run.mkdir()
            write(run / 'scenes.json', {'shots': [{'start': 0, 'end': 250, 'class': 'lecturer'}]})
            edit_doc = {
                'baseline_fingerprint': 'fp1', 'frames': 250, 'deleted': [], 'joins': [],
                'retained': [[0, 250, 0, 1]], 'confirmed_interpretation_ranges': [], 'no_dub_gaps': [],
            }
            write(run / 'edit.json', edit_doc)
            (run / 'edited.srt').write_text(srt.read_text(encoding='utf-8'), encoding='utf-8')
            snap02 = {
                'fingerprint': 'fp02', 'timeline_id': '02', 'start': 0, 'end': 250,
                'settings': {'timelineFrameRate': '25'}, 'markers': {}, 'tracks': {'video': []},
            }
            write(run / '02.sdk.json', snap02)
            write(run / 'scope.json', {'turns': []})
            write(run / 'evidence/approved-boundaries.json', {'speaker_anchors': [], 'dialogue_transitions': []})

            bplan = build_browsing_scan(course, run, max_interval_s=3.0, frames_per_sheet=4)
            self.assertEqual(bplan['computed_uncovered_ranges'], [])
            self.assertGreaterEqual(bplan['sheet_count'], 1)
            self.assertGreaterEqual(len(bplan['motion_candidates']), 1)

            vplan = build_event_verification_plan(course, run, dense_frames=8)
            self.assertGreaterEqual(vplan['candidate_count'], 1)
            v_item = vplan['candidates'][0]
            self.assertTrue(Path(v_item['path']).is_file())

            # Write Layer-2 event obs + Layer-1 visual obs -> compile_anchors emits verified `display` anchor!
            vobs_p = run / 'evidence/anchors/obs-vevt-000.json'
            write(vobs_p, {
                'media_files': [{'path': v_item['path'], 'sha256': v_item['sha256']}],
                'result': {'event_candidate_id': v_item['event_candidate_id'], 'frame': 125, 'kind': 'display'},
            })
            write(run / 'evidence/anchors/obs-anchors-visual.json', {
                'media_files': bplan['media_files'],
                'result': {
                    'event_anchors': [{
                        'frame': 125, 'kind': 'display', 'name': '图示展示开始',
                        'reason': 'Layer-2 逐帧密图确认第 125 帧起展示示意图',
                        'verify_obs_path': str(vobs_p),
                    }],
                },
            })
            anc = compile_anchors(course, run)
            self.assertTrue(anc['display_and_specific_gestures'])
            self.assertEqual(anc['anchors'], 1)
            bundle = json.loads((run / 'reviews/anchors.json').read_text())
            self.assertEqual(bundle['anchors'][0]['kind'], 'display')
            self.assertEqual(bundle['anchors'][0]['frame'], 125)

    def test_phase3_w2_caption_head_overhang_end_to_end_and_invariants(self):
        """Phase 3 W2 trims <=2s silent cue head cleanly, eliminates interpreter flash, and rejects DSP-only/over-2s."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'w2.mp4'
            # 24s @ 25fps = 600f: shots [0,200) lecturer, [200,400) interpreter, [400,600) lecturer
            # Audio: lecturer 0.2..7.8s (5..195), interp 8.2..14.8s (205..370), SILENCE 14.8..16.2s (370..405), lecturer 16.2..23.8s (405..595)
            # Cue 2 starts EARLY at 15.2s (frame 380) during dead silence before shot cut 400 and onset 405!
            # Without W2, cut_b was pulled back to 380 leaving a 20-frame dead-air interpreter flash [380,400)!
            # With W2, cut_b snaps cleanly to shot cut 400 and trims ONLY cue 2's 20-frame (0.8s <= 2s) silent head!
            subprocess.run(
                [
                    'ffmpeg', '-nostdin', '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=25:d=8',
                    '-f', 'lavfi', '-i', 'color=red:s=160x90:r=25:d=8',
                    '-f', 'lavfi', '-i', 'color=green:s=160x90:r=25:d=8',
                    '-f', 'lavfi', '-i', "aevalsrc='if(between(t,0.2,7.8),0.2*sin(2*PI*300*t),if(between(t,8.2,14.8),0.2*sin(2*PI*600*t),if(between(t,16.2,23.8),0.2*sin(2*PI*300*t),0)))':s=48000:c=stereo:d=24",
                    '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
                    '-map', '[v]', '-map', '3:a:0',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(vid),
                ],
                check=True, timeout=60,
            )
            source = scene.probe(vid)
            srt = root / 'clip.srt'
            srt.write_text(
                '1\n00:00:00,200 --> 00:00:07,800\n主讲第一句\n\n'
                '2\n00:00:15,200 --> 00:00:23,800\n主讲第二句正文不变\n',
                encoding='utf-8',
            )
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'w2', 'course': 'w2', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
                'source_languages': {
                    'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'f'},
                    'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'f'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'f'},
                },
            })
            run = root / 'run'
            run.mkdir()
            write(run / 'state.json', {'course_path': str(course)})
            write(run / 'scenes.json', {
                'course_sha256': sha(course), 'scan_sha256': 's',
                'shots': [
                    {'start': 0, 'end': 200, 'class': 'lecturer', 'evidence': 'l1'},
                    {'start': 200, 'end': 400, 'class': 'other', 'evidence': 'i1'},
                    {'start': 400, 'end': 600, 'class': 'lecturer', 'evidence': 'l2'},
                ],
            })
            headless_timeline.stage(Namespace(stage='resolve_01', course=course, run=run), run, json.loads(course.read_text()))
            snap01 = json.loads((run / '01.sdk.json').read_text())
            write(run / 'speech.json', {
                'course_sha256': sha(course), 'audio_binding': audio_binding(json.loads(course.read_text())),
                'source_frames': 600, 'sample_rate': 16000,
                'channels': {ch: {'samples': 24 * 16000, 'interval_samples': [[3200, 124800], [131200, 236800], [259200, 380800]]} for ch in ('mix', 'left', 'right')},
            })
            write(run / 'interpretation-candidates.json', candidate_index(course, run))
            pcm, rms, fps, tf = extract_pcm_and_rms(json.loads(course.read_text()), run)
            write(run / 'evidence/acoustics/silence-valleys.json', {'fps': fps, 'total_frames': tf, 'valleys': compute_silence_valleys(rms, fps)})
            write(run / 'evidence/decisions/same-course-voice-scores.json', {
                'course_sha256': sha(course), 'baseline_fingerprint': snap01['fingerprint'],
                'model': 'campplus-test', 'references': {'lecturer': [[10, 120]], 'interpreter': [[210, 260], [310, 355]]},
                'voice_matches': [
                    {'start': 125, 'end': 195, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                    {'start': 210, 'end': 300, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 300, 'end': 375, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 405, 'end': 590, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                ],
            })
            plan = plan_perception(course, run, core_seconds=8.0, pad_seconds=1.5)
            for w in plan['windows']:
                lo, hi = w['source_frames']
                segs = []
                for a, b, spk, ct, rep in [(0, 200, 'lecturer', 'speech', False), (200, 385, 'interpreter', 'repeat_interpretation', True), (385, 600, 'lecturer', 'speech', False)]:
                    sa, sb = max(lo, a), min(hi, b)
                    if sb > sa:
                        segs.append({
                            'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                            'speaker': spk, 'language': 'en' if rep else 'bo',
                            'content_type': ct, 'repeat_interpretation': rep, 'overlaps_with_retained': False, 'summary': ct,
                        })
                write(run / 'evidence/perception' / f'obs-{w["window_id"]}.json', {
                    'media_files': [{'path': w['wav_path'], 'sha256': w['wav_sha256']}, {'path': w['strip_path'], 'sha256': w['strip_sha256']}],
                    'result': {'window_id': w['window_id'], 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': segs, 'events': []},
                })
            for pt in plan.get('packaging_tasks') or []:
                if pt['task_id'] == 'intro':
                    continue
                write(run / 'evidence/perception' / f'obs-{pt["task_id"]}.json', {
                    'media_files': [{'path': pt['wav_path'], 'sha256': pt['wav_sha256']}, {'path': pt['strip_path'], 'sha256': pt['strip_sha256']}],
                    'result': {'decision': 'retain', 'audio_observed': True, 'frame_accurate_observed': True, 'summary': 'interp'},
                })

            app = adjudicate(course, run)
            self.assertEqual(len(app['cuts']), 1)
            # W2 snaps cut_b cleanly to shot cut 400 (eliminating the 20f interpreter flash [380,400)!)
            self.assertEqual(app['cuts'][0]['source_frames'][1], 400)

            compile_decisions(course, run)
            dec_doc = json.loads((run / 'reviews/decisions.json').read_text())
            del_turn = next(t for t in dec_doc['turns'] if t['action'] == 'delete')
            self.assertIn('caption_head_overhang_ref', del_turn)

            # Native RC18 compilation + resolve_revision.validate MUST pass on Attempt 1!
            old_env = os.environ.get('LV_ROUGH_OFFLINE_FIXTURE')
            os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = '1'
            try:
                native_compile_decisions(course, run, no_interpretation=False, require_languages=True)
            finally:
                if old_env is None:
                    os.environ.pop('LV_ROUGH_OFFLINE_FIXTURE', None)
                else:
                    os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = old_env

            edit = json.loads((run / 'edit.json').read_text())
            self.assertEqual(edit['caption_head_overhangs'], ['2'])
            # Zero frames of interpreter shot [200, 400) survive in retained!
            self.assertEqual(len(edit['retained']), 2)
            self.assertEqual(edit['retained'][0][0], 0)
            self.assertLessEqual(edit['retained'][0][1], 200)
            self.assertEqual(edit['retained'][1][:2], [400, 600])
            edited_srt = (run / 'edited.srt').read_text(encoding='utf-8')
            self.assertIn('主讲第二句正文不变', edited_srt)

            # Negative invariants on verified_caption_head_overhang:
            # 1) Removing obs_claim (pure DSP blind-sign) MUST fail!
            href = del_turn['caption_head_overhang_ref']
            hpath = Path(dec_doc['evidence_files'][href]['path'])
            hdata = json.loads(hpath.read_text())
            hdata.pop('obs_claim', None)
            hpath.write_text(json.dumps(hdata), encoding='utf-8')
            dec_doc['evidence_files'][href]['sha256'] = sha(hpath)
            with self.assertRaises(ValueError):
                verified_caption_head_overhang(del_turn, dec_doc, [{'id': '2', 'start': 380, 'end': 595}], rate=25)

            # 2) Exceeding 2s trim (e.g. cue start 340 -> cut_b 400 = 60f > 50f at 25fps) MUST fail!
            obs_ok_p = root / 'dummy_obs.json'
            write(obs_ok_p, {'ok': True})
            hdata['obs_claim'] = build_obs_claim(
                conclusion_kind='overhang_alignment', subject_id='test', interval=[200, 400],
                coordinate_axis='01_source', version_binding={'baseline_fingerprint': snap01['fingerprint']},
                obs_path=obs_ok_p, matched_record={'ok': True},
            )
            hdata['cues'][0]['baseline_range'] = [340, 595]
            hpath.write_text(json.dumps(hdata), encoding='utf-8')
            dec_doc['evidence_files'][href]['sha256'] = sha(hpath)
            with self.assertRaises(ValueError):
                verified_caption_head_overhang(del_turn, dec_doc, [{'id': '2', 'start': 340, 'end': 595}], rate=25)

    def test_phase4_performance_report_five_buckets(self):
        """performance_report exports all 5 empirical timing buckets (取证/排队/模型处理/重试/复编译)."""
        with TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            run.mkdir()
            course = Path(tmp) / 'course.json'
            write(course, {'source': {'rate': '50', 'frames': 10000}})
            write(run / 'state.json', {
                'status': 'delivered', 'course_path': str(course), 'received_at_epoch': 100.0,
                'invocations': [{'trace_id': 'i1', 'status': 'delivered', 'start_epoch': 100.0, 'end_epoch': 160.0, 'machine_wall_seconds': 60.0}],
                'stages': {
                    'scene_scan': {'status': 'done', 'attempts': [{'status': 'done', 'seconds': 18.5, 'executor_queue_seconds': 1.2, 'retry_wait_seconds': 0.5}]},
                    'decisions': {'status': 'done', 'attempts': [{'status': 'done', 'seconds': 4.0}]},
                },
            })
            res = performance_report.generate(run)
            perf = json.loads(Path(res['json']).read_text(encoding='utf-8'))
            fb = perf['five_bucket_breakdown']
            self.assertAlmostEqual(fb['evidence_extraction_seconds'], 18.5, places=2)
            self.assertAlmostEqual(fb['recompile_seconds'], 4.0, places=2)
            self.assertGreaterEqual(fb['queue_wait_seconds'], 1.2)
            self.assertGreaterEqual(fb['retry_rework_seconds'], 0.5)
            html_txt = Path(res['report']).read_text(encoding='utf-8')
            self.assertIn('五分项实测耗时拆解', html_txt)

    def test_adjacent_interpretation_pause_and_zero_gap_seam_no_onset_deadlock(self):
        """Interpreter pauses <=4s without retained content merge cleanly; zero-gap touching cuts never demand onset at internal seams; protected events still block merging."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'adj.mp4'
            # 24s @ 25fps = 600f:
            # 0.2..5.8s lecturer (5..145)
            # 6.2..8.8s interp1 (155..220), 8.8..11.2s silent interp pause (2.4s > 1s!), 11.2..15.8s interp2 (280..395)
            # 16.2..23.8s lecturer (405..595)
            subprocess.run(
                [
                    'ffmpeg', '-nostdin', '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=25:d=6',
                    '-f', 'lavfi', '-i', 'color=red:s=160x90:r=25:d=8',
                    '-f', 'lavfi', '-i', 'color=black:s=160x90:r=25:d=2',
                    '-f', 'lavfi', '-i', 'color=green:s=160x90:r=25:d=8',
                    '-f', 'lavfi', '-i', (
                        "aevalsrc='if(between(t,0.2,5.8),0.2*sin(2*PI*300*t),"
                        "if(between(t,6.2,8.8),0.2*sin(2*PI*600*t),"
                        "if(between(t,11.2,13.8),0.2*sin(2*PI*600*t),"
                        "if(between(t,16.2,23.8),0.2*sin(2*PI*300*t),0))))':s=48000:c=stereo:d=24"
                    ),
                    '-filter_complex', '[0:v][1:v][2:v][3:v]concat=n=4:v=1:a=0[v]',
                    '-map', '[v]', '-map', '4:a:0',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(vid),
                ],
                check=True, timeout=60,
            )
            source = scene.probe(vid)
            srt = root / 'clip.srt'
            srt.write_text(
                '1\n00:00:00,200 --> 00:00:05,800\n主讲第一句\n\n'
                '2\n00:00:16,200 --> 00:00:23,800\n主讲第二句\n',
                encoding='utf-8',
            )
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'adj', 'course': 'adj', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
                'source_languages': {
                    'lecturer': {'code': 'zh', 'confirmed': True, 'evidence': 'f'},
                    'interpreter': {'code': 'ja', 'confirmed': True, 'evidence': 'f'},
                    'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'f'},
                },
            })
            run = root / 'run'
            run.mkdir()
            write(run / 'state.json', {'course_path': str(course)})
            write(run / 'scenes.json', {
                'course_sha256': sha(course), 'scan_sha256': 's',
                'shots': [
                    {'start': 0, 'end': 150, 'class': 'lecturer', 'evidence': 'l1'},
                    {'start': 150, 'end': 350, 'class': 'lecturer', 'evidence': 'wide during interp'},
                    {'start': 350, 'end': 400, 'class': 'other', 'evidence': 'card'},
                    {'start': 400, 'end': 600, 'class': 'lecturer', 'evidence': 'l2'},
                ],
            })
            headless_timeline.stage(Namespace(stage='resolve_01', course=course, run=run), run, json.loads(course.read_text()))
            snap01 = json.loads((run / '01.sdk.json').read_text())
            write(run / 'speech.json', {
                'course_sha256': sha(course), 'audio_binding': audio_binding(json.loads(course.read_text())),
                'source_frames': 600, 'sample_rate': 16000,
                'channels': {ch: {'samples': 24 * 16000, 'interval_samples': [[3200, 92800], [99200, 140800], [179200, 220800], [259200, 380800]]} for ch in ('mix', 'left', 'right')},
            })
            write(run / 'interpretation-candidates.json', candidate_index(course, run))
            pcm, rms, fps, tf = extract_pcm_and_rms(json.loads(course.read_text()), run)
            write(run / 'evidence/acoustics/silence-valleys.json', {'fps': fps, 'total_frames': tf, 'valleys': compute_silence_valleys(rms, fps)})
            write(run / 'evidence/decisions/same-course-voice-scores.json', {
                'course_sha256': sha(course), 'baseline_fingerprint': snap01['fingerprint'],
                'model': 'campplus-test', 'references': {'lecturer': [[10, 120]], 'interpreter': [[155, 220], [280, 345]]},
                'voice_matches': [
                    {'start': 10, 'end': 145, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                    {'start': 155, 'end': 220, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 280, 'end': 345, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
                    {'start': 405, 'end': 590, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
                ],
            })
            plan = plan_perception(course, run, core_seconds=8.0, pad_seconds=1.5)

            def _write_obs(events_list=None, cut_card=False):
                events_list = events_list or []
                for w in plan['windows']:
                    lo, hi = w['source_frames']
                    segs = []
                    timeline_segs = [
                        (0, 150, 'lecturer', 'speech', False),
                        (150, 225, 'interpreter', 'repeat_interpretation', True),
                        (225, 275, 'interpreter', 'silence', False),
                        (275, 350, 'interpreter', 'repeat_interpretation', True),
                        (400, 600, 'lecturer', 'speech', False),
                    ]
                    for a, b, spk, ct, rep in timeline_segs:
                        sa, sb = max(lo, a), min(hi, b)
                        if sb > sa:
                            segs.append({
                                'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                                'speaker': spk, 'language': 'ja' if rep else ('none' if ct == 'silence' else 'zh'),
                                'content_type': ct, 'repeat_interpretation': rep, 'overlaps_with_retained': False, 'summary': ct,
                            })
                    wevs = []
                    for ea, eb, ek in events_list:
                        sa, sb = max(lo, ea), min(hi, eb)
                        if sb > sa:
                            wevs.append({
                                'start_s': round((sa - lo) / fps, 3), 'end_s': round((sb - lo) / fps, 3),
                                'kind': ek, 'speaker': 'lecturer', 'summary': ek,
                            })
                    write(run / 'evidence/perception' / f'obs-{w["window_id"]}.json', {
                        'media_files': [{'path': w['wav_path'], 'sha256': w['wav_sha256']}, {'path': w['strip_path'], 'sha256': w['strip_sha256']}],
                        'result': {'window_id': w['window_id'], 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': segs, 'events': wevs},
                    })
                for pt in plan.get('packaging_tasks') or []:
                    if pt['task_id'] == 'intro':
                        continue
                    is_card_shot = (pt.get('candidate_range') == [350, 400])
                    if cut_card and is_card_shot:
                        res = {
                            'decision': 'chapter_card', 'cut_start_frame': 350, 'cut_end_frame': 400,
                            'audio_observed': True, 'frame_accurate_observed': True, 'summary': 'mid chapter card',
                        }
                    else:
                        res = {'decision': 'retain', 'audio_observed': True, 'frame_accurate_observed': True, 'summary': 'normal'}
                    write(run / 'evidence/perception' / f'obs-{pt["task_id"]}.json', {
                        'media_files': [{'path': pt['wav_path'], 'sha256': pt['wav_sha256']}, {'path': pt['strip_path'], 'sha256': pt['strip_sha256']}],
                        'result': res,
                    })

            # Case A + B: 2.0s silent interpreter pause merges cleanly AND touching [150,350) + chapter_card [350,400)
            # MUST NOT emit onset_unresolved or onsets at internal zero-gap seam 350!
            _write_obs(events_list=[], cut_card=True)
            app = adjudicate(course, run)
            rep_cuts = [c for c in app['cuts'] if c['purpose'] == 'repeat_interpretation']
            card_cuts = [c for c in app['cuts'] if c['purpose'] == 'chapter_card']
            self.assertEqual(len(rep_cuts), 1, f'Expected 2s interpreter pause to merge into 1 cut, got {rep_cuts}')
            self.assertEqual(len(card_cuts), 1)
            self.assertEqual(rep_cuts[0]['source_frames'][1], 350)
            self.assertEqual(card_cuts[0]['source_frames'], [350, 400])
            onset_pending_frames = [
                p.get('boundary_frame') for p in (app.get('pending_reviews') or [])
                if p.get('kind') == 'onset_unresolved'
            ]
            self.assertNotIn(350, onset_pending_frames, 'Internal zero-gap seam 350 must never demand onset proof')
            self.assertNotIn('350', app.get('onsets') or {}, 'Internal zero-gap seam 350 must not register onset')
            # Outer resumed-speech boundary after 400 IS verified!
            self.assertTrue(any(int(k) >= 400 and v.get('onset_verified') for k, v in (app.get('onsets') or {}).items()))

            # Case C: Protected event inside the 2.0s gap MUST block merging!
            _write_obs(events_list=[(235, 265, 'laughter')], cut_card=False)
            app_prot = adjudicate(course, run)
            rep_cuts_prot = [c for c in app_prot['cuts'] if c['purpose'] == 'repeat_interpretation']
            self.assertEqual(len(rep_cuts_prot), 2, f'Protected laughter inside gap must block merge, got {rep_cuts_prot}')

    def test_multimodal_provider_thinking_config_and_content_cache(self):
        """multimodal_provider sends thinkingConfig (default thinkingBudget=0), separates thoughts_tokens, and caches strictly by version+media SHA256."""
        from unittest import mock
        import multimodal_provider as mp

        cfg = mp.load_provider_config({'backend': 'api', 'provider': 'gemini', 'model': 'gemini-3.8-flash'})
        self.assertEqual(cfg['thinking_budget'], 0)
        self.assertIsNone(cfg['thinking_level'])

        captured_bodies = []

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({
                    'candidates': [{'content': {'parts': [{'text': '{"ok": true}'}]}}],
                    'usageMetadata': {'promptTokenCount': 120, 'candidatesTokenCount': 18, 'thoughtsTokenCount': 0, 'totalTokenCount': 138},
                }).encode('utf-8')

        class _FakeOpener:
            def open(self, req, timeout=120):
                captured_bodies.append(json.loads(req.data.decode('utf-8')))
                return _FakeResp()

        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {'GEMINI_API_KEY': 'AIzaTESTKEY1234567890'}):
            root = Path(tmp)
            wav = root / 'a.wav'
            wav.write_bytes(b'RIFF0000WAVEfake')
            out = root / 'obs-a.json'
            with mock.patch.object(mp, '_make_opener', return_value=_FakeOpener()):
                # 1st run -> fresh API call with thinkingBudget=0
                res1 = mp.run_api_batch([{
                    'task_id': 't1', 'version_key': 'v1', 'prompt': 'test', 'media_paths': [str(wav)], 'output_path': str(out),
                }], cfg, max_workers=4)
                self.assertEqual(len(captured_bodies), 1)
                self.assertEqual(captured_bodies[0]['generationConfig']['thinkingConfig'], {'thinkingBudget': 0})
                self.assertFalse(res1[0]['cache_hit'])
                self.assertEqual(res1[0]['usage']['candidate_tokens'], 18)
                self.assertEqual(res1[0]['usage']['thoughts_tokens'], 0)

                # 2nd run identical media & version -> cache hit (0 API calls!)
                res2 = mp.run_api_batch([{
                    'task_id': 't1', 'version_key': 'v1', 'prompt': 'test', 'media_paths': [str(wav)], 'output_path': str(out),
                }], cfg, max_workers=4)
                self.assertEqual(len(captured_bodies), 1)
                self.assertTrue(res2[0]['cache_hit'])

                # 3rd run new version_key -> MUST miss cache and call API freshly!
                res3 = mp.run_api_batch([{
                    'task_id': 't1', 'version_key': 'v2', 'prompt': 'test', 'media_paths': [str(wav)], 'output_path': str(out),
                }], cfg, max_workers=4)
                self.assertEqual(len(captured_bodies), 2)
                self.assertFalse(res3[0]['cache_hit'])


if __name__ == '__main__':
    unittest.main()
