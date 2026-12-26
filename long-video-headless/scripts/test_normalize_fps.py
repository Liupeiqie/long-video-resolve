"""Unit and real-FFmpeg tests for pre-intake >30fps normalization (`normalize_fps.py`)."""
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from ffmpeg_env import ffprobe_bin, run_ffmpeg, run_ffprobe
import normalize_fps as nf


def _make_cfr_video(dest: Path, rate_str: str, frames: int, *, with_audio: bool = True) -> Path:
    rate = Fraction(rate_str)
    cmd = [
        '-y',
        '-f', 'lavfi', '-i', f'testsrc2=size=160x120:rate={rate_str}',
    ]
    if with_audio:
        cmd.extend(['-f', 'lavfi', '-i', 'aevalsrc=0.08*sin(2*PI*220*t)|0.06*sin(2*PI*330*t):s=48000'])
    cmd.extend(['-frames:v', str(frames), '-t', f'{float(Fraction(frames, rate)):.9f}'])
    cmd.extend(['-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-threads:v', '2'])
    if rate in nf.STANDARD_NTSC_RATES:
        cmd.extend(['-video_track_timescale', str(rate.numerator)])
    if with_audio:
        cmd.extend(['-c:a', 'pcm_s16le'])
    else:
        cmd.append('-an')
    cmd.append(str(dest))
    run_ffmpeg(cmd, timeout=60, capture_output=True)
    return dest


class NormalizeFpsTests(unittest.TestCase):
    def test_plan_rules_option_a(self):
        for rate_str in ('24', '25', '30', '24000/1001', '30000/1001'):
            plan = nf.plan_fps_normalization(Fraction(rate_str))
            self.assertEqual(plan['action'], 'skip')
            self.assertEqual(plan['divisor'], 1)
            self.assertEqual(plan['target_rate'], Fraction(rate_str))

        expected_pairs = [
            ('50', '25', 2),
            ('60', '30', 2),
            ('48', '24', 2),
            ('60000/1001', '30000/1001', 2),
            ('48000/1001', '24000/1001', 2),
        ]
        for src_r, dst_r, div in expected_pairs:
            plan = nf.plan_fps_normalization(Fraction(src_r))
            self.assertEqual(plan['action'], 'downsample')
            self.assertEqual(plan['divisor'], div)
            self.assertEqual(plan['target_rate'], Fraction(dst_r))

        with self.assertRaisesRegex(ValueError, '无法按整数倍抽帧'):
            nf.plan_fps_normalization(Fraction(55, 1))

    def test_skip_when_fps_le_30_leaves_source_untouched(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rate_str, frames in (('25', 50), ('30000/1001', 60)):
                with self.subTest(rate=rate_str):
                    src = _make_cfr_video(root / f'src-{rate_str.replace("/", "_")}.mov', rate_str, frames)
                    before_sha = sha256(src.read_bytes()).hexdigest()
                    out_target = root / 'should-not-exist.mov'
                    rep = nf.normalize_fps(src, out_target, verify_source_sha256=True)
                    self.assertEqual(rep['status'], 'skipped')
                    self.assertEqual(rep['action'], 'skip')
                    self.assertEqual(rep['output'], str(src.resolve()))
                    self.assertFalse(out_target.exists())
                    self.assertEqual(sha256(src.read_bytes()).hexdigest(), before_sha)

    def test_downsample_50_60_and_5994_exact_frames_pts_and_readonly_source(self):
        cases = [
            ('50', '25', 100, 50),
            ('50', '25', 101, 51),  # odd frame count -> ceil(101/2) = 51
            ('60', '30', 90, 45),
            ('60000/1001', '30000/1001', 90, 45),
        ]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, (src_rate, dst_rate, src_frames, exp_frames) in enumerate(cases):
                with self.subTest(src_rate=src_rate, src_frames=src_frames):
                    src = _make_cfr_video(root / f'case-{idx}.mov', src_rate, src_frames)
                    before_sha = sha256(src.read_bytes()).hexdigest()
                    dst = root / f'case-{idx}-out.mov'

                    check = nf.normalize_fps(src, dst, check_only=True)
                    self.assertEqual(check['status'], 'needs-normalize')
                    self.assertEqual(check['expected_output_frames'], exp_frames)
                    self.assertFalse(dst.exists())

                    rep = nf.normalize_fps(src, dst, verify_source_sha256=True)
                    self.assertEqual(rep['status'], 'normalized')
                    self.assertEqual(rep['source_rate'], src_rate)
                    self.assertEqual(rep['target_rate'], dst_rate)
                    self.assertEqual(rep['source_frames'], src_frames)
                    self.assertEqual(rep['output_frames'], exp_frames)
                    self.assertTrue(dst.is_file())
                    self.assertEqual(sha256(src.read_bytes()).hexdigest(), before_sha)

                    if Fraction(dst_rate) in nf.STANDARD_NTSC_RATES:
                        pts_proc = run_ffprobe([
                            '-v', 'error', '-select_streams', 'v:0',
                            '-show_frames', '-show_entries', 'frame=best_effort_timestamp',
                            '-of', 'csv=p=0', str(dst),
                        ], timeout=30, text=True)
                        pts = [int(line.split(',')[0]) for line in pts_proc.stdout.splitlines() if line.strip()]
                        self.assertEqual(pts, [i * 1001 for i in range(exp_frames)])

    def test_rejects_same_output_path_and_vfr_input(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src50 = _make_cfr_video(root / 'src50.mov', '50', 50)
            with self.assertRaisesRegex(ValueError, '不能与源片路径相同'):
                nf.normalize_fps(src50, src50)

            # Build a genuine VFR file (two frames with unequal durations via concat demuxer)
            f1 = root / 'f1.png'
            f2 = root / 'f2.png'
            run_ffmpeg(['-y', '-f', 'lavfi', '-i', 'color=c=red:s=160x120:d=0.1', '-frames:v', '1', str(f1)], capture_output=True)
            run_ffmpeg(['-y', '-f', 'lavfi', '-i', 'color=c=blue:s=160x120:d=0.1', '-frames:v', '1', str(f2)], capture_output=True)
            concat = root / 'vfr.txt'
            concat.write_text(f"file '{f1}'\nduration 0.04\nfile '{f2}'\nduration 0.13\nfile '{f2}'\n", encoding='utf-8')
            vfr = root / 'vfr.mp4'
            run_ffmpeg([
                '-y', '-f', 'concat', '-safe', '0', '-i', str(concat),
                '-fps_mode', 'vfr', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(vfr),
            ], capture_output=True)
            with self.assertRaisesRegex(ValueError, 'VFR|非标'):
                nf.probe_video_grid(vfr)

    def test_cli_check_only_json(self):
        with TemporaryDirectory() as tmp:
            src = _make_cfr_video(Path(tmp) / 'clip50.mov', '50', 50, with_audio=False)
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / 'normalize_fps.py'), '--input', str(src), '--check-only'],
                capture_output=True, text=True, timeout=60, check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload['status'], 'needs-normalize')
            self.assertEqual(payload['target_rate'], '25')


if __name__ == '__main__':
    unittest.main()
