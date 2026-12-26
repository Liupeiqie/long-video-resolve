#!/usr/bin/env python3
"""Standard local evidence CLI for RC19 Headless fine-editing.

Replaces ad-hoc per-course helper scripts (audio_evidence.py, cut_sheet.py, ending.py,
recheck_*_audio.py) with three deterministic, auditable subcommands:
  - interval : compare return vs base PCM RMS/peak/silencedetect + boundary strip JPEG
  - cut-sheet: stitch cut-evidence JPEGs into compact contact sheets + pre/post pixel MAE
  - tail     : measure ending audio decay curve to pinpoint true digital-zero tail frame
"""
from argparse import ArgumentParser
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from fine_runtime import adopt, load, media_subprocess_env, obs, record, resolve_media_binary

SILENCE_START_RE = re.compile(r'silence_start:\s*([0-9.]+)')
SILENCE_END_RE = re.compile(r'silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)')


def _decode_pcm_mono(video: Path, start_s: float, duration_s: float, rate: int = 16000) -> np.ndarray:
    ffmpeg = resolve_media_binary('ffmpeg')
    cmd = [
        ffmpeg, '-nostdin', '-v', 'error',
        '-ss', f'{max(0.0, start_s):.6f}',
        '-t', f'{max(0.02, duration_s):.6f}',
        '-i', str(video),
        '-map', '0:a:0', '-vn', '-ac', '1', '-ar', str(rate), '-f', 'f32le', '-',
    ]
    raw = subprocess.check_output(cmd, env=media_subprocess_env(bin_path=ffmpeg))
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype='<f4')


def _frame_rms(samples, sample_rate, fps):
    """Use cumulative frame boundaries; rounding samples/frame accumulates NTSC drift."""
    rate = Fraction(str(fps))
    frames = round(Fraction(samples.size, sample_rate) * rate)
    while frames and round(Fraction(frames * sample_rate, rate)) > samples.size:
        frames -= 1
    if not frames:
        return np.zeros(0, dtype=np.float64)
    edges = np.array([round(Fraction(i * sample_rate, rate)) for i in range(frames + 1)], dtype=np.int64)
    power = np.square(samples[:edges[-1]].astype(np.float64))
    return np.sqrt(np.add.reduceat(power, edges[:-1]) / np.diff(edges))


def _audio_stats(samples: np.ndarray, sample_rate: int = 16000, frame_fps: float = 50.0) -> dict:
    if samples.size == 0:
        return {'samples': 0, 'peak_dbfs': -120.0, 'rms_dbfs': -120.0,
                'active_frame_ratio': 0.0, 'frame_rms_max_dbfs': -120.0}
    peak = float(np.max(np.abs(samples)))
    rms = float(np.sqrt(np.mean(samples * samples)))
    peak_db = round(20.0 * math.log10(peak), 2) if peak > 1e-6 else -120.0
    rms_db = round(20.0 * math.log10(rms), 2) if rms > 1e-6 else -120.0
    f_rms = _frame_rms(samples, sample_rate, frame_fps)
    if f_rms.size > 0:
        thresh = 10.0 ** (-45.0 / 20.0)
        active_ratio = round(float(np.mean(f_rms >= thresh)), 4)
        f_max = float(np.max(f_rms))
        f_max_db = round(20.0 * math.log10(f_max), 2) if f_max > 1e-6 else -120.0
    else:
        active_ratio = 0.0
        f_max_db = rms_db
    return {
        'samples': int(samples.size),
        'peak_dbfs': peak_db,
        'rms_dbfs': rms_db,
        'active_frame_ratio': active_ratio,
        'frame_rms_max_dbfs': f_max_db,
    }


def _extract_still(video: Path, time_s: float, target: Path, width: int = 320) -> bool:
    ffmpeg = resolve_media_binary('ffmpeg')
    cmd = [
        ffmpeg, '-nostdin', '-v', 'error', '-y',
        '-ss', f'{max(0.0, time_s):.6f}', '-i', str(video),
        '-frames:v', '1', '-vf', f'scale={width}:-2', '-q:v', '4', str(target),
    ]
    res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env=media_subprocess_env(bin_path=ffmpeg))
    return res.returncode == 0 and target.is_file() and target.stat().st_size > 0


