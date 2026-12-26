#!/usr/bin/env python3
"""Comprehensive P0 unit & synthetic-media integration tests for media engine stability and speed."""
from __future__ import annotations

from argparse import Namespace
import errno
from fractions import Fraction
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

import numpy as np

import aux_media
from course_plan import sha
from course_workflow import write
import delivery_plan as dp
import ffmpeg_env
import headless_shared_base as hsb
from headless_timeline import make_snapshot, publish_timeline
import joins_evidence as je
import local_acoustics as la
import media_engine as me
import scene_detection as sd
import shared_padding as sp
import speech_evidence as se


def _synth_mov(dest: Path, *, duration: float = 6.0, fps: str = '25', size: str = '320x240', stereo_diff: bool = False) -> None:
    if stereo_diff:
        af = f"aevalsrc='0.2*sin(2*PI*440*t)|0.2*sin(2*PI*880*t)':s=48000:c=stereo:d={duration}"
    else:
        af = f"sine=frequency=440:sample_rate=48000:duration={duration}"
    ffmpeg_env.run_ffmpeg(
        [
            '-f', 'lavfi', '-i', f'testsrc2=size={size}:rate={fps}:duration={duration}',
            '-f', 'lavfi', '-i', af,
            '-t', str(duration),
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
            '-c:a', 'pcm_s16le', '-ac', '2', '-y', str(dest),
        ],
        timeout=60,
    )


