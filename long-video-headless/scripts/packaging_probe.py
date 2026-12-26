#!/usr/bin/env python3
"""Packaging transition probe & multi-sheet strip builder for outro / mid-packaging windows.

Guarantees:
- Continuous 64x36 gray8 streaming probes (`step=1` for <= 7200f; dense stride + `step=1` refinement for > 7200f)
  or test-injected `decode_batch_fn` / `scan_gray_frames_fn` / `scan_luma_fn` hooks.
- Joint dark-run + 2D spatial `pair_mad` transition detection so gradual fades and equal-luma hard cuts
  are both surfaced accurately.
- Multi-sheet partitioning (`select_packaging_strip_frame_chunks`) that never drops required anchors or detected
  transition frames when total required frames exceed `max_frames` (default 18).
- Safe fallback on missing or corrupt placeholder videos so unit tests with dummy files never crash.
"""
from __future__ import annotations

import inspect
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from course_plan import sha
from evidence_integrity import decode_exact_frame_rgb_batch
import ffmpeg_env


_TILE_W = 240
_TILE_H = 135
_LABEL_H = 22
_BANNER_H = 26


def _clamp_frame(frame: int, lo: int, hi_inclusive: int) -> int:
    return max(lo, min(hi_inclusive, int(frame)))


def _to_gray2d(frame_obj: Any) -> np.ndarray | None:
    if frame_obj is None:
        return None
    if isinstance(frame_obj, Image.Image):
        return np.asarray(frame_obj.convert('L'), dtype=np.float32)
    arr = np.asarray(frame_obj)
    if arr.ndim == 2:
        return arr.astype(np.float32, copy=False)
    if arr.ndim == 3 and arr.shape[2] >= 3:
        rgb = arr[:, :, :3].astype(np.float32, copy=False)
        return 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    if arr.ndim == 3 and arr.shape[2] == 1:
        return arr[:, :, 0].astype(np.float32, copy=False)
    return None


