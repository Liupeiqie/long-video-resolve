#!/usr/bin/env python3
"""Fast parallel actual-cut join evidence generator (6s concatenated WAV + 12-frame PIL strip + SRT cues).

Zero OpenCV dependency: uses numpy (from local_acoustics source-mix.npy) + parallel FFmpeg + Pillow
so every edit join in `edit.json['joins']` gets real actual-cut audio & visual evidence in ~2-3s.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import os
import subprocess
import sys
import time
import wave

import numpy as np
from PIL import Image, ImageDraw

from course_plan import load, require, safe_replace, sha
from evidence_integrity import PIPELINE_REMEDIATION_STATUS, decode_exact_frame_rgb, decode_exact_frame_rgb_batch
from ffmpeg_env import atomic_temp_path, atomic_write_json
from local_acoustics import extract_pcm_and_rms
from short_shots import from_retained, visible_runs
from subtitles import parse


def _parse_fps(rate) -> float:
    return float(Fraction(str(rate)))


def spans_for(edit: dict, lo: int, hi: int) -> list[list[int]]:
    """Map an output-frame range [lo, hi) on 02 back to exact contiguous source-frame spans."""
    out = []
    for a, b, o, _t in edit['retained']:
        if o < hi and lo < o + (b - a):
            sa = a + max(lo, o) - o
            sb = a + min(hi, o + (b - a)) - o
            if sa < sb:
                out.append([int(sa), int(sb)])
    return out


def output_to_source(edit: dict, out_frame: int) -> int:
    for a, b, o, _t in edit['retained']:
        if o <= out_frame < o + (b - a):
            return int(a + (out_frame - o))
    # Fallback clamp to last retained frame
    a, b, o, _t = edit['retained'][-1]
    return int(b - 1)


def _extract_rgb_frame(video_path: str, src_frame: int, fps: float, width: int = 240, height: int = 135) -> Image.Image:
    return decode_exact_frame_rgb(video_path, src_frame, fps, width, height)


def _adjacent_clip_frames(edit: dict, join_frame: int | None) -> tuple[int | None, int | None]:
    retained = edit.get('retained') or []
    if not retained:
        return None, None
    if join_frame is None:
        a0, b0, _o0, _t0 = retained[0]
        return None, int(b0 - a0)
    prev_f: int | None = None
    next_f: int | None = None
    for a, b, o, _t in retained:
        dur = int(b - a)
        out_start = int(o)
        out_end = out_start + dur
        if out_end == join_frame:
            prev_f = dur
        if out_start == join_frame:
            next_f = dur
    return prev_f, next_f


def _rows_split_by_shots(retained: list, shots: list[dict]) -> list[dict]:
    if not retained or not shots:
        return []
    ordered_shots = sorted(shots, key=lambda sh: (int(sh['start']), int(sh['end'])))
    shot_starts = [int(sh['start']) for sh in ordered_shots]
    shot_ends = [int(sh['end']) for sh in ordered_shots]
    max_end_prefix: list[int] = []
    cur_max = -1
    for se in shot_ends:
        if se > cur_max:
            cur_max = se
        max_end_prefix.append(cur_max)

    rows: list[dict] = []
    n_shots = len(ordered_shots)
    for a, b, o, track in retained:
        a, b, o = int(a), int(b), int(o)
        # First shot whose prefix max_end > a (handles any overlapping or non-overlapping shot order safely)
        idx = bisect_right(max_end_prefix, a)
        while idx < n_shots and shot_starts[idx] < b:
            sa = max(a, shot_starts[idx])
            sb = min(b, shot_ends[idx])
            if sa < sb:
                off = sa - a
                rows.append({'start': o + off, 'end': o + off + (sb - sa), 'src': sa, 'track': track})
            idx += 1
    return rows


def _adjacent_shot_info(
    edit: dict,
    shots: list[dict] | None,
    join_frame: int | None,
    runs: list[dict] | None = None,
    run_starts: list[int] | None = None,
) -> dict:
    """Measure true camera-shot durations touching join_frame (never merged retained span lengths)."""
    retained = edit.get('retained') or []
    if not retained or not shots:
        pf, nf = _adjacent_clip_frames(edit, join_frame)
        return {
            'prev_frames': pf, 'next_frames': nf,
            'prev_truncated': False, 'next_truncated': False,
            'same_shot_jump_cut': False,
        }
    if runs is None:
        runs = visible_runs(_rows_split_by_shots(retained, shots), shots)
    if not runs:
        pf, nf = _adjacent_clip_frames(edit, join_frame)
        return {
            'prev_frames': pf, 'next_frames': nf,
            'prev_truncated': False, 'next_truncated': False,
            'same_shot_jump_cut': False,
        }

    def _is_trunc(run: dict) -> bool:
        sh = shots[run['shot']]
        src_a = int(run['rows'][0]['src'])
        lr = run['rows'][-1]
        src_b = int(lr['src'] + (lr['end'] - lr['start']))
        return (src_a > int(sh['start'])) or (src_b < int(sh['end']))

    if join_frame is None:
        r0 = runs[0]
        return {
            'prev_frames': None,
            'next_frames': int(r0['output_range'][1] - r0['output_range'][0]),
            'prev_truncated': False,
            'next_truncated': _is_trunc(r0),
            'same_shot_jump_cut': False,
        }

    if run_starts is None:
        run_starts = [int(r['output_range'][0]) for r in runs]
    pos = bisect_right(run_starts, join_frame) - 1

    # Check if join_frame splits the SAME camera shot (same-shot jump cut)
    if 0 <= pos < len(runs):
        r = runs[pos]
        oa, ob = int(r['output_range'][0]), int(r['output_range'][1])
        if oa < join_frame < ob:
            return {
                'prev_frames': int(join_frame - oa),
                'next_frames': int(ob - join_frame),
                'prev_truncated': True,
                'next_truncated': True,
                'same_shot_jump_cut': True,
            }

    prev_f: int | None = None
    next_f: int | None = None
    prev_t = False
    next_t = False
    for cand_idx in (pos - 1, pos, pos + 1):
        if 0 <= cand_idx < len(runs):
            r = runs[cand_idx]
            oa, ob = int(r['output_range'][0]), int(r['output_range'][1])
            if ob == join_frame:
                prev_f = ob - oa
                prev_t = _is_trunc(r)
            if oa == join_frame:
                next_f = ob - oa
                next_t = _is_trunc(r)
    return {
        'prev_frames': prev_f, 'next_frames': next_f,
        'prev_truncated': prev_t, 'next_truncated': next_t,
        'same_shot_jump_cut': False,
    }


def _build_strip(
    video_path: str,
    edit: dict,
    positions: list[int],
    join_frame: int | None,
    fps: float,
    dest_png: Path,
    *,
    prev_clip_frames: int | None = None,
    next_clip_frames: int | None = None,
    flash_risk: bool = False,
    same_shot_jump_cut: bool = False,
    predecoded_imgs: list[Image.Image] | None = None,
) -> None:
    tw, th = 240, 135
    label_h = 24
    header_h = 28
    cols = 6
    rows = max(1, (len(positions) + cols - 1) // cols)
    canvas = Image.new('RGB', (cols * tw, header_h + rows * (th + label_h)), (24, 24, 24))
    draw = ImageDraw.Draw(canvas)

    # Top header banner: explicit adjacent CAMERA-SHOT durations (not merged retained blocks!).
    banner_bg = (127, 29, 29) if flash_risk else ((120, 53, 15) if same_shot_jump_cut else (38, 42, 50))
    draw.rectangle([0, 0, cols * tw - 1, header_h - 1], fill=banner_bg)
    if join_frame is None:
        nxt_txt = f'{next_clip_frames}f ({next_clip_frames / fps:.2f}s)' if next_clip_frames is not None else 'n/a'
        banner = f'OPENING shot: {nxt_txt} [VERIFY LIVE VENUE - ZERO TITLE CARD/PACKAGING]'
    else:
        prv_txt = f'{prev_clip_frames}f ({prev_clip_frames / fps:.2f}s)' if prev_clip_frames is not None else 'n/a'
        nxt_txt = f'{next_clip_frames}f ({next_clip_frames / fps:.2f}s)' if next_clip_frames is not None else 'n/a'
        banner = f'JOIN out:{join_frame} | PREV shot: {prv_txt} | NEXT shot: {nxt_txt}'
    if flash_risk:
        banner += '  [P0 FLASH RISK <0.5s SHOT - VERIFY!]'
    elif same_shot_jump_cut:
        banner += '  [SAME-SHOT JUMP CUT]'
    draw.text((8, 7), banner, fill=(254, 226, 226) if flash_risk else (235, 238, 245))

    src_positions = [output_to_source(edit, pos) for pos in positions]
    decoded_imgs = (
        list(predecoded_imgs)
        if predecoded_imgs is not None and len(predecoded_imgs) == len(src_positions)
        else decode_exact_frame_rgb_batch(video_path, src_positions, fps, width=tw, height=th)
    )
    tiles = [
        (idx, pos, src, img)
        for idx, (pos, src, img) in enumerate(zip(positions, src_positions, decoded_imgs))
    ]

    ref_frame = join_frame if join_frame is not None else (positions[0] if positions else 0)
    first_post_marked = False
    for idx, pos, src, img in sorted(tiles, key=lambda x: x[0]):
        r, c = divmod(idx, cols)
        x0, y0 = c * tw, header_h + r * (th + label_h)
        canvas.paste(img, (x0, y0))
        rel_s = (pos - ref_frame) / fps
        is_post = join_frame is not None and pos >= join_frame
        if is_post and not first_post_marked:
            # Red highlight border marks the exact first retained frame at/after the cut join.
            draw.rectangle([x0, y0, x0 + tw - 1, y0 + th - 1], outline=(239, 68, 68), width=3)
            first_post_marked = True
            tag = f'CUT! {rel_s:+.2f}s o:{pos} s:{src}'
            fg = (252, 165, 165)
        else:
            tag = f'{rel_s:+.2f}s o:{pos} s:{src}'
            fg = (230, 230, 230)
        draw.text((x0 + 4, y0 + th + 5), tag, fill=fg)

    with atomic_temp_path(dest_png, suffix='.png') as tmp:
        canvas.save(tmp, format='PNG', optimize=True)
        safe_replace(tmp, dest_png)


def _sample_positions(
    lo: int, hi: int, join_frame: int | None, count: int = 12, shot_runs: list[dict] | None = None,
) -> list[int]:
    if hi <= lo:
        return [lo]
    if join_frame is None or not (lo < join_frame < hi):
        step = max(1, (hi - lo) // count)
        pts = [min(hi - 1, lo + i * step) for i in range(count)]
        combined = sorted(set(pts[:count]))
    else:
        # 6 frames before join (ending at join-2, join-1) + 6 frames at/after join (starting at join, join+1)
        before_span = join_frame - lo
        after_span = hi - join_frame
        pre = sorted({
            lo,
            lo + before_span // 3,
            lo + (2 * before_span) // 3,
            max(lo, join_frame - max(3, before_span // 8)),
            max(lo, join_frame - 2),
            max(lo, join_frame - 1),
        })
        post = sorted({
            join_frame,
            min(hi - 1, join_frame + 1),
            min(hi - 1, join_frame + max(3, after_span // 8)),
            min(hi - 1, join_frame + after_span // 3),
            min(hi - 1, join_frame + (2 * after_span) // 3),
            hi - 1,
        })
        combined = sorted(set(pre[-6:] + post[:6]))
        while len(combined) < count and (hi - lo) >= count:
            cand = lo + ((len(combined) * (hi - lo)) // count)
            if cand not in combined:
                combined.append(cand)
            else:
                break
        combined = sorted(combined)[:count]

    # Shot-aware guaranteed sampling: ensure EVERY visible camera shot inside [lo, hi) has >=1 sampled frame!
    if shot_runs:
        protected_pts = set()
        if join_frame is not None and lo < join_frame < hi:
            protected_pts.update({max(lo, join_frame - 1), join_frame, min(hi - 1, join_frame + 1)})
        else:
            protected_pts.add(lo)
        missing_mids: list[int] = []
        for r in shot_runs:
            oa, ob = int(r['output_range'][0]), int(r['output_range'][1])
            ca, cb = max(lo, oa), min(hi, ob)
            if cb <= ca:
                continue
            if not any(ca <= p < cb for p in combined):
                missing_mids.append((ca + cb) // 2)
        for mid in missing_mids:
            if mid in combined:
                continue
            if len(combined) < count:
                combined.append(mid)
            else:
                # Replace a non-protected point from a shot that already has >=2 sampled frames (or farthest from join)
                replaceable = [p for p in combined if p not in protected_pts]
                if replaceable:
                    ref = join_frame if join_frame is not None else lo
                    drop = max(replaceable, key=lambda p: abs(p - ref))
                    combined.remove(drop)
                    combined.append(mid)
        combined = sorted(set(combined))[:count]
    return combined


def write_wav_from_spans_checked(
    pcm: np.ndarray,
    fps: float,
    spans: list[list[int]],
    dest_wav: Path,
    *,
    context: str = 'wav_stitch',
) -> dict:
    """Stitch exact 01-axis source spans into a 16kHz mono PCM16 WAV with strict bounds & sample checks.

    Never fabricates silence when spans are empty or out of bounds of `pcm`.
    """
    require(bool(spans), f'{context}: spans list is empty; refusing to fabricate silence')
    require(fps > 0, f'{context}: invalid fps {fps!r}')
    spf = 16000.0 / float(fps)
    n_pcm = int(len(pcm))
    require(n_pcm > 0, f'{context}: empty source PCM array')
    max_trunc_samples = int(round(2.5 * spf))  # allow <=2.5 frames rounding at true EOF only
    chunks: list[np.ndarray] = []
    norm_spans: list[list[int]] = []
    for idx, raw_sp in enumerate(spans):
        require(
            isinstance(raw_sp, (list, tuple)) and len(raw_sp) == 2,
            f'{context}: span[{idx}] must be [start, end], got {raw_sp!r}',
        )
        a, b = int(raw_sp[0]), int(raw_sp[1])
        require(0 <= a < b, f'{context}: span[{idx}] invalid range [{a}, {b})')
        s0_req = int(round(a * spf))
        s1_req = int(round(b * spf))
        require(
            s0_req < n_pcm,
            f'{context}: span[{idx}] [{a}, {b}) starts at sample {s0_req} beyond PCM length {n_pcm}',
        )
        require(
            s1_req - n_pcm <= max_trunc_samples,
            f'{context}: span[{idx}] [{a}, {b}) ends at sample {s1_req} beyond PCM length {n_pcm} (truncation > 2.5 frames)',
        )
        s0 = max(0, s0_req)
        s1 = min(n_pcm, s1_req)
        require(s1 > s0, f'{context}: span[{idx}] [{a}, {b}) produced 0 PCM samples')
        chunks.append(pcm[s0:s1])
        norm_spans.append([a, b])
    samples = np.concatenate(chunks)
    require(len(samples) > 0, f'{context}: concatenated PCM is empty')
    i16 = np.clip(samples * 32767.0, -32768.0, 32767.0).astype('<i2')
    with atomic_temp_path(dest_wav, suffix='.wav') as tmp:
        with wave.open(str(tmp), 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(i16.tobytes())
        safe_replace(tmp, dest_wav)
    return {
        'wav_path': str(dest_wav.resolve()),
        'wav_sha256': sha(dest_wav),
        'samples': int(len(i16)),
        'sample_rate': 16000,
        'duration_s': round(len(i16) / 16000.0, 3),
        'source_spans_01': norm_spans,
    }


def _write_wav_from_spans(pcm: np.ndarray, fps: float, spans: list[list[int]], dest_wav: Path) -> float:
    return float(write_wav_from_spans_checked(pcm, fps, spans, dest_wav, context='joins_evidence')['duration_s'])


def prepare_join_evidence(
    course_path: Path,
    run_dir: Path,
    *,
    half_window_seconds: float = 3.0,
    include_opening: bool = True,
    max_workers: int | None = None,
) -> dict:
    """Materialize concatenated actual-cut WAV + 12-frame strip PNG + SRT context for every join."""
    t0 = time.time()
    course = load(course_path)
    edit_path = run_dir / 'edit.json'
    srt_path = run_dir / 'edited.srt'
    require(edit_path.is_file() and srt_path.is_file(), 'edit.json and edited.srt required before joins_evidence')

    edit = load(edit_path)
    edit_sha = sha(edit_path)
    fps = _parse_fps(course['source']['rate'])
    total_out = int(edit['frames'])
    half_f = int(round(half_window_seconds * fps))
    video_path = course['source']['path']

    pcm, _rms, _fps, _tf = extract_pcm_and_rms(course, run_dir)
    edited_cues = sorted(parse(srt_path.read_bytes()).cues, key=lambda c: (c.start, c.end))
    cue_max_end_prefix: list[int] = []
    cur_cue_max = -1
    for c in edited_cues:
        if c.end > cur_cue_max:
            cur_cue_max = c.end
        cue_max_end_prefix.append(cur_cue_max)

    def _cues_in_window(lo_ms: float, hi_ms: float) -> list[dict]:
        if not edited_cues:
            return []
        idx = bisect_right(cue_max_end_prefix, lo_ms)
        out = []
        n_c = len(edited_cues)
        while idx < n_c and edited_cues[idx].start < hi_ms:
            c = edited_cues[idx]
            if lo_ms < c.end:
                out.append({'id': str(c.id), 'start_ms': c.start, 'end_ms': c.end, 'text': ' '.join(c.lines)})
            idx += 1
        return out

    approved_p = run_dir / 'evidence' / 'approved-boundaries.json'
    approved = load(approved_p) if approved_p.is_file() else {}
    scenes_p = run_dir / 'scenes.json'
    shots: list[dict] | None = list(load(scenes_p).get('shots') or []) if scenes_p.is_file() else None
    shot_runs: list[dict] | None = (
        visible_runs(_rows_split_by_shots(edit['retained'], shots), shots)
        if (shots and edit.get('retained')) else None
    )
    shot_run_starts: list[int] | None = (
        [int(r['output_range'][0]) for r in shot_runs] if shot_runs else None
    )
    opening_was_cut = bool(edit.get('retained') and int(edit['retained'][0][0]) > 0)

    def _source_context(spans: list[list[int]]) -> list[dict]:
        ctx = []
        for ev in approved.get('retained_events') or []:
            ea, eb = ev['source_frames']
            if any(a < eb and ea < b for a, b in spans):
                ctx.append({
                    'kind': ev.get('purpose') or ev.get('exception_type') or 'protected_event',
                    'speaker': ev.get('speaker'),
                    'source_frames': [ea, eb],
                    'note': ev.get('reason', ''),
                })
        return ctx

    out_dir = run_dir / 'evidence' / 'join-review'
    out_dir.mkdir(parents=True, exist_ok=True)

    targets: list[tuple[str, int | None, int, int]] = []
    if include_opening:
        open_hi = min(total_out, int(round(min(6.0, half_window_seconds * 2.0) * fps)))
        targets.append(('opening:0', None, 0, open_hi))
    for jf in sorted(set(int(x) for x in edit.get('joins', []))):
        lo = max(0, jf - half_f)
        hi = min(total_out, jf + half_f)
        targets.append((f'join:{jf}', jf, lo, hi))
    cleanup_path = run_dir / 'cleanup.json'
    if cleanup_path.is_file():
        for entry in load(cleanup_path).get('dark_entries') or []:
            a, b = entry['range']
            require(0 <= a < b <= total_out, f'Dark entry outside current edit: {[a, b]}')
            targets.append((f'dark:{a}:{b}', a, max(0, a - half_f), min(total_out, a + half_f)))

    flash_thresh_f = max(1, int(round(0.50 * fps)))
    trunc_flash_thresh_f = max(1, int(round(0.60 * fps)))

    # Pre-plan all targets and collect every missing strip source frame for ONE unified batch decode
    # (eliminates outer ThreadPoolExecutor x inner decode_exact_frame_rgb_batch ThreadPoolExecutor nesting!)
    planned: list[dict] = []
    missing_src_frames_set: set[int] = set()
    missing_src_frames_ordered: list[int] = []
    for item_id, jf, lo, hi in targets:
        spans = spans_for(edit, lo, hi)
        sinfo = _adjacent_shot_info(edit, shots, jf, runs=shot_runs, run_starts=shot_run_starts)
        prev_cf, next_cf = sinfo['prev_frames'], sinfo['next_frames']
        prev_trunc, next_trunc = bool(sinfo['prev_truncated']), bool(sinfo['next_truncated'])
        same_shot_jc = bool(sinfo['same_shot_jump_cut'])
        flash_risk = bool(
            (prev_cf is not None and (prev_cf < flash_thresh_f or (prev_trunc and prev_cf < trunc_flash_thresh_f)))
            or (next_cf is not None and (next_cf < flash_thresh_f or (next_trunc and next_cf < trunc_flash_thresh_f)))
        )
        key = hashlib.sha256(
            json.dumps(
                {
                    'strip_schema': 'v3-shot-aware-banner',
                    'item_id': item_id,
                    'spans': spans,
                    'jf': jf,
                    'prev_cf': prev_cf,
                    'next_cf': next_cf,
                    'prev_trunc': prev_trunc,
                    'next_trunc': next_trunc,
                    'same_shot_jc': same_shot_jc,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()[:16]
        wav_p = out_dir / f'{key}.wav'
        png_p = out_dir / f'{key}.png'
        positions = _sample_positions(lo, hi, jf, count=12, shot_runs=shot_runs)
        src_positions = [output_to_source(edit, pos) for pos in positions]
        need_strip = not png_p.is_file() or png_p.stat().st_size < 100
        if need_strip:
            for sf in src_positions:
                if sf not in missing_src_frames_set:
                    missing_src_frames_set.add(sf)
                    missing_src_frames_ordered.append(sf)
        planned.append({
            'item_id': item_id, 'jf': jf, 'lo': lo, 'hi': hi,
            'spans': spans, 'prev_cf': prev_cf, 'next_cf': next_cf,
            'prev_trunc': prev_trunc, 'next_trunc': next_trunc,
            'same_shot_jc': same_shot_jc, 'flash_risk': flash_risk,
            'key': key, 'wav_p': wav_p, 'png_p': png_p,
            'positions': positions, 'src_positions': src_positions,
            'need_strip': need_strip,
        })

    decoded_frame_map: dict[int, Image.Image] = {}
    if missing_src_frames_ordered:
        decoded_imgs = decode_exact_frame_rgb_batch(
            video_path, missing_src_frames_ordered, fps, width=240, height=135,
        )
        decoded_frame_map = dict(zip(missing_src_frames_ordered, decoded_imgs))

    def _build_one(plan_row: dict):
        item_id = plan_row['item_id']
        jf = plan_row['jf']
        lo, hi = plan_row['lo'], plan_row['hi']
        spans = plan_row['spans']
        prev_cf, next_cf = plan_row['prev_cf'], plan_row['next_cf']
        prev_trunc, next_trunc = plan_row['prev_trunc'], plan_row['next_trunc']
        same_shot_jc, flash_risk = plan_row['same_shot_jc'], plan_row['flash_risk']
        key = plan_row['key']
        wav_p, png_p = plan_row['wav_p'], plan_row['png_p']
        positions, src_positions = plan_row['positions'], plan_row['src_positions']

        if not wav_p.is_file() or wav_p.stat().st_size < 100:
            dur_s = _write_wav_from_spans(pcm, fps, spans, wav_p)
        else:
            with wave.open(str(wav_p), 'rb') as wf:
                dur_s = round(wf.getnframes() / float(wf.getframerate()), 3)
        if plan_row['need_strip']:
            pre_imgs = [decoded_frame_map[sf] for sf in src_positions]
            _build_strip(
                video_path, edit, positions, jf, fps, png_p,
                prev_clip_frames=prev_cf, next_clip_frames=next_cf,
                flash_risk=flash_risk, same_shot_jump_cut=same_shot_jc,
                predecoded_imgs=pre_imgs,
            )

        lo_ms = (lo / fps) * 1000.0
        hi_ms = (hi / fps) * 1000.0
        cues = _cues_in_window(lo_ms, hi_ms)
        return {
            'item_id': item_id,
            'join_frame': jf,
            'key': key,
            'output_range': [lo, hi],
            'join_audio_relative_s': round((jf - lo) / fps, 3) if jf is not None else 0.0,
            'duration_seconds': dur_s,
            'prev_clip_frames': prev_cf,
            'next_clip_frames': next_cf,
            'prev_clip_seconds': round(prev_cf / fps, 3) if prev_cf is not None else None,
            'next_clip_seconds': round(next_cf / fps, 3) if next_cf is not None else None,
            'prev_shot_truncated': prev_trunc,
            'next_shot_truncated': next_trunc,
            'same_shot_jump_cut': same_shot_jc,
            'flash_risk': flash_risk,
            'source_spans': spans,
            'sampled_output_frames': positions,
            'wav_path': str(wav_p.resolve()),
            'wav_sha256': sha(wav_p),
            'strip_path': str(png_p.resolve()),
            'strip_sha256': sha(png_p),
            'cues': cues,
            'opening_was_cut': (opening_was_cut if item_id == 'opening:0' else None),
            'source_native_context': _source_context(spans),
        }

    with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers or 4), len(planned) or 1))) as pool:
        items = list(pool.map(_build_one, planned))

    manifest = {
        'schema': 'join-review-manifest-v2',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'course_sha256': sha(course_path),
        'edit_sha256': edit_sha,
        'fps': fps,
        'rate': str(Fraction(course['source']['rate'])),
        'total_output_frames': total_out,
        'join_count': sum(x['item_id'].startswith('join:') for x in items),
        'flash_risk_count': sum(x['flash_risk'] for x in items if not x['item_id'].startswith('dark:')),
        'elapsed_seconds': round(time.time() - t0, 3),
        'items': [x for x in items if not x['item_id'].startswith('dark:')],
        'dark_entries': {x['item_id']: x for x in items if x['item_id'].startswith('dark:')},
    }
    mp = out_dir / 'manifest.json'
    atomic_write_json(mp, manifest)
    return manifest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--half-window-seconds', type=float, default=3.0)
    p.add_argument('--no-opening', action='store_true')
    p.add_argument('--max-workers', type=int, default=None)
    args = p.parse_args()
    res = prepare_join_evidence(
        args.course.resolve(),
        args.run.resolve(),
        half_window_seconds=args.half_window_seconds,
        include_opening=not args.no_opening,
        max_workers=args.max_workers,
    )
    print(json.dumps({
        'manifest': str((args.run.resolve() / 'evidence' / 'join-review' / 'manifest.json')),
        'join_count': res['join_count'],
        'items': len(res['items']),
        'elapsed_seconds': res['elapsed_seconds'],
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'joins_evidence.py')
