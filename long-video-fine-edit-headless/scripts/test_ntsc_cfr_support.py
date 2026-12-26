"""Real NTSC CFR replay, PCM trim, lossless master, render_video, and Resolve settings matching."""
from fractions import Fraction
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

import numpy as np

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import fine_runtime
from fine_runtime import record, resolve_media_binary
import fine_headless_integrity as integrity
from fine_media import render_pcm, render_master, render_video, sample
from fine_probe_evidence import _frame_rms
from fine_review_resolve import verify_project_settings
from fine_audio_rules import PADDING_MS
from fine_speech_silence import POLICY as SILENCE_POLICY, silence_boundaries, silence_plan


class _FakeResolveProject:
    def __init__(self, settings):
        self._settings = dict(settings)

    def GetSetting(self, key):
        return self._settings.get(key)


class NtscFineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        cls.root = Path(cls.temp.name)
        cls.ffmpeg = resolve_media_binary('ffmpeg')
        cls.ffprobe = resolve_media_binary('ffprobe')
        cls.sources = {}
        for raw in ('60000/1001', '30000/1001'):
            rate = Fraction(raw)
            source = cls.root / f'source-{rate.numerator}.mov'
            subprocess.run([
                cls.ffmpeg, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                f'testsrc2=size=160x120:rate={raw}', '-f', 'lavfi', '-i',
                'aevalsrc=0.08*sin(2*PI*233*t)|0.06*sin(2*PI*317*t):s=48000',
                '-frames:v', '90', '-t', f'{float(90 / rate):.12f}',
                '-c:v', 'libx264', '-threads:v', '2', '-video_track_timescale', str(rate.numerator),
                '-c:a', 'pcm_s16le', str(source),
            ], check=True, capture_output=True, timeout=60)
            cls.sources[raw] = source

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def provenance(self, raw, sr=48000):
        source = self.sources[raw]
        rate = Fraction(raw)
        a, b = 7, 68  # Neither cut is on the NTSC 48kHz five-frame sample grid.
        derived = self.root / f'derived-{rate.numerator}-{sr}.wav'
        edges = [round(Fraction(x * sr, rate)) for x in (a, b)]
        subprocess.run([
            self.ffmpeg, '-nostdin', '-v', 'error', '-y', '-i', str(source), '-map', '0:a:0',
            '-af', f'aresample={sr},atrim=start_sample={edges[0]}:end_sample={edges[1]},asetpts=PTS-STARTPTS,volume=2.5dB',
            '-ar', str(sr), '-ac', '2', '-c:a', 'pcm_s16le', str(derived),
        ], check=True, capture_output=True, timeout=30)
        segment = {'ordinal': 1, 'video': record(source), 'video_rate': raw, 'video_frames': 90}
        row = {
            'source': segment['video'],
            'derived': record(derived),
            'source_frames': [a, b],
            'recipe': {'kind': 'pcm-trim-gain-v1', 'sample_rate': sr, 'channels': 2, 'gain_db': 2.5},
            'tool': record(Path(self.ffmpeg).resolve()),
        }
        return row, {'segments': [segment]}, edges

    def test_replay_rounded_endpoints_and_exact_derived_frame_mapping(self):
        for raw in self.sources:
            for sr in (16000, 44100, 48000):
                with self.subTest(rate=raw, sr=sr):
                    row, handoff, edges = self.provenance(raw, sr)
                    self.assertNotEqual(Fraction(7 * sr, Fraction(raw)).denominator, 1)
                    verified = integrity.verify_audio_provenance(row, handoff)
                    self.assertEqual(verified['verification'], 'restricted-transform-replayed')
                    with wave.open(row['derived']['path'], 'rb') as pcm:
                        self.assertEqual(pcm.getnframes(), edges[1] - edges[0])
                    snapshot = {'settings': {'timelineFrameRate': raw}, 'tracks': {'audio': [
                        {'track': 1, 'path': row['derived']['path'], 'src': 1, 'start': 0, 'end': 53},
                    ]}}
                    resolved, unknown = integrity.resolve_placements(handoff, snapshot, {}, [row])
                    self.assertFalse(unknown)
                    self.assertEqual(resolved[0]['src'], [8, 61])
                    # Frame correspondence is still exact: no rounding a mapping beyond its declared source.
                    snapshot['tracks']['audio'][0]['end'] = 70
                    with self.assertRaisesRegex(ValueError, '派生音频映射须精确覆盖'):
                        integrity.resolve_placements(handoff, snapshot, {}, [row])

    def test_modified_pcm_is_rejected_even_with_updated_hash(self):
        for raw in self.sources:
            with self.subTest(rate=raw):
                row, handoff, _ = self.provenance(raw)
                path = Path(row['derived']['path'])
                with wave.open(str(path), 'rb') as pcm:
                    params = pcm.getparams()
                    data = bytearray(pcm.readframes(pcm.getnframes()))
                data[100] ^= 1  # Valid WAV, same extent; one changed sample must fail replay.
                with wave.open(str(path), 'wb') as pcm:
                    pcm.setparams(params)
                    pcm.writeframes(data)
                row['derived'] = record(path)
                with self.assertRaisesRegex(ValueError, '派生PCM与受限处理链不一致'):
                    integrity.verify_audio_provenance(row, handoff)
        # Integer FPS retains the original exact-divisibility interlock at 44.1kHz.
        row, handoff, _ = self.provenance('60000/1001', 44100)
        handoff['segments'][0]['video_rate'] = '24'
        with self.assertRaisesRegex(ValueError, '不在样本网格'):
            integrity.verify_audio_provenance(row, handoff)

    def test_real_fine_pcm_trim_matches_sample_grid(self):
        def command(argv, **kwargs):
            return subprocess.check_output([str(x) for x in argv], timeout=60)

        runtime = SimpleNamespace(render_environment={'ffmpeg': {'path': self.ffmpeg}}, command=command, ref=record)
        for raw, source in self.sources.items():
            with self.subTest(rate=raw):
                rate = Fraction(raw)
                frames = 61
                snapshot = {
                    'fingerprint': raw,
                    'settings': {'timelineFrameRate': raw},
                    'main_frames': frames,
                    'tracks': {'audio': [{'track': 1, 'start': 0, 'end': frames, 'src': 7, 'path': str(source)}]},
                }
                dest = self.root / f'isolated-{rate.numerator}.wav'
                render_pcm(runtime, snapshot, 1, dest)
                start = sample(7, rate)
                count = sample(frames, rate)
                expected = subprocess.check_output([
                    self.ffmpeg, '-v', 'error', '-i', str(source), '-map', '0:a:0',
                    '-af', f'atrim=start_sample={start}:end_sample={start + count}',
                    '-c:a', 'pcm_s32le', '-f', 's32le', '-',
                ], timeout=30)
                with wave.open(str(dest), 'rb') as pcm:
                    self.assertEqual(pcm.getnframes(), count)
                    self.assertEqual(pcm.readframes(count), expected)

    def test_sample_still_accepts_fractional_frame_coordinates(self):
        # 5.3 near-cut peak inspection passes float frame positions; keep float support intact.
        self.assertEqual(sample(10.5, Fraction(30000, 1001)), round(Fraction('10.5') * 48000 / Fraction(30000, 1001)))

    def test_cumulative_rms_and_rough_cue_silence_policy_without_500ms_exemption(self):
        self.assertEqual(SILENCE_POLICY, 'headless-rough-cue-audio-v8')
        for raw in self.sources:
            with self.subTest(rate=raw):
                rate = Fraction(raw)
                frames = 6000
                sr = 16000
                signal = np.zeros(round(frames * sr / rate), dtype=np.float32)
                last_start = round((frames - 1) * sr / rate)
                signal[last_start:] = 0.25
                levels = _frame_rms(signal, sr, rate)
                self.assertEqual(len(levels), frames)
                self.assertEqual(np.flatnonzero(levels).tolist(), [frames - 1])

                # v8 policy: NO 500ms exemption; rough-cut cue groups are protected,
                # and even short inter-cue silent gaps (e.g., 10 frames < 500ms) remain removable candidates.
                padding = math.ceil(rate * Fraction(PADDING_MS, 1000))
                a, b = 30, 70
                gap_start = b + 6
                gap_end = gap_start + 10  # < 500ms at both 29.97 and 59.94 fps
                c = gap_end + padding
                d = c + 40
                snapshot = {
                    'settings': {'timelineFrameRate': raw},
                    'main_frames': d + 30,
                    'start': 0,
                    'end': d + 30,
                    'markers': {},
                    'tracks': {
                        'video': [],
                        'audio': [],
                        'subtitle': [{'start': a, 'end': b}, {'start': c, 'end': d}],
                    },
                }
                speech = [
                    {'start': math.ceil(a * 16000 / rate), 'end': math.floor(b * 16000 / rate)},
                    {'start': math.ceil(c * 16000 / rate), 'end': math.floor(d * 16000 / rate)},
                ]
                rough_groups = [
                    {'cue_id': 's1-c1', 'frames': [a, b]},
                    {'cue_id': 's1-c2', 'frames': [c, d]},
                ]
                _, _, blocked = silence_boundaries(snapshot, speech, rough_groups)
                self.assertTrue(blocked[a:b + 6].all())
                self.assertFalse(blocked[gap_start:gap_end].any())
                with patch('fine_speech_silence.predict', return_value={}):
                    _, plan = silence_plan(snapshot, speech, {'protected': [], 'pending_sounds': []}, [], rough_groups=rough_groups)
                self.assertIn([gap_start, gap_end], plan['remove_frames'])
                self.assertNotIn('minimum_blue_ms', plan['checks'])

    def test_real_fine_lossless_master_and_render_video_ntsc(self):
        for raw, source in self.sources.items():
            with self.subTest(rate=raw):
                rate = Fraction(raw)
                run = self.root / f'render-{rate.numerator}'
                run.mkdir()

                def command(argv, *, cwd=None, **kwargs):
                    return subprocess.check_output([str(x) for x in argv], cwd=cwd, timeout=60)

                runtime = SimpleNamespace(
                    run=run,
                    ref=record,
                    command=command,
                    render_environment={
                        'ffmpeg': {'path': self.ffmpeg},
                        'ffprobe': {'path': self.ffprobe},
                    },
                )
                rows = [
                    {'track': 1, 'path': str(source), 'start': 0, 'end': 31, 'src': 7},
                    {'track': 1, 'path': str(source), 'start': 31, 'end': 61, 'src': 44},
                ]
                snapshot = {
                    'fingerprint': raw,
                    'settings': {
                        'timelineFrameRate': raw,
                        'timelineResolutionWidth': 160,
                        'timelineResolutionHeight': 120,
                    },
                    'main_frames': 61,
                    'sources': {str(source): record(source)},
                    'tracks': {'video': rows, 'audio': rows, 'subtitle': []},
                }
                master = render_master(runtime, snapshot)
                self.assertEqual(master.suffix, '.mov')
                ref, info = render_video(runtime, snapshot, master, None, run / 'out.mp4')
                video, = [s for s in info['streams'] if s['codec_type'] == 'video']
                self.assertEqual(Fraction(video['avg_frame_rate']), rate)
                self.assertEqual(Fraction(video['time_base']), Fraction(1, rate.numerator))
                self.assertEqual(int(video['nb_read_frames']), 61)
                frames = subprocess.check_output([
                    self.ffprobe, '-v', 'error',
                    '-select_streams', 'v:0', '-show_frames', '-show_entries', 'frame=best_effort_timestamp',
                    '-of', 'csv=p=0', ref['path'],
                ], timeout=30).decode().splitlines()
                pts = [int(line.split(',')[0]) for line in frames if line and line.split(',')[0].isdigit()]
                self.assertEqual(pts, [i * 1001 for i in range(61)])

    def test_verify_project_settings_accepts_resolve_ntsc_decimal_labels(self):
        cases = [
            ('29.97', '30000/1001'),
            ('29.97 DF', '30000/1001'),
            ('59.94', '60000/1001'),
            ('23.976', '24000/1001'),
            ('25', '25'),
            ('30', '30/1'),
        ]
        for resolve_val, snap_val in cases:
            with self.subTest(resolve=resolve_val, snapshot=snap_val):
                proj = _FakeResolveProject({
                    'timelineFrameRate': resolve_val,
                    'timelineResolutionWidth': '1920',
                    'timelineResolutionHeight': '1080',
                })
                snap = {'settings': {
                    'timelineFrameRate': snap_val,
                    'timelineResolutionWidth': 1920,
                    'timelineResolutionHeight': 1080,
                }}
                verify_project_settings(proj, snap)

        mismatch_proj = _FakeResolveProject({
            'timelineFrameRate': '25',
            'timelineResolutionWidth': '1920',
            'timelineResolutionHeight': '1080',
        })
        mismatch_snap = {'settings': {
            'timelineFrameRate': '30000/1001',
            'timelineResolutionWidth': 1920,
            'timelineResolutionHeight': 1080,
        }}
        with self.assertRaisesRegex(ValueError, 'timelineFrameRate'):
            verify_project_settings(mismatch_proj, mismatch_snap)


if __name__ == '__main__':
    unittest.main()