def probe_interval(return_video: Path, fps: Fraction, start_frame: int, end_frame: int,
                   out_dir: Path, *, base_video: Path = None, base_frames=None, pad_seconds: float = 0.3) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    fps_f = float(fps)
    start_s = start_frame / fps_f
    dur_s = max(1, end_frame - start_frame) / fps_f
    ret_pcm = _decode_pcm_mono(return_video, start_s, dur_s)
    ret_wide = _decode_pcm_mono(return_video, max(0.0, start_s - pad_seconds), dur_s + 2 * pad_seconds)

    result = {
        'policy': 'fine-probe-interval-v1',
        'fps': str(fps),
        'return_video': record(return_video),
        'return_frames': [start_frame, end_frame],
        'duration_seconds': round(dur_s, 3),
        'return_audio': {
            'exact': _audio_stats(ret_pcm, frame_fps=fps),
            'wide': _audio_stats(ret_wide, frame_fps=fps),
        },
    }
    if base_video is not None and base_video.is_file():
        b_start, b_end = base_frames if base_frames is not None else (start_frame, end_frame)
        bs = b_start / fps_f
        bd = max(1, b_end - b_start) / fps_f
        base_pcm = _decode_pcm_mono(base_video, bs, bd)
        result['base_video'] = record(base_video)
        result['base_frames'] = [b_start, b_end]
        result['base_audio'] = {'exact': _audio_stats(base_pcm, frame_fps=fps)}
        result['likely_return_silent_drop'] = (
            result['base_audio']['exact']['rms_dbfs'] > -35.0
            and result['return_audio']['exact']['rms_dbfs'] < -45.0
            and result['return_audio']['exact']['active_frame_ratio'] < 0.05
        )
    else:
        result['likely_return_silent'] = (
            result['return_audio']['exact']['rms_dbfs'] < -45.0
            and result['return_audio']['exact']['active_frame_ratio'] < 0.05
        )

    # Extract 3 key stills (start, mid, end-1) into one compact contact strip
    sample_frames = sorted({max(0, start_frame), (start_frame + end_frame) // 2, max(0, end_frame - 1)})
    tiles = []
    for idx, f in enumerate(sample_frames):
        tmp_jpg = out_dir / f'_tile_{idx}.jpg'
        if _extract_still(return_video, f / fps_f, tmp_jpg):
            with Image.open(tmp_jpg) as im:
                tiles.append((f, im.convert('RGB').copy()))
            tmp_jpg.unlink(missing_ok=True)
    if tiles:
        w = max(im.width for _, im in tiles)
        h = max(im.height for _, im in tiles)
        strip = Image.new('RGB', (w * len(tiles), h + 22), (20, 20, 20))
        draw = ImageDraw.Draw(strip)
        for i, (f, im) in enumerate(tiles):
            strip.paste(im, (i * w, 22))
            draw.text((i * w + 6, 4), f'frame {f} ({f/fps_f:.2f}s)', fill=(240, 240, 240))
        strip_path = out_dir / f'interval-{start_frame}-{end_frame}.jpg'
        strip.save(strip_path, quality=85)
        result['contact_strip'] = record(strip_path)

    out_json = out_dir / f'interval-{start_frame}-{end_frame}.json'
    adopt(out_json, result)
    return {'json': str(out_json), 'data': result}


def build_cut_sheets(evidence_json: Path, out_dir: Path, *, rows_per_sheet: int = 8,
                     static_mae_threshold: float = 4.5) -> dict:
    """Stitch cut-evidence JPEGs into compact contact sheets and measure pre/post frame pixel MAE."""
    ev = load(evidence_json)
    ev_dir = evidence_json.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    scored = []
    for item in ev.get('items', []):
        pics = [p for p in item.get('pictures', []) if p.get('image')]
        mae = None
        if len(pics) >= 2:
            p1, p2 = ev_dir / pics[0]['image'], ev_dir / pics[1]['image']
            if p1.is_file() and p2.is_file():
                with Image.open(p1) as im1, Image.open(p2) as im2:
                    a1 = np.asarray(im1.convert('RGB').resize((160, 90)), dtype=np.float32)
                    a2 = np.asarray(im2.convert('RGB').resize((160, 90)), dtype=np.float32)
                    mae = round(float(np.mean(np.abs(a1 - a2))), 2)
        scored.append({
            'id': item['id'],
            'kind': item.get('kind'),
            'frame': item.get('frame'),
            'range': item.get('range'),
            'pixel_mae': mae,
            'likely_smooth_or_static': (mae is not None and mae < static_mae_threshold),
            'images': [str(ev_dir / p['image']) for p in pics[:2]],
        })

    sheets = []
    for sheet_idx in range(0, len(scored), rows_per_sheet):
        chunk = scored[sheet_idx:sheet_idx + rows_per_sheet]
        row_h = 180 + 24
        col_w = 320
        canvas = Image.new('RGB', (col_w * 2 + 12, row_h * len(chunk)), (18, 18, 18))
        draw = ImageDraw.Draw(canvas)
        for r_i, row in enumerate(chunk):
            y = r_i * row_h
            tag = f"{row['id']} ({row['kind']})  MAE={row['pixel_mae']}"
            if row['likely_smooth_or_static']:
                tag += ' [LOW-DIFF]'
            draw.text((8, y + 4), tag, fill=(240, 230, 120) if not row['likely_smooth_or_static'] else (140, 230, 160))
            for c_i, img_p in enumerate(row['images']):
                if Path(img_p).is_file():
                    with Image.open(img_p) as im:
                        im_r = im.convert('RGB').resize((col_w, 180))
                        canvas.paste(im_r, (c_i * (col_w + 8), y + 22))
        sheet_path = out_dir / f'cut-sheet-{(sheet_idx // rows_per_sheet) + 1:02d}.jpg'
        canvas.save(sheet_path, quality=84)
        sheets.append(record(sheet_path))

    summary = {
        'policy': 'fine-cut-sheet-v1',
        'evidence_source': record(evidence_json),
        'total_items': len(scored),
        'low_diff_count': sum(1 for s in scored if s['likely_smooth_or_static']),
        'static_mae_threshold': static_mae_threshold,
        'sheets': sheets,
        'items': scored,
    }
    summary_path = out_dir / 'cut-sheets-summary.json'
    adopt(summary_path, summary)
    return {'json': str(summary_path), 'data': summary}


def probe_tail(video: Path, fps: Fraction, out_dir: Path, *, tail_seconds: float = 15.0,
               silence_threshold_dbfs: float = -50.0) -> dict:
    """Measure per-frame RMS decay at the end of a video to find true digital-zero tail frame."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ffprobe = resolve_media_binary('ffprobe')
    probe_out = subprocess.check_output([
        ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1', str(video)
    ], env=media_subprocess_env(bin_path=ffprobe)).decode('utf-8').strip()
    total_s = float(probe_out)
    fps_f = float(fps)
    total_frames = int(round(total_s * fps_f))
    start_s = max(0.0, total_s - tail_seconds)
    start_frame = int(round(start_s * fps_f))
    start_s = float(Fraction(start_frame, fps))
    pcm = _decode_pcm_mono(video, start_s, total_s - start_s)
    rms = _frame_rms(pcm, 16000, fps)
    if rms.size > 0:
        db = np.where(rms > 1e-6, 20.0 * np.log10(np.maximum(rms, 1e-6)), -120.0)
        above = np.where(db >= silence_threshold_dbfs)[0]
        last_audible_rel = int(above[-1]) if above.size > 0 else -1
    else:
        db = np.array([], dtype=np.float32)
        last_audible_rel = -1

    last_audible_frame = start_frame + last_audible_rel if last_audible_rel >= 0 else start_frame
    trailing_silent_frames = max(0, total_frames - (last_audible_frame + 1))

    result = {
        'policy': 'fine-probe-tail-v1',
        'video': record(video),
        'fps': str(fps),
        'total_frames': total_frames,
        'scanned_from_frame': start_frame,
        'silence_threshold_dbfs': silence_threshold_dbfs,
        'last_audible_frame': last_audible_frame,
        'last_audible_seconds': round(last_audible_frame / fps_f, 3),
        'trailing_silent_frames': trailing_silent_frames,
        'trailing_silent_seconds': round(trailing_silent_frames / fps_f, 3),
        'tail_min_rms_dbfs': round(float(np.min(db)), 2) if db.size else -120.0,
        'tail_max_rms_dbfs': round(float(np.max(db)), 2) if db.size else -120.0,
    }
    still_path = out_dir / 'tail-last-audible.jpg'
    if _extract_still(video, max(0.0, last_audible_frame / fps_f), still_path):
        result['still'] = record(still_path)
    out_json = out_dir / 'tail-evidence.json'
    adopt(out_json, result)
    return {'json': str(out_json), 'data': result}


def main(argv=None):
    parser = ArgumentParser(description='Standard local evidence probe CLI for RC19 Headless fine-editing.')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_int = sub.add_parser('interval', help='Measure return/base audio & extract boundary contact strip.')
    p_int.add_argument('--return-video', required=True, type=Path)
    p_int.add_argument('--base-video', type=Path)
    p_int.add_argument('--fps', required=True, type=Fraction)
    p_int.add_argument('--frames', nargs=2, required=True, type=int, metavar=('START', 'END'))
    p_int.add_argument('--base-frames', nargs=2, type=int, metavar=('START', 'END'))
    p_int.add_argument('--out', required=True, type=Path)

    p_cut = sub.add_parser('cut-sheet', help='Build compact contact sheets & pixel MAE from cut-evidence.')
    p_cut.add_argument('--evidence', required=True, type=Path)
    p_cut.add_argument('--out', required=True, type=Path)
    p_cut.add_argument('--rows-per-sheet', type=int, default=8)
    p_cut.add_argument('--static-mae', type=float, default=4.5)

    p_tail = sub.add_parser('tail', help='Measure ending audio decay to pinpoint true digital-zero tail frame.')
    p_tail.add_argument('--video', required=True, type=Path)
    p_tail.add_argument('--fps', required=True, type=Fraction)
    p_tail.add_argument('--seconds', type=float, default=15.0)
    p_tail.add_argument('--threshold-dbfs', type=float, default=-50.0)
    p_tail.add_argument('--out', required=True, type=Path)

    args = parser.parse_args(argv)
    if args.cmd == 'interval':
        out = probe_interval(args.return_video, args.fps, args.frames[0], args.frames[1],
                             args.out, base_video=args.base_video, base_frames=args.base_frames)
    elif args.cmd == 'cut-sheet':
        out = build_cut_sheets(args.evidence, args.out, rows_per_sheet=args.rows_per_sheet,
                               static_mae_threshold=args.static_mae)
    else:
        out = probe_tail(args.video, args.fps, args.out, tail_seconds=args.seconds,
                         silence_threshold_dbfs=args.threshold_dbfs)
    print(json.dumps({'json': out['json'], 'summary': {k: v for k, v in out['data'].items()
                      if k not in ('items',)}}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
