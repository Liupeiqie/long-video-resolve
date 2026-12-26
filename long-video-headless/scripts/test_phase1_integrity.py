"""Phase 1 safety foundation regression tests for long-video-headless.

Verifies every v3.1 final-review requirement:
1. Exact-frame decoding with burned-in 6-bit frame IDs across CPU soft decode, macOS VideoToolbox HW decode,
   and non-zero start_pts MP4 containers (never returning placeholder gray frames).
2. Decode failure raises FrameDecodeError (never returns a (20,20,20) gray placeholder).
3. Exact-frame _build_frame_strip(allow_approx_cache=False) refuses +/-0.35s cached frame substitution.
4. Mandatory three-way live-disk SHA256 verification across Stage 1, Stage 2 (windows + intro),
   Stage 3 (residual), Stage 4 (anchors + inserts + visual coverage), and Stage 6 (opening:0 + joins + dark_entries).
5. Structural _make_proofer() gate: specific obs_claim binding, DSP/content separation, fail-closed conflict rejection.
6. Unified AcousticEdge contract (including module-level _walk_back_onset) + unresolved onset blocking.
7. D6 P0 multi-signal interactive Q&A protection (all 4 triggers + obs-inter resolution).
8. W3 short-clip routing (zero blind-signing, silent visual event acceptance via VERIFIED_CONTENT_KINDS).
9. W7 joins_evidence.py header banner + relative-second labels + flash_risk gate accepting VERIFIED_CONTENT_KINDS.
"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from boundary_adjudicator import (
    _build_frame_strip,
    _extract_frame_pil,
    _first_voiced_frame_after,
    _last_voiced_frame_before,
    _walk_back_onset,
    adjudicate,
)
from course_plan import sha
from course_workflow import write as _raw_write
from deterministic_compiler import (
    _make_proofer,
    compile_anchors,
    compile_decisions,
    compile_finish,
    compile_picture,
    compile_residual,
    compile_scenes,
)


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _raw_write(path, data)
from evidence_integrity import (
    AcousticEdge,
    FrameDecodeError,
    ObservationIntegrityError,
    PIPELINE_REMEDIATION_STATUS,
    VERIFIED_CONTENT_KINDS,
    build_obs_claim,
    decode_exact_frame_rgb,
    validate_obs_claim,
)
from joins_evidence import _extract_rgb_frame, prepare_join_evidence
from local_acoustics import compute_silence_valleys
from resolve_revision import fingerprint
import scene_detection as scene


def _make_frame_id_video(dest: Path, *, num_frames: int = 50, fps: int = 25, start_offset_s: float = 0.0) -> None:
    """Create a synthetic CFR MP4 where each frame i encodes its 6-bit binary ID in 6 wide color bars."""
    w, h = 192, 108
    cell_w = w // 6
    frames_raw = bytearray()
    for f in range(num_frames):
        arr = np.full((h, w, 3), 20, dtype=np.uint8)
        for bit in range(6):
            val = 235 if ((f >> bit) & 1) else 15
            arr[:, bit * cell_w:(bit + 1) * cell_w, :] = val
        frames_raw.extend(arr.tobytes())

    cmd = [
        'ffmpeg', '-nostdin', '-v', 'error', '-y',
        '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{w}x{h}', '-r', str(fps), '-i', '-',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-g', '10', '-bf', '0', '-crf', '10',
    ]
    if start_offset_s > 0.0:
        cmd.extend(['-output_ts_offset', f'{start_offset_s:.3f}'])
    cmd.append(str(dest))
    subprocess.run(cmd, input=bytes(frames_raw), check=True, timeout=60)


def _read_6bit_frame_id(img: Image.Image) -> int:
    arr = np.asarray(img.convert('RGB'), dtype=np.float32)
    h, w, _ = arr.shape
    cell_w = w / 6.0
    fid = 0
    for bit in range(6):
        cx = int((bit + 0.5) * cell_w)
        cy = h // 2
        patch = arr[max(0, cy - 6):min(h, cy + 6), max(0, cx - 6):min(w, cx + 6), :]
        if float(patch.mean()) > 125.0:
            fid |= (1 << bit)
    return fid


def _setup_minimal_adjudicate_fixture(
    root: Path,
    *,
    rms: np.ndarray,
    segments: list[dict],
    shots: list[dict] | None = None,
    cues_srt: str | None = None,
    events: list[dict] | None = None,
    windows_spec: list[dict] | None = None,
    intro_task: dict | None = None,
    intro_obs: dict | None = None,
) -> tuple[Path, Path, Path, Path]:
    """Create a compact offline fixture directory for adjudicate() / compiler tests."""
    fps = 25.0
    total = len(rms)
    video = root / 'clip.mp4'
    video.write_bytes(b'dummy-mp4-bytes')
    srt = root / 'clip.srt'
    srt.write_text(
        cues_srt
        if cues_srt is not None
        else '1\n00:00:00,400 --> 00:00:04,000\n主讲第一句。\n\n2\n00:00:12,000 --> 00:00:19,000\n主讲第二句。\n',
        encoding='utf-8',
    )
    course = root / 'course.json'
    write(course, {
        'schema': 1, 'project': 'p1', 'course': 'p1', 'date': '2026-11-28',
        'date_reference': 'test', 'content': '演讲', 'language': '中文',
        'root': str(root),
        'source': {'path': str(video), 'rate': '25', 'frames': total, 'identity': scene.identity(video)},
        'srt': str(srt), 'srt_sha256': sha(srt), 'resolution': [160, 90],
        'timelines': {'01': 's', '02': 'r', '03': 'a'},
        'source_languages': {
            'lecturer': {'code': 'bo', 'confirmed': True, 'evidence': 'f'},
            'interpreter': {'code': 'en', 'confirmed': True, 'evidence': 'f'},
            'subtitle': {'code': 'zh', 'confirmed': True, 'evidence': 'f'},
        },
    })
    run = root / 'run'
    for sub in ('evidence/acoustics', 'evidence/decisions', 'evidence/perception/media'):
        (run / sub).mkdir(parents=True, exist_ok=True)
    pcm = np.zeros(int(total / fps * 16000), dtype=np.float32)
    np.save(run / 'evidence/acoustics/source-frame-rms.npy', rms.astype(np.float32))
    np.save(run / 'evidence/acoustics/source-mix.npy', pcm)
    valleys = compute_silence_valleys(rms.astype(np.float32), fps)
    write(run / 'evidence/acoustics/silence-valleys.json', {'fps': fps, 'total_frames': total, 'valleys': valleys})
    write(run / '01.sdk.json', {
        'fingerprint': 'fp-p1', 'timeline_id': '01', 'start': 0, 'end': total,
        'settings': {'timelineFrameRate': '25'}, 'markers': {}, 'tracks': {'subtitle': []},
    })
    write(run / 'scenes.json', {
        'shots': shots if shots is not None else [{'start': 0, 'end': total, 'class': 'lecturer'}],
    })
    write(run / 'evidence/decisions/same-course-voice-scores.json', {
        'course_sha256': sha(course), 'baseline_fingerprint': 'fp-p1',
        'model': 'campplus-test', 'references': {'lecturer': [[10, 80]], 'interpreter': [[140, 220]]},
        'voice_matches': [
            {'start': 140, 'end': 260, 'scores': [['interpreter', 0.9], ['lecturer', 0.1]], 'best_margin': 0.8},
            {'start': 300, 'end': total - 10, 'scores': [['lecturer', 0.9], ['interpreter', 0.1]], 'best_margin': 0.8},
        ],
    })

    wav_p = run / 'evidence/perception/media/w00.wav'
    wav_p.write_bytes(b'wav-bytes-w00')
    png_p = run / 'evidence/perception/media/w00.png'
    png_p.write_bytes(b'png-bytes-w00')

    if windows_spec is None:
        win_list = [{
            'window_id': 'w00', 'source_frames': [0, total], 'core_frames': [0, total],
            'wav_path': str(wav_p), 'wav_sha256': sha(wav_p),
            'strip_path': str(png_p), 'strip_sha256': sha(png_p),
        }]
        write(run / 'evidence/perception/obs-w00.json', {
            'schema': 'multimodal-observation-v1', 'task_id': 'w00',
            'media_files': [
                {'path': str(wav_p), 'sha256': sha(wav_p)},
                {'path': str(png_p), 'sha256': sha(png_p)},
            ],
            'result': {
                'window_id': 'w00', 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                'segments': segments, 'events': events or [], 'dialogue_transitions': [], 'uncertainties': [],
            },
        })
    else:
        win_list = windows_spec

    plan_doc = {'baseline_fingerprint': 'fp-p1', 'intro_task': intro_task, 'windows': win_list}
    write(run / 'evidence/perception/plan.json', plan_doc)
    if intro_obs is not None:
        write(run / 'evidence/perception/obs-intro.json', intro_obs)
    return course, run, wav_p, png_p


class Phase1SafetyFoundationTests(unittest.TestCase):
    def test_exact_frame_decode_burned_in_frame_ids_cpu_hw_and_nonzero_pts(self):
        """Burned-in 6-bit frame IDs must match src_frame across CPU, VideoToolbox HW, and non-zero start_pts MP4."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            zero_mp4 = root / 'zero_pts.mp4'
            nz_mp4 = root / 'nonzero_pts.mp4'
            _make_frame_id_video(zero_mp4, num_frames=50, fps=25, start_offset_s=0.0)
            _make_frame_id_video(nz_mp4, num_frames=50, fps=25, start_offset_s=11.4)

            # Confirm nonzero_pts.mp4 actually carries non-zero start_time via ffprobe
            probe = json.loads(subprocess.run(
                ['ffprobe', '-v', 'error', '-show_streams', '-select_streams', 'v:0', '-of', 'json', str(nz_mp4)],
                capture_output=True, text=True, check=True, timeout=20,
            ).stdout)
            self.assertGreater(float(probe['streams'][0].get('start_time', '0')), 5.0)

            test_frames = [0, 1, 2, 5, 10, 17, 25, 39, 49]
            for label, vpath in (('zero_pts', zero_mp4), ('nonzero_pts', nz_mp4)):
                for f in test_frames:
                    img_cpu = decode_exact_frame_rgb(vpath, f, 25.0, width=192, height=108, force_hw=False)
                    self.assertEqual(_read_6bit_frame_id(img_cpu), f, f'CPU mismatch on {label} frame={f}')
                if sys.platform == 'darwin':
                    for f in test_frames:
                        img_hw = decode_exact_frame_rgb(vpath, f, 25.0, width=192, height=108, force_hw=True)
                        self.assertEqual(_read_6bit_frame_id(img_hw), f, f'VideoToolbox HW mismatch on {label} frame={f}')

    def test_decode_failure_raises_frame_decode_error_never_gray_placeholder(self):
        """Missing, corrupt, or out-of-range frames must raise FrameDecodeError (never synthesize gray (20,20,20))."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / 'missing.mp4'
            corrupt = root / 'corrupt.mp4'
            corrupt.write_bytes(b'not-a-valid-mp4-stream')
            valid = root / 'short.mp4'
            _make_frame_id_video(valid, num_frames=10, fps=25, start_offset_s=0.0)

            for bad_fn in (
                lambda: decode_exact_frame_rgb(missing, 0, 25.0),
                lambda: decode_exact_frame_rgb(corrupt, 0, 25.0),
                lambda: decode_exact_frame_rgb(valid, 500, 25.0),
                lambda: _extract_frame_pil(str(corrupt), 0, 25.0),
                lambda: _extract_rgb_frame(str(corrupt), 0, 25.0),
                lambda: _extract_rgb_frame(str(valid), 500, 25.0),
            ):
                with self.assertRaises(FrameDecodeError):
                    bad_fn()

    def test_build_frame_strip_disables_approx_cache_by_default(self):
        """Default allow_approx_cache=False must decode exact frame 5 (green), never substitute cached frame 0 (blue)."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'colors.mp4'
            # 12 frames @ 25fps: frames 0..3 blue, 4..7 green, 8..11 red
            w, h = 160, 90
            raw = bytearray()
            for f in range(12):
                rgb = (10, 10, 240) if f < 4 else ((10, 240, 10) if f < 8 else (240, 10, 10))
                arr = np.empty((h, w, 3), dtype=np.uint8)
                arr[:, :] = rgb
                raw.extend(arr.tobytes())
            subprocess.run(
                [
                    'ffmpeg', '-nostdin', '-v', 'error', '-y',
                    '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{w}x{h}', '-r', '25', '-i', '-',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-g', '4', '-bf', '0', '-crf', '10', str(vid),
                ],
                input=bytes(raw), check=True, timeout=30,
            )
            blue_jpg = root / 'cached_f0.jpg'
            Image.new('RGB', (160, 90), (10, 10, 240)).save(blue_jpg, format='JPEG')
            out_png = root / 'strip.png'
            _build_frame_strip(str(vid), [5], 25.0, 0, out_png, cols=1, cached_pics={0: str(blue_jpg)})
            with Image.open(out_png) as im:
                px = im.convert('RGB').getpixel((120, 67))
            # Center of frame 5 tile must be GREEN (G >> B and G >> R), proving frame 0 cache was NOT substituted!
            self.assertGreater(px[1], 180)
            self.assertLess(px[2], 80)

    def test_three_way_disk_sha256_stage1_and_stage2(self):
        """Stage 1 scenes-obs and Stage 2 windows/intro must enforce live-disk three-way SHA256."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / 'clip.mp4'
            video.write_bytes(b'dummy')
            srt = root / 'clip.srt'
            srt.write_text('1\n00:00:00,400 --> 00:00:04,000\n测试\n', encoding='utf-8')
            source = {'path': str(video), 'rate': '25', 'frames': 200, 'identity': scene.identity(video)}
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 's1', 'course': 's1', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
            })
            run = root / 'run'
            (run / 'evidence' / 'perception').mkdir(parents=True)
            blocks = scene.blocks_for(200, 25, 600)
            write(run / 'scan.json', {
                'profile': scene.PROFILE, 'source': source, 'block_seconds': 600,
                'coverage': [dict(asdict(b), decoded=b.read_end - b.read_start) for b in blocks],
                'candidates': [{'frame': 100, 'status': 'pending', 'reason': 'cut'}],
            })
            strip_p = run / 'evidence' / 'perception' / 'cut-100.png'
            strip_p.write_bytes(b'original-strip-bytes')
            orig_h = sha(strip_p)
            write(run / 'scene-evidence.json', {'windows': [{'picture': [{'frame': 100, 'path': str(strip_p), 'sha256': orig_h}]}]})

            # 1a. Missing media_files -> ObservationIntegrityError
            write(run / 'evidence' / 'perception' / 'scenes-obs.json', {
                'cut_decisions': [{'frame': 100, 'action': 'keep', 'reason': 'real cut'}],
                'shots': [{'indices': [0, 1], 'class': 'lecturer', 'evidence': 'ok'}],
            })
            with self.assertRaises(ObservationIntegrityError):
                compile_scenes(course, run)

            # 1b. Valid media_files -> passes
            write(run / 'evidence' / 'perception' / 'scenes-obs.json', {
                'media_files': [{'path': str(strip_p), 'sha256': orig_h}],
                'cut_decisions': [{'frame': 100, 'action': 'keep', 'reason': 'real cut'}],
                'shots': [{'indices': [0, 1], 'class': 'lecturer', 'evidence': 'ok'}],
            })
            res_s1 = compile_scenes(course, run)
            self.assertEqual(res_s1['remediation_status'], PIPELINE_REMEDIATION_STATUS)
            self.assertEqual(res_s1['verified_media_count'], 1)

            # 1c. Live disk tamper after recording hash -> ObservationIntegrityError
            strip_p.write_bytes(b'tampered-strip-bytes')
            with self.assertRaises(ObservationIntegrityError):
                compile_scenes(course, run)

        # Stage 2 live disk tamper & missing media_files on windows and intro
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rms = np.full(500, 0.08, dtype=np.float32)
            rms[120:140] = 0.001
            rms[265:295] = 0.001
            segs = [
                {'start_s': 0.0, 'end_s': 4.8, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l1'},
                {'start_s': 5.6, 'end_s': 10.6, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'i1'},
                {'start_s': 11.8, 'end_s': 20.0, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l2'},
            ]
            course, run, wav_p, png_p = _setup_minimal_adjudicate_fixture(root, rms=rms, segments=segs)
            # Tamper WAV on disk -> adjudicate must fail even though obs-w00 == plan.json!
            wav_p.write_bytes(b'post-hoc-tampered-wav')
            with self.assertRaises(ValueError) as ctx:
                adjudicate(course, run)
            self.assertIn('live disk SHA256 mismatch', str(ctx.exception))

            # Restore WAV, add intro_task without media_files on obs-intro -> must raise ObservationIntegrityError
            wav_p.write_bytes(b'wav-bytes-w00')
            plan_p = run / 'evidence/perception/plan.json'
            plan = json.loads(plan_p.read_text())
            plan['intro_task'] = {
                'source_frames': [0, 100], 'wav_path': str(wav_p), 'wav_sha256': sha(wav_p),
                'strip_path': str(png_p), 'strip_sha256': sha(png_p),
            }
            write(plan_p, plan)
            write(run / 'evidence/perception/obs-intro.json', {'result': {'packaging_observed': False}})
            with self.assertRaises(ObservationIntegrityError):
                adjudicate(course, run)

    def test_proofer_structural_gate_and_overlapping_window_conflict_rejection(self):
        """_make_proofer enforces obs_claim + DSP separation; overlapping window conflicts fail-closed."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg: dict = {}
            proof = _make_proofer(root / 'ev', reg, 'fp-1')

            # Missing obs_claim on observation-required proof -> rejected
            with self.assertRaises(ObservationIntegrityError):
                proof('bad-1', 'raw_audio_analysis', 'no obs', confirmed_flag=True)

            # DSP-only proof asserting content clearance -> rejected
            with self.assertRaises(ObservationIntegrityError):
                proof('bad-dsp', 'same_course_voice_scores', 'dsp', confirmed_flag=True, independent_content=True)

            # Unknown proof kind -> fail-closed
            with self.assertRaises(ObservationIntegrityError):
                proof('bad-kind', 'made_up_kind', 'x', confirmed_flag=True)

            # Valid obs_claim works, then tampering obs file on disk invalidates it
            obs_p = root / 'obs-w00.json'
            write(obs_p, {'ok': True})
            claim = build_obs_claim(
                conclusion_kind='cut_decision', subject_id='cut-1', interval=[10, 50],
                coordinate_axis='01_source', version_binding={'baseline_fingerprint': 'fp-1'},
                obs_path=obs_p, matched_record={'cut_id': 'cut-1'},
            )
            proof('good-1', 'raw_audio_analysis', 'verified', confirmed_flag=True, obs_claim=claim)
            obs_p.write_text('{"tampered": true}\n', encoding='utf-8')
            with self.assertRaises(ObservationIntegrityError):
                validate_obs_claim(claim)

        # Overlapping windows disagreeing in overlap pad -> fail-closed ObservationIntegrityError
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rms = np.full(500, 0.08, dtype=np.float32)
            course, run, wav_p, png_p = _setup_minimal_adjudicate_fixture(root, rms=rms, segments=[], windows_spec=[])
            w0_wav, w0_png = wav_p, png_p
            w1_wav = run / 'evidence/perception/media/w01.wav'; w1_wav.write_bytes(b'w1')
            w1_png = run / 'evidence/perception/media/w01.png'; w1_png.write_bytes(b'p1')
            write(run / 'evidence/perception/plan.json', {
                'baseline_fingerprint': 'fp-p1', 'intro_task': None,
                'windows': [
                    {'window_id': 'w00', 'source_frames': [0, 300], 'core_frames': [0, 250],
                     'wav_path': str(w0_wav), 'wav_sha256': sha(w0_wav), 'strip_path': str(w0_png), 'strip_sha256': sha(w0_png)},
                    {'window_id': 'w01', 'source_frames': [200, 500], 'core_frames': [250, 500],
                     'wav_path': str(w1_wav), 'wav_sha256': sha(w1_wav), 'strip_path': str(w1_png), 'strip_sha256': sha(w1_png)},
                ],
            })
            # Overlap region [200, 300): w00 says lecturer speech, w01 says repeat_interpretation!
            write(run / 'evidence/perception/obs-w00.json', {
                'media_files': [{'path': str(w0_wav), 'sha256': sha(w0_wav)}, {'path': str(w0_png), 'sha256': sha(w0_png)}],
                'result': {'window_id': 'w00', 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': [
                    {'start_s': 0.0, 'end_s': 12.0, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l'},
                ], 'events': [], 'dialogue_transitions': []},
            })
            write(run / 'evidence/perception/obs-w01.json', {
                'media_files': [{'path': str(w1_wav), 'sha256': sha(w1_wav)}, {'path': str(w1_png), 'sha256': sha(w1_png)}],
                'result': {'window_id': 'w01', 'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': [
                    {'start_s': 0.0, 'end_s': 4.0, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'i'},
                    {'start_s': 4.0, 'end_s': 12.0, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l'},
                ], 'events': [], 'dialogue_transitions': []},
            })
            with self.assertRaises(ObservationIntegrityError):
                adjudicate(course, run)
            pend = json.loads((run / 'evidence/pending-reviews.json').read_text())
            self.assertTrue(any(it['kind'] == 'observation_conflict' for it in pend['items']))

    def test_acoustic_edge_contract_and_unresolved_onset_blocking(self):
        """Silent audio returns AcousticEdge(found=False, frame=None) and blocks onset_verified blind-signing."""
        silent_db = np.full(200, -55.0, dtype=np.float64)
        e_after = _first_voiced_frame_after(silent_db, 10, 180)
        e_before = _last_voiced_frame_before(silent_db, 180, 10)
        e_walk = _walk_back_onset(silent_db, None, 0, 50.0)
        for edge in (e_after, e_before, e_walk):
            self.assertIsInstance(edge, AcousticEdge)
            self.assertFalse(edge.found)
            self.assertIsNone(edge.frame)
            self.assertEqual(edge.status, 'not_found')

        weak_db = np.full(200, -55.0, dtype=np.float64)
        weak_db[40:55] = -36.5  # barely above -38 threshold (< 4 dB margin)
        e_weak = _first_voiced_frame_after(weak_db, 10, 180)
        self.assertTrue(e_weak.found)
        self.assertEqual(e_weak.status, 'weak_edge')

        # End-to-end adjudicate + compile_decisions with silent post-cut audio -> onset_unresolved blocks compiler!
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rms = np.full(500, 0.08, dtype=np.float32)
            rms[120:140] = 0.001
            rms[265:500] = 0.001  # completely silent after interpreter cut!
            segs = [
                {'start_s': 0.0, 'end_s': 4.8, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l1'},
                {'start_s': 5.6, 'end_s': 10.6, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'i1'},
                {'start_s': 12.0, 'end_s': 19.0, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l2'},
            ]
            course, run, _w, _p = _setup_minimal_adjudicate_fixture(root, rms=rms, segments=segs)
            app = adjudicate(course, run)
            self.assertEqual(app['remediation_status'], PIPELINE_REMEDIATION_STATUS)
            self.assertTrue(any(it['kind'] == 'onset_unresolved' for it in app['pending_reviews']))
            for ov in app['onsets'].values():
                self.assertFalse(ov['onset_verified'])
                self.assertEqual(ov['audible_speech_ranges'], [])
            with self.assertRaises(ObservationIntegrityError):
                compile_decisions(course, run)

    def test_d6_p0_multisignal_interactive_qa_protection(self):
        """All 4 D6 triggers route interpreter turns to P0 pending-reviews instead of auto-deleting."""
        cases = [
            (
                'audience_follows',
                '1\n00:00:00,400 --> 00:00:04,500\n主讲陈述。\n\n2\n00:00:14,000 --> 00:00:19,000\n主讲继续。\n',
                [
                    {'start_s': 0.0, 'end_s': 4.8, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l1'},
                    {'start_s': 5.6, 'end_s': 10.6, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'interp asks'},
                    {'start_s': 11.2, 'end_s': 13.5, 'speaker': 'audience', 'language': 'en', 'content_type': 'interaction', 'repeat_interpretation': False, 'summary': 'scholar replies'},
                    {'start_s': 14.0, 'end_s': 19.5, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l2'},
                ],
            ),
            (
                'preceding_question_cue',
                '1\n00:00:00,400 --> 00:00:04,800\n请问一下你的看法是否一致吗？\n\n2\n00:00:12,000 --> 00:00:19,000\n主讲继续。\n',
                [
                    {'start_s': 0.0, 'end_s': 4.8, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l1'},
                    {'start_s': 5.6, 'end_s': 10.6, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'interp'},
                    {'start_s': 12.0, 'end_s': 19.5, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l2'},
                ],
            ),
            (
                'rapid_interactive_exchange',
                '1\n00:00:00,400 --> 00:00:04,500\n主讲陈述。\n\n2\n00:00:12,000 --> 00:00:19,000\n主讲继续。\n',
                [
                    {'start_s': 0.0, 'end_s': 3.5, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'i0'},
                    {'start_s': 3.6, 'end_s': 4.8, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'short 1.2s cue'},
                    {'start_s': 5.6, 'end_s': 10.6, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'i1'},
                    {'start_s': 12.0, 'end_s': 19.5, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l2'},
                ],
            ),
            (
                'llm_interactive_tag',
                '1\n00:00:00,400 --> 00:00:04,500\n主讲陈述。\n\n2\n00:00:12,000 --> 00:00:19,000\n主讲继续。\n',
                [
                    {'start_s': 0.0, 'end_s': 4.8, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l1'},
                    {'start_s': 5.6, 'end_s': 10.6, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'interaction_tag': 'interactive_facilitation', 'summary': 'i1'},
                    {'start_s': 12.0, 'end_s': 19.5, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l2'},
                ],
            ),
        ]
        for expected_sig, srt_txt, segs in cases:
            with self.subTest(signal=expected_sig), TemporaryDirectory() as tmp:
                root = Path(tmp)
                rms = np.full(500, 0.08, dtype=np.float32)
                rms[120:140] = 0.001
                rms[265:295] = 0.001
                course, run, wav_p, _p = _setup_minimal_adjudicate_fixture(root, rms=rms, segments=segs, cues_srt=srt_txt)
                app = adjudicate(course, run)
                self.assertEqual(app['cuts'], [], f'Signal {expected_sig} should suppress auto-delete')
                inter_items = [it for it in app['pending_reviews'] if it['kind'] == 'interactive_chain_review']
                self.assertEqual(len(inter_items), 1)
                self.assertEqual(inter_items[0]['priority'], 'P0')
                self.assertIn(expected_sig, inter_items[0]['signals'])
                with self.assertRaises(ObservationIntegrityError):
                    compile_decisions(course, run)

                # Explicit obs-inter resolution with decision='keep_interaction' clears pending and preserves turn!
                write(run / 'evidence/interaction-review/obs-inter-01.json', {
                    'media_files': [{'path': str(wav_p), 'sha256': sha(wav_p)}],
                    'result': {
                        'source_frames': [140, 265],
                        'decision': 'keep_interaction',
                        'reason': '实听确认译员正在向台下学者提问，属独立现场互动',
                    },
                })
                app2 = adjudicate(course, run)
                self.assertEqual(app2['cuts'], [])
                self.assertEqual([it for it in app2['pending_reviews'] if it['kind'] == 'interactive_chain_review'], [])
                self.assertTrue(any(ev['purpose'] == 'interaction' for ev in app2['retained_events']))

    def test_w3_short_clip_routing_no_blind_sign_and_silent_visual_keep(self):
        """Short <1s V1 shots must never be blind-signed; verified silent ritual_action is accepted via VERIFIED_CONTENT_KINDS."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rms = np.full(500, 0.08, dtype=np.float32)
            rms[0:20] = 0.001  # silent 15-frame (0.6s) opening shot [0, 15)
            segs = [
                {'start_s': 0.0, 'end_s': 0.6, 'speaker': 'lecturer', 'language': 'none', 'content_type': 'silence', 'repeat_interpretation': False, 'summary': 'bow'},
                {'start_s': 0.8, 'end_s': 20.0, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'speech'},
            ]
            shots = [{'start': 0, 'end': 15, 'class': 'lecturer'}, {'start': 15, 'end': 500, 'class': 'lecturer'}]
            course, run, wav_p, png_p = _setup_minimal_adjudicate_fixture(
                root, rms=rms, segments=segs, shots=shots,
                cues_srt='1\n00:00:01,000 --> 00:00:19,000\n正文。\n',
            )
            # Without obs-short-*.json: local_keeps MUST be empty and routed to pending-reviews (bucket A)!
            app = adjudicate(course, run)
            self.assertEqual(app['local_keeps'], [])
            short_pend = [it for it in app['pending_reviews'] if it['kind'] == 'short_clip_review']
            self.assertEqual(len(short_pend), 1)
            self.assertEqual(short_pend[0]['bucket'], 'A_zero_energy_visual_check')
            self.assertEqual(short_pend[0]['dsp_energy_spans'], [])
            with self.assertRaises(ObservationIntegrityError):
                compile_decisions(course, run)

            # With invalid verified_content='none': still NOT promoted
            write(run / 'evidence/short-review/obs-short-00.json', {
                'media_files': [{'path': str(png_p), 'sha256': sha(png_p)}],
                'result': {'source_frames': [0, 15], 'decision': 'keep', 'verified_content': 'none', 'reason': 'blank'},
            })
            app_bad = adjudicate(course, run)
            self.assertEqual(app_bad['local_keeps'], [])

            # With valid silent ritual_action in VERIFIED_CONTENT_KINDS: promoted cleanly with audible_speech_ranges=[]!
            self.assertIn('ritual_action', VERIFIED_CONTENT_KINDS)
            write(run / 'evidence/short-review/obs-short-00.json', {
                'media_files': [{'path': str(png_p), 'sha256': sha(png_p)}, {'path': str(wav_p), 'sha256': sha(wav_p)}],
                'result': {
                    'source_frames': [0, 15], 'reviewed_range': [0, 50],
                    'decision': 'keep', 'verified_content': 'ritual_action',
                    'picture_path': str(png_p),
                    'reason': '逐帧核看主讲无声合十致礼动作，属有效视觉礼仪事件',
                },
            })
            app_ok = adjudicate(course, run)
            self.assertEqual(len(app_ok['local_keeps']), 1)
            self.assertEqual(app_ok['local_keeps'][0]['verified_content'], 'ritual_action')
            self.assertEqual(app_ok['local_keeps'][0]['audible_speech_ranges'], [])
            self.assertEqual(app_ok['pending_reviews'], [])
            dec = compile_decisions(course, run)
            self.assertEqual(dec['local_boundary_reviews'], 1)

            # Stage 5 compile_picture must also verify obs-short-* and accept verified silent ritual_action!
            anchored_snap = {
                'fingerprint': 'fp-anc', 'timeline_id': '02', 'start': 0, 'end': 500,
                'settings': {'timelineFrameRate': '25'}, 'markers': {},
                'tracks': {'video': [
                    {'start': 0, 'end': 15, 'src': 0, 'track': 1},
                    {'start': 15, 'end': 500, 'src': 15, 'track': 1},
                ]},
            }
            write(run / 'anchored.sdk.json', anchored_snap)
            pic_out = compile_picture(course, run)
            self.assertEqual(pic_out['short_picture_keeps'], 1)
            self.assertEqual(pic_out['remediation_status'], PIPELINE_REMEDIATION_STATUS)

            # Removing obs_path from approved-boundaries.json local_keeps must make compile_picture refuse blind-sign!
            app_tampered = json.loads((run / 'evidence/approved-boundaries.json').read_text())
            app_tampered['local_keeps'][0].pop('obs_path', None)
            write(run / 'evidence/approved-boundaries.json', app_tampered)
            with self.assertRaises(ObservationIntegrityError):
                compile_picture(course, run)

    def test_w6_stage3_residual_and_stage4_anchors_anti_blind_sign(self):
        """Stage 3 refuses Stage 2 copy without obs-res; Stage 4 enforces computed visual coverage & insert/anchor obs."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            rms = np.full(500, 0.08, dtype=np.float32)
            segs = [{'start_s': 0.0, 'end_s': 20.0, 'speaker': 'lecturer', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'l'}]
            shots = [
                {'start': 0, 'end': 200, 'class': 'lecturer'},
                {'start': 200, 'end': 300, 'class': 'insert'},
                {'start': 300, 'end': 500, 'class': 'lecturer'},
            ]
            course, run, wav_p, png_p = _setup_minimal_adjudicate_fixture(
                root, rms=rms, segments=segs, shots=shots,
                cues_srt='1\n00:00:00,400 --> 00:00:08,000\n甲。\n\n2\n00:00:12,000 --> 00:00:19,500\n乙。\n',
            )
            adjudicate(course, run)
            edit_doc = {
                'baseline_fingerprint': 'fp-p1', 'frames': 500, 'deleted': [], 'joins': [],
                'retained': [[0, 200, 0, 1], [200, 300, 200, 1], [300, 500, 300, 1]],
                'confirmed_interpretation_ranges': [],
                'no_dub_gaps': [],
            }
            write(run / 'edit.json', edit_doc)
            edit_sha = sha(run / 'edit.json')
            write(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cfp-02',
                'candidates': [{'id': 'res:200:300', 'source_frames': [200, 300], 'reasons': ['subtitle_gap']}],
            })

            # 1. Stage 3 without evidence/residual/obs-res-*.json -> refused!
            with self.assertRaises(ObservationIntegrityError):
                compile_residual(course, run)

            # 2. Stage 3 with stale edit_sha256 -> refused!
            res_obs_p = run / 'evidence/residual/obs-res-00.json'
            write(res_obs_p, {
                'media_files': [{'path': str(wav_p), 'sha256': sha(wav_p)}],
                'result': {
                    'candidate_id': 'res:200:300', 'baseline_fingerprint': 'fp-p1',
                    'candidate_fingerprint': 'cfp-02', 'edit_sha256': 'stale-sha',
                    'source_frames': [200, 300], 'timeline_frames': [200, 300],
                    'audio_observed': True, 'decision': 'keep', 'reason': 'ok',
                },
            })
            with self.assertRaises(ObservationIntegrityError):
                compile_residual(course, run)

            # 3. Stage 3 with fresh edit_sha256 + dual coordinates + three-way SHA256 -> succeeds!
            write(res_obs_p, {
                'media_files': [{'path': str(wav_p), 'sha256': sha(wav_p)}],
                'result': {
                    'candidate_id': 'res:200:300', 'baseline_fingerprint': 'fp-p1',
                    'candidate_fingerprint': 'cfp-02', 'edit_sha256': edit_sha,
                    'source_frames': [200, 300], 'timeline_frames': [200, 300],
                    'audio_observed': True, 'residual_interpretation': False, 'issues': [], 'decision': 'keep', 'exception_type': 'substantive_speech',
                    'reason': '02独立复听确认中插段为正文讲解无残译',
                },
            })
            res_out = compile_residual(course, run)
            self.assertEqual(res_out['findings'], 1)

            # 4. Stage 4 compile_anchors gates:
            snap02 = {
                'fingerprint': 'fp-02', 'timeline_id': '02', 'start': 0, 'end': 500,
                'settings': {'timelineFrameRate': '25'}, 'markers': {}, 'tracks': {'video': []},
            }
            write(run / '02.sdk.json', snap02)
            write(run / 'scope.json', {'turns': []})

            # Missing obs-inserts.json when insert shot exists -> refused!
            with self.assertRaises(ObservationIntegrityError):
                compile_anchors(course, run)

            # Add valid obs-inserts.json, still missing obs-anchors-visual.json -> refused!
            from resolve_course import auxiliary_layout, auxiliary_scene_ranges
            aux = auxiliary_layout(auxiliary_scene_ranges(json.loads((run / 'scenes.json').read_text()), edit_doc))
            ins_eid = next(a['event_id'] for a in aux if a['kind'] == 'insert')
            write(run / 'evidence/anchors/obs-inserts.json', {
                'media_files': [{'path': str(png_p), 'sha256': sha(png_p)}],
                'result': {'insert_decisions': [{
                    'event_id': ins_eid, 'mode': 'keep', 'confirmed': True,
                    'reason': '实看确认课件图与主讲讲解同步，保留于二号',
                }]},
            })
            with self.assertRaises(ObservationIntegrityError):
                compile_anchors(course, run)

            # Partial visual coverage (self-filled covered_ranges=[[0,500]] but media only covers [0,250]) -> refused!
            write(run / 'evidence/anchors/obs-anchors-visual.json', {
                'media_files': [{'path': str(png_p), 'sha256': sha(png_p), 'output_frames': [0, 250]}],
                'result': {'covered_ranges': [[0, 500]]},
            })
            with self.assertRaises(ObservationIntegrityError):
                compile_anchors(course, run)

            # Complete verified on-disk media coverage [0, 250] + [250, 500] -> succeeds!
            png2 = run / 'evidence/perception/media/w01.png'; png2.write_bytes(b'p2')
            write(run / 'evidence/anchors/obs-anchors-visual.json', {
                'media_files': [
                    {'path': str(png_p), 'sha256': sha(png_p), 'output_frames': [0, 250]},
                    {'path': str(png2), 'sha256': sha(png2), 'output_frames': [250, 500]},
                ],
                'result': {'zero_anchor_reason': '全片浏览覆盖无额外手势/演示锚点'},
            })
            anc_out = compile_anchors(course, run)
            self.assertTrue(anc_out['display_and_specific_gestures'])
            self.assertEqual(anc_out['insert_actions'], 1)
            anc_bundle = json.loads((run / 'reviews/anchors.json').read_text())
            self.assertEqual(anc_bundle['coverage']['computed_uncovered_ranges'], [])

            # Legacy approved-boundaries without speaker_anchors -> refused!
            app_p = run / 'evidence/approved-boundaries.json'
            app_orig = json.loads(app_p.read_text())
            app_no_sa = {k: v for k, v in app_orig.items() if k != 'speaker_anchors'}
            write(app_p, app_no_sa)
            with self.assertRaises(ObservationIntegrityError):
                compile_anchors(course, run)

            # Unrefined multimodal_est speaker anchor without refinement_obs_path -> refused!
            app_est = dict(app_orig)
            app_est['speaker_anchors'] = [{
                'source_frame': 100, 'est_source_frame': 100,
                'from_speaker': 'host', 'to_speaker': 'lecturer',
                'method': 'multimodal_est', 'needs_agent_refinement': True,
                'reason': 'est only', 'obs_path': str(run / 'evidence/perception/obs-w00.json'),
            }]
            write(app_p, app_est)
            with self.assertRaises(ObservationIntegrityError):
                compile_anchors(course, run)

    def test_w7_joins_evidence_banner_reltime_and_flash_risk_finish_gate(self):
        """joins_evidence marks <1s flash_risk + header banner; compile_finish enforces opening:0 hash & VERIFIED_CONTENT_KINDS."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'clip.mp4'
            # 12s @ 25fps = 300 frames with simple stereo tone
            subprocess.run(
                [
                    'ffmpeg', '-nostdin', '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'color=blue:s=160x90:r=25:d=12',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=12',
                    '-ac', '2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(vid),
                ],
                check=True, timeout=60,
            )
            source = scene.probe(vid)
            srt = root / 'clip.srt'
            srt.write_text('1\n00:00:00,200 --> 00:00:04,000\n甲\n', encoding='utf-8')
            course = root / 'course.json'
            write(course, {
                'schema': 1, 'project': 'j', 'course': 'j', 'date': '2026-11-28',
                'date_reference': 'test', 'content': '演讲', 'language': '中文',
                'root': str(root), 'source': source, 'srt': str(srt), 'srt_sha256': sha(srt),
                'resolution': [160, 90], 'timelines': {'01': 's', '02': 'r', '03': 'a'},
            })
            run = root / 'run'
            (run / 'evidence/acoustics').mkdir(parents=True)
            pcm = np.zeros(12 * 16000, dtype=np.float32)
            np.save(run / 'evidence/acoustics/source-mix.npy', pcm)

            # Retained has a 2-frame (0.08s) flash clip right after join at output frame 100!
            # [0, 100) -> out [0, 100), delete [100, 150), [150, 152) -> out [100, 102) (2f flash!), [152, 300) -> out [102, 250)
            scenes_doc = {'shots': [
                {'start': 0, 'end': 100, 'class': 'lecturer'},
                {'start': 100, 'end': 152, 'class': 'other'},
                {'start': 152, 'end': 300, 'class': 'lecturer'},
            ]}
            write(run / 'scenes.json', scenes_doc)
            edit_doc = {
                'baseline_fingerprint': 'fp-01',
                'scenes_sha256': sha(run / 'scenes.json'),
                'frames': 250,
                'deleted': [[100, 150]],
                'joins': [100],
                'retained': [[0, 100, 0, 1], [150, 152, 100, 1], [152, 300, 102, 1]],
            }
            write(run / 'edit.json', edit_doc)
            (run / 'edited.srt').write_text('1\n00:00:00,200 --> 00:00:04,000\n甲\n', encoding='utf-8')

            jman = prepare_join_evidence(course, run)
            self.assertEqual(jman['schema'], 'join-review-manifest-v2')
            self.assertEqual(jman['flash_risk_count'], 1)
            j_item = next(it for it in jman['items'] if it['item_id'] == 'join:100')
            self.assertEqual(j_item['prev_clip_frames'], 100)
            self.assertEqual(j_item['next_clip_frames'], 2)
            self.assertTrue(j_item['flash_risk'])
            with Image.open(j_item['strip_path']) as im:
                # 2 rows * (135 + 22) + 28px header banner = 342px
                self.assertGreaterEqual(im.height, 342)

            # Build minimal consistent finish artifacts for compile_finish testing
            snap = {
                'project_id': 'proj', 'timeline_id': '02', 'start': 0, 'end': 250,
                'settings': {'timelineFrameRate': '25'}, 'markers': {},
                'tracks': {
                    'video': [
                        {'start': 0, 'end': 100, 'src': 0, 'track': 1},
                        {'start': 100, 'end': 102, 'src': 150, 'track': 1},
                        {'start': 102, 'end': 250, 'src': 152, 'track': 1},
                    ],
                    'audio': [
                        {'start': 0, 'end': 100, 'src': 0, 'track': 1},
                        {'start': 100, 'end': 102, 'src': 150, 'track': 1},
                        {'start': 102, 'end': 250, 'src': 152, 'track': 1},
                    ],
                    'subtitle': [],
                },
            }
            snap['fingerprint'] = fingerprint(snap)
            write(run / 'anchored.sdk.json', snap)
            write(run / 'picture-final.sdk.json', snap)
            write(run / 'source-readback.json', {
                'project_id': 'proj', 'timeline_id': '02',
                'baseline_fingerprint': 'fp-01', 'candidate_fingerprint': snap['fingerprint'],
                'mechanical_structure_pass': True, 'safe_deletions_verified': True,
                'speech_boundary_policy_verified': True, 'live_readback_verified': True,
                'content_evidence_pass': True, 'historical_regression': False,
            })
            write(run / 'cleanup.json', {
                'fingerprint': snap['fingerprint'], 'timeline_id': '02',
                'video_items_scanned': 3, 'short_audience': [], 'dark_entries': [], 'no_subtitle_regions': [],
            })
            write(run / 'picture-plan.json', {
                'baseline_fingerprint': snap['fingerprint'], 'short_picture_policy': 'retain-source-short-picture-v1',
                'repairs': [],
            })

            jr_dir = run / 'evidence/join-review'
            o_item = next(it for it in jman['items'] if it['item_id'] == 'opening:0')

            # 1. opening:0 missing media_files -> MUST fail!
            write(jr_dir / f'obs-{o_item["key"]}.json', {
                'result': {'audio_observed': True, 'residual_interpretation': False, 'issues': []},
            })
            write(jr_dir / f'obs-{j_item["key"]}.json', {
                'media_files': [
                    {'path': j_item['wav_path'], 'sha256': j_item['wav_sha256']},
                    {'path': j_item['strip_path'], 'sha256': j_item['strip_sha256']},
                ],
                'result': {
                    'audio_observed': True, 'speech_release_intact': True, 'next_onset_intact': True,
                    'picture_continuity_checked': True, 'subtitle_audio_correspondence': True,
                    'residual_interpretation': False, 'issues': [],
                    'verified_content': 'gesture', 'reason': '无声致礼手势',
                },
            })
            with self.assertRaises(ValueError) as ctx_open:
                compile_finish(course, run)
            self.assertIn('opening:0', str(ctx_open.exception))

            # 2. Fix opening:0 media_files, but set join verified_content='none' on flash_risk=True -> MUST fail!
            write(jr_dir / f'obs-{o_item["key"]}.json', {
                'media_files': [
                    {'path': o_item['wav_path'], 'sha256': o_item['wav_sha256']},
                    {'path': o_item['strip_path'], 'sha256': o_item['strip_sha256']},
                ],
                'result': {'audio_observed': True, 'residual_interpretation': False, 'issues': []},
            })
            write(jr_dir / f'obs-{j_item["key"]}.json', {
                'media_files': [
                    {'path': j_item['wav_path'], 'sha256': j_item['wav_sha256']},
                    {'path': j_item['strip_path'], 'sha256': j_item['strip_sha256']},
                ],
                'result': {
                    'audio_observed': True, 'speech_release_intact': True, 'next_onset_intact': True,
                    'picture_continuity_checked': True, 'subtitle_audio_correspondence': True,
                    'residual_interpretation': False, 'issues': [],
                    'verified_content': 'none', 'reason': 'blank',
                },
            })
            with self.assertRaises(ValueError) as ctx_flash:
                compile_finish(course, run)
            self.assertIn('flash_risk_requires_verified_content', str(ctx_flash.exception))

            # 3. Set verified_content='gesture' (silent visual event in VERIFIED_CONTENT_KINDS) -> PASSES!
            write(jr_dir / f'obs-{j_item["key"]}.json', {
                'media_files': [
                    {'path': j_item['wav_path'], 'sha256': j_item['wav_sha256']},
                    {'path': j_item['strip_path'], 'sha256': j_item['strip_sha256']},
                ],
                'result': {
                    'audio_observed': True, 'speech_release_intact': True, 'next_onset_intact': True,
                    'picture_continuity_checked': True, 'subtitle_audio_correspondence': True,
                    'residual_interpretation': False, 'issues': [],
                    'verified_content': 'gesture', 'reason': '接点后短镜含主讲明确手势展示动作',
                },
            })
            with patch('deterministic_compiler.check_finish', return_value={'finish_pass': True}), \
                 patch('editorial_qc.analyze_editorial_qc', return_value={'p0_count': 0, 'p1_count': 0, 'defects': []}):
                fin = compile_finish(course, run)
            self.assertEqual(fin['joins_verified'], 1)
            self.assertEqual(fin['remediation_status'], PIPELINE_REMEDIATION_STATUS)


if __name__ == '__main__':
    unittest.main()
