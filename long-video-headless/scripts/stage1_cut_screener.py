#!/usr/bin/env python3
"""Headless-side Stage 1 suspicious `confirmed` cut screener (W1 — zero edits to upstream scene_detection.py).

Screens `scan.json` confirmed cuts for 3 false-cut families:
  1. paired_short_pulse: two cuts within <= ceil(0.16 * fps) (flash / strobe / momentary occlusion),
     annotated with exact cross-pulse frame MAD between (f1 - 2) and (f2 + 2).
  2. short_burst_cluster: adjacent gap < round(0.50 * fps) or >= 3 cuts inside <= 2.5s.
  3. low_margin_or_zoom_drift: low detector score/margin or gradual monotonic luma drift across the cut.

Extracts exact 5-frame comparison strips [f-3, f-1, f, f+1, f+3] via decode_exact_frame_rgb
(never approximate cache, never gray placeholder) for every screened confirmed cut and every
native pending/review cut, writing `evidence/perception/stage1-cut-screen.json`.
"""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import time

import numpy as np
from PIL import Image, ImageDraw

from course_plan import load, require, sha
from evidence_integrity import PIPELINE_REMEDIATION_STATUS, decode_exact_frame_rgb, decode_exact_frame_rgb_batch


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def _mad_rgb(im_a: Image.Image, im_b: Image.Image) -> float:
    a = np.asarray(im_a.convert('RGB'), dtype=np.float32)
    b = np.asarray(im_b.convert('RGB'), dtype=np.float32)
    return round(float(np.mean(np.abs(a - b))), 2)


def _mean_luma(im: Image.Image) -> float:
    arr = np.asarray(im.convert('L'), dtype=np.float32)
    return round(float(arr.mean()), 2)


def detect_suspicious_confirmed_cuts(
    candidates: list[dict],
    fps: float,
    total_frames: int,
    *,
    video_path: str | Path | None = None,
    low_score_threshold: float = 30.0,
    low_scene_score_threshold: float = 10.0,
) -> list[dict]:
    """Identify suspicious confirmed cuts from scan.json without modifying scene_detection.py."""
    sorted_cands = sorted(candidates, key=lambda c: int(c['frame']))
    frames = [int(c['frame']) for c in sorted_cands]
    status_by_f = {int(c['frame']): str(c.get('status') or 'pending') for c in sorted_cands}
    cand_by_f = {int(c['frame']): c for c in sorted_cands}

    pulse_max_f = max(2, math.ceil(0.16 * fps))       # 50fps -> 8f
    short_gap_f = max(4, round(0.50 * fps))           # 50fps -> 25f
    cluster_win_f = max(10, round(2.50 * fps))        # 50fps -> 125f

    reasons_by_f: dict[int, list[str]] = {}
    meta_by_f: dict[int, dict] = {}

    def _add(f: int, reason: str, **extra) -> None:
        if status_by_f.get(f) != 'confirmed':
            return
        lst = reasons_by_f.setdefault(f, [])
        if reason not in lst:
            lst.append(reason)
        if extra:
            meta_by_f.setdefault(f, {}).update(extra)

    # 1. Paired short pulses (<= ceil(0.16 * fps))
    can_decode = bool(video_path and Path(video_path).is_file())
    pulse_indices = [i for i in range(len(frames) - 1) if 0 < (frames[i + 1] - frames[i]) <= pulse_max_f]
    pulse_imgs: list[Image.Image] | None = None
    if can_decode and pulse_indices:
        pulse_req_frames = [
            f
            for i in pulse_indices
            for f in (max(0, frames[i] - 2), min(total_frames - 1, frames[i + 1] + 2))
        ]
        try:
            pulse_imgs = decode_exact_frame_rgb_batch(video_path, pulse_req_frames, fps, width=160, height=90)
        except Exception:
            pulse_imgs = None
    for p_ord, i in enumerate(pulse_indices):
        f1, f2 = frames[i], frames[i + 1]
        gap = f2 - f1
        cross_mad = None
        high_conf_flash = False
        if pulse_imgs is not None:
            pre_im = pulse_imgs[2 * p_ord]
            post_im = pulse_imgs[2 * p_ord + 1]
            cross_mad = _mad_rgb(pre_im, post_im)
            high_conf_flash = cross_mad <= 18.0
        elif can_decode:
            try:
                pre_im = decode_exact_frame_rgb(video_path, max(0, f1 - 2), fps, width=160, height=90)
                post_im = decode_exact_frame_rgb(video_path, min(total_frames - 1, f2 + 2), fps, width=160, height=90)
                cross_mad = _mad_rgb(pre_im, post_im)
                high_conf_flash = cross_mad <= 18.0
            except Exception:
                cross_mad = None
        _add(
            f1, 'paired_short_pulse',
            pair_frame=f2, pulse_frames=gap, cross_pulse_mad=cross_mad,
            high_confidence_flash_pair=high_conf_flash,
        )
        _add(
            f2, 'paired_short_pulse',
            pair_frame=f1, pulse_frames=gap, cross_pulse_mad=cross_mad,
            high_confidence_flash_pair=high_conf_flash,
        )

    # 2. Short burst clusters (< round(0.50 * fps) adjacent gap OR >= 3 cuts in <= 2.5s)
    for i in range(len(frames) - 1):
        f1, f2 = frames[i], frames[i + 1]
        gap = f2 - f1
        if pulse_max_f < gap < short_gap_f:
            _add(f1, 'short_burst_cluster', adjacent_gap_frames=gap)
            _add(f2, 'short_burst_cluster', adjacent_gap_frames=gap)

    for i in range(len(frames)):
        j = i
        while j < len(frames) and frames[j] - frames[i] <= cluster_win_f:
            j += 1
        if j - i >= 3:
            cluster_fs = frames[i:j]
            for cf in cluster_fs:
                _add(cf, 'short_burst_cluster', cluster_size=len(cluster_fs), cluster_span_frames=cluster_fs[-1] - cluster_fs[0])

    # 3. Low-margin / zoom-drift cuts
    # Real scene_detection.py scan.json uses `scene_score` (confirm >= 7.5) and `luma` (confirm >= 10.5);
    # keep legacy `score` / `margin` fallbacks for synthetic or custom fixtures.
    for f in frames:
        if status_by_f.get(f) != 'confirmed':
            continue
        c = cand_by_f[f]
        scene_score = c.get('scene_score')
        luma = c.get('luma')
        score = c.get('score')
        margin = c.get('margin')
        low_native = (
            (isinstance(scene_score, (int, float)) and float(scene_score) < low_scene_score_threshold)
            or (isinstance(luma, (int, float)) and float(luma) < 20.0)
        )
        low_legacy = (
            (isinstance(score, (int, float)) and float(score) < low_score_threshold)
            or (isinstance(margin, (int, float)) and float(margin) < 5.0)
        )
        if low_native or low_legacy:
            _add(
                f, 'low_margin_or_zoom_drift',
                scene_score=scene_score, luma=luma, score=score, margin=margin,
            )

    suspects = []
    for f in sorted(reasons_by_f):
        suspects.append({
            'frame': f,
            'time_s': round(f / fps, 3),
            'status': 'confirmed',
            'reasons': reasons_by_f[f],
            **meta_by_f.get(f, {}),
        })
    return suspects