def _run_gray8_ffmpeg_chunk(
    video_path: Path,
    start_f: int,
    count: int,
    fps: float,
    width: int,
    height: int,
    *,
    step: int = 1,
) -> list[tuple[int, np.ndarray]]:
    """Stream raw gray8 frames via FFmpeg (VideoToolbox first on Darwin with CPU fallback)."""
    if count <= 0 or fps <= 0:
        return []
    ff = ffmpeg_env.ffmpeg_bin()
    run_env = ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff)
    ts = max(0.0, (start_f - 0.5) / fps)
    step = max(1, int(step))
    vf_parts = []
    out_count = count
    if step > 1:
        vf_parts.append(f"select='not(mod(n\\,{step}))'")
        out_count = max(1, math.ceil(count / step))
    vf_parts.append(f'scale={width}:{height},format=gray')
    vf = ','.join(vf_parts)
    frame_bytes = width * height

    def _exec(hw: bool) -> bytes:
        cmd = [ff, '-v', 'error', '-nostdin']
        if hw:
            cmd += ['-hwaccel', 'videotoolbox']
        else:
            cmd += ['-threads', '2']
        cmd += [
            '-ss', f'{ts:.6f}', '-i', str(video_path), '-map', '0:v:0', '-an', '-sn',
            '-fps_mode', 'passthrough', '-frames:v', str(out_count), '-vf', vf, '-f', 'rawvideo', 'pipe:1',
        ]
        return subprocess.run(
            cmd, capture_output=True, check=True, timeout=120, env=run_env,
        ).stdout

    use_vt = (
        sys.platform == 'darwin'
        and count >= 30
        and os.environ.get('LV_DISABLE_VIDEOTOOLBOX') != '1'
        and os.environ.get('LV_DISABLE_HW_DECODE') != '1'
    )
    raw = b''
    if use_vt:
        try:
            raw = _exec(True)
        except (subprocess.SubprocessError, OSError) as exc:
            ffmpeg_env.record_hw_fallback('packaging_probe_vt', str(exc), emit_stderr=False)
            raw = b''
    if len(raw) < frame_bytes:
        try:
            raw = _exec(False)
        except (subprocess.SubprocessError, OSError):
            return []

    n_got = min(out_count, len(raw) // frame_bytes)
    out: list[tuple[int, np.ndarray]] = []
    for idx in range(n_got):
        chunk = raw[idx * frame_bytes:(idx + 1) * frame_bytes]
        arr = np.frombuffer(chunk, dtype=np.uint8).reshape((height, width)).astype(np.float32)
        out.append((start_f + idx * step, arr))
    return out


def _scan_gray_frames(
    video_path: str | Path,
    start_f: int,
    end_f: int,
    fps: float,
    width: int = 64,
    height: int = 36,
    *,
    step: int = 1,
) -> list[tuple[int, np.ndarray]]:
    vp = Path(video_path)
    if end_f <= start_f or not vp.is_file():
        return []
    span = end_f - start_f
    chunk_frames = 2400
    all_frames: list[tuple[int, np.ndarray]] = []
    cur = start_f
    while cur < end_f:
        cnt = min(chunk_frames, end_f - cur)
        # Align multi-chunk stepping cleanly when step > 1
        got = _run_gray8_ffmpeg_chunk(vp, cur, cnt, fps, width, height, step=step)
        if not got:
            break
        all_frames.extend(got)
        cur += cnt
    return [pair for pair in all_frames if start_f <= pair[0] < end_f][:span]


def _invoke_scan_gray_fn(fn, video_path: str | Path, start_f: int, end_f: int, fps: float) -> list[tuple[int, np.ndarray]]:
    try:
        rows = fn(video_path, start_f, end_f, fps, width=64, height=36)
    except TypeError:
        rows = fn(video_path, start_f, end_f, fps)
    out: list[tuple[int, np.ndarray]] = []
    for f, im in rows or []:
        g = _to_gray2d(im)
        if g is not None:
            out.append((int(f), g))
    out.sort(key=lambda x: x[0])
    return out


def _invoke_decode_batch_fn(fn, video_path: str | Path, frames: list[int], fps: float) -> dict[int, np.ndarray]:
    if not frames:
        return {}
    try:
        imgs = fn(video_path, frames, fps, width=64, height=36)
    except TypeError:
        imgs = fn(video_path, frames, fps)
    if not imgs or len(imgs) != len(frames):
        return {}
    out: dict[int, np.ndarray] = {}
    for f, im in zip(frames, imgs):
        g = _to_gray2d(im)
        if g is not None:
            out[int(f)] = g
    return out


def _detect_from_gray_frames(
    frames_gray: list[tuple[int, np.ndarray]],
    lo: int,
    hi: int,
    fps: float,
    *,
    dark_luma_thresh: float = 24.0,
    dluma_thresh: float = 12.0,
    pair_mad_thresh: float = 10.0,
    min_black_n: int = 4,
) -> dict[str, Any]:
    if not frames_gray:
        return {'transition_frames': [], 'transition_hints': [], 'luma_samples': []}

    # Deduplicate & sort
    by_f: dict[int, np.ndarray] = {}
    for f, g in frames_gray:
        if lo <= int(f) < hi:
            by_f[int(f)] = g
    ordered = sorted(by_f.items(), key=lambda x: x[0])
    if not ordered:
        return {'transition_frames': [], 'transition_hints': [], 'luma_samples': []}

    lumas = {f: float(g.mean()) for f, g in ordered}

    # 1. Detect dark runs (mean_luma <= 24.0 for >= min_black_n consecutive frames)
    dark_runs: list[tuple[int, int]] = []
    run_start: int | None = None
    prev_dark_f: int | None = None
    for f, _ in ordered:
        if lumas[f] <= dark_luma_thresh:
            if run_start is None or (prev_dark_f is not None and f - prev_dark_f > 1):
                if run_start is not None and prev_dark_f is not None:
                    if prev_dark_f - run_start + 1 >= min_black_n:
                        dark_runs.append((run_start, prev_dark_f))
                run_start = f
            prev_dark_f = f
        else:
            if run_start is not None and prev_dark_f is not None:
                if prev_dark_f - run_start + 1 >= min_black_n:
                    dark_runs.append((run_start, prev_dark_f))
            run_start = None
            prev_dark_f = None
    if run_start is not None and prev_dark_f is not None and (prev_dark_f - run_start + 1 >= min_black_n):
        dark_runs.append((run_start, prev_dark_f))

    dark_events: dict[int, dict[str, Any]] = {}
    for rs, re_f in dark_runs:
        if rs > lo and (rs - 1) in lumas:
            g_prev = by_f[rs - 1]
            g_cur = by_f[rs]
            pmad = float(np.mean(np.abs(g_cur - g_prev))) if g_prev.shape == g_cur.shape else 0.0
            dluma = abs(lumas[rs] - lumas[rs - 1])
            dark_events[rs] = {
                'frame': rs,
                'kind': 'dark_onset',
                'luma_before': round(lumas[rs - 1], 2),
                'luma_after': round(lumas[rs], 2),
                'delta_luma': round(dluma, 2),
                'pair_mad': round(pmad, 2),
                'dark_run': [rs, re_f],
                '_priority': (1, re_f - rs + 1, pmad + dluma),
            }
        exit_f = re_f + 1
        if exit_f < hi and exit_f in lumas:
            g_prev = by_f[re_f]
            g_cur = by_f[exit_f]
            pmad = float(np.mean(np.abs(g_cur - g_prev))) if g_prev.shape == g_cur.shape else 0.0
            dluma = abs(lumas[exit_f] - lumas[re_f])
            dark_events[exit_f] = {
                'frame': exit_f,
                'kind': 'dark_exit',
                'luma_before': round(lumas[re_f], 2),
                'luma_after': round(lumas[exit_f], 2),
                'delta_luma': round(dluma, 2),
                'pair_mad': round(pmad, 2),
                'dark_run': [rs, re_f],
                '_priority': (1, re_f - rs + 1, pmad + dluma),
            }

    # 2. Detect consecutive frame transitions (|Δluma| >= 12.0 OR 2D spatial pair_mad >= 10.0)
    cut_candidates: list[dict[str, Any]] = []
    for idx in range(1, len(ordered)):
        f_prev, g_prev = ordered[idx - 1]
        f_cur, g_cur = ordered[idx]
        if f_cur - f_prev != 1 or g_prev.shape != g_cur.shape:
            continue
        pmad = float(np.mean(np.abs(g_cur - g_prev)))
        dluma = abs(lumas[f_cur] - lumas[f_prev])
        if dluma >= dluma_thresh or pmad >= pair_mad_thresh:
            kind = 'luma_jump' if dluma >= dluma_thresh else 'spatial_cut'
            cut_candidates.append({
                'frame': f_cur,
                'kind': kind,
                'luma_before': round(lumas[f_prev], 2),
                'luma_after': round(lumas[f_cur], 2),
                'delta_luma': round(dluma, 2),
                'pair_mad': round(pmad, 2),
                '_priority': (0, 0, pmad + dluma),
            })

    # Coalesce consecutive cut peaks within <= 3 frames, preserving dark boundary frames
    merged_events: dict[int, dict[str, Any]] = dict(dark_events)
    if cut_candidates:
        clusters: list[list[dict[str, Any]]] = [[cut_candidates[0]]]
        for cand in cut_candidates[1:]:
            if cand['frame'] - clusters[-1][-1]['frame'] <= 3:
                clusters[-1].append(cand)
            else:
                clusters.append([cand])
        for cluster in clusters:
            # Skip emitting a redundant cut right on top of a dark boundary (within <= 2 frames)
            if any(abs(c['frame'] - df) <= 2 for c in cluster for df in dark_events):
                continue
            best = max(cluster, key=lambda c: c['pair_mad'] + c['delta_luma'])
            merged_events[best['frame']] = best

    ordered_events = sorted(merged_events.values(), key=lambda e: int(e['frame']))
    hints = [{k: v for k, v in e.items() if k != '_priority'} for e in ordered_events]
    transition_frames = [int(h['frame']) for h in hints]

    # Build bounded luma_samples covering transitions, dark runs, and uniform milestones
    sample_fs: set[int] = {ordered[0][0], ordered[-1][0]}
    for h in hints:
        f = int(h['frame'])
        for df in (f - 2, f - 1, f, f + 1, f + 2):
            if df in lumas:
                sample_fs.add(df)
    for rs, re_f in dark_runs:
        for df in (rs, re_f):
            if df in lumas:
                sample_fs.add(df)
    step_sample = max(1, len(ordered) // 24)
    for f, _ in ordered[::step_sample]:
        sample_fs.add(f)
    luma_samples = [
        {'frame': f, 'mean_luma': round(lumas[f], 2)}
        for f in sorted(sample_fs)[:64]
    ]
    return {
        'transition_frames': transition_frames,
        'transition_hints': hints,
        'luma_samples': luma_samples,
    }


def _detect_from_luma_rows(
    rows: list[dict[str, Any]],
    lo: int,
    hi: int,
    *,
    min_black_n: int = 4,
) -> dict[str, Any]:
    by_f: dict[int, float] = {}
    for row in rows or []:
        if 'frame' in row and 'mean_luma' in row:
            f = int(row['frame'])
            if lo <= f < hi:
                by_f[f] = float(row['mean_luma'])
    ordered = sorted(by_f.items())
    if not ordered:
        return {'transition_frames': [], 'transition_hints': [], 'luma_samples': []}

    events: dict[int, dict[str, Any]] = {}
    run_start: int | None = None
    prev_f: int | None = None
    for f, luma in ordered:
        if luma <= 24.0:
            if run_start is None or (prev_f is not None and f - prev_f > 1):
                run_start = f
            prev_f = f
        else:
            if run_start is not None and prev_f is not None and (prev_f - run_start + 1 >= min_black_n):
                if run_start > lo and (run_start - 1) in by_f:
                    events[run_start] = {
                        'frame': run_start,
                        'kind': 'dark_onset',
                        'luma_before': round(by_f[run_start - 1], 2),
                        'luma_after': round(by_f[run_start], 2),
                        'delta_luma': round(abs(by_f[run_start] - by_f[run_start - 1]), 2),
                        'pair_mad': 0.0,
                        'dark_run': [run_start, prev_f],
                    }
                if f in by_f:
                    events[f] = {
                        'frame': f,
                        'kind': 'dark_exit',
                        'luma_before': round(by_f[prev_f], 2),
                        'luma_after': round(luma, 2),
                        'delta_luma': round(abs(luma - by_f[prev_f]), 2),
                        'pair_mad': 0.0,
                        'dark_run': [run_start, prev_f],
                    }
            run_start = None
            prev_f = None
    for idx in range(1, len(ordered)):
        f0, l0 = ordered[idx - 1]
        f1, l1 = ordered[idx]
        if f1 - f0 == 1 and abs(l1 - l0) >= 12.0 and not any(abs(f1 - df) <= 2 for df in events):
            events[f1] = {
                'frame': f1,
                'kind': 'luma_jump',
                'luma_before': round(l0, 2),
                'luma_after': round(l1, 2),
                'delta_luma': round(abs(l1 - l0), 2),
                'pair_mad': 0.0,
            }
    hints = sorted(events.values(), key=lambda e: e['frame'])
    luma_samples = [{'frame': f, 'mean_luma': round(v, 2)} for f, v in ordered[:64]]
    return {
        'transition_frames': [int(h['frame']) for h in hints],
        'transition_hints': hints,
        'luma_samples': luma_samples,
    }


def _find_coarse_trigger_windows(
    coarse_frames: list[tuple[int, np.ndarray]],
    lo: int,
    hi: int,
    fps: float,
) -> list[tuple[int, int]]:
    pad = max(12, int(round(1.5 * fps)))
    triggers: set[int] = set()
    prev_f: int | None = None
    prev_g: np.ndarray | None = None
    prev_luma: float | None = None
    for f, g in sorted(coarse_frames, key=lambda x: x[0]):
        luma = float(g.mean())
        if luma <= 24.0:
            triggers.add(f)
        if prev_g is not None and prev_luma is not None and prev_g.shape == g.shape:
            pmad = float(np.mean(np.abs(g - prev_g)))
            dluma = abs(luma - prev_luma)
            if dluma >= 10.0 or pmad >= 8.0:
                triggers.add(prev_f if prev_f is not None else f)
                triggers.add(f)
        prev_f = f
        prev_g = g
        prev_luma = luma
    if not triggers:
        return []
    spans = sorted((max(lo, t - pad), min(hi, t + pad)) for t in triggers)
    merged: list[tuple[int, int]] = [spans[0]]
    for a, b in spans[1:]:
        la, lb = merged[-1]
        if a <= lb + 2:
            merged[-1] = (la, max(lb, b))
        else:
            merged.append((a, b))
    return merged


def probe_packaging_transitions(
    video_path: str | Path,
    p_lo: int,
    p_hi: int,
    fps: float,
    total_frames: int,
    *,
    ca: int | None = None,
    cb: int | None = None,
    scan_gray_frames_fn=None,
    decode_batch_fn=None,
    scan_luma_fn=None,
) -> dict[str, Any]:
    """Detect gradual dark fades and abrupt luma/spatial transitions across [p_lo, p_hi)."""
    empty = {'transition_frames': [], 'transition_hints': [], 'luma_samples': []}
    _ = ca, cb
    fps_val = float(fps) if fps and fps > 0 else 25.0
    tot = max(0, int(total_frames))
    lo = max(0, int(p_lo))
    hi = min(tot, int(p_hi)) if tot > 0 else max(lo, int(p_hi))
    if hi <= lo:
        return empty

    min_black_n = max(4, int(round(0.10 * fps_val)))
    vp = Path(video_path)
    test_decode_fn = decode_batch_fn if (decode_batch_fn is not None and decode_batch_fn is not decode_exact_frame_rgb_batch) else None
    has_hook = any(fn is not None for fn in (scan_gray_frames_fn, test_decode_fn, scan_luma_fn))
    if not has_hook and (not vp.is_file() or vp.stat().st_size < 64):
        return empty

    try:
        if scan_luma_fn is not None and scan_gray_frames_fn is None and test_decode_fn is None:
            rows = scan_luma_fn(video_path, lo, hi, fps_val)
            return _detect_from_luma_rows(rows, lo, hi, min_black_n=min_black_n)

        if scan_gray_frames_fn is not None:
            frames_gray = _invoke_scan_gray_fn(scan_gray_frames_fn, video_path, lo, hi, fps_val)
            return _detect_from_gray_frames(frames_gray, lo, hi, fps_val, min_black_n=min_black_n)

        if test_decode_fn is not None:
            stride = max(1, min(3, min_black_n // 2))
            coarse_pick = list(range(lo, hi, stride))
            if coarse_pick and coarse_pick[-1] != hi - 1:
                coarse_pick.append(hi - 1)
            coarse_map = _invoke_decode_batch_fn(test_decode_fn, video_path, coarse_pick, fps_val)
            if not coarse_map:
                return empty
            coarse_pairs = sorted(coarse_map.items())
            if stride == 1:
                return _detect_from_gray_frames(coarse_pairs, lo, hi, fps_val, min_black_n=min_black_n)
            refine_windows = _find_coarse_trigger_windows(coarse_pairs, lo, hi, fps_val)
            refined_map = dict(coarse_map)
            for ra, rb in refine_windows:
                need = [f for f in range(ra, rb) if f not in refined_map]
                if need:
                    refined_map.update(_invoke_decode_batch_fn(test_decode_fn, video_path, need, fps_val))
            return _detect_from_gray_frames(sorted(refined_map.items()), lo, hi, fps_val, min_black_n=min_black_n)

        # Default path: streaming FFmpeg 64x36 gray8 scan
        span = hi - lo
        if span <= 7200:
            frames_gray = _scan_gray_frames(vp, lo, hi, fps_val, step=1)
            return _detect_from_gray_frames(frames_gray, lo, hi, fps_val, min_black_n=min_black_n)

        stride = max(1, min(3, min_black_n // 2))
        coarse_gray = _scan_gray_frames(vp, lo, hi, fps_val, step=stride)
        if not coarse_gray:
            return empty
        merged_map: dict[int, np.ndarray] = dict(coarse_gray)
        for ra, rb in _find_coarse_trigger_windows(coarse_gray, lo, hi, fps_val):
            for f, arr in _scan_gray_frames(vp, ra, rb, fps_val, step=1):
                merged_map[f] = arr
        return _detect_from_gray_frames(sorted(merged_map.items()), lo, hi, fps_val, min_black_n=min_black_n)
    except (subprocess.SubprocessError, OSError, ValueError, TypeError):
        return empty


def select_packaging_strip_frame_chunks(
    p_lo: int,
    p_hi: int,
    total_frames: int,
    *,
    ca: int,
    cb: int,
    transition_frames: list[int],
    max_frames: int = 18,
) -> list[list[int]]:
    """Select sorted anchor + transition frames and partition into chunks of `<= max_frames` without dropping any."""
    tot = max(1, int(total_frames))
    hi_inc = max(0, tot - 1)
    lo_bound = max(0, min(hi_inc, int(p_lo)))
    hi_end = max(lo_bound, min(hi_inc, int(p_hi) - 1))
    budget = max(1, int(max_frames))

    required: set[int] = set()
    for f in (ca - 1, ca, ca + 1, cb - 2, cb - 1, cb):
        required.add(_clamp_frame(f, 0, hi_inc))
    for tf in transition_frames or []:
        for df in (-2, -1, 0, 1, 2):
            required.add(_clamp_frame(int(tf) + df, 0, hi_inc))

    selected = sorted(required)
    if len(selected) < budget and hi_end > lo_bound:
        need = budget - len(selected)
        span_anchors = sorted({lo_bound, *selected, hi_end})
        # Fill largest interior gaps cleanly without exceeding `budget`
        while need > 0:
            gaps: list[tuple[int, int, int]] = []
            for a, b in zip(span_anchors, span_anchors[1:]):
                if b - a > 1:
                    gaps.append((b - a, a, b))
            if not gaps:
                break
            gaps.sort(reverse=True)
            _gap, ga, gb = gaps[0]
            mid = (ga + gb) // 2
            if mid in required:
                break
            required.add(mid)
            span_anchors = sorted({lo_bound, *required, hi_end})
            need -= 1
        selected = sorted(required)

    return [selected[i:i + budget] for i in range(0, len(selected), budget)]


def _render_chunk_grid(
    imgs: list[Image.Image],
    chunk_frames: list[int],
    dest: Path,
    *,
    lo: int,
    fps: float,
    transition_set: set[int],
    header_text: str,
) -> Path:
    cols = min(6, max(1, len(chunk_frames)))
    rows = max(1, math.ceil(len(chunk_frames) / cols))
    banner_h = _BANNER_H if header_text else 0
    canvas = Image.new('RGB', (cols * _TILE_W, banner_h + rows * (_TILE_H + _LABEL_H)), (24, 24, 24))
    draw = ImageDraw.Draw(canvas)
    if header_text:
        draw.rectangle([0, 0, canvas.width - 1, banner_h - 1], fill=(34, 40, 50))
        draw.text((8, 6), header_text[:140], fill=(235, 240, 250))

    for idx, (im, frame) in enumerate(zip(imgs, chunk_frames)):
        r, c = divmod(idx, cols)
        x0 = c * _TILE_W
        y0 = banner_h + r * (_TILE_H + _LABEL_H)
        tile = im.convert('RGB')
        if tile.size != (_TILE_W, _TILE_H):
            tile.thumbnail((_TILE_W, _TILE_H))
            boxed = Image.new('RGB', (_TILE_W, _TILE_H), (0, 0, 0))
            boxed.paste(tile, ((_TILE_W - tile.width) // 2, (_TILE_H - tile.height) // 2))
            tile = boxed
        canvas.paste(tile, (x0, y0))
        rel_s = (frame - lo) / (fps if fps > 0 else 25.0)
        mark = ' *' if frame in transition_set else ''
        lbl = f'f={frame} ({rel_s:+.2f}s){mark}'
        draw.text((x0 + 6, y0 + _TILE_H + 4), lbl[:38], fill=(255, 220, 120) if mark else (235, 235, 235))

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f'.{dest.name}.tmp.{os.getpid()}.{threading.get_ident()}.png')
    try:
        canvas.save(tmp, format='PNG', optimize=True)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _call_strip_builder(
    strip_builder,
    video_path: str | Path,
    chunk_frames: list[int],
    fps: float,
    sa: int,
    out_p: Path,
    predecoded: list[Image.Image] | None = None,
) -> None:
    sig = inspect.signature(strip_builder)
    params = list(sig.parameters.values())
    pos_count = sum(1 for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD))
    kw: dict[str, Any] = {}
    if 'predecoded_frames' in sig.parameters and predecoded is not None:
        kw['predecoded_frames'] = predecoded
    elif 'predecoded_imgs' in sig.parameters and predecoded is not None:
        kw['predecoded_imgs'] = predecoded
    if pos_count >= 5:
        strip_builder(str(video_path), chunk_frames, fps, sa, out_p, **kw)
    elif pos_count == 3:
        strip_builder(str(video_path), chunk_frames, out_p, **kw)
    elif pos_count == 2:
        strip_builder(chunk_frames, out_p, **kw)
    else:
        strip_builder(video_path=video_path, frames=chunk_frames, dest=out_p, **kw)


def reprobe_packaging_followup(
    video_path: str | Path,
    sa: int,
    sb: int,
    fps: float,
    total_frames: int,
    *,
    dest_png: Path,
    strip_builder=None,
    scan_gray_frames_fn=None,
    decode_batch_fn=None,
    scan_luma_fn=None,
) -> dict[str, Any]:
    """Re-probe `[sa, sb)` transitions and materialize one or more frame-accurate PNG strips."""
    fps_val = float(fps) if fps and fps > 0 else 25.0
    probe_res = probe_packaging_transitions(
        video_path,
        sa,
        sb,
        fps_val,
        total_frames,
        ca=sa,
        cb=sb,
        scan_gray_frames_fn=scan_gray_frames_fn,
        decode_batch_fn=decode_batch_fn,
        scan_luma_fn=scan_luma_fn,
    )
    chunks = select_packaging_strip_frame_chunks(
        sa,
        sb,
        total_frames,
        ca=sa,
        cb=sb,
        transition_frames=probe_res['transition_frames'],
        max_frames=18,
    )
    sampled_frames = [int(f) for ch in chunks for f in ch]
    dest_p = Path(dest_png)
    part_paths = [
        dest_p if idx == 0 else dest_p.with_name(f'{dest_p.stem}-part{idx + 1}{dest_p.suffix}')
        for idx in range(len(chunks))
    ]

    decoder = decode_batch_fn or decode_exact_frame_rgb_batch
    all_imgs: list[Image.Image] = []
    if strip_builder is None or decode_batch_fn is not None:
        raw_imgs = decoder(video_path, sampled_frames, fps_val, width=_TILE_W, height=_TILE_H)
        all_imgs = [im if isinstance(im, Image.Image) else Image.fromarray(np.asarray(im)) for im in (raw_imgs or [])]

    transition_set = set(probe_res['transition_frames'])
    strip_paths: list[str] = []
    strip_sha256s: list[str] = []
    offset = 0
    for idx, (chunk, out_p) in enumerate(zip(chunks, part_paths)):
        n_chunk = len(chunk)
        chunk_imgs = all_imgs[offset:offset + n_chunk] if len(all_imgs) == len(sampled_frames) else None
        offset += n_chunk
        if strip_builder is not None:
            _call_strip_builder(strip_builder, video_path, chunk, fps_val, sa, out_p, predecoded=chunk_imgs)
        else:
            if chunk_imgs is None:
                raw_sub = decoder(video_path, chunk, fps_val, width=_TILE_W, height=_TILE_H)
                chunk_imgs = [im if isinstance(im, Image.Image) else Image.fromarray(np.asarray(im)) for im in raw_sub]
            part_tag = f' (part {idx + 1}/{len(chunks)})' if len(chunks) > 1 else ''
            _render_chunk_grid(
                chunk_imgs,
                chunk,
                out_p,
                lo=sa,
                fps=fps_val,
                transition_set=transition_set,
                header_text=f'Packaging probe [{sa},{sb}){part_tag}',
            )
        resolved_p = out_p.resolve() if out_p.is_file() else out_p
        strip_paths.append(str(resolved_p))
        strip_sha256s.append(sha(resolved_p))

    return {
        'strip_path': strip_paths[0],
        'strip_sha256': strip_sha256s[0],
        'strip_paths': strip_paths,
        'strip_sha256s': strip_sha256s,
        'sampled_frames': sampled_frames,
        'sampled_frame_chunks': chunks,
        'transition_hints': probe_res['transition_hints'],
        'luma_samples': probe_res['luma_samples'],
    }


def format_transition_hints_summary(item: dict[str, Any]) -> str:
    """Format concise transition hint text for VLM / subscription prompts."""
    if not isinstance(item, dict):
        return ''
    hints = item.get('transition_hints') or []
    parts: list[str] = []
    for h in hints[:6]:
        if not isinstance(h, dict) or 'frame' not in h:
            continue
        f = int(h['frame'])
        kind = str(h.get('kind') or 'transition')
        lb = h.get('luma_before')
        la = h.get('luma_after')
        pm = h.get('pair_mad')
        detail = [kind]
        if lb is not None and la is not None:
            detail.append(f'luma {float(lb):.1f}->{float(la):.1f}')
        if pm is not None and float(pm) > 0:
            detail.append(f'mad={float(pm):.1f}')
        if h.get('dark_run'):
            dr = h['dark_run']
            detail.append(f'dark=[{dr[0]},{dr[1]}]')
        parts.append(f"f={f} ({', '.join(detail)})")
    if parts:
        suffix = f' (+{len(hints) - 6} more)' if len(hints) > 6 else ''
        return 'Detected visual transitions: ' + '; '.join(parts) + suffix + '.'
    tframes = item.get('transition_frames') or []
    if tframes:
        suffix = f' (+{len(tframes) - 6} more)' if len(tframes) > 6 else ''
        return 'Detected visual transition candidate frames: ' + ', '.join(str(int(f)) for f in tframes[:6]) + suffix + '.'
    return ''
