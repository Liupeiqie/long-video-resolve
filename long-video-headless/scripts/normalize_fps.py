#!/usr/bin/env python3
"""Pre-intake frame-rate normalizer for rough-cut source masters.

Policy (Option A):
  - Source CFR <= 30 fps (e.g. 24, 25, 30, 23.976, 29.97): skip untouched, zero re-encoding.
  - Source CFR > 30 fps (e.g. 50->25, 60->30, 59.94->29.97, 48->24, 47.952->23.976):
    exact integer frame decimation (÷2) into a new working master without modifying the source.
  - VFR or non-standard fractional rates: fail closed with a clear diagnostic.
"""
from __future__ import annotations

from argparse import ArgumentParser
from fractions import Fraction
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from ffmpeg_env import atomic_temp_path, run_ffmpeg, run_ffprobe
from frame_rates import (
    NTSC_RESOLVE_RATES,
    STANDARD_NTSC_RATES,
    ntsc_mov_timescale_args,
    require_supported_cfr,
    supported_cfr_rate,
)

MAX_INTAKE_FPS = Fraction(30, 1)
PCM_CODECS = frozenset({'pcm_s16le', 'pcm_s24le', 'pcm_s32le', 'pcm_s16be', 'pcm_s24be', 'pcm_s32be', 'pcm_f32le'})


def _file_identity(path: Path) -> tuple[int, int, int, int]:
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _file_sha256(path: Path) -> str:
    h = sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _parse_positive_fraction(raw: Any, label: str) -> Fraction:
    text = str(raw or '').strip()
    if not text or text == '0/0':
        raise ValueError(f'无法读取有效的 {label}：{raw!r}')
    try:
        value = Fraction(text)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f'无法解析 {label}：{raw!r}') from exc
    if value <= 0:
        raise ValueError(f'{label} 必须为正数：{raw!r}')
    return value


def probe_video_grid(path: Path | str, *, exact_frame_count: bool = True) -> dict[str, Any]:
    """Probe media strictly for CFR rate, exact video frame count, time_base, and audio presence."""
    media = Path(path).resolve(strict=True)
    proc = run_ffprobe([
        '-v', 'error',
        '-count_packets',
        '-show_entries',
        'stream=index,codec_type,codec_name,avg_frame_rate,r_frame_rate,time_base,width,height,nb_frames,nb_read_packets,duration:format=duration',
        '-of', 'json',
        str(media),
    ], timeout=120)
    data = json.loads(proc.stdout)
    streams = data.get('streams') or []
    videos = [s for s in streams if s.get('codec_type') == 'video']
    if len(videos) != 1:
        raise ValueError(f'仅支持单视频轨源片，当前检测到 {len(videos)} 条视频轨：{media.name}')
    v = videos[0]
    audios = [s for s in streams if s.get('codec_type') == 'audio']

    avg_rate = _parse_positive_fraction(v.get('avg_frame_rate'), 'avg_frame_rate')
    r_rate = _parse_positive_fraction(v.get('r_frame_rate'), 'r_frame_rate')
    if avg_rate != r_rate:
        raise ValueError(
            f'拒绝变帧率（VFR）源片：avg_frame_rate={avg_rate} != r_frame_rate={r_rate}（{media.name}）。'
            '请先转为标准恒定帧率（CFR）后再预处理。'
        )
    rate = require_supported_cfr(avg_rate)

    nb_frames_raw = str(v.get('nb_frames') or '')
    nb_packets_raw = str(v.get('nb_read_packets') or '')
    frame_count = None
    if nb_frames_raw.isdecimal() and nb_packets_raw.isdecimal() and int(nb_frames_raw) == int(nb_packets_raw) > 0:
        frame_count = int(nb_frames_raw)
    elif nb_packets_raw.isdecimal() and int(nb_packets_raw) > 0 and not exact_frame_count:
        frame_count = int(nb_packets_raw)
    else:
        dec = run_ffprobe([
            '-v', 'error', '-select_streams', 'v:0', '-count_frames',
            '-show_entries', 'stream=nb_read_frames', '-of', 'json', str(media),
        ], timeout=600)
        dec_streams = json.loads(dec.stdout).get('streams') or []
        raw_cnt = str((dec_streams[0] if dec_streams else {}).get('nb_read_frames') or '')
        if not raw_cnt.isdecimal() or int(raw_cnt) <= 0:
            raise ValueError(f'无法确认源片精确视频帧数：{media.name}')
        frame_count = int(raw_cnt)

    fmt_dur = (data.get('format') or {}).get('duration')
    a_dur = None
    a_codec = None
    if audios:
        a_codec = audios[0].get('codec_name')
        raw_ad = audios[0].get('duration') or fmt_dur
        if raw_ad not in (None, '', 'N/A'):
            try:
                a_dur = float(raw_ad)
            except ValueError:
                a_dur = None

    return {
        'path': str(media),
        'rate': rate,
        'rate_str': str(rate),
        'rate_label': NTSC_RESOLVE_RATES.get(rate, str(rate)),
        'frame_count': frame_count,
        'width': int(v.get('width') or 0),
        'height': int(v.get('height') or 0),
        'video_codec': v.get('codec_name'),
        'time_base': str(v.get('time_base') or ''),
        'has_audio': bool(audios),
        'audio_codec': a_codec,
        'audio_duration': a_dur,
        'duration_seconds': float(Fraction(frame_count, rate)),
    }


