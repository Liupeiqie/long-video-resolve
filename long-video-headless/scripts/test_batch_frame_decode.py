#!/usr/bin/env python3
"""Unit tests for F12 decode_exact_frame_rgb_batch output-equivalence & fail-closed contracts."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from evidence_integrity import (
    FrameDecodeError,
    decode_exact_frame_rgb,
    decode_exact_frame_rgb_batch,
)


def _make_synthetic_cfr_mp4(dest: Path, *, frames: int, fps: int = 25, ts_offset_s: float = 0.0) -> Path:
    """Create a deterministic CFR MP4 where every frame renders its unique frame index via testsrc2."""
    cmd = [
        'ffmpeg', '-v', 'error', '-nostdin', '-y',
        '-f', 'lavfi', '-i', f'testsrc2=s=320x180:r={fps}:d={frames / fps:.6f}',
        '-frames:v', str(frames),
        '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '18', '-g', '15', '-pix_fmt', 'yuv420p',
    ]
    if ts_offset_s > 0.0:
        cmd += ['-output_ts_offset', f'{ts_offset_s:.3f}']
    cmd.append(str(dest))
    subprocess.run(cmd, check=True, timeout=60)
    return dest


class BatchFrameDecodeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory()
        root = Path(cls._td.name)
        cls.zero_pts_mp4 = _make_synthetic_cfr_mp4(root / 'zero_pts.mp4', frames=36, fps=25, ts_offset_s=0.0)
        cls.nonzero_pts_mp4 = _make_synthetic_cfr_mp4(root / 'nonzero_pts.mp4', frames=30, fps=25, ts_offset_s=12.4)
        cls.long_threshold_mp4 = _make_synthetic_cfr_mp4(root / 'threshold_520.mp4', frames=520, fps=50, ts_offset_s=0.0)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def test_clause_1_and_5_full_frame_byte_parity_duplicates_and_out_of_order(self) -> None:
        """Every frame 0..N-1, duplicates, and out-of-order sequences match decode_exact_frame_rgb byte-for-byte."""
        all_frames = list(range(36))
        single_bytes = {f: decode_exact_frame_rgb(self.zero_pts_mp4, f, 25.0, 240, 135).tobytes() for f in all_frames}
        # Ensure consecutive frames actually differ in our synthetic clip
        self.assertGreater(len(set(single_bytes.values())), 30)

        # Full sequential sweep with small chunk_size=7 and multi-worker pool
        batch_all = decode_exact_frame_rgb_batch(
            self.zero_pts_mp4, all_frames, 25.0, 240, 135, chunk_size=7, max_workers=3
        )
        self.assertEqual(len(batch_all), 36)
        for f, im in zip(all_frames, batch_all):
            self.assertEqual(im.tobytes(), single_bytes[f], f'Byte mismatch at frame {f}')

        # Out-of-order + duplicates + first (0) + last (35)
        tricky = [35, 0, 17, 35, 4, 0, 17, 29, 1, 35]
        batch_tricky = decode_exact_frame_rgb_batch(
            self.zero_pts_mp4, tricky, 25.0, 240, 135, chunk_size=4, max_workers=2
        )
        self.assertEqual([im.tobytes() for im in batch_tricky], [single_bytes[f] for f in tricky])
        # Distinct PIL.Image instances for duplicate positions
        self.assertIsNot(batch_tricky[0], batch_tricky[3])
        # Empty request returns []
        self.assertEqual(decode_exact_frame_rgb_batch(self.zero_pts_mp4, [], 25.0), [])

    def test_clause_2_nonzero_pts_and_error_semantics(self) -> None:
        """Non-zero PTS parity plus negative frame, missing file, and out-of-bounds FrameDecodeError parity."""
        req = [29, 0, 1, 14, 28, 0]
        singles = [decode_exact_frame_rgb(self.nonzero_pts_mp4, f, 25.0, 160, 90).tobytes() for f in req]
        batched = [im.tobytes() for im in decode_exact_frame_rgb_batch(self.nonzero_pts_mp4, req, 25.0, 160, 90, chunk_size=3)]
        self.assertEqual(batched, singles)

        # Negative frame raises FrameDecodeError even before checking file existence
        with self.assertRaisesRegex(FrameDecodeError, 'negative frame index'):
            decode_exact_frame_rgb_batch('/nonexistent/file.mp4', [5, -1, 2], 25.0)

        # Missing file raises FrameDecodeError
        with self.assertRaisesRegex(FrameDecodeError, 'video file does not exist'):
            decode_exact_frame_rgb_batch('/nonexistent/file.mp4', [0, 1], 25.0)

        # Out-of-bounds frame mixed inside valid frames MUST fail-closed (never shift or drop!)
        with self.assertRaises(FrameDecodeError):
            decode_exact_frame_rgb_batch(self.zero_pts_mp4, [0, 99999, 5], 25.0)

    def test_clause_3_hw_threshold_500_and_cpu_fallback(self) -> None:
        """Batch crossing the 500-frame HW threshold matches single-frame decode and falls back cleanly on HW error."""
        cross_req = [519, 0, 499, 500, 501, 250, 500]
        singles = [decode_exact_frame_rgb(self.long_threshold_mp4, f, 50.0, 240, 135).tobytes() for f in cross_req]
        batched = [im.tobytes() for im in decode_exact_frame_rgb_batch(self.long_threshold_mp4, cross_req, 50.0, 240, 135)]
        self.assertEqual(batched, singles)

        # Simulate VideoToolbox failure -> force_hw=None falls back to CPU cleanly, force_hw=True raises FrameDecodeError!
        orig_run = subprocess.run

        def fail_vt(cmd, *a, **kw):
            if isinstance(cmd, list) and 'videotoolbox' in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr=b'vt simulated error')
            return orig_run(cmd, *a, **kw)

        with patch('evidence_integrity.subprocess.run', side_effect=fail_vt):
            fb = [im.tobytes() for im in decode_exact_frame_rgb_batch(self.long_threshold_mp4, [500, 510], 50.0, 240, 135, force_hw=None)]
            cpu_ref = [decode_exact_frame_rgb(self.long_threshold_mp4, f, 50.0, 240, 135, force_hw=False).tobytes() for f in (500, 510)]
            self.assertEqual(fb, cpu_ref)
            with self.assertRaisesRegex(FrameDecodeError, 'videotoolbox error'):
                decode_exact_frame_rgb_batch(self.long_threshold_mp4, [500, 510], 50.0, 240, 135, force_hw=True)

    def test_clause_4_timeout_and_short_read_fail_closed(self) -> None:
        """Timeout and truncated rawvideo output MUST raise FrameDecodeError (never partial/placeholder)."""
        with patch('evidence_integrity.subprocess.run', side_effect=subprocess.TimeoutExpired(['ffmpeg'], 1)):
            with self.assertRaises(FrameDecodeError):
                decode_exact_frame_rgb_batch(self.zero_pts_mp4, [0, 5, 10], 25.0, force_hw=False, timeout=1)

        orig_run = subprocess.run

        def truncate_second_output(cmd, *a, **kw):
            res = orig_run(cmd, *a, **kw)
            # Corrupt the last rawvideo file written by multi-output ffmpeg
            rgb_outs = [Path(tok) for tok in cmd if isinstance(tok, str) and tok.endswith('.rgb')]
            if rgb_outs:
                rgb_outs[-1].write_bytes(b'\x00' * 100)
            return res

        with patch('evidence_integrity.subprocess.run', side_effect=truncate_second_output):
            with self.assertRaisesRegex(FrameDecodeError, 'short read'):
                decode_exact_frame_rgb_batch(self.zero_pts_mp4, [0, 5, 10], 25.0, force_hw=False)

    def test_clause_3b_hw_exit_zero_short_read_falls_back_to_cpu_identically(self) -> None:
        """Exit-0 VideoToolbox short read falls back to CPU identically across 1-frame and multi-frame batches for both force_hw=None and force_hw=True."""
        orig_run = subprocess.run

        def hw_short_read_exit_zero(cmd, *a, **kw):
            if isinstance(cmd, list) and 'videotoolbox' in cmd:
                rgb_outs = [Path(tok) for tok in cmd if isinstance(tok, str) and tok.endswith('.rgb')]
                if rgb_outs:
                    # Multi-frame batch path: first frame ok (simulate via CPU or empty), second frame short read, exit 0!
                    for idx_o, rp in enumerate(rgb_outs):
                        rp.write_bytes(b'\x00' * 64 if idx_o == len(rgb_outs) - 1 else b'\x00' * 64)
                    return subprocess.CompletedProcess(cmd, 0, stdout=b'', stderr=b'')
                # Single-frame stdout path: exit 0 with truncated stdout
                return subprocess.CompletedProcess(cmd, 0, stdout=b'\x00' * 64, stderr=b'')
            return orig_run(cmd, *a, **kw)

        cpu_500 = decode_exact_frame_rgb(self.long_threshold_mp4, 500, 50.0, 160, 90, force_hw=False).tobytes()
        cpu_510 = decode_exact_frame_rgb(self.long_threshold_mp4, 510, 50.0, 160, 90, force_hw=False).tobytes()

        with patch('evidence_integrity.subprocess.run', side_effect=hw_short_read_exit_zero):
            for mode in (None, True):
                single_500 = decode_exact_frame_rgb(self.long_threshold_mp4, 500, 50.0, 160, 90, force_hw=mode).tobytes()
                single_510 = decode_exact_frame_rgb(self.long_threshold_mp4, 510, 50.0, 160, 90, force_hw=mode).tobytes()
                batch_1 = [im.tobytes() for im in decode_exact_frame_rgb_batch(self.long_threshold_mp4, [500], 50.0, 160, 90, force_hw=mode)]
                batch_2 = [im.tobytes() for im in decode_exact_frame_rgb_batch(self.long_threshold_mp4, [500, 510], 50.0, 160, 90, force_hw=mode)]
                self.assertEqual(single_500, cpu_500)
                self.assertEqual(single_510, cpu_510)
                self.assertEqual(batch_1, [cpu_500])
                self.assertEqual(batch_2, [cpu_500, cpu_510])


    def test_T01_resource_defaults_and_all_decode_commands(self):
        import concurrent.futures
        import evidence_integrity as ei
        original_chunk = ei._decode_chunk_to_bytes
        original_run = subprocess.run
        for resolution,limit in (((3840,2160),3),((1920,1080),4),(None,4)):
            chunks=[];workers=[]
            def chunk(*args,**kw):
                chunks.append(len(args[1]))
                return original_chunk(*args,**kw)
            def pool(*args,**kw):
                workers.append(kw['max_workers'])
                return original_pool(*args,**kw)
            original_pool=concurrent.futures.ThreadPoolExecutor
            with patch.dict(os.environ,{'LV_FRAME_BATCH_CHUNK_SIZE':'','LV_FRAME_BATCH_MAX_WORKERS':''}), \
                 patch.object(ei,'_probe_video_resolution',return_value=resolution), \
                 patch.object(ei,'_decode_chunk_to_bytes',side_effect=chunk), \
                 patch.object(concurrent.futures,'ThreadPoolExecutor',side_effect=pool):
                ei.decode_exact_frame_rgb_batch(self.zero_pts_mp4,list(range(12)),25,width=32,height=18,force_hw=False)
            self.assertLessEqual(max(chunks),limit)
            self.assertEqual(workers,[2])
        for env in ('LV_FRAME_BATCH_CHUNK_SIZE','LV_FRAME_BATCH_MAX_WORKERS'):
            for value in ('0','abc','-1','1.5'):
                with patch.dict(os.environ,{env:value}),self.assertRaises(ValueError):
                    ei.decode_exact_frame_rgb_batch(self.zero_pts_mp4,[0,1],25)
        with patch.dict(os.environ,{'LV_FRAME_BATCH_CHUNK_SIZE':'2','LV_FRAME_BATCH_MAX_WORKERS':'1'}), \
             patch.object(ei,'_decode_chunk_to_bytes',wraps=original_chunk) as decoder:
            ei.decode_exact_frame_rgb_batch(self.zero_pts_mp4,[0,1,2,3],25,32,18,force_hw=False)
            self.assertEqual([len(c.args[1]) for c in decoder.call_args_list],[2,2])
        commands=[]
        def check_run(cmd,*a,**kw):
            if '-i' in cmd:
                self.assertNotIn('preexec_fn',kw)
                self.assertIn('-filter_threads',cmd)
                self.assertEqual(cmd[cmd.index('-filter_threads')+1],'1')
                start=0
                for idx,token in enumerate(cmd):
                    if token=='-i':
                        opts=cmd[start:idx]
                        self.assertIn('-threads',opts)
                        self.assertEqual(opts[opts.index('-threads')+1],'1')
                        start=idx+2
                commands.append(cmd)
                if 'videotoolbox' in cmd:
                    raise subprocess.CalledProcessError(1,cmd,stderr=b'synthetic hardware failure')
            return original_run(cmd,*a,**kw)
        with patch.object(ei.subprocess,'run',side_effect=check_run):
            ei.decode_exact_frame_rgb(self.long_threshold_mp4,500,50,32,18)
            for frames in ([500],[500,510],[0,1]):
                ei.decode_exact_frame_rgb_batch(self.long_threshold_mp4,frames,50,32,18,chunk_size=3)
        self.assertTrue(any('videotoolbox' in c for c in commands))
        self.assertTrue(any('videotoolbox' not in c for c in commands))


if __name__ == '__main__':
    unittest.main()