def render_cut_5frame_strip(
    video_path: str | Path,
    cut_frame: int,
    fps: float,
    total_frames: int,
    dest: Path,
    *,
    tile_w: int = 240,
    tile_h: int = 135,
    predecoded_imgs: list[Image.Image] | None = None,
) -> dict:
    """Render an exact 5-frame comparison strip [f-3, f-1, f, f+1, f+3] with zero approximation or gray fallback."""
    offsets = (-3, -1, 0, 1, 3)
    sample_frames = [max(0, min(total_frames - 1, cut_frame + off)) for off in offsets]
    imgs = (
        list(predecoded_imgs)
        if predecoded_imgs is not None and len(predecoded_imgs) == len(sample_frames)
        else decode_exact_frame_rgb_batch(video_path, sample_frames, fps, width=tile_w, height=tile_h)
    )
    mad_prev_cut = _mad_rgb(imgs[1], imgs[2])
    mad_outer = _mad_rgb(imgs[0], imgs[4])
    lumas = [_mean_luma(im) for im in imgs]
    # Detect gradual monotonic luminance drift across the 5 frames with modest cut jump
    diffs = [lumas[i + 1] - lumas[i] for i in range(4)]
    monotonic_drift = (all(d >= -0.5 for d in diffs) or all(d <= 0.5 for d in diffs)) and abs(lumas[4] - lumas[0]) >= 6.0 and mad_prev_cut < 18.0

    banner_h = 26
    label_h = 22
    canvas = Image.new('RGB', (len(offsets) * tile_w, banner_h + tile_h + label_h), (20, 20, 20))
    draw = ImageDraw.Draw(canvas)
    banner_txt = (
        f'CUT f={cut_frame} ({cut_frame / fps:.2f}s) | MAD(f-1,f)={mad_prev_cut:.1f} | '
        f'MAD(f-3,f+3)={mad_outer:.1f}' + (' | DRIFT?' if monotonic_drift else '')
    )
    draw.rectangle([0, 0, canvas.width - 1, banner_h - 1], fill=(38, 42, 52))
    draw.text((8, 6), banner_txt, fill=(255, 225, 130) if (mad_outer < 18.0 or monotonic_drift) else (235, 235, 235))

    for idx, (off, sf, im, ym) in enumerate(zip(offsets, sample_frames, imgs, lumas)):
        x0 = idx * tile_w
        y0 = banner_h
        canvas.paste(im, (x0, y0))
        if off == 0:
            draw.rectangle([x0, y0, x0 + tile_w - 1, y0 + tile_h - 1], outline=(255, 196, 64), width=2)
        tag = 'CUT' if off == 0 else f'{off:+d}f'
        draw.text((x0 + 6, y0 + tile_h + 4), f'{tag} f={sf} Y={ym:.0f}', fill=(235, 235, 235))

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix('.tmp.png')
    canvas.save(tmp, format='PNG', optimize=True)
    tmp.replace(dest)
    return {
        'frame': cut_frame,
        'path': str(dest.resolve()),
        'sha256': sha(dest),
        'sampled_frames': sample_frames,
        'mad_prev_cut': mad_prev_cut,
        'mad_outer': mad_outer,
        'lumas': lumas,
        'monotonic_drift_flag': monotonic_drift,
    }