def plan_fps_normalization(rate: Fraction) -> dict[str, Any]:
    """Compute target CFR rate under Option A (<=30 skip, >30 exact integer ÷2 decimation)."""
    rate = require_supported_cfr(rate)
    if rate <= MAX_INTAKE_FPS:
        return {
            'action': 'skip',
            'source_rate': rate,
            'target_rate': rate,
            'divisor': 1,
            'reason': f'源片帧率 {NTSC_RESOLVE_RATES.get(rate, str(rate))} fps <= 30，无需降帧，直接使用原片。',
        }
    target = rate
    divisor = 1
    while target > MAX_INTAKE_FPS:
        target = target / 2
        divisor *= 2
    if not supported_cfr_rate(target) or target > MAX_INTAKE_FPS:
        raise ValueError(
            f'源片帧率 {rate} fps 无法按整数倍抽帧降至 <=30 的标准 CFR（计算得 {target}）。'
        )
    return {
        'action': 'downsample',
        'source_rate': rate,
        'target_rate': target,
        'divisor': divisor,
        'reason': (
            f'源片帧率 {NTSC_RESOLVE_RATES.get(rate, str(rate))} fps > 30，'
            f'执行精确 1/{divisor} 抽帧降至 {NTSC_RESOLVE_RATES.get(target, str(target))} fps CFR。'
        ),
    }


def default_output_path(input_path: Path, target_rate: Fraction, codec: str) -> Path:
    label = NTSC_RESOLVE_RATES.get(target_rate, str(target_rate))
    if codec in ('prores', 'ffv1'):
        suffix = '.mov'
    else:
        suffix = input_path.suffix.lower() if input_path.suffix.lower() in ('.mov', '.mp4') else '.mov'
    return input_path.with_name(f'{input_path.stem}_{label}fps{suffix}')


def _video_codec_args(codec: str, crf: int) -> list[str]:
    if codec == 'h264':
        return ['-c:v', 'libx264', '-preset', 'medium', '-crf', str(crf), '-pix_fmt', 'yuv420p']
    if codec == 'prores':
        return ['-c:v', 'prores_ks', '-profile:v', '3', '-vendor', 'apl0', '-pix_fmt', 'yuv422p10le']
    if codec == 'ffv1':
        return ['-c:v', 'ffv1', '-level', '3', '-pix_fmt', 'yuv422p10le']
    raise ValueError(f'不支持的视频编码器选项：{codec}')


