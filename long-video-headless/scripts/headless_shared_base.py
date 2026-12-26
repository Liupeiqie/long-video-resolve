#!/usr/bin/env python3
"""Headless FFmpeg RC19 black-group shared-base assembler (original + padded black).

Never mutates adopted 02.otio or original anchors. Zero Resolve SDK dependency.
Implements cumulative-boundary audio sample accounting (zero rational-fps drift),
02-axis split-cut mapping, and explicit two-stage verification:
  - Stage A: exact lossless intermediate verification (frames, PCM samples, pixels, zero PCM)
  - Stage B: final lossy H.265 Main + AAC QuickTime MOV verification.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from frame_rates import (ntsc_mov_timescale_args, STANDARD_NTSC_RATES, cfr_copy_grid_args,
                         lossless_cfr_suffix as _lossless_suffix, lossless_cfr_mux_args as _lossless_mux_args)
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import wave

import numpy as np
import opentimelineio as otio

from course_plan import load, require, safe_link_or_copy, safe_replace, sha
from course_workflow import write
from delivery_plan import bound_file, record
from ffmpeg_env import (
    ffmpeg_bin as _env_ffmpeg_bin,
    ffprobe_bin as _env_ffprobe_bin,
    filter_complex_script_flag,
    probe_media as _env_probe_media,
    record_hw_fallback,
    run_ffmpeg as _env_run_ffmpeg,
    run_ffprobe as _env_run_ffprobe,
)
from resolve_revision import digest
import shared_padding

BLACK_LUMA_LIMITED = 16
BLACK_CHROMA_LIMITED = 128
STAGE_B_BLACK_MEAN_MAX = 18.0
STAGE_B_BLACK_PIXEL_MAX = 22.0
STAGE_B_SILENCE_MAX_DBFS = -65.0
STAGE_B_FRAME_MAE_MAX = 8.0
STAGE_B_AUDIO_CORR_MIN = 0.99
MAX_MOV_BYTES = 2_000_000_000

MARKER_STYLE = {
    'black': ('RED', '补黑屏'),
}

_HEVC_ENCODER_CACHE: dict[str, str] = {}


def _ffmpeg_bin() -> str:
    return _env_ffmpeg_bin()


def _ffprobe_bin() -> str:
    return _env_ffprobe_bin()


def _concat_quote(path: Path) -> str:
    escaped = path.as_posix().replace("'", "'\\''")
    return f"file '{escaped}'\n"


def _ffmpeg(args, *, timeout=7200, capture_output=False, cwd=None):
    return _env_run_ffmpeg(
        args,
        timeout=timeout,
        capture_output=capture_output,
        cwd=cwd,
    )


def _ffprobe(path: Path) -> dict:
    return _env_probe_media(path, timeout=60)


def _smoke_test_hevc_encoder(codec: str) -> bool:
    """Verify an HEVC encoder can actually encode a 5-frame Main-profile MOV on this host."""
    try:
        with TemporaryDirectory() as tmp_str:
            out = Path(tmp_str) / 'probe.mov'
            codec_args = ['-c:v', codec]
            if codec == 'hevc_videotoolbox':
                codec_args += ['-allow_sw', '0']
            elif codec == 'hevc_nvenc':
                codec_args += ['-preset', 'p5']
            elif codec == 'libx265':
                codec_args += ['-preset', 'fast']
            args = [
                '-f', 'lavfi', '-i', 'color=c=gray:s=160x120:r=25',
                '-frames:v', '5', *codec_args,
                '-profile:v', 'main', '-pix_fmt', 'yuv420p',
                '-b:v', '2000k', '-tag:v', 'hvc1',
                '-movflags', '+faststart', str(out),
            ]
            _ffmpeg(args, timeout=30, capture_output=True)
            info = _ffprobe(out)
            v = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video'), None)
            ok = bool(v and v.get('codec_name') == 'hevc' and int(v.get('nb_frames', 0)) == 5)
            if not ok:
                record_hw_fallback(f'hevc_smoke_test:{codec}', 'unexpected probed stream/nb_frames')
            return ok
    except Exception as exc:
        record_hw_fallback(f'hevc_smoke_test:{codec}', f'{type(exc).__name__}: {exc}')
        return False


def resolve_hevc_encoder(preference: str = 'auto') -> str:
    """Select verified HEVC encoder: auto (macOS videotoolbox / Win-Linux nvenc -> libx265) or explicit."""
    pref = (preference or 'auto').strip().lower()
    alias = {
        'videotoolbox': 'hevc_videotoolbox',
        'hevc_videotoolbox': 'hevc_videotoolbox',
        'nvenc': 'hevc_nvenc',
        'hevc_nvenc': 'hevc_nvenc',
        'libx265': 'libx265',
        'cpu': 'libx265',
        'auto': 'auto',
    }
    require(pref in alias, f'不支持的 HEVC 编码器选项：{preference!r}（可选 auto/videotoolbox/nvenc/libx265）')
    norm = alias[pref]
    if norm != 'auto':
        return norm
    env_override = (os.environ.get('LV_HEADLESS_HEVC_ENCODER') or '').strip().lower()
    if env_override in alias and alias[env_override] != 'auto':
        return alias[env_override]
    cache_key = f'{_ffmpeg_bin()}:{sys.platform}'
    if cache_key in _HEVC_ENCODER_CACHE:
        return _HEVC_ENCODER_CACHE[cache_key]
    hw_candidates = ['hevc_videotoolbox'] if sys.platform == 'darwin' else ['hevc_nvenc']
    for cand in hw_candidates:
        if _smoke_test_hevc_encoder(cand):
            _HEVC_ENCODER_CACHE[cache_key] = cand
            return cand
    _HEVC_ENCODER_CACHE[cache_key] = 'libx265'
    return 'libx265'


def cumulative_sample_boundary(local_frame: int, fps: Fraction, sample_rate: int) -> int:
    """Exact cumulative PCM sample index at a derived timeline frame boundary.

    Computing each op's sample count as boundary(local_end) - boundary(local_start)
    guarantees telescoping zero drift across arbitrarily many spans at any rational
    frame rate (e.g. 30000/1001 @ 48kHz).
    """
    return round(Fraction(local_frame * sample_rate, fps))


def plan_source_spans(padding: dict) -> list[dict]:
    """Partition RC19 black-group padding plan into ordered derived spans without importing Resolve modules."""
    require(padding.get('schema') != 2, '旧版减速/补画底板计划已停用，仅支持 RC19 补黑组计划')
    shared_padding.validate_plan(padding)
    result = []
    source = 0
    output = 0
    for entry in padding['entries']:
        point = entry['before_frame']
        if point > source:
            width = point - source
            result.append({
                'kind': 'source',
                'source_frames': [source, point],
                'frames': [output, output + width],
                'speed': '1',
            })
            output += width
        width = entry['frames']
        result.append({
            'kind': 'black',
            'source_frames': [0, width],
            'frames': [output, output + width],
            'speed': '1',
        })
        output += width
        source = point
    if source < padding['source_frames']:
        width = padding['source_frames'] - source
        result.append({
            'kind': 'source',
            'source_frames': [source, padding['source_frames']],
            'frames': [output, output + width],
            'speed': '1',
        })
        output += width
    require(output == padding['frames'], '共用底板源帧分区与派生总长不符')
    require(
        sum(r['source_frames'][1] - r['source_frames'][0] for r in result if r['kind'] == 'source')
        == padding['source_frames'],
        '共用底板复用了或遗漏了二号源帧',
    )
    return result


def validate_headless_padding(padding: dict, manifest: dict, actual_02: dict, binding: dict | None = None) -> dict:
    """Validate RC19 black-group padding plan against 02 timeline length and frame rate."""
    require(isinstance(padding, dict) and padding.get('schema') != 2, '旧版减速/补画底板计划已停用，仅支持 RC19 补黑组计划')
    validated = shared_padding.validate_plan(padding, binding)
    source_frames = actual_02['end'] - actual_02.get('start', 0)
    require(
        validated['source_frames'] == source_frames
        and Fraction(validated['rate']) == Fraction(manifest['source']['rate']),
        '共用补黑计划与原二号轴总帧或帧率不符',
    )
    return validated


def slice_segment_ops(
    padding: dict,
    actual_02: dict,
    seg_start: int,
    seg_end: int,
    sample_rate: int,
) -> list[dict]:
    """Slice derived RC19 black-group spans onto [seg_start, seg_end) with split-cut mapping and exact sample counts."""
    from media_engine import spans_for

    require(0 <= seg_start < seg_end <= padding['frames'], '分段范围超出派生底板总帧数')
    fps = Fraction(padding['rate'])
    all_spans = plan_source_spans(padding)
    ops = []
    for row in all_spans:
        d0, d1 = row['frames']
        a, b = max(seg_start, d0), min(seg_end, d1)
        if a >= b:
            continue
        local_start = a - seg_start
        local_end = b - seg_start
        out_frames = local_end - local_start
        sample_start = cumulative_sample_boundary(local_start, fps, sample_rate)
        sample_end = cumulative_sample_boundary(local_end, fps, sample_rate)
        span_samples = sample_end - sample_start
        kind = row['kind']

        if kind == 'source':
            s0 = row['source_frames'][0] + (a - d0)
            src_02 = [s0, s0 + out_frames]
            physical_spans = [list(pair) for pair in spans_for(actual_02, src_02[0], src_02[1])]
            in_frames = src_02[1] - src_02[0]
            require(
                sum(hi - lo for lo, hi in physical_spans) == in_frames,
                '原二号物理源帧映射总长不符',
            )
            ops.append({
                'kind': 'source',
                'derived_frames': [a, b],
                'local_frames': [local_start, local_end],
                'out_frames': out_frames,
                'source_02_frames': src_02,
                'in_frames': in_frames,
                'physical_spans': physical_spans,
                'speed': '1',
                'audio_mode': 'source',
                'sample_range': [sample_start, sample_end],
                'span_samples': span_samples,
            })
        elif kind == 'black':
            ops.append({
                'kind': 'black',
                'derived_frames': [a, b],
                'local_frames': [local_start, local_end],
                'out_frames': out_frames,
                'physical_spans': [],
                'speed': '1',
                'audio_mode': 'silence',
                'sample_range': [sample_start, sample_end],
                'span_samples': span_samples,
            })
        else:
            raise ValueError(f'未知派生底板区间类型：{kind}')

    require(ops and ops[0]['local_frames'][0] == 0 and ops[-1]['local_frames'][1] == seg_end - seg_start,
            '分段操作序列未完整覆盖目标区间')
    require(all(x['local_frames'][1] == y['local_frames'][0] for x, y in zip(ops, ops[1:])),
            '分段操作序列存在间隙或重叠')
    expected_total_samples = cumulative_sample_boundary(seg_end - seg_start, fps, sample_rate)
    require(sum(op['span_samples'] for op in ops) == expected_total_samples,
            '分段音频累计样本数漂移校验失败')
    return ops


def _stream_start(stream: dict) -> Fraction:
    raw = stream.get('start_time')
    return Fraction(raw) if raw not in (None, '', 'N/A') else Fraction(0)


def _source_timing(source: Path, rate: Fraction, src_info: dict | None = None) -> dict:
    """Extract exact video/audio stream starts and integer CFR PTS grid (when available)."""
    info = src_info or _ffprobe(source)
    v_stream, = [s for s in info['streams'] if s['codec_type'] == 'video']
    a_stream, = [s for s in info['streams'] if s['codec_type'] == 'audio']
    v_tb = Fraction(v_stream['time_base'])
    a_tb = Fraction(a_stream['time_base'])
    v_start = _stream_start(v_stream)
    a_start = _stream_start(a_stream)
    stride_q = Fraction(1, 1) / (rate * v_tb)
    raw_start_pts = v_stream.get('start_pts')
    pts_start = int(raw_start_pts) if raw_start_pts not in (None, '', 'N/A') else None
    pts_stride = int(stride_q) if stride_q.denominator == 1 else None
    return {
        'v_start': v_start,
        'a_start': a_start,
        'v_tb': v_tb,
        'a_tb': a_tb,
        'pts_start': pts_start,
        'pts_stride': pts_stride,
    }


def _coalesce_spans(spans: list[list[int]], gap_limit: int) -> list[list[list[int]]]:
    groups: list[list[list[int]]] = []
    for lo, hi in spans:
        if groups and lo - groups[-1][-1][1] <= gap_limit:
            groups[-1].append([lo, hi])
        else:
            groups.append([[lo, hi]])
    return groups


def _video_select_expr(
    spans: list[list[int]],
    rate: Fraction,
    v_start: Fraction,
    pts_start: int | None,
    pts_stride: int | None,
) -> str:
    """Build exact frame selection expression for -copyts streams (exact integer PTS when CFR grid is integral)."""
    if pts_start is not None and pts_stride is not None:
        return '+'.join(
            f'between(pts,{pts_start + lo * pts_stride},{pts_start + (hi - 1) * pts_stride})'
            for lo, hi in spans
        )
    return '+'.join(
        f'between(floor((t-({float(v_start):.9f}))*{float(rate):.9f}+0.5),{lo},{hi - 1})'
        for lo, hi in spans
    )


def _extract_source_pcm_full(
    source: Path,
    physical_spans: list[list[int]],
    rate: Fraction,
    sample_rate: int,
    tmp: Path,
) -> np.ndarray:
    """Fallback frame-0 stereo float32 PCM decode."""
    from media_engine import samples as frame_samples

    labels = ''.join(f'[a{i}]' for i in range(len(physical_spans)))
    graph = []
    if len(physical_spans) > 1:
        graph.append(f'[0:a:0]asplit={len(physical_spans)}{labels}')
    for i, (p0, p1) in enumerate(physical_spans):
        ain = f'[a{i}]' if len(physical_spans) > 1 else '[0:a:0]'
        s0 = frame_samples(p0, rate, sample_rate)
        s1 = frame_samples(p1, rate, sample_rate)
        graph.append(f'{ain}atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS[c{i}]')
    if len(physical_spans) > 1:
        graph.append(''.join(f'[c{i}]' for i in range(len(physical_spans))) + f'concat=n={len(physical_spans)}:v=0:a=1[a]')
    else:
        graph.append('[c0]anull[a]')

    script = tmp / 'pcm_graph_full.txt'
    script.write_text(';'.join(graph), encoding='utf-8')
    raw = _ffmpeg(
        ['-i', source, filter_complex_script_flag(), script, '-map', '[a]', '-ac', '2', '-ar', str(sample_rate),
         '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
        timeout=600,
        capture_output=True,
    ).stdout
    require(len(raw) % 8 == 0, '源音频解码字节长度非立体声 float32 对齐')
    return np.frombuffer(raw, dtype='<f4').reshape(-1, 2).copy()


def _extract_source_pcm(
    source: Path,
    physical_spans: list[list[int]],
    rate: Fraction,
    sample_rate: int,
    tmp: Path,
    *,
    src_info: dict | None = None,
) -> np.ndarray:
    """Decode exact concatenated stereo float32 PCM using fast-seek (-copyts -ss) with frame-0 fallback."""
    from media_engine import samples as frame_samples

    expected_total = sum(frame_samples(p1, rate, sample_rate) - frame_samples(p0, rate, sample_rate) for p0, p1 in physical_spans)
    groups = _coalesce_spans(physical_spans, max(1, int(rate * 5)))
    if len(groups) <= 8:
        try:
            timing = _source_timing(source, rate, src_info=src_info)
            a_start = timing['a_start']
            a_tb = timing['a_tb']
            inputs: list[str] = []
            graph: list[str] = []
            a_parts: list[str] = []
            idx = 0
            for gi, grp in enumerate(groups):
                g_start, g_end = grp[0][0], grp[-1][1]
                seek_sec = max(Fraction(0), a_start + Fraction(g_start, rate) - Fraction(2))
                dur_sec = a_start + Fraction(g_end, rate) - seek_sec + Fraction(2)
                if seek_sec > 0:
                    inputs += ['-ss', f'{float(seek_sec):.6f}', '-t', f'{float(dur_sec):.6f}', '-threads', '2', '-i', str(source)]
                else:
                    inputs += ['-t', f'{float(dur_sec):.6f}', '-threads', '2', '-i', str(source)]
                if len(grp) > 1:
                    alabels = ''.join(f'[ag{gi}_{j}]' for j in range(len(grp)))
                    graph.append(f'[{gi}:a:0]asplit={len(grp)}{alabels}')
                for j, (p0, p1) in enumerate(grp):
                    ain = f'[ag{gi}_{j}]' if len(grp) > 1 else f'[{gi}:a:0]'
                    s0 = frame_samples(p0, rate, sample_rate)
                    s1 = frame_samples(p1, rate, sample_rate)
                    expected_n = s1 - s0
                    if seek_sec > 0:
                        t0 = a_start + Fraction(s0, sample_rate)
                        t1 = a_start + Fraction(s1, sample_rate)
                        pts0 = round(t0 / a_tb)
                        pts1 = round(t1 / a_tb) + max(1, round(Fraction(1, sample_rate) / a_tb))
                        graph.append(
                            f'{ain}atrim=start_pts={pts0}:end_pts={pts1},asetpts=PTS-STARTPTS,'
                            f'atrim=start_sample=0:end_sample={expected_n},asetpts=PTS-STARTPTS[ac{idx}]'
                        )
                    else:
                        graph.append(f'{ain}atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS[ac{idx}]')
                    a_parts.append(f'[ac{idx}]')
                    idx += 1
            if len(a_parts) > 1:
                graph.append(''.join(a_parts) + f'concat=n={len(a_parts)}:v=0:a=1[a]')
            else:
                graph.append(f'{a_parts[0]}anull[a]')
            script = tmp / 'pcm_graph.txt'
            script.write_text(';'.join(graph), encoding='utf-8')
            raw = _ffmpeg(
                ['-copyts', *inputs, '-filter_complex_threads', '2', filter_complex_script_flag(), script, '-map', '[a]',
                 '-ac', '2', '-ar', str(sample_rate), '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
                timeout=600,
                capture_output=True,
            ).stdout
            if len(raw) % 8 == 0:
                arr = np.frombuffer(raw, dtype='<f4').reshape(-1, 2).copy()
                if abs(len(arr) - expected_total) <= max(2, len(physical_spans)):
                    return arr
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            print(f'[headless_shared_base] fast-seek PCM fallback to frame-0 ({type(exc).__name__}: {exc})', file=sys.stderr)

    return _extract_source_pcm_full(source, physical_spans, rate, sample_rate, tmp)


def _fit_pcm_length(pcm: np.ndarray, target_samples: int) -> np.ndarray:
    if len(pcm) == target_samples:
        return pcm
    if len(pcm) > target_samples:
        return pcm[:target_samples].copy()
    pad = np.zeros((target_samples - len(pcm), 2), dtype='<f4')
    return np.vstack([pcm, pad])


def _f32_wav_header(total_samples: int, sample_rate: int) -> bytes:
    """Build standard 44-byte IEEE float32 stereo RIFF/WAVE header for streaming writes."""
    import struct

    n_channels = 2
    bits_per_sample = 32
    byte_rate = sample_rate * n_channels * (bits_per_sample // 8)
    block_align = n_channels * (bits_per_sample // 8)
    data_bytes = int(total_samples) * block_align
    require(data_bytes <= 0xFFFFFFFF - 36, 'Stage A WAV 超过 4 GiB RIFF 上限，请拆分分段')
    fmt_chunk = struct.pack('<4sIHHIIHH', b'fmt ', 16, 3, n_channels, sample_rate, byte_rate, block_align, bits_per_sample)
    data_hdr = struct.pack('<4sI', b'data', data_bytes)
    riff_size = 4 + len(fmt_chunk) + len(data_hdr) + data_bytes
    return struct.pack('<4sI4s', b'RIFF', riff_size, b'WAVE') + fmt_chunk + data_hdr


def _write_f32_wav(path: Path, pcm: np.ndarray, sample_rate: int) -> None:
    """Write an IEEE float32 stereo WAV file (format code 3) directly without extra subprocesses."""
    arr = np.ascontiguousarray(pcm, dtype='<f4')
    require(arr.ndim == 2 and arr.shape[1] == 2, 'Stage A PCM 必须为双声道立体声')
    with path.open('wb') as fh:
        fh.write(_f32_wav_header(len(arr), sample_rate))
        fh.write(arr.tobytes())


def _count_video_frames(mkv_path: Path, resolution: list[int]) -> int:
    info = _ffprobe(mkv_path)
    v, = [s for s in info['streams'] if s['codec_type'] == 'video']
    require([int(v['width']), int(v['height'])] == resolution, f'Stage A 片段分辨率不符：{mkv_path.name}')
    nb = int(v.get('nb_frames', v.get('nb_read_frames', -1)))
    if nb <= 0:
        # Matroska streams sometimes omit nb_frames header; count packets explicitly.
        counted = _env_run_ffprobe(
            ['-v', 'error', '-count_frames', '-select_streams', 'v:0',
             '-show_entries', 'stream=nb_read_frames', '-of', 'default=nokey=1:noprint_wrappers=1', str(mkv_path)],
            timeout=60,
            text=True,
        ).stdout.strip()
        nb = int(counted)
    return nb


def _check_black_clip_exact(mkv_path: Path, expected_frames: int) -> dict:
    """Verify every frame in a Stage A black clip is exact limited-range black (Y=16, U=128, V=128)."""
    proc = _ffmpeg(
        ['-i', mkv_path, '-vf', 'signalstats,metadata=mode=print:file=-', '-f', 'null', '-'],
        timeout=300,
        capture_output=True,
    )
    values: dict[str, list[str]] = {}
    for line in proc.stdout.decode('utf-8', errors='replace').splitlines():
        if '=' in line:
            k, v = line.strip().split('=', 1)
            values.setdefault(k, []).append(v)
    for key, expected in (
        ('YMIN', BLACK_LUMA_LIMITED), ('YMAX', BLACK_LUMA_LIMITED),
        ('UMIN', BLACK_CHROMA_LIMITED), ('UMAX', BLACK_CHROMA_LIMITED),
        ('VMIN', BLACK_CHROMA_LIMITED), ('VMAX', BLACK_CHROMA_LIMITED),
    ):
        seen = values.get('lavfi.signalstats.' + key, [])
        valid = len(seen) == expected_frames and all(Fraction(val) == expected for val in seen)
        require(valid, f'Stage A 黑场片段非逐帧纯黑（{key}）')
    return {'frames': expected_frames, 'Y': BLACK_LUMA_LIMITED, 'U': BLACK_CHROMA_LIMITED, 'V': BLACK_CHROMA_LIMITED}


def _verify_lossless_grid(path, frames, rate):
    rate = Fraction(rate)
    if rate not in STANDARD_NTSC_RATES:
        return
    info = _ffprobe(path)
    video, = [s for s in info['streams'] if s['codec_type'] == 'video']
    require(Fraction(video['time_base']) == Fraction(1, rate.numerator)
            and Fraction(video['avg_frame_rate']) == rate, 'NTSC 无损中间件时间基或帧率不符')
    data = _env_run_ffprobe(['-v', 'error', '-select_streams', 'v:0', '-show_packets',
                            '-show_entries', 'packet=pts,duration', '-of', 'json', str(path)],
                           timeout=300, text=True)
    packets = json.loads(data.stdout)['packets']
    require(len(packets) == frames and all(int(p['pts']) == i * rate.denominator
            and int(p['duration']) == rate.denominator for i, p in enumerate(packets)),
            'NTSC 无损中间件 PTS 步长漂移或缺帧')


def ensure_black_master(directory: Path, max_frames: int, rate: Fraction, resolution: list[int]) -> dict:
    """Generate and signalstats-verify ONE lossless black master clip reused across all black entries."""
    require(type(max_frames) is int and max_frames > 0, '补黑母片帧数须为正整数')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    black_mkv = directory / ('black' + _lossless_suffix(rate))
    receipt_p = directory / 'black.receipt.json'
    rate_str = str(Fraction(rate))
    w, h = int(resolution[0]), int(resolution[1])
    basis = {'frames': max_frames, 'rate': rate_str, 'resolution': [w, h], 'policy': 'single-black-master-v1'}

    if receipt_p.is_file() and black_mkv.is_file():
        old = load(receipt_p)
        require(
            old.get('basis') == basis
            and old.get('asset', {}).get('path') == str(black_mkv.resolve())
            and old.get('asset', {}).get('sha256') == sha(black_mkv),
            '共用黑场母片回执或文件哈希不符，拒绝使用损坏缓存',
        )
        return old

    require(not black_mkv.exists(), f'存在未登记黑场母片文件：{black_mkv}')
    with TemporaryDirectory(dir=directory) as tmp_str:
        cand = Path(tmp_str) / black_mkv.name
        _ffmpeg(
            ['-f', 'lavfi', '-i', f'color=c=black:s={w}x{h}:r={rate_str}',
             '-frames:v', str(max_frames), '-vf', 'format=yuv420p,setpts=PTS-STARTPTS',
             '-r', rate_str, '-fps_mode', 'cfr',
             '-c:v', 'ffv1', '-level', '3', '-g', '1', '-pix_fmt', 'yuv420p', '-an', '-sn', *_lossless_mux_args(rate), cand],
            timeout=600,
        )
        nb = _count_video_frames(cand, [w, h])
        require(nb == max_frames, f'黑场母片帧数不符：got={nb}, expected={max_frames}')
        _verify_lossless_grid(cand, max_frames, rate)
        exact = _check_black_clip_exact(cand, max_frames)
        safe_replace(cand, black_mkv)

    doc = {'basis': basis, 'asset': record(black_mkv), 'signal_check': exact}
    write(receipt_p, doc)
    return doc


def _render_op_video(
    source: Path,
    op: dict,
    rate: Fraction,
    resolution: list[int],
    out_mkv: Path,
    tmp: Path,
    *,
    src_info: dict | None = None,
    black_master_mkv: Path | None = None,
) -> None:
    """Render one RC19 black-group op into an all-intra lossless FFV1 yuv420p clip at exact out_frames."""
    kind = op['kind']
    out_frames = op['out_frames']
    rate_str = str(rate)
    w, h = resolution

    if kind == 'black':
        if black_master_mkv is not None and black_master_mkv.is_file():
            _ffmpeg(
                ['-i', black_master_mkv, '-map', '0:v:0', '-frames:v', str(out_frames),
                 '-c:v', 'copy', '-an', '-sn', *_lossless_mux_args(rate), out_mkv],
                timeout=300,
            )
        else:
            _ffmpeg(
                ['-f', 'lavfi', '-i', f'color=c=black:s={w}x{h}:r={rate_str}',
                 '-frames:v', str(out_frames), '-vf', 'format=yuv420p,setpts=PTS-STARTPTS',
                 '-r', rate_str, '-fps_mode', 'cfr',
                 '-c:v', 'ffv1', '-level', '3', '-g', '1', '-pix_fmt', 'yuv420p', '-an', '-sn', *_lossless_mux_args(rate), out_mkv],
                timeout=600,
            )
    elif kind == 'source':
        spans = op['physical_spans']
        groups = _coalesce_spans(spans, max(1, int(rate * 5)))
        fast_done = False
        if len(groups) <= 8:
            try:
                timing = _source_timing(source, rate, src_info=src_info)
                v_start = timing['v_start']
                pts_start = timing['pts_start']
                pts_stride = timing['pts_stride']
                inputs: list[str] = []
                graph: list[str] = []
                v_parts: list[str] = []
                for gi, grp in enumerate(groups):
                    g_start, g_end = grp[0][0], grp[-1][1]
                    seek_sec = max(Fraction(0), v_start + Fraction(g_start, rate) - Fraction(2))
                    dur_sec = v_start + Fraction(g_end, rate) - seek_sec + Fraction(2)
                    if seek_sec > 0:
                        inputs += ['-ss', f'{float(seek_sec):.6f}', '-t', f'{float(dur_sec):.6f}', '-threads', '2', '-i', str(source)]
                        sel = _video_select_expr(grp, rate, v_start, pts_start, pts_stride)
                    else:
                        inputs += ['-t', f'{float(dur_sec):.6f}', '-threads', '2', '-i', str(source)]
                        sel = '+'.join(f'between(n,{lo},{hi - 1})' for lo, hi in grp)
                    graph.append(f"[{gi}:v:0]select='{sel}',setpts=N/({rate_str}*TB)[vg{gi}]")
                    v_parts.append(f'[vg{gi}]')
                if len(v_parts) > 1:
                    graph.append(''.join(v_parts) + f'concat=n={len(v_parts)}:v=1:a=0,setpts=N/({rate_str}*TB),format=yuv420p[v]')
                else:
                    graph.append(f'{v_parts[0]}format=yuv420p[v]')
                script = tmp / f'vf_fast_{out_mkv.stem}.txt'
                script.write_text(';'.join(graph), encoding='utf-8')
                _ffmpeg(
                    ['-copyts', *inputs, '-filter_complex_threads', '2', filter_complex_script_flag(), script, '-map', '[v]',
                     '-r', rate_str, '-fps_mode', 'cfr', '-frames:v', str(out_frames),
                     '-c:v', 'ffv1', '-level', '3', '-g', '1', '-pix_fmt', 'yuv420p', '-an', '-sn', *_lossless_mux_args(rate), out_mkv],
                    timeout=3600,
                )
                nb_fast = _count_video_frames(out_mkv, resolution)
                if nb_fast == out_frames:
                    fast_done = True
                else:
                    out_mkv.unlink(missing_ok=True)
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                print(f'[headless_shared_base] fast-seek video fallback to frame-0 ({type(exc).__name__}: {exc})', file=sys.stderr)
                out_mkv.unlink(missing_ok=True)

        if not fast_done:
            selection = '+'.join(f'between(n,{lo},{hi - 1})' for lo, hi in spans)
            vf = f"select='{selection}',setpts=N/({rate_str}*TB),format=yuv420p"
            script = tmp / f'vf_{out_mkv.stem}.txt'
            script.write_text(f'[0:v:0]{vf}[v]', encoding='utf-8')
            _ffmpeg(
                ['-i', source, filter_complex_script_flag(), script, '-map', '[v]',
                 '-r', rate_str, '-fps_mode', 'cfr', '-frames:v', str(out_frames),
                 '-c:v', 'ffv1', '-level', '3', '-g', '1', '-pix_fmt', 'yuv420p', '-an', '-sn', *_lossless_mux_args(rate), out_mkv],
                timeout=3600,
            )
    else:
        raise ValueError(f'未知视频操作类型（仅支持 RC19 source/black）：{kind}')

    _verify_lossless_grid(out_mkv, out_frames, rate)
    nb = _count_video_frames(out_mkv, resolution)
    require(nb == out_frames, f'Stage A 片段 {out_mkv.name} 帧数不符：got={nb}, expected={out_frames}')


def _decode_gray_frame(path: Path, frame_idx: int, rate: Fraction, width: int, height: int) -> np.ndarray:
    """Decode one exact frame in full-resolution yuv420p Y plane (limited range 16..235)."""
    ts = f'{float(Fraction(frame_idx, rate)):.9f}'
    raw = _ffmpeg(
        ['-ss', ts, '-i', path, '-map', '0:v:0', '-frames:v', '1',
         '-vf', 'format=yuv420p', '-f', 'rawvideo', 'pipe:1'],
        timeout=60,
        capture_output=True,
    ).stdout
    y_bytes = width * height
    require(len(raw) >= y_bytes, f'解码帧缺失：{path} frame={frame_idx}')
    return np.frombuffer(raw[:y_bytes], dtype=np.uint8).astype(np.float32)


def _decode_scaled_gray(path: Path, frame_idx: int, rate: Fraction) -> np.ndarray:
    from media_engine import image_at
    return image_at(path, frame_idx, rate).astype(np.float32)


def _decode_audio_slice(path: Path, start_sec: float, dur_sec: float, sample_rate: int) -> np.ndarray:
    # P2-2: for short windows (<0.5s) or compressed AAC containers, pre-seek 0.5s early and trim
    # accurately on the output side so AAC priming/packet-boundary transients never skew correlation.
    pre_seek = max(0.0, start_sec - 0.5)
    fine_seek = max(0.0, start_sec - pre_seek)
    args = (['-ss', f'{pre_seek:.9f}'] if pre_seek > 0.0 else []) + [
        '-i', path, '-map', '0:a:0',
        *([] if fine_seek <= 0.0 else ['-ss', f'{fine_seek:.9f}']),
        '-t', f'{dur_sec:.9f}',
        '-ac', '2', '-ar', str(sample_rate), '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1',
    ]
    raw = _ffmpeg(args, timeout=60, capture_output=True).stdout
    if not raw:
        return np.zeros((0, 2), dtype='<f4')
    n = len(raw) - (len(raw) % 8)
    return np.frombuffer(raw[:n], dtype='<f4').reshape(-1, 2)


def _rms_dbfs(pcm: np.ndarray) -> float:
    if pcm.size == 0:
        return float('-inf')
    rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
    if rms <= 0.0:
        return float('-inf')
    return 20.0 * math.log10(rms)


def assemble_stage_a(
    source: Path,
    ops: list[dict],
    rate: Fraction,
    resolution: list[int],
    sample_rate: int,
    tmp: Path,
    *,
    src_info: dict | None = None,
    black_master_mkv: Path | None = None,
    black_master_verified: bool = False,
    max_workers: int = 3,
) -> tuple[Path, Path, dict]:
    """Assemble and verify lossless Stage A intermediate (stage_a.mkv + stage_a.wav) with parallel ops."""
    seg_frames = ops[-1]['local_frames'][1]
    expected_samples = cumulative_sample_boundary(seg_frames, rate, sample_rate)
    stage_a_wav = tmp / 'stage_a.wav'
    info_cached = src_info or _ffprobe(source)

    def _prepare_op(item: tuple[int, dict]) -> tuple[Path, Path, int, dict]:
        idx, op = item
        op_dir = tmp / f'op_{idx:04d}'
        op_dir.mkdir(exist_ok=True)
        op_mkv = op_dir / (f'op_{idx:04d}' + _lossless_suffix(rate))
        op_pcm_path = op_dir / f'op_{idx:04d}.f32'
        _render_op_video(
            source, op, rate, resolution, op_mkv, op_dir,
            src_info=info_cached, black_master_mkv=black_master_mkv,
        )

        kind = op['kind']
        span_samples = op['span_samples']
        if kind == 'black':
            pcm = np.zeros((span_samples, 2), dtype='<f4')
            require(float(np.abs(pcm).max()) == 0.0, 'Stage A 静音段非精确零样本')
        elif kind == 'source':
            raw_pcm = _extract_source_pcm(source, op['physical_spans'], rate, sample_rate, op_dir, src_info=info_cached)
            require(
                abs(len(raw_pcm) - span_samples) <= max(2, len(op['physical_spans'])),
                f'Stage A 原速源音频样本数偏差异常：got={len(raw_pcm)}, expected={span_samples}',
            )
            pcm = _fit_pcm_length(raw_pcm, span_samples)
        else:
            raise ValueError(f'未知 Stage A 操作类型（仅支持 RC19 source/black）：{kind}')

        arr_f32 = np.ascontiguousarray(pcm, dtype='<f4')
        require(arr_f32.ndim == 2 and arr_f32.shape[1] == 2, 'Stage A PCM 必须为双声道立体声')
        with op_pcm_path.open('wb') as pf:
            pf.write(arr_f32.tobytes())

        check_row: dict = {
            'index': idx,
            'kind': kind,
            'local_frames': op['local_frames'],
            'out_frames': op['out_frames'],
            'speed': op['speed'],
            'span_samples': span_samples,
        }
        if kind == 'black':
            if black_master_verified and black_master_mkv is not None and black_master_mkv.is_file():
                check_row['black_exact'] = {
                    'frames': op['out_frames'],
                    'Y': BLACK_LUMA_LIMITED,
                    'U': BLACK_CHROMA_LIMITED,
                    'V': BLACK_CHROMA_LIMITED,
                    'reused_master': True,
                }
            else:
                check_row['black_exact'] = _check_black_clip_exact(op_mkv, op['out_frames'])
            check_row['pcm_max_abs'] = float(np.abs(arr_f32).max())
            require(check_row['pcm_max_abs'] == 0.0, 'Stage A 黑屏音频必须精确为零')
        else:
            first_src = op['physical_spans'][0][0]
            last_src = op['physical_spans'][-1][1] - 1
            mae_first = float(np.abs(_decode_scaled_gray(source, first_src, rate) - _decode_scaled_gray(op_mkv, 0, rate)).mean())
            mae_last = float(np.abs(_decode_scaled_gray(source, last_src, rate) - _decode_scaled_gray(op_mkv, op['out_frames'] - 1, rate)).mean())
            require(max(mae_first, mae_last) < 2.0, f'Stage A 源段边界帧不符：first={mae_first}, last={mae_last}')
            check_row['boundary_mae'] = [round(mae_first, 4), round(mae_last, 4)]
            check_row['pcm_rms_dbfs'] = round(_rms_dbfs(arr_f32), 3) if arr_f32.size else None
        return op_mkv, op_pcm_path, len(arr_f32), check_row

    workers = max(1, min(int(max_workers), len(ops)))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            prepared = list(pool.map(_prepare_op, enumerate(ops)))
    else:
        prepared = [_prepare_op(item) for item in enumerate(ops)]

    op_mkvs: list[Path] = []
    op_checks: list[dict] = []
    written_samples = 0
    # Stream PCM chunks into stage_a.wav in exact op order (constant RAM overhead)
    with stage_a_wav.open('wb') as wav_fh:
        wav_fh.write(_f32_wav_header(expected_samples, sample_rate))
        for op_mkv, op_pcm_path, n_samples, check_row in prepared:
            op_mkvs.append(op_mkv)
            op_checks.append(check_row)
            with op_pcm_path.open('rb') as pf:
                while True:
                    buf = pf.read(4 * 1024 * 1024)
                    if not buf:
                        break
                    wav_fh.write(buf)
            op_pcm_path.unlink(missing_ok=True)
            written_samples += n_samples

    # Concatenate Stage A lossless video via stream copy.
    stage_a_mkv = tmp / ('stage_a' + _lossless_suffix(rate))
    if len(op_mkvs) == 1:
        safe_link_or_copy(op_mkvs[0], stage_a_mkv, move=False)
    else:
        concat_txt = tmp / 'stage_a_concat.txt'
        concat_txt.write_text(''.join(_concat_quote(p) for p in op_mkvs), encoding='utf-8')
        # ffconcat offsets are microseconds. Re-grid all-intra packets by index,
        # so even many tiny NTSC ops cannot accumulate timestamp rounding.
        grid = cfr_copy_grid_args(rate)
        _ffmpeg(['-f', 'concat', '-safe', '0', '-i', concat_txt, '-c', 'copy',
                 *grid, *_lossless_mux_args(rate), stage_a_mkv], timeout=1800)

    _verify_lossless_grid(stage_a_mkv, seg_frames, rate)
    require(written_samples == expected_samples,
            f'Stage A 总音频样本数不符：got={written_samples}, expected={expected_samples}')

    # Final Stage A container frame count check
    counted = _env_run_ffprobe(
        ['-v', 'error', '-count_frames', '-select_streams', 'v:0',
         '-show_entries', 'stream=nb_read_frames', '-of', 'default=nokey=1:noprint_wrappers=1', str(stage_a_mkv)],
        timeout=120,
        text=True,
    ).stdout.strip()
    require(int(counted) == seg_frames, f'Stage A 合并总帧数不符：got={counted}, expected={seg_frames}')

    from media_engine import _wav_sample_frames
    require(_wav_sample_frames(stage_a_wav, channels=2, sample_bytes=4) == expected_samples,
            'Stage A WAV 头记录样本数不符')

    report = {
        'status': 'stage-a-exact-passed',
        'frames': seg_frames,
        'sample_rate': sample_rate,
        'samples': expected_samples,
        'black_master_reused': bool(black_master_mkv is not None and any(op['kind'] == 'black' for op in ops)),
        'ops': op_checks,
    }
    return stage_a_mkv, stage_a_wav, report


def _read_f32_wav_slice(wav_path: Path, start_sample: int, count: int) -> np.ndarray:
    """Read stereo float32 PCM slice directly from Stage A IEEE-float WAV without spawning FFmpeg."""
    # Standard 44-byte RIFF/WAVE header written by _write_f32_wav
    offset = 44 + max(0, int(start_sample)) * 8
    nbytes = max(0, int(count)) * 8
    with wav_path.open('rb') as fh:
        fh.seek(offset)
        raw = fh.read(nbytes)
    n = len(raw) - (len(raw) % 8)
    return np.frombuffer(raw[:n], dtype='<f4').reshape(-1, 2).copy()


def _best_lag_pearson(ref_mono: np.ndarray, got_mono: np.ndarray, max_lag: int = 2048) -> tuple[float, int]:
    """Compute maximum normalized Pearson correlation between ref and got within +-max_lag samples."""
    n = min(len(ref_mono), len(got_mono))
    if n < 256:
        return 0.0, 0
    a = ref_mono[:n].astype(np.float64)
    b = got_mono[:n].astype(np.float64)
    a = a - np.mean(a)
    b = b - np.mean(b)
    norm_a = float(np.linalg.norm(a))
    norm_b = float(np.linalg.norm(b))
    if norm_a < 1e-9 or norm_b < 1e-9:
        return 0.0, 0
    lag_lim = min(max_lag, n // 4)
    # Use FFT cross-correlation to find best lag in O(N log N)
    fft_len = 1 << (2 * n - 1).bit_length()
    cc = np.fft.irfft(np.fft.rfft(b, fft_len) * np.conj(np.fft.rfft(a, fft_len)), fft_len)
    # Positive lag k means b[k:] aligns with a[:n-k]; negative lag -k means a[k:] aligns with b[:n-k]
    pos = cc[:lag_lim + 1]
    neg = cc[-lag_lim:] if lag_lim > 0 else np.zeros(0, dtype=np.float64)
    best_pos_i = int(np.argmax(pos))
    best_pos_v = float(pos[best_pos_i])
    if len(neg) > 0:
        best_neg_i = int(np.argmax(neg))
        best_neg_v = float(neg[best_neg_i])
    else:
        best_neg_i, best_neg_v = 0, -1e18
    if best_pos_v >= best_neg_v:
        lag = best_pos_i
        sa = a[:n - lag]
        sb = b[lag:]
    else:
        lag = -(lag_lim - best_neg_i)
        k = -lag
        sa = a[k:]
        sb = b[:n - k]
    if len(sa) < 128:
        return 0.0, lag
    sa = sa - np.mean(sa)
    sb = sb - np.mean(sb)
    denom = float(np.linalg.norm(sa) * np.linalg.norm(sb))
    if denom < 1e-9:
        return 0.0, lag
    return float(np.dot(sa, sb) / denom), lag


def verify_voiced_audio_correlation(
    stage_a_wav: Path,
    dest_mov: Path,
    ops: list[dict],
    rate: Fraction,
    sample_rate: int,
    *,
    max_windows: int = 5,
    min_corr: float = STAGE_B_AUDIO_CORR_MIN,
) -> tuple[list[dict], float | None]:
    """Verify voiced source spans in dest_mov stay waveform-correlated (r >= 0.99) with lossless Stage A WAV."""
    source_ops = [
        (idx, op) for idx, op in enumerate(ops)
        if op['kind'] == 'source' and float(Fraction(op['out_frames'], rate)) >= 0.30
    ]
    if not source_ops:
        return [], None
    # Spread up to max_windows probe positions across all source ops
    candidates: list[tuple[int, float, float]] = []
    for idx, op in source_ops:
        lo, hi = op['local_frames']
        op_start = float(Fraction(lo, rate))
        op_dur = float(Fraction(hi - lo, rate))
        inset = min(0.08, op_dur * 0.15)
        avail = op_dur - 2.0 * inset
        if avail < 0.15:
            continue
        win_dur = min(2.0, avail)
        # Candidate points: start, middle, near-end of long source ops
        if avail >= 5.0:
            offsets = [inset, inset + (avail - win_dur) * 0.5, inset + (avail - win_dur)]
        else:
            offsets = [inset + (avail - win_dur) * 0.5]
        for off in offsets:
            candidates.append((idx, op_start + off, win_dur))

    if len(candidates) > max_windows:
        picks = [candidates[int(round(i * (len(candidates) - 1) / (max_windows - 1)))] for i in range(max_windows)]
    else:
        picks = candidates

    results: list[dict] = []
    min_observed: float | None = None
    any_voiced_probe_seen = False
    for op_idx, start_s, win_dur in picks:
        s0 = int(round(start_s * sample_rate))
        n_samp = int(round(win_dur * sample_rate))
        ref_pcm = _read_f32_wav_slice(stage_a_wav, s0, n_samp)
        if len(ref_pcm) < 512:
            continue
        # Per-channel RMS & correlation (catches L/R channel swap & anti-phase cancellation that mono mean hides!)
        ref_l_rms = float(np.sqrt(np.mean(ref_pcm[:, 0].astype(np.float64) ** 2)))
        ref_r_rms = float(np.sqrt(np.mean(ref_pcm[:, 1].astype(np.float64) ** 2)))
        if max(ref_l_rms, ref_r_rms) < 1e-3:
            # Skip near-silent segments (< -60 dBFS on BOTH channels); silence noise floor is checked separately.
            continue
        any_voiced_probe_seen = True
        got_pcm = _decode_audio_slice(dest_mov, start_s, win_dur, sample_rate)
        require(len(got_pcm) >= 512 and got_pcm.ndim == 2 and got_pcm.shape[1] == 2,
                f'Stage B 解码立体声音频异常：op={op_idx} t={start_s:.2f}s shape={getattr(got_pcm, "shape", None)}')

        ch_corrs: list[float] = []
        corr_l: float | None = None
        corr_r: float | None = None
        lag_l: int | None = None
        lag_r: int | None = None
        if ref_l_rms >= 1e-3:
            corr_l, lag_l = _best_lag_pearson(ref_pcm[:, 0], got_pcm[:, 0], max_lag=2048)
            ch_corrs.append(corr_l)
        if ref_r_rms >= 1e-3:
            corr_r, lag_r = _best_lag_pearson(ref_pcm[:, 1], got_pcm[:, 1], max_lag=2048)
            ch_corrs.append(corr_r)
        if lag_l is not None and lag_r is not None:
            require(
                abs(int(lag_l) - int(lag_r)) <= 8,
                f'Stage B 逐声道左右声道相位/延迟漂移超限：op={op_idx} t={start_s:.2f}s lag_L={lag_l} vs lag_R={lag_r}',
            )
        corr = min(ch_corrs)
        lag = int(lag_l if (lag_l is not None and (corr_r is None or corr_l <= corr_r)) else (lag_r or 0))
        results.append({
            'op_index': op_idx,
            'start_sec': round(start_s, 3),
            'dur_sec': round(win_dur, 3),
            'lag_samples': lag,
            'pearson_r': round(corr, 6),
            'pearson_r_left': None if corr_l is None else round(corr_l, 6),
            'pearson_r_right': None if corr_r is None else round(corr_r, 6),
        })
        min_observed = corr if min_observed is None else min(min_observed, corr)
        require(
            corr >= min_corr,
            f'Stage B 逐声道有声段音轨波形相关性不足：op={op_idx} t={start_s:.2f}s '
            f'r_min={corr:.4f} (L={corr_l}, R={corr_r}) < {min_corr} (lag={lag})',
        )
    # Fail closed if source ops have voiced audio in Stage A WAV yet zero active probes were verified!
    if not any_voiced_probe_seen and candidates:
        for _op_idx, start_s, win_dur in candidates:
            ref_chk = _read_f32_wav_slice(stage_a_wav, int(round(start_s * sample_rate)), int(round(win_dur * sample_rate)))
            if len(ref_chk) >= 512 and max(
                float(np.sqrt(np.mean(ref_chk[:, 0].astype(np.float64) ** 2))),
                float(np.sqrt(np.mean(ref_chk[:, 1].astype(np.float64) ** 2))),
            ) >= 1e-3:
                raise ValueError('Stage B 有声源段未命中任何有效音频相关探针（禁止全跳过假通过）')
    return results, (None if min_observed is None else round(min_observed, 6))


def encode_and_verify_stage_b(
    stage_a_mkv: Path,
    stage_a_wav: Path,
    ops: list[dict],
    rate: Fraction,
    resolution: list[int],
    sample_rate: int,
    dest_mov: Path,
    tmp: Path,
    *,
    encoder: str = 'auto',
) -> tuple[dict, dict]:
    """Encode Stage A lossless intermediate to H.265 Main + AAC MOV (HW auto or libx265) and run Stage B checks."""
    from deliver_settings import probe_mov

    seg_frames = ops[-1]['local_frames'][1]
    rate_str = str(rate)
    w, h = resolution
    chosen_encoder = resolve_hevc_encoder(encoder)

    common_args = [
        '-i', stage_a_mkv, '-i', stage_a_wav,
        '-map', '0:v:0', '-map', '1:a:0',
        '-map_metadata', '-1', '-map_chapters', '-1',
        '-r', rate_str, '-fps_mode', 'cfr', *ntsc_mov_timescale_args(rate),
        '-c:a', 'aac', '-b:a', '150k', '-ac', '2', '-ar', str(sample_rate),
    ]
    def _encode_libx265() -> None:
        base_args = [
            *common_args,
            '-c:v', 'libx265', '-preset', 'fast', '-profile:v', 'main',
            '-pix_fmt', 'yuv420p', '-b:v', '10240k', '-tag:v', 'hvc1',
        ]
        _ffmpeg([*base_args, '-x265-params', 'pass=1:stats=x265.stats:pools=4', '-f', 'null', '-'], timeout=14400, cwd=tmp)
        _ffmpeg([*base_args, '-x265-params', 'pass=2:stats=x265.stats:pools=4', '-movflags', '+faststart', dest_mov], timeout=14400, cwd=tmp)

    if chosen_encoder in ('hevc_videotoolbox', 'hevc_nvenc'):
        hw_args = (
            ['-c:v', 'hevc_videotoolbox', '-allow_sw', '0', '-profile:v', 'main']
            if chosen_encoder == 'hevc_videotoolbox'
            else ['-c:v', 'hevc_nvenc', '-preset', 'p5', '-profile:v', 'main']
        )
        try:
            _ffmpeg(
                [*common_args, *hw_args, '-pix_fmt', 'yuv420p', '-b:v', '10240k',
                 '-tag:v', 'hvc1', '-movflags', '+faststart', dest_mov],
                timeout=14400,
                cwd=tmp,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            if (encoder or 'auto').strip().lower() != 'auto':
                raise
            record_hw_fallback(f'hevc_stage_b:{chosen_encoder}', f'{type(exc).__name__}: {exc}')
            dest_mov.unlink(missing_ok=True)
            chosen_encoder = 'libx265'
            _encode_libx265()
    else:
        _encode_libx265()

    require(dest_mov.stat().st_size < MAX_MOV_BYTES, '导出 MOV 超过 2 GB 上限')
    media = probe_mov(dest_mov, seg_frames, rate, resolution, 'Main')

    info = _ffprobe(dest_mov)
    v, = [s for s in info['streams'] if s['codec_type'] == 'video']
    a, = [s for s in info['streams'] if s['codec_type'] == 'audio']
    expected_dur = Fraction(seg_frames, rate)
    v_dur = Fraction(int(v['duration_ts'])) * Fraction(v['time_base'])
    a_dur = Fraction(int(a['duration_ts'])) * Fraction(a['time_base'])
    require(v_dur == expected_dur, f'Stage B 视频时长不符：{v_dur} vs {expected_dur}')
    # AAC encoder priming adds ~1024 samples; require tight <= 1/fps tolerance (or <= 2048/sr if high fps).
    av_tol = max(Fraction(1, rate), Fraction(2048, sample_rate))
    require(abs(a_dur - expected_dur) <= av_tol, f'Stage B 音画时长偏差超限：{a_dur} vs {expected_dur}')

    def _verify_stage_b_op(item: tuple[int, dict]) -> tuple[dict, float, float, float, float]:
        idx, op = item
        lo, hi = op['local_frames']
        n = op['out_frames']
        kind = op['kind']
        sample_frames = sorted({lo, lo + n // 2, hi - 1})
        maes = []
        for f_idx in sample_frames:
            ref = _decode_scaled_gray(stage_a_mkv, f_idx, rate)
            got = _decode_scaled_gray(dest_mov, f_idx, rate)
            mae = float(np.abs(ref - got).mean())
            maes.append(mae)
        op_max_mae = max(maes)
        require(op_max_mae < STAGE_B_FRAME_MAE_MAX,
                f'Stage B 解码画面与无损基准偏差超限：op={idx} ({kind}) mae={op_max_mae:.3f}')

        row: dict = {'index': idx, 'kind': kind, 'local_frames': [lo, hi], 'max_frame_mae': round(op_max_mae, 4)}
        op_bm = 0.0
        op_bp = 0.0
        op_sil_db = float('-inf')
        if kind == 'black':
            black_means, black_peaks = [], []
            for f_idx in sample_frames:
                y_plane = _decode_gray_frame(dest_mov, f_idx, rate, w, h)
                black_means.append(float(y_plane.mean()))
                black_peaks.append(float(y_plane.max()))
            op_bm, op_bp = max(black_means), max(black_peaks)
            require(
                op_bm <= STAGE_B_BLACK_MEAN_MAX and op_bp <= STAGE_B_BLACK_PIXEL_MAX,
                f'Stage B 黑屏解码亮度偏离纯黑：mean={op_bm:.2f}, max={op_bp:.2f}',
            )
            row['black_y_mean'] = round(op_bm, 3)
            row['black_y_max'] = round(op_bp, 3)

            op_dur_sec = float(Fraction(n, rate))
            # Inset 60ms from AAC frame boundaries when long enough so adjacent non-silent MDCT bleed is excluded.
            inset = 0.06 if op_dur_sec > 0.16 else op_dur_sec * 0.25
            start_s = float(Fraction(lo, rate)) + inset
            check_dur = max(0.02, op_dur_sec - 2 * inset)
            if op_dur_sec >= 0.08:
                decoded_pcm = _decode_audio_slice(dest_mov, start_s, check_dur, sample_rate)
                op_sil_db = _rms_dbfs(decoded_pcm)
                require(
                    op_sil_db < STAGE_B_SILENCE_MAX_DBFS,
                    f'Stage B 静音段解码底噪过高：op={idx} ({kind}) rms={op_sil_db:.2f} dBFS',
                )
                row['silence_rms_dbfs'] = None if math.isinf(op_sil_db) else round(op_sil_db, 3)
        return row, op_max_mae, op_bm, op_bp, op_sil_db

    b_workers = max(1, min(3, len(ops)))
    if b_workers > 1:
        with ThreadPoolExecutor(max_workers=b_workers) as pool:
            verified_ops = list(pool.map(_verify_stage_b_op, enumerate(ops)))
    else:
        verified_ops = [_verify_stage_b_op(item) for item in enumerate(ops)]

    op_reports = [r for r, _, _, _, _ in verified_ops]
    max_mae = max((m for _, m, _, _, _ in verified_ops), default=0.0)
    max_black_mean = max((bm for _, _, bm, _, _ in verified_ops), default=0.0)
    max_black_pixel = max((bp for _, _, _, bp, _ in verified_ops), default=0.0)
    max_silence_dbfs = max((sd for _, _, _, _, sd in verified_ops), default=float('-inf'))

    audio_corr_windows, min_audio_corr = verify_voiced_audio_correlation(
        stage_a_wav, dest_mov, ops, rate, sample_rate,
    )

    stage_b_report = {
        'status': 'stage-b-lossy-passed',
        'encoder': chosen_encoder,
        'frames': seg_frames,
        'max_frame_mae': round(max_mae, 4),
        'max_black_y_mean': round(max_black_mean, 3),
        'max_black_y_pixel': round(max_black_pixel, 3),
        'max_silence_rms_dbfs': None if math.isinf(max_silence_dbfs) else round(max_silence_dbfs, 3),
        'min_audio_corr': min_audio_corr,
        'audio_waveform_correlation': audio_corr_windows,
        'sha256': sha(dest_mov),
        'ops': op_reports,
    }
    return media, stage_b_report


def ensure_derived_otio(
    run: Path,
    manifest: dict,
    actual_02: dict,
    padding: dict,
    padding_plan_path: Path,
) -> dict:
    """Create or reuse read-only derived OTIO & single black master receipt for a validated padding plan."""
    from headless_timeline import span

    run = Path(run)
    plan_sha = padding['plan_sha256']
    short = plan_sha[:12]
    otio_path = run / f'shared-base-{short}.otio'
    receipt_path = run / f'shared-base-{short}.json'
    rate = Fraction(padding['rate'])
    fps_float = float(rate)
    resolution = list(manifest['resolution'])

    basis = {
        'policy': 'headless-shared-base-otio-v1',
        'padding_plan_sha256': plan_sha,
        'original_timeline_id': actual_02['timeline_id'],
        'original_fingerprint': actual_02['fingerprint'],
        'frames': padding['frames'],
        'rate': str(rate),
    }
    if receipt_path.is_file() and otio_path.is_file():
        old = load(receipt_path)
        require(
            old.get('basis') == basis and old.get('derived_otio', {}).get('sha256') == sha(otio_path),
            '派生共用底板 OTIO 或回执与本轮补时计划不符',
        )
        if old.get('black_asset'):
            ba = old['black_asset']
            ba_path = Path(ba['path'])
            require(ba_path.is_file() and sha(ba_path) == ba['sha256'], '派生共用底板黑场母片已变化或缺失')
        return {'otio_path': otio_path, 'receipt_path': receipt_path, 'receipt': old}

    ops = slice_segment_ops(padding, actual_02, 0, padding['frames'], 48000)
    black_asset = None
    black_ops = [op for op in ops if op['kind'] == 'black']
    if black_ops:
        max_black = max(op['out_frames'] for op in black_ops)
        master_doc = ensure_black_master(run / f'shared-base-{short}-black', max_black, rate, resolution)
        black_asset = master_doc['asset']

    source_path = str(Path(manifest['source']['path']).resolve(strict=True))
    timeline = otio.schema.Timeline(name=f"{manifest['timelines']['02']}-shared-{short}")
    timeline.global_start_time = otio.opentime.RationalTime(0, fps_float)
    timeline.metadata['rc19_shared_base'] = {
        **basis,
        'read_only': True,
        'padding_plan_path': str(Path(padding_plan_path).resolve()),
    }

    v_track = otio.schema.Track(name='V1', kind=otio.schema.TrackKind.Video)
    a_track = otio.schema.Track(name='A1', kind=otio.schema.TrackKind.Audio)

    for idx, op in enumerate(ops):
        kind = op['kind']
        out_f = op['out_frames']
        if kind == 'black':
            v_ref = (
                otio.schema.ExternalReference(target_url=black_asset['path'])
                if black_asset is not None
                else otio.schema.GeneratorReference(
                    name='black',
                    generator_kind='SolidColor',
                    parameters={'color': [0.0, 0.0, 0.0, 1.0]},
                )
            )
            v_clip = otio.schema.Clip(
                name=f'black-{idx:03d}',
                media_reference=v_ref,
                source_range=span(0, out_f, fps_float),
                metadata={'shared_base_op': op},
            )
            a_clip = otio.schema.Gap(
                name=f'silence-black-{idx:03d}',
                source_range=span(0, out_f, fps_float),
                metadata={'shared_base_op': op},
            )
            v_track.append(v_clip)
            a_track.append(a_clip)
        elif kind == 'source':
            for sub_i, (p0, p1) in enumerate(op['physical_spans']):
                sub_len = p1 - p0
                v_clip = otio.schema.Clip(
                    name=f'source-{idx:03d}-{sub_i:02d}',
                    media_reference=otio.schema.ExternalReference(target_url=source_path),
                    source_range=span(p0, sub_len, fps_float),
                    metadata={'shared_base_op': op},
                )
                a_clip = otio.schema.Clip(
                    name=f'source-{idx:03d}-{sub_i:02d}',
                    media_reference=otio.schema.ExternalReference(target_url=source_path),
                    source_range=span(p0, sub_len, fps_float),
                    metadata={'shared_base_op': op},
                )
                v_track.append(v_clip)
                a_track.append(a_clip)
        else:
            raise ValueError(f'未知派生底板区间类型（仅支持 RC19 source/black）：{kind}')

    timeline.tracks.append(v_track)
    timeline.tracks.append(a_track)

    markers_data = [
        {'kind': 'black', 'frames': e['derived_frames'], 'note': f"补黑 {e['frames']} 帧"}
        for e in padding['entries']
    ]
    for row in markers_data:
        color, title = MARKER_STYLE[row['kind']]
        f0, f1 = row['frames']
        marker = otio.schema.Marker(
            name=title,
            marked_range=span(f0, f1 - f0, fps_float),
            color=color,
            comment=row['note'],
            metadata={'rc19_shared_base': row},
        )
        timeline.tracks.markers.append(marker)

    with TemporaryDirectory(dir=run) as tmp:
        cand = Path(tmp) / otio_path.name
        otio.adapters.write_to_file(timeline, str(cand))
        reopened = otio.adapters.read_from_file(str(cand))
        require(len(reopened.tracks.markers) == len(markers_data), '派生 OTIO 范围标记回读不符')
        safe_replace(cand, otio_path)

    receipt = {
        'basis': basis,
        'derived_otio': record(otio_path),
        'padding_plan': record(padding_plan_path),
        'black_asset': black_asset,
        'original_timeline_id': actual_02['timeline_id'],
        'original_fingerprint': actual_02['fingerprint'],
        'range_markers': markers_data,
        'ops_count': len(ops),
    }
    write(receipt_path, receipt)
    return {'otio_path': otio_path, 'receipt_path': receipt_path, 'receipt': receipt}


def export_segment(
    manifest: dict,
    actual_02: dict,
    padding: dict,
    seg_start: int,
    seg_end: int,
    dest_mov: Path,
    *,
    binding: dict | None = None,
    encoder: str = 'auto',
    black_master_mkv: Path | None = None,
) -> dict:
    """Render and two-stage-verify one padded shared-base MOV segment via FFmpeg (reusing one black master)."""
    validate_headless_padding(padding, manifest, actual_02, binding)
    source = Path(manifest['source']['path']).resolve(strict=True)
    rate = Fraction(padding['rate'])
    resolution = list(manifest['resolution'])

    src_info = _ffprobe(source)
    a_stream, = [s for s in src_info['streams'] if s['codec_type'] == 'audio']
    sample_rate = int(a_stream['sample_rate'])
    require(int(a_stream['channels']) == 2, '原片须为双声道立体声')

    ops = slice_segment_ops(padding, actual_02, seg_start, seg_end, sample_rate)
    dest_mov = Path(dest_mov)
    dest_mov.parent.mkdir(parents=True, exist_ok=True)
    require(not dest_mov.exists(), f'输出路径已有未登记的文件：{dest_mov}')

    with TemporaryDirectory(dir=dest_mov.parent) as tmp_str:
        tmp = Path(tmp_str)
        master_mkv = Path(black_master_mkv) if black_master_mkv is not None else None
        master_verified = False
        black_ops = [op for op in ops if op['kind'] == 'black']
        if black_ops:
            max_black = max(op['out_frames'] for op in black_ops)
            if master_mkv is not None and master_mkv.is_file():
                # Caller provided a verified black master from ensure_derived_otio; ensure length covers max_black.
                master_nb = _count_video_frames(master_mkv, resolution)
                if master_nb >= max_black:
                    master_verified = True
                else:
                    master_mkv = None
            if master_mkv is None:
                master_doc = ensure_black_master(tmp / 'black-master', max_black, rate, resolution)
                master_mkv = Path(master_doc['asset']['path'])
                master_verified = True

        stage_a_mkv, stage_a_wav, stage_a_report = assemble_stage_a(
            source, ops, rate, resolution, sample_rate, tmp,
            src_info=src_info,
            black_master_mkv=master_mkv,
            black_master_verified=master_verified,
        )
        candidate = tmp / dest_mov.name
        media, stage_b_report = encode_and_verify_stage_b(
            stage_a_mkv, stage_a_wav, ops, rate, resolution, sample_rate, candidate, tmp,
            encoder=encoder,
        )
        safe_replace(candidate, dest_mov)

    return {
        'video': record(dest_mov),
        'media': media,
        'ops': ops,
        'stage_a_verification': stage_a_report,
        'stage_b_verification': stage_b_report,
        'decoded_verification': {
            'frames': seg_end - seg_start,
            'encoder': stage_b_report['encoder'],
            'stage_a': stage_a_report['status'],
            'stage_b': stage_b_report['status'],
            'max_frame_mae': stage_b_report['max_frame_mae'],
            'max_black_y_mean': stage_b_report['max_black_y_mean'],
            'max_black_y_pixel': stage_b_report['max_black_y_pixel'],
            'max_silence_rms_dbfs': stage_b_report['max_silence_rms_dbfs'],
            'min_audio_corr': stage_b_report['min_audio_corr'],
            'sha256': stage_b_report['sha256'],
        },
    }