class P0MediaEngineTests(unittest.TestCase):
    def setUp(self):
        ffmpeg_env.clear_cache()
        ffmpeg_env.reset_hw_fallback_stats()

    def tearDown(self):
        ffmpeg_env.clear_cache()
        ffmpeg_env.reset_hw_fallback_stats()

    # --- 1. Broken PATH bypass & atomic I/O (ffmpeg_env.py) ---
    def test_ffmpeg_env_bypasses_broken_path_binary_and_caches(self):
        with TemporaryDirectory() as tmp_str:
            bad_dir = Path(tmp_str) / 'badbin'
            bad_dir.mkdir()
            for tool in ('ffmpeg', 'ffprobe'):
                fake = bad_dir / tool
                fake.write_text('#!/bin/sh\necho "dyld: Library not loaded: libx265.216.dylib" >&2\nexit 134\n', encoding='utf-8')
                fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

            old_path = os.environ.get('PATH', '')
            env_patch = {'PATH': f'{bad_dir}{os.pathsep}{old_path}', 'LV_FFMPEG_BIN': '', 'LV_FFPROBE_BIN': ''}
            with patch.dict(os.environ, env_patch):
                ffmpeg_env.clear_cache()
                ff = ffmpeg_env.ffmpeg_bin()
                fp = ffmpeg_env.ffprobe_bin()
                self.assertNotEqual(Path(ff).parent.resolve(), bad_dir.resolve())
                self.assertNotEqual(Path(fp).parent.resolve(), bad_dir.resolve())
                self.assertTrue(ffmpeg_env._is_healthy_binary(ff, 'ffmpeg'))
                self.assertTrue(ffmpeg_env._is_healthy_binary(fp, 'ffprobe'))

                # Cached _has_aac_at() / has_encoder() should only invoke -encoders once
                with patch('ffmpeg_env.subprocess.check_output', wraps=subprocess.check_output) as spy:
                    first = me._has_aac_at()
                    second = me._has_aac_at()
                    self.assertEqual(first, second)
                    self.assertEqual(spy.call_count, 1)

    def test_ffmpeg_env_prefers_healthy_libass_binary_over_non_libass(self):
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            no_ass_dir = root / 'no_ass'
            with_ass_dir = root / 'with_ass'
            no_ass_dir.mkdir()
            with_ass_dir.mkdir()

            def _make_fake_pair(d: Path, *, has_libass: bool) -> None:
                ff = d / 'ffmpeg'
                flt_line = ' ... ass               V->V       Render ASS subtitles.\n' if has_libass else ' ... scale             V->V       Scale.\n'
                ff.write_text(
                    '#!/bin/sh\n'
                    'if [ "$1" = "-version" ]; then echo "ffmpeg version 8.0 fake"; exit 0; fi\n'
                    f'if [ "$2" = "-filters" ]; then printf "{flt_line}"; exit 0; fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                ff.chmod(ff.stat().st_mode | stat.S_IEXEC)
                fp = d / 'ffprobe'
                fp.write_text('#!/bin/sh\necho "ffprobe version 8.0 fake"\nexit 0\n', encoding='utf-8')
                fp.chmod(fp.stat().st_mode | stat.S_IEXEC)

            _make_fake_pair(no_ass_dir, has_libass=False)
            _make_fake_pair(with_ass_dir, has_libass=True)

            env_patch = {'LV_FFMPEG_BIN': '', 'LV_FFPROBE_BIN': ''}
            with patch.dict(os.environ, env_patch), \
                 patch('ffmpeg_env._candidate_dirs', return_value=[no_ass_dir, with_ass_dir]), \
                 patch('ffmpeg_env.shutil.which', return_value=None):
                ffmpeg_env.clear_cache()
                self.assertEqual(Path(ffmpeg_env.ffmpeg_bin()).resolve(), (with_ass_dir / 'ffmpeg').resolve())
                self.assertEqual(Path(ffmpeg_env.ffprobe_bin()).resolve(), (with_ass_dir / 'ffprobe').resolve())

            # Fallback to first healthy binary if no candidate supports libass
            with patch.dict(os.environ, env_patch), \
                 patch('ffmpeg_env._candidate_dirs', return_value=[no_ass_dir]), \
                 patch('ffmpeg_env.shutil.which', return_value=None):
                ffmpeg_env.clear_cache()
                self.assertEqual(Path(ffmpeg_env.ffmpeg_bin()).resolve(), (no_ass_dir / 'ffmpeg').resolve())
                self.assertEqual(Path(ffmpeg_env.ffprobe_bin()).resolve(), (no_ass_dir / 'ffprobe').resolve())

    def test_atomic_write_json_and_temp_cleanup_on_failure(self):
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str)
            target = root / 'state.json'
            ffmpeg_env.atomic_write_json(target, {'ok': True, 'n': 42})
            self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'ok': True, 'n': 42})
            self.assertEqual(list(root.glob('*.tmp.*')), [])

            with self.assertRaises(RuntimeError):
                with ffmpeg_env.atomic_temp_path(target, suffix='.json') as tmp_p:
                    tmp_p.write_text('partial', encoding='utf-8')
                    raise RuntimeError('simulated crash')
            self.assertEqual(list(root.glob('*.tmp.*')), [])
            self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['n'], 42)

    # --- 2. Atomic WAV + truncated cache poisoning guard (local_acoustics.py) ---
    def test_ensure_16k_wav_rejects_truncated_cache_and_rebuilds_atomically(self):
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            src = root / 'clip.mov'
            _synth_mov(src, duration=4.0, fps='25')
            src_meta = sd.probe(src)
            course = {'source': src_meta}
            run_dir = root / 'run'
            wav_p = run_dir / 'evidence-audio' / 'source-original.wav'
            wav_p.parent.mkdir(parents=True, exist_ok=True)

            # Poison cache with >1000 bytes of garbage (old code blindly returned this!)
            wav_p.write_bytes(b'\x00' * 4096)
            rebuilt = la.ensure_16k_wav(course, run_dir)
            self.assertEqual(rebuilt, wav_p)
            with wave.open(str(wav_p), 'rb') as wf:
                self.assertEqual(wf.getframerate(), 16000)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertGreaterEqual(wf.getnframes(), 60000)

            # Also poison with a valid WAV header whose duration is severely truncated (0.5s vs 4.0s)
            with wave.open(str(wav_p), 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b'\x00' * (8000 * 2))
            la.ensure_16k_wav(course, run_dir)
            with wave.open(str(wav_p), 'rb') as wf:
                self.assertGreaterEqual(wf.getnframes(), 60000)
            self.assertEqual(list(wav_p.parent.glob('*.tmp.*')), [])

    # --- 3. Vectorized non-integer fps RMS & silence valleys equivalence ---
    def test_vectorized_rms_and_silence_valleys_match_reference(self):
        rng = np.random.default_rng(12345)
        for rate_str in ('30000/1001', '60000/1001'):
            fps = float(Fraction(rate_str))
            total_frames = 350
            n_pcm = int(round(total_frames * 16000.0 / fps)) + 37
            pcm_i16 = rng.integers(-16000, 16000, size=n_pcm, dtype='<i2')
            pcm_f32 = pcm_i16.astype(np.float32) / 32768.0

            # Exact reference Python loop
            spf = 16000.0 / fps
            ref_rms = np.zeros(total_frames, dtype=np.float32)
            for f in range(total_frames):
                s0 = int(round(f * spf))
                s1 = min(n_pcm, max(s0 + 1, int(round((f + 1) * spf))))
                if s0 < n_pcm:
                    ref_rms[f] = float(np.sqrt(np.mean(pcm_f32[s0:s1] ** 2)))

            with TemporaryDirectory() as tmp_str:
                root = Path(tmp_str)
                run_dir = root / 'run'
                wav_p = run_dir / 'evidence-audio' / 'source-original.wav'
                wav_p.parent.mkdir(parents=True, exist_ok=True)
                with wave.open(str(wav_p), 'wb') as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(pcm_i16.tobytes())
                course = {'source': {'path': str(root / 'unused.mov'), 'rate': rate_str, 'frames': total_frames}}
                _pcm, got_rms, _fps, _tf = la.extract_pcm_and_rms(course, run_dir)
                max_diff = float(np.max(np.abs(got_rms - ref_rms)))
                self.assertLess(max_diff, 1e-6, f'fps={rate_str} max_diff={max_diff}')

        # Silence valleys exact equivalence across edge cases
        test_arrays = [
            np.array([], dtype=np.float32),
            np.zeros(50, dtype=np.float32),
            np.full(50, 0.5, dtype=np.float32),
            np.array([0.0]*10 + [0.2]*5 + [0.0]*3 + [0.2]*4 + [0.0]*6 + [0.2]*2 + [0.0]*8, dtype=np.float32),
        ]
        for arr in test_arrays:
            fps = 50.0
            db = 20.0 * np.log10(np.maximum(arr.astype(np.float64), 1e-7))
            quiet = db <= -40.0
            min_frames = max(2, int(round(0.1 * fps)))
            ref_v = []
            start = None
            for i, q in enumerate(quiet):
                if q and start is None:
                    start = i
                elif not q and start is not None:
                    if i - start >= min_frames:
                        ref_v.append([start, i])
                    start = None
            if start is not None and len(quiet) - start >= min_frames:
                ref_v.append([start, len(quiet)])
            self.assertEqual(la.compute_silence_valleys(arr, fps), ref_v)

    # --- 4. Single Black Master Reuse & Dead Code Removal (headless_shared_base.py) ---
    def test_black_master_reused_across_multiple_black_ops_and_dead_code_removed(self):
        self.assertFalse(hasattr(hsb, '_retime_pcm'))
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            src = root / 'source.mov'
            _synth_mov(src, duration=7.0, fps='25')
            src_meta = sd.probe(src)
            manifest = {
                'root': str(root), 'project': 'p0-black-reuse', 'course': '测试',
                'content': '演讲', 'source': src_meta, 'resolution': [320, 240],
                'timelines': {'01': '01', '02': '02', '03': '03'},
            }
            run = root / 'run'
            run.mkdir()
            caption = root / 'edited.srt'
            caption.write_text(
                '1\n00:00:00,000 --> 00:00:02,000\n第一段\n\n'
                '2\n00:00:02,000 --> 00:00:04,000\n第二段\n\n'
                '3\n00:00:04,000 --> 00:00:05,000\n第三段\n',
                encoding='utf-8',
            )
            otio_02 = run / '02.otio'
            snap_02 = make_snapshot(manifest, otio_02, [[0, 50, 0, 1], [60, 110, 50, 1], [130, 155, 100, 1]], caption, stage='02')
            actual_02 = publish_timeline(otio_02, run / 'anchored.sdk.json', snap_02, caption)
            binding = {
                'project': manifest['project'], 'content': manifest['content'],
                'project_id': actual_02['project_id'], 'timeline_id': actual_02['timeline_id'],
                'fingerprint': actual_02['fingerprint'],
            }
            safe_points = [
                {'id': 'end-1', 'frame': 50, 'kind': 'lecture_sentence_end', 'role': 'lecturer', 'confirmed': True,
                 'binding': binding, 'source_cue_ids': ['1'], 'evidence_ref': 'end 1'},
                {'id': 'end-2', 'frame': 100, 'kind': 'lecture_sentence_end', 'role': 'lecturer', 'confirmed': True,
                 'binding': binding, 'source_cue_ids': ['2'], 'evidence_ref': 'end 2'},
            ]
            padding = sp.build_plan(
                binding, '25', 125,
                [
                    {'binding': binding, 'language_code': 'id', 'interval_frames': [0, 50],
                     'safe_point_id': 'end-1', 'groups': [{'source_cue_ids': ['1'], 'target_lines': ['a' * 60]}]},
                    {'binding': binding, 'language_code': 'id', 'interval_frames': [50, 100],
                     'safe_point_id': 'end-2', 'groups': [{'source_cue_ids': ['2'], 'target_lines': ['b' * 75]}]},
                ],
                safe_points=safe_points,
                cue_ranges={'1': [0, 50], '2': [50, 100], '3': [100, 125]},
            )
            self.assertEqual(len(padding['entries']), 2)
            padding_path = run / 'padding-plan.json'
            write(padding_path, padding)

            with patch('headless_shared_base._check_black_clip_exact', wraps=hsb._check_black_clip_exact) as spy_chk:
                derived = hsb.ensure_derived_otio(run, manifest, actual_02, padding, padding_path)
                self.assertEqual(spy_chk.call_count, 1)
                ba = derived['receipt']['black_asset']
                self.assertIsNotNone(ba)
                self.assertTrue(Path(ba['path']).is_file())

                out_mov = root / 'padded-part1.mov'
                exported = hsb.export_segment(
                    manifest, actual_02, padding, 0, padding['frames'], out_mov,
                    binding=binding, black_master_mkv=Path(ba['path']),
                )
                # Master was already verified once during ensure_derived_otio -> 0 extra signalstats calls!
                self.assertEqual(spy_chk.call_count, 1)
                self.assertTrue(exported['stage_a_verification']['black_master_reused'])
                black_ops = [r for r in exported['stage_a_verification']['ops'] if r['kind'] == 'black']
                self.assertEqual(len(black_ops), 2)
                self.assertTrue(all(r['black_exact'].get('reused_master') is True for r in black_ops))
                self.assertEqual(exported['stage_b_verification']['status'], 'stage-b-lossy-passed')

    # --- 5. Original Base HW HEVC + Fallback Telemetry + Exact Integer PTS (media_engine.py) ---
    def test_original_base_hw_encode_fallback_telemetry_and_exact_pts_select(self):
        # Exact integer PTS expression check for NTSC 30000/1001
        v_stream_ntsc = {'start_time': '0.000000', 'time_base': '1/30000', 'start_pts': 0}
        expr = me._exact_frame_select([(100, 200)], Fraction(30000, 1001), v_stream_ntsc)
        self.assertEqual(expr, 'between(pts,100100,199199)')

        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            src = root / 'source.mov'
            _synth_mov(src, duration=4.0, fps='25')
            src_meta = sd.probe(src)
            out_hw = root / 'orig-hw.mov'
            used = me.encode(str(src), [(0, 50), (60, 100)], Fraction(25), out_hw, encoder='auto')
            self.assertTrue(out_hw.is_file())
            if sys.platform == 'darwin':
                self.assertEqual(used, 'hevc_videotoolbox')
            checks = me.verify(str(src), out_hw, [(0, 50), (60, 100)], Fraction(25))
            self.assertEqual(checks['frames'], 90)

            # Verify fallback telemetry when HW encode fails under encoder='auto'
            ffmpeg_env.reset_hw_fallback_stats()
            real_ff = me.ffmpeg
            call_n = {'n': 0}

            def _fail_hw_once(args, **kw):
                call_n['n'] += 1
                if 'hevc_videotoolbox' in [str(x) for x in args]:
                    raise subprocess.CalledProcessError(1, ['ffmpeg'])
                return real_ff(args, **kw)

            out_fb = root / 'orig-fb.mov'
            with patch('media_engine.ffmpeg', side_effect=_fail_hw_once), \
                 patch('headless_shared_base.resolve_hevc_encoder', return_value='hevc_videotoolbox'):
                used_fb = me.encode(str(src), [(0, 50)], Fraction(25), out_fb, encoder='auto')
            self.assertEqual(used_fb, 'libx265')
            self.assertTrue(out_fb.is_file())
            stats = ffmpeg_env.get_hw_fallback_stats()
            self.assertGreaterEqual(stats['total'], 1)
            self.assertIn('hevc_original_base:hevc_videotoolbox', stats['counts'])

    # --- 6. Protected Inserts Fast-Seek + ProRes VideoToolbox (aux_media.py) ---
    def test_aux_media_fast_seek_and_prores_videotoolbox_export(self):
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            src = root / 'source.mov'
            _synth_mov(src, duration=8.0, fps='25')
            src_meta = sd.probe(src)
            target = root / 'insert.mov'
            sidecar = root / 'insert.json'

            seen_cmds = []
            real_run = subprocess.run

            def _capture_run(cmd, *a, **kw):
                seen_cmds.append([str(x) for x in cmd])
                return real_run(cmd, *a, **kw)

            with patch('aux_media.subprocess.run', side_effect=_capture_run):
                media = aux_media.export_spans_exact(
                    src_meta, Fraction(25), [(100, 130), (140, 175)], target, sidecar, {'test': True},
                )
            self.assertTrue(target.is_file())
            self.assertEqual(media['verification']['frames'], 65)
            ff_cmds = [c for c in seen_cmds if 'ffmpeg' in Path(c[0]).name]
            self.assertTrue(any('-copyts' in c and '-ss' in c for c in ff_cmds), f'Expected fast-seek in {ff_cmds}')
            if sys.platform == 'darwin' and ffmpeg_env.has_encoder('prores_videotoolbox'):
                self.assertTrue(any('prores_videotoolbox' in c for c in ff_cmds))

    # --- 7. Joins Evidence Single Batch Decode + Bisect Equivalence (joins_evidence.py) ---
    def test_joins_evidence_single_batch_decode_and_bisect_equivalence(self):
        # Verify bisect _rows_split_by_shots matches naive O(R*S)
        shots = [{'start': i * 100, 'end': (i + 1) * 100} for i in range(20)]
        retained = [[50, 260, 0, 1], [310, 520, 210, 1], [700, 1150, 420, 1]]
        naive = []
        for a, b, o, trk in retained:
            for sh in shots:
                sa, sb = max(a, sh['start']), min(b, sh['end'])
                if sa < sb:
                    off = sa - a
                    naive.append({'start': o + off, 'end': o + off + (sb - sa), 'src': sa, 'track': trk})
        self.assertEqual(je._rows_split_by_shots(retained, shots), naive)

        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            src = root / 'clip.mov'
            _synth_mov(src, duration=6.0, fps='25')
            src_meta = sd.probe(src)
            course_p = root / 'course.json'
            write(course_p, {'source': src_meta, 'resolution': [320, 240]})
            run = root / 'run'
            run.mkdir()
            write(run / 'edit.json', {
                'frames': 120,
                'retained': [[0, 40, 0, 1], [50, 90, 40, 1], [100, 140, 80, 1]],
                'joins': [40, 80],
            })
            (run / 'edited.srt').write_text(
                '1\n00:00:00,000 --> 00:00:01,500\n句一\n\n'
                '2\n00:00:01,600 --> 00:00:03,200\n句二\n\n'
                '3\n00:00:03,300 --> 00:00:04,700\n句三\n',
                encoding='utf-8',
            )
            write(run / 'scenes.json', {'shots': [{'start': 0, 'end': 75}, {'start': 75, 'end': 150}]})

            with patch.dict(os.environ, {'LV_FFMPEG_BIN': ffmpeg_env.ffmpeg_bin()}), \
                 patch('joins_evidence.decode_exact_frame_rgb_batch', wraps=je.decode_exact_frame_rgb_batch) as spy_batch:
                man = je.prepare_join_evidence(course_p, run, half_window_seconds=1.0, max_workers=4)
                # 3 items (opening:0 + join:40 + join:80) -> MUST be exactly ONE batch decode call!
                self.assertEqual(spy_batch.call_count, 1)
            self.assertEqual(len(man['items']), 3)
            for item in man['items']:
                self.assertTrue(Path(item['strip_path']).is_file())
                self.assertTrue(Path(item['wav_path']).is_file())
                self.assertGreaterEqual(len(item['cues']), 1)

    # --- 8. Single-Pass Stereo Decode + Dual-Mono (L==R) VAD Deduplication (speech_evidence.py) ---
    def test_speech_evidence_single_stereo_decode_and_dual_mono_dedup(self):
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            src_mono = root / 'dual_mono.mov'
            src_diff = root / 'stereo_diff.mov'
            _synth_mov(src_mono, duration=3.0, fps='25', stereo_diff=False)
            _synth_mov(src_diff, duration=3.0, fps='25', stereo_diff=True)
            srt = root / 'c.srt'
            srt.write_text('1\n00:00:00,000 --> 00:00:02,000\n测试\n', encoding='utf-8')

            for label, clip, expect_vad_calls in (('dual_mono', src_mono, 1), ('stereo_diff', src_diff, 3)):
                meta = sd.probe(clip)
                course_p = root / f'course_{label}.json'
                write(course_p, {'source': meta, 'srt': str(srt), 'srt_sha256': sha(srt)})
                out_p = root / f'speech_{label}.json'
                rev_wav = root / f'review_{label}.wav'
                args = Namespace(
                    command='inventory', course=course_p, output=out_p,
                    channel=None, voice_windows=None, model=None, review_audio=rev_wav,
                )
                vad_calls = {'n': 0}

                def _fake_vad(chunk, opts):
                    vad_calls['n'] += 1
                    return [{'start': 0, 'end': min(len(chunk), 16000)}]

                with patch('speech_evidence.ffmpeg', wraps=se.ffmpeg) as spy_ff, \
                     patch('faster_whisper.vad.get_speech_timestamps', side_effect=_fake_vad):
                    se.inventory(args)
                # Always exactly 1 ffmpeg decode (not 3!)
                self.assertEqual(spy_ff.call_count, 1, f'{label}: expected 1 ffmpeg decode')
                self.assertEqual(vad_calls['n'], expect_vad_calls, f'{label}: unexpected VAD call count')
                doc = json.loads(out_p.read_text(encoding='utf-8'))
                self.assertEqual(set(doc['channels'].keys()), {'mix', 'left', 'right'})
                with wave.open(str(rev_wav), 'rb') as wf:
                    self.assertEqual((wf.getnchannels(), wf.getsampwidth(), wf.getframerate()), (2, 2, 16000))
                    self.assertGreater(wf.getnframes(), 40000)

    # --- 9. exFAT 0-byte Race Fix (scene_detection.py:publish) ---
    def test_scene_detection_publish_exfat_never_leaves_zero_byte_file(self):
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str)
            target = root / 'chunk.json'

            with patch('scene_detection.os.link', side_effect=OSError(errno.ENOTSUP, 'Operation not supported')):
                # Simulated crash during os.replace must NOT leave a 0-byte file or lock behind
                with patch('scene_detection.os.replace', side_effect=OSError('simulated disk hiccup')):
                    with self.assertRaises(OSError):
                        sd.publish(target, b'{"ok": 1}', replace=False)
                self.assertFalse(target.exists())
                self.assertEqual(list(root.glob('*.exfat-lock')), [])

                # Normal exFAT publish succeeds cleanly
                sd.publish(target, b'{"ok": 1}', replace=False)
                self.assertEqual(target.read_bytes(), b'{"ok": 1}')
                self.assertEqual(list(root.glob('*.exfat-lock')), [])

                # Second non-replace publish raises FileExistsError and preserves original
                with self.assertRaises(FileExistsError):
                    sd.publish(target, b'{"ok": 2}', replace=False)
                self.assertEqual(target.read_bytes(), b'{"ok": 1}')

    # --- 10. ONNX CoreML probe with safe CPU fallback (local_acoustics.py) ---
    def test_create_ort_session_prefers_coreml_and_falls_back_cleanly(self):
        calls = []

        class _FakeOrt:
            @staticmethod
            def get_available_providers():
                return ['CoreMLExecutionProvider', 'CPUExecutionProvider']

            @staticmethod
            def InferenceSession(model_path, sess_options=None, providers=None):
                calls.append(list(providers or []))
                if 'CoreMLExecutionProvider' in (providers or []):
                    raise RuntimeError('CoreML EP unsupported op')
                return ('cpu-session', model_path)

        ffmpeg_env.reset_hw_fallback_stats()
        with patch.object(la.sys, 'platform', 'darwin'), \
             patch.dict(os.environ, {'LV_DISABLE_COREML': '0'}):
            sess = la._create_ort_session(_FakeOrt, '/tmp/fake.onnx', object())
        self.assertEqual(sess, ('cpu-session', '/tmp/fake.onnx'))
        self.assertEqual(calls, [['CoreMLExecutionProvider', 'CPUExecutionProvider'], ['CPUExecutionProvider']])
        self.assertEqual(ffmpeg_env.get_hw_fallback_stats()['counts'].get('ort_coreml'), 1)

    # --- 11. T04: FFmpeg/x265 Cellar Dylib Auto-Resolution & Subprocess Env Injection ---
    def test_t04_ffmpeg_dylib_auto_resolution_and_subprocess_env(self):
        # 1. Gracefully ignores nonexistent bin_path without raising
        safe_env = ffmpeg_env.ffmpeg_subprocess_env({'CUSTOM_KEEP': '1'}, bin_path='nonexistent-bare-binary')
        self.assertEqual(safe_env, {'CUSTOM_KEEP': '1'})

        # 2. Hermetic Homebrew Cellar dylib healing picks ONLY valid 4.3/lib (excluding 4.4 lacking .217 and unrelated foo/1.0/lib)
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str)
            ff_dir = root / 'opt' / 'ffmpeg-full' / 'bin'
            ff_dir.mkdir(parents=True)
            fake_ff = ff_dir / 'ffmpeg'
            fake_fp = ff_dir / 'ffprobe'
            fake_ff.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            fake_fp.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            # 4.4 exists but lacks libx265.217.dylib (has 224 instead); unrelated foo/1.0/lib also exists
            lib_44 = root / 'Cellar' / 'x265' / '4.4' / 'lib'
            lib_44.mkdir(parents=True)
            (lib_44 / 'libx265.224.dylib').write_bytes(b'dylib224')
            lib_foo = root / 'Cellar' / 'foo' / '1.0' / 'lib'
            lib_foo.mkdir(parents=True)
            (lib_foo / 'libfoo.1.dylib').write_bytes(b'foo')
            for ver in ('4.2', '4.3'):
                lib_d = root / 'Cellar' / 'x265' / ver / 'lib'
                lib_d.mkdir(parents=True)
                (lib_d / 'libx265.217.dylib').write_bytes(b'dylib217')

            expected_lib = str(root / 'Cellar' / 'x265' / '4.3' / 'lib')
            excluded_44 = str(lib_44)
            excluded_foo = str(lib_foo)
            real_run = subprocess.run

            def _fake_run(cmd, *a, **kw):
                exe = str(cmd[0])
                args = list(cmd[1:])
                env = kw.get('env') or {}
                if exe in (str(fake_ff), str(fake_fp)):
                    fb_dirs = [p for p in str(env.get('DYLD_FALLBACK_LIBRARY_PATH', '')).split(os.pathsep) if p]
                    if expected_lib not in fb_dirs:
                        return subprocess.CompletedProcess(
                            cmd, -6, stdout='',
                            stderr='dyld[999]: Library not loaded: /opt/homebrew/opt/x265/lib/libx265.217.dylib\n',
                        )
                    if args[:1] == ['-version']:
                        pfx = 'ffprobe' if exe == str(fake_fp) else 'ffmpeg'
                        return subprocess.CompletedProcess(cmd, 0, stdout=f'{pfx} version 9.1 test\n', stderr='')
                    if args == ['-hide_banner', '-filters']:
                        return subprocess.CompletedProcess(cmd, 0, stdout=' T.. ass    libass\n', stderr='')
                    if args == ['-hide_banner', '-encoders']:
                        return subprocess.CompletedProcess(cmd, 0, stdout=' V....D libx264  H.264\n', stderr='')
                return real_run(cmd, *a, **kw)

            with patch('ffmpeg_env.sys.platform', 'darwin'), \
                 patch('ffmpeg_env.subprocess.run', side_effect=_fake_run), \
                 patch.dict(os.environ, {'LV_FFMPEG_BIN': str(fake_ff), 'LV_FFPROBE_BIN': str(fake_fp)}, clear=False):
                os.environ.pop('DYLD_FALLBACK_LIBRARY_PATH', None)
                os.environ.pop('DYLD_LIBRARY_PATH', None)
                ffmpeg_env.clear_cache()

                cand = ffmpeg_env.probe_ffmpeg_candidate(fake_ff)
                self.assertIsNotNone(cand)
                self.assertTrue(cand['has_libass'])
                self.assertTrue(cand['has_libx264'])
                self.assertTrue(cand['healed_by_dylib_fallback'])
                self.assertEqual(cand['dylib_env_var'], 'DYLD_FALLBACK_LIBRARY_PATH')
                self.assertEqual(cand['dylib_fallback_dirs'], [expected_lib])
                self.assertNotIn(excluded_44, cand['dylib_fallback_dirs'])
                self.assertNotIn(excluded_foo, cand['dylib_fallback_dirs'])

                info = ffmpeg_env.ffmpeg_resolution_info()
                self.assertEqual(info['ffmpeg'], str(fake_ff))
                self.assertEqual(info['ffprobe'], str(fake_fp))
                self.assertTrue(info['healed_by_dylib_fallback'])
                self.assertEqual(info['dylib_fallback_dirs'], [expected_lib])
                self.assertNotIn(excluded_44, info['dylib_fallback_dirs'])
                self.assertNotIn(excluded_foo, info['dylib_fallback_dirs'])

                sub_env = ffmpeg_env.ffmpeg_subprocess_env({'KEEP_ME': 'yes'})
                self.assertEqual(sub_env['KEEP_ME'], 'yes')
                self.assertIn(expected_lib, sub_env['DYLD_FALLBACK_LIBRARY_PATH'].split(os.pathsep))
                self.assertIn(str(ff_dir), sub_env['PATH'].split(os.pathsep))

                # Self-healing os.environ must NOT mask healed_by_dylib_fallback after clear_cache()
                ffmpeg_env.clear_cache()
                info2 = ffmpeg_env.ffmpeg_resolution_info()
                self.assertTrue(info2['healed_by_dylib_fallback'])
                self.assertEqual(info2['dylib_fallback_dirs'], [expected_lib])
            ffmpeg_env.clear_cache()

        # 3. Real host ffmpeg-full check (when installed on this machine) without manual DYLD_LIBRARY_PATH
        real_ff_full = Path('/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg')
        if real_ff_full.is_file():
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('LV_FFMPEG_BIN', None)
                os.environ.pop('LV_FFPROBE_BIN', None)
                os.environ.pop('DYLD_LIBRARY_PATH', None)
                os.environ.pop('DYLD_FALLBACK_LIBRARY_PATH', None)
                ffmpeg_env.clear_cache()
                info = ffmpeg_env.ffmpeg_resolution_info()
                self.assertEqual(info['ffmpeg'], str(real_ff_full))
                cand = ffmpeg_env.probe_ffmpeg_candidate(real_ff_full)
                self.assertTrue(cand and cand['has_libass'] and cand['has_libx264'])
                res = ffmpeg_env.run_ffmpeg(['-hide_banner', '-version'], raw=True, capture_output=True, check=True)
                self.assertEqual(res.returncode, 0)
            ffmpeg_env.clear_cache()


if __name__ == '__main__':
    unittest.main()