def _audio_codec_args(audio_codec_opt: str, src_audio_codec: str | None, out_suffix: str) -> list[str]:
    if audio_codec_opt == 'copy':
        return ['-c:a', 'copy']
    if audio_codec_opt == 'pcm':
        return ['-c:a', 'pcm_s24le']
    if audio_codec_opt == 'aac':
        return ['-c:a', 'aac', '-b:a', '256k']
    # auto mode: copy whenever compatible with target container
    if out_suffix.lower() == '.mp4' and (src_audio_codec or '') in PCM_CODECS:
        return ['-c:a', 'aac', '-b:a', '256k']
    return ['-c:a', 'copy']


def normalize_fps(
    input_path: Path | str,
    output_path: Path | str | None = None,
    *,
    codec: str = 'h264',
    audio_codec: str = 'auto',
    crf: int = 14,
    check_only: bool = False,
    overwrite: bool = False,
    verify_source_sha256: bool = False,
    timeout: float = 7200,
) -> dict[str, Any]:
    """Normalize a >30 fps CFR source master down to <=30 fps CFR via exact integer decimation."""
    src = Path(input_path).resolve(strict=True)
    src_ident_before = _file_identity(src)
    src_sha_before = _file_sha256(src) if verify_source_sha256 else None

    src_grid = probe_video_grid(src)
    plan = plan_fps_normalization(src_grid['rate'])

    if plan['action'] == 'skip':
        return {
            'status': 'skipped',
            'action': 'skip',
            'reason': plan['reason'],
            'input': str(src),
            'output': str(src),
            'source_rate': src_grid['rate_str'],
            'source_rate_label': src_grid['rate_label'],
            'target_rate': src_grid['rate_str'],
            'target_rate_label': src_grid['rate_label'],
            'divisor': 1,
            'source_frames': src_grid['frame_count'],
            'output_frames': src_grid['frame_count'],
            'source_untouched': True,
        }

    target_rate: Fraction = plan['target_rate']
    divisor: int = plan['divisor']
    expected_frames = math.ceil(src_grid['frame_count'] / divisor)

    dst = Path(output_path).expanduser().resolve() if output_path is not None else default_output_path(src, target_rate, codec)
    if dst == src:
        raise ValueError('输出路径不能与源片路径相同；源片必须保持严格只读。')
    if codec in ('prores', 'ffv1') and dst.suffix.lower() != '.mov':
        raise ValueError(f'编码器 {codec} 需要 .mov 输出容器，当前为：{dst.name}')

    if check_only:
        return {
            'status': 'needs-normalize',
            'action': 'downsample',
            'reason': plan['reason'],
            'input': str(src),
            'suggested_output': str(dst),
            'source_rate': src_grid['rate_str'],
            'source_rate_label': src_grid['rate_label'],
            'target_rate': str(target_rate),
            'target_rate_label': NTSC_RESOLVE_RATES.get(target_rate, str(target_rate)),
            'divisor': divisor,
            'source_frames': src_grid['frame_count'],
            'expected_output_frames': expected_frames,
        }

    if dst.exists() and not overwrite:
        raise FileExistsError(f'目标文件已存在（如需覆盖请加 --overwrite）：{dst}')

    # Exact integer decimation (keep frames 0, divisor, 2*divisor, ...) with rational CFR PTS.
    vf = f"select='not(mod(n\\,{divisor}))',setpts=N/(({target_rate.numerator}/{target_rate.denominator})*TB)"
    v_args = _video_codec_args(codec, crf)
    mux_args = list(ntsc_mov_timescale_args(target_rate))
    if dst.suffix.lower() in ('.mp4', '.mov'):
        mux_args.extend(['-movflags', '+faststart'])
    if codec == 'ffv1' and target_rate in STANDARD_NTSC_RATES:
        mux_args = ['-strict', '-2', *mux_args]

    with atomic_temp_path(dst, suffix=dst.suffix) as tmp:
        cmd: list[Any] = [
            '-y',
            '-i', str(src),
            '-map', '0:v:0',
            '-vf', vf,
            '-fps_mode', 'cfr',
            '-r', str(target_rate),
            *v_args,
        ]
        if src_grid['has_audio']:
            cmd.extend(['-map', '0:a:0', *_audio_codec_args(audio_codec, src_grid['audio_codec'], dst.suffix)])
        else:
            cmd.append('-an')
        cmd.extend([*mux_args, str(tmp)])
        run_ffmpeg(cmd, timeout=timeout, capture_output=True)

        out_grid = probe_video_grid(tmp)
        if out_grid['rate'] != target_rate:
            raise ValueError(f'输出帧率核验失败：期望 {target_rate}，实测 {out_grid["rate"]}')
        if out_grid['frame_count'] != expected_frames:
            raise ValueError(f'输出帧数核验失败：期望 {expected_frames}，实测 {out_grid["frame_count"]}')
        if target_rate in STANDARD_NTSC_RATES:
            expected_tb = Fraction(1, target_rate.numerator)
            actual_tb = _parse_positive_fraction(out_grid['time_base'], 'output time_base')
            if actual_tb != expected_tb:
                raise ValueError(f'NTSC time_base 核验失败：期望 {expected_tb}，实测 {actual_tb}')
        if src_grid['has_audio'] and out_grid['audio_duration'] is not None:
            tol = max(0.08, 2.0 / float(target_rate))
            drift = abs(out_grid['audio_duration'] - out_grid['duration_seconds'])
            if drift > tol:
                raise ValueError(
                    f'音画时长核验失败：音频 {out_grid["audio_duration"]:.3f}s vs 视频 {out_grid["duration_seconds"]:.3f}s（偏差 {drift:.3f}s）'
                )
        os.replace(tmp, dst)

    if _file_identity(src) != src_ident_before:
        raise RuntimeError(f'检测到源文件在预处理期间发生变化：{src}')
    if src_sha_before is not None and _file_sha256(src) != src_sha_before:
        raise RuntimeError(f'检测到源文件 SHA-256 在预处理期间发生变化：{src}')

    return {
        'status': 'normalized',
        'action': 'downsample',
        'reason': plan['reason'],
        'input': str(src),
        'output': str(dst),
        'codec': codec,
        'source_rate': src_grid['rate_str'],
        'source_rate_label': src_grid['rate_label'],
        'target_rate': out_grid['rate_str'],
        'target_rate_label': out_grid['rate_label'],
        'output_time_base': out_grid['time_base'],
        'divisor': divisor,
        'source_frames': src_grid['frame_count'],
        'output_frames': out_grid['frame_count'],
        'has_audio': out_grid['has_audio'],
        'source_untouched': True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--input', '-i', required=True, type=Path, help='源视频路径（严格只读）')
    parser.add_argument('--output', '-o', type=Path, default=None, help='输出路径（省略时自动生成 *_<fps>fps.<ext>）')
    parser.add_argument('--codec', choices=('h264', 'prores', 'ffv1'), default='h264',
                        help='降帧视频编码（默认 h264 CRF14；可选 prores 422 HQ 或无损 ffv1）')
    parser.add_argument('--audio-codec', choices=('auto', 'copy', 'pcm', 'aac'), default='auto',
                        help='音轨处理策略（默认 auto：容器兼容时无损直拷 copy）')
    parser.add_argument('--crf', type=int, default=14, help='h264 编码 CRF（默认 14，视觉无损）')
    parser.add_argument('--check-only', action='store_true', help='仅检测是否需要降帧，不写入文件')
    parser.add_argument('--overwrite', action='store_true', help='允许覆盖已存在的目标输出文件')
    parser.add_argument('--verify-source-sha256', action='store_true', help='额外校验源片前后 SHA-256 未变化')
    args = parser.parse_args(argv)
    try:
        report = normalize_fps(
            args.input,
            args.output,
            codec=args.codec,
            audio_codec=args.audio_codec,
            crf=args.crf,
            check_only=args.check_only,
            overwrite=args.overwrite,
            verify_source_sha256=args.verify_source_sha256,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({'status': 'error', 'error': str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