def screen_stage1_cuts(
    course_path: Path,
    run_dir: Path,
    *,
    extract_strips: bool = True,
    low_score_threshold: float = 30.0,
) -> dict:
    """Screen scan.json confirmed cuts + extract exact 5-frame strips for all suspect & pending cuts."""
    t0 = time.time()
    course = load(course_path)
    scan_p = run_dir / 'scan.json'
    require(scan_p.is_file(), f'Missing {scan_p}')
    scan = load(scan_p)
    scan_hash = sha(scan_p)
    fps = float(Fraction(str(scan['source']['rate'])))
    total_frames = int(scan['source']['frames'])
    video_path = course['source']['path']
    candidates = scan.get('candidates') or []

    suspects = detect_suspicious_confirmed_cuts(
        candidates,
        fps,
        total_frames,
        video_path=video_path if extract_strips else None,
        low_score_threshold=low_score_threshold,
    )
    pending_frames = sorted(int(c['frame']) for c in candidates if c.get('status') != 'confirmed')
    suspect_frames = [s['frame'] for s in suspects]
    required_frames = sorted(set(suspect_frames) | set(pending_frames))

    strips_dir = run_dir / 'evidence' / 'perception' / 'stage1-cuts'
    strip_records = []
    media_files = []
    if extract_strips and required_frames:
        from concurrent.futures import ThreadPoolExecutor

        offsets = (-3, -1, 0, 1, 3)
        all_strip_frames = [
            max(0, min(total_frames - 1, f + off))
            for f in required_frames
            for off in offsets
        ]
        all_strip_imgs = decode_exact_frame_rgb_batch(video_path, all_strip_frames, fps, width=240, height=135)

        def _render_one(idx_f: tuple[int, int]) -> dict:
            idx, f = idx_f
            slice_imgs = all_strip_imgs[idx * 5:(idx + 1) * 5]
            return render_cut_5frame_strip(
                video_path, f, fps, total_frames, strips_dir / f'cut_{f:07d}.png',
                predecoded_imgs=slice_imgs,
            )

        max_w = min(4, len(required_frames))
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            strip_records = list(pool.map(_render_one, enumerate(required_frames)))
        for rec in strip_records:
            media_files.append({'path': rec['path'], 'sha256': rec['sha256'], 'frame': rec['frame']})

    doc = {
        'schema': 'stage1-cut-screen-v1',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'course_path': str(course_path.resolve()),
        'course_sha256': sha(course_path),
        'scan_sha256': scan_hash,
        'fps': fps,
        'total_frames': total_frames,
        'total_candidates': len(candidates),
        'confirmed_count': sum(1 for c in candidates if c.get('status') == 'confirmed'),
        'pending_frames': pending_frames,
        'suspect_frames': suspect_frames,
        'required_review_frames': required_frames,
        'suspects': suspects,
        'strips': strip_records,
        'media_files': media_files,
        'elapsed_seconds': round(time.time() - t0, 3),
    }
    out_p = run_dir / 'evidence' / 'perception' / 'stage1-cut-screen.json'
    _atomic_json(out_p, doc)
    return doc


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--no-strips', action='store_true')
    p.add_argument('--low-score-threshold', type=float, default=30.0)
    args = p.parse_args()
    res = screen_stage1_cuts(
        args.course.resolve(),
        args.run.resolve(),
        extract_strips=not args.no_strips,
        low_score_threshold=args.low_score_threshold,
    )
    print(json.dumps({
        'output': str(args.run.resolve() / 'evidence' / 'perception' / 'stage1-cut-screen.json'),
        'total_candidates': res['total_candidates'],
        'pending_count': len(res['pending_frames']),
        'suspect_confirmed_count': len(res['suspect_frames']),
        'required_review_count': len(res['required_review_frames']),
        'strips_extracted': len(res['strips']),
        'elapsed_seconds': res['elapsed_seconds'],
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'stage1_cut_screener.py')
