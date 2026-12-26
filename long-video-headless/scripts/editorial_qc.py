#!/usr/bin/env python3
"""Deterministic P0 Editorial Hard-Gate & 30-Second Visual Quick-Check Sheet.

Enforces editor-level P0 invariants directly on the final 02 timeline (never overridable by AI opinions):
  1. Opening purity:
     - `opening_sandwiched_island`: forbids uncaptioned island sandwiched between opening deletes.
     - `opening_black_fade_leak`: forbids uncaptioned pure-black / dark fade-in frames at 00:00:00.
     - `opening_static_title_card`: forbids uncaptioned static digital title/venue slides of ANY color at 00:00:00.
  2. Zero cut-induced flash slivers (left OR right edge of any cut):
     - `cut_flash_sliver`: forbids truncated camera-shot runs <0.50s touching any cut join without captions.
     - `pixel_detected_flash_sliver`: independent frame-diff cross-check around every join catching <0.50s
       double-cut visual flashes even if scenes.json missed a shot boundary.
  3. Outro static card check:
     - `outro_static_card`: flags uncaptioned static digital end-cards/credits (while permitting natural fade-to-black).
  4. Advisory P1 diagnostics (reported in JSON & 30-second visual quick-check HTML):
     - `same_shot_jump_cuts`: joins splitting one camera shot (helpful for fine-edit B-roll cover).
     - `marker_issues`: sub-0.20s `no_dub_gap` markers or >=3 markers clustered within 0.60s.
     - `short_visible_shots`: inventory of all visible camera shots <2.0s.
"""
from __future__ import annotations

import argparse
import base64
from fractions import Fraction
import html
import io
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import numpy as np
from PIL import Image

from course_plan import load, overlaps, safe_replace
from short_shots import from_retained, visible_runs


def _parse_fps(rate: Any) -> float:
    return float(Fraction(str(rate)))


def _tc(frame: int, fps: float) -> str:
    fps_i = max(1, int(round(fps)))
    total_s, fr = divmod(max(0, int(frame)), fps_i)
    mins, secs = divmod(total_s, 60)
    hrs, mins = divmod(mins, 60)
    return f'{hrs:02d}:{mins:02d}:{secs:02d}:{fr:02d}'


def _output_spans_for(edit: dict, lo: int, hi: int) -> list[list[int]]:
    out: list[list[int]] = []
    for a, b, o, _t in edit.get('retained') or []:
        if o < hi and lo < o + (b - a):
            sa = a + max(lo, o) - o
            sb = a + min(hi, o + (b - a)) - o
            if sa < sb:
                out.append([int(sa), int(sb)])
    return out


def _output_to_source(edit: dict, out_frame: int) -> int:
    for a, b, o, _t in edit.get('retained') or []:
        if o <= out_frame < o + (b - a):
            return int(a + (out_frame - o))
    ret = edit.get('retained') or []
    if ret:
        return int(ret[-1][1] - 1)
    return 0


def _decode_gray_span(video_path: str, src_start: int, count: int, fps: float, w: int = 128, h: int = 72) -> np.ndarray | None:
    if count <= 0:
        return np.zeros((0, h, w), dtype=np.float32)
    from ffmpeg_env import ffmpeg_bin, ffmpeg_subprocess_env
    ff = ffmpeg_bin()
    cmd = [
        ff, '-nostdin', '-v', 'error', '-threads', '2',
        '-ss', f'{src_start / fps:.9f}', '-i', str(video_path),
        '-map', '0:v:0', '-an', '-sn', '-frames:v', str(count),
        '-vf', f'scale={w}:{h},format=gray', '-pix_fmt', 'gray',
        '-f', 'rawvideo', 'pipe:1',
    ]
    try:
        raw = subprocess.run(
            cmd, capture_output=True, check=True, timeout=30,
            env=ffmpeg_subprocess_env(bin_path=ff),
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    expected = count * w * h
    if len(raw) < expected:
        got = len(raw) // (w * h)
        if got <= 0:
            return None
        raw = raw[: got * w * h]
        count = got
    return np.frombuffer(raw[: count * w * h], dtype=np.uint8).reshape(count, h, w).astype(np.float32)


def _decode_output_gray_range(
    video_path: str, edit: dict, lo: int, hi: int, fps: float, w: int = 128, h: int = 72,
) -> np.ndarray | None:
    spans = _output_spans_for(edit, lo, hi)
    if not spans:
        return None
    chunks = []
    for sa, sb in spans:
        arr = _decode_gray_span(video_path, sa, sb - sa, fps, w=w, h=h)
        if arr is None or len(arr) == 0:
            return None
        chunks.append(arr)
    return np.concatenate(chunks, axis=0) if chunks else None


def _decode_rgb_b64(video_path: str, src_frame: int, fps: float, w: int = 240, h: int = 135) -> str:
    from ffmpeg_env import ffmpeg_bin, ffmpeg_subprocess_env
    ff = ffmpeg_bin()
    cmd = [
        ff, '-nostdin', '-v', 'error', '-threads', '2',
        '-ss', f'{src_frame / fps:.9f}', '-i', str(video_path),
        '-map', '0:v:0', '-an', '-sn', '-frames:v', '1',
        '-vf', f'scale={w}:{h}', '-pix_fmt', 'rgb24',
        '-f', 'rawvideo', 'pipe:1',
    ]
    try:
        raw = subprocess.run(
            cmd, capture_output=True, check=True, timeout=20,
            env=ffmpeg_subprocess_env(bin_path=ff),
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return ''
    if len(raw) < w * h * 3:
        return ''
    img = Image.frombytes('RGB', (w, h), raw[: w * h * 3])
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=78)
    return base64.b64encode(buf.getvalue()).decode('ascii')


def _subtitle_spans_02(snap: dict | None, srt_path: Path | None, fps: float) -> list[tuple[int, int]]:
    if snap and isinstance((snap.get('tracks') or {}).get('subtitle'), list):
        out = [
            (int(c['start']), int(c['end']))
            for c in snap['tracks']['subtitle']
            if isinstance(c, dict) and 'start' in c and 'end' in c
        ]
        if out:
            return sorted(out)
    if srt_path and srt_path.is_file():
        from subtitles import parse as parse_srt
        cues = parse_srt(srt_path.read_bytes()).cues
        return sorted((int(round(c.start / 1000.0 * fps)), int(round(c.end / 1000.0 * fps))) for c in cues)
    return []


def _has_subtitle(a: int, b: int, sub_spans: list[tuple[int, int]]) -> bool:
    return any(overlaps(a, b, sa, sb) for sa, sb in sub_spans)


def _check_static_card(frames: np.ndarray, *, require_non_black: bool = False) -> dict | None:
    """Detect digital static title/credit cards (near-zero frame diff, << tripod camera noise)."""
    if frames is None or len(frames) < 10:
        return None
    diffs = np.abs(frames[1:] - frames[:-1]).mean(axis=(1, 2))
    lumas = frames.mean(axis=(1, 2))
    med_diff = float(np.median(diffs))
    p90_diff = float(np.percentile(diffs, 90))
    luma_std = float(np.std(lumas))
    mean_luma = float(np.mean(lumas))
    if require_non_black and mean_luma < 8.0:
        return None
    # Calibrated on real footage: digital static cards have med_diff ~0.00-0.05; locked tripod cameras ~0.30-0.50.
    if med_diff <= 0.08 and p90_diff <= 0.20 and luma_std <= 0.8:
        return {
            'median_diff': round(med_diff, 4),
            'p90_diff': round(p90_diff, 4),
            'luma_mean': round(mean_luma, 2),
            'luma_std': round(luma_std, 3),
        }
    return None


def _check_track_continuity_issues(rows: list[dict], expected_end: int, label: str) -> list[dict[str, Any]]:
    """Verify sorted timeline track clips cover [0, expected_end) with zero gaps or overlaps."""
    ordered = sorted(
        (int(r['start']), int(r['end']))
        for r in rows
        if isinstance(r, dict) and 'start' in r and 'end' in r
    )
    if not ordered:
        return [{'kind': f'{label}_empty', 'range': [0, expected_end]}]
    issues: list[dict[str, Any]] = []
    cursor = 0
    for a, b in ordered:
        if a >= b:
            issues.append({'kind': f'{label}_invalid_span', 'range': [a, b]})
            continue
        if a > cursor:
            issues.append({'kind': f'{label}_gap', 'range': [cursor, a]})
        elif a < cursor:
            issues.append({'kind': f'{label}_overlap', 'range': [a, cursor]})
        if b > cursor:
            cursor = b
    if cursor < expected_end:
        issues.append({'kind': f'{label}_trailing_gap', 'range': [cursor, expected_end]})
    elif cursor > expected_end:
        issues.append({'kind': f'{label}_overrun', 'range': [expected_end, cursor]})
    return issues


def analyze_editorial_qc(
    *,
    edit: dict,
    scenes: dict | None = None,
    snap: dict | None = None,
    srt_path: Path | None = None,
    video_path: str | Path | None = None,
    fps: float | None = None,
    pixel_check: bool = True,
    flash_threshold_s: float = 0.50,
    edit_sha256: str | None = None,
    approved_dark_ranges: list[list[int]] | None = None,
) -> dict[str, Any]:
    """Run deterministic P0 editorial checks + P1 advisory diagnostics on Timeline 02."""
    if fps is None:
        rate_raw = (
            (snap.get('settings') or {}).get('timelineFrameRate')
            if isinstance(snap, dict) else None
        ) or edit.get('rate') or 50
        fps = _parse_fps(rate_raw)
    fps = float(fps)
    total_out = int(edit.get('frames') or 0)
    joins = sorted(set(int(x) for x in (edit.get('joins') or [])))
    joins_set = set(joins)
    sub_spans = _subtitle_spans_02(snap, srt_path, fps)
    shots = list((scenes or {}).get('shots') or [])
    flash_thresh_f = max(1, int(round(flash_threshold_s * fps)))
    dark_spans = [
        (int(pair[0]), int(pair[1]))
        for pair in (approved_dark_ranges or [])
        if isinstance(pair, (list, tuple)) and len(pair) == 2 and int(pair[1]) > int(pair[0])
    ]

    p0_defects: list[dict[str, Any]] = []
    p1_advisories: list[dict[str, Any]] = []
    short_visible_shots: list[dict[str, Any]] = []
    same_shot_jump_cuts: list[dict[str, Any]] = []
    marker_issues: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # P0-0: Structural V1/A1 & retained-span continuity (zero cut/timeline gaps)
    # ------------------------------------------------------------------
    retained = list(edit.get('retained') or [])
    if total_out > 0:
        span_cursor = 0
        cont_issues: list[dict[str, Any]] = []
        if not retained:
            cont_issues.append({'kind': 'retained_empty', 'range': [0, total_out]})
        else:
            for row in retained:
                a, b, o = int(row[0]), int(row[1]), int(row[2])
                if a >= b:
                    cont_issues.append({'kind': 'invalid_retained_span', 'range': [o, o]})
                    continue
                if o != span_cursor:
                    cont_issues.append({'kind': 'retained_output_gap_or_overlap', 'range': [min(span_cursor, o), max(span_cursor, o)]})
                span_cursor = o + (b - a)
            if span_cursor != total_out:
                cont_issues.append({'kind': 'retained_total_mismatch', 'range': [min(span_cursor, total_out), max(span_cursor, total_out)]})
        if isinstance(snap, dict) and isinstance(snap.get('tracks'), dict):
            tracks = snap['tracks']
            if 'video' in tracks:
                v1_rows = [r for r in (tracks.get('video') or []) if int(r.get('track', 1)) == 1]
                cont_issues.extend(_check_track_continuity_issues(v1_rows, total_out, 'v1'))
            if 'audio' in tracks:
                a1_rows = [r for r in (tracks.get('audio') or []) if int(r.get('track', 1)) == 1]
                cont_issues.extend(_check_track_continuity_issues(a1_rows, total_out, 'a1'))
        if cont_issues:
            first_rng = cont_issues[0]['range']
            p0_defects.append({
                'code': 'output_timeline_gap_or_overlap',
                'severity': 'P0',
                'output_range': first_rng,
                'timecode': _tc(first_rng[0], fps),
                'issues': cont_issues[:8],
                'reason': f'二号输出时间线存在断帧/空隙或轨长不一致（{len(cont_issues)} 处，首处 {cont_issues[0]["kind"]} @ {_tc(first_rng[0], fps)}）。',
            })

    # ------------------------------------------------------------------
    # P0-1a: Structural opening sandwiched-island check
    # ------------------------------------------------------------------
    deleted = sorted((int(a), int(b)) for a, b in (edit.get('deleted') or []) if int(b) > int(a))
    if len(deleted) >= 2 and deleted[0][0] == 0 and retained:
        d0_end = deleted[0][1]
        d1_start, d1_end = deleted[1]
        first_ret_a, first_ret_b, first_ret_o, _ = retained[0]
        if first_ret_a == d0_end and first_ret_b <= d1_start and first_ret_o == 0:
            island_out_end = int(d1_start - d0_end)
            island_s = island_out_end / fps
            # An uncaptioned opening island <= 15s sandwiched between [0, d0_end) and [d1_start, d1_end)
            # is a classic unremoved title-card / slide leak.
            if 0 < island_out_end <= int(round(15.0 * fps)) and not _has_subtitle(0, island_out_end, sub_spans):
                p0_defects.append({
                    'code': 'opening_sandwiched_island',
                    'severity': 'P0',
                    'output_range': [0, island_out_end],
                    'source_range': [d0_end, d1_start],
                    'seconds': round(island_s, 3),
                    'timecode': _tc(0, fps),
                    'reason': (
                        f'片头删剪 [0,{d0_end}) 与 [{d1_start},{d1_end}) 之间夹留了 {island_s:.2f}s 无字幕画面 '
                        f'(源帧 [{d0_end},{d1_start}))，疑似未切干净的片头标题卡/包装夹层。'
                    ),
                })

    # ------------------------------------------------------------------
    # P0-2a: Shot-level cut-induced flash sliver scan (LEFT & RIGHT edges)
    # ------------------------------------------------------------------
    runs: list[dict] = []
    if retained and shots:
        rows = []
        for a, b, o, track in retained:
            a, b, o = int(a), int(b), int(o)
            for sh in shots:
                sa, sb = max(a, int(sh['start'])), min(b, int(sh['end']))
                if sa < sb:
                    off = sa - a
                    rows.append({'start': o + off, 'end': o + off + (sb - sa), 'src': sa, 'track': track})
        runs = visible_runs(rows, shots)
        for idx, run in enumerate(runs):
            oa, ob = int(run['output_range'][0]), int(run['output_range'][1])
            dur_f = ob - oa
            dur_s = dur_f / fps
            sh = shots[run['shot']]
            sh_a, sh_b = int(sh['start']), int(sh['end'])
            src_a = int(run['rows'][0]['src'])
            last_r = run['rows'][-1]
            src_b = int(last_r['src'] + (last_r['end'] - last_r['start']))
            truncated = (src_a > sh_a) or (src_b < sh_b)
            touch_l = oa in joins_set
            touch_r = ob in joins_set
            if dur_f < int(round(2.0 * fps)):
                short_visible_shots.append({
                    'run_index': idx,
                    'output_range': [oa, ob],
                    'timecode': _tc(oa, fps),
                    'frames': dur_f,
                    'seconds': round(dur_s, 3),
                    'shot_index': int(run['shot']),
                    'shot_class': sh.get('class'),
                    'source_range': [src_a, src_b],
                    'source_shot_range': [sh_a, sh_b],
                    'truncated': truncated,
                    'touches_join': bool(touch_l or touch_r),
                    'has_subtitle': _has_subtitle(oa, ob, sub_spans),
                })
            # P0 hard rule: ANY truncated shot run <0.50s touching a cut join with zero captions is a P0 flash sliver!
            if (touch_l or touch_r) and truncated and dur_f < flash_thresh_f and not _has_subtitle(oa, ob, sub_spans):
                side = 'both' if (touch_l and touch_r) else ('left' if touch_l else 'right')
                p0_defects.append({
                    'code': 'cut_flash_sliver',
                    'severity': 'P0',
                    'side': side,
                    'output_range': [oa, ob],
                    'source_range': [src_a, src_b],
                    'source_shot_range': [sh_a, sh_b],
                    'frames': dur_f,
                    'seconds': round(dur_s, 3),
                    'timecode': _tc(oa, fps),
                    'shot_class': sh.get('class'),
                    'reason': (
                        f'剪口处残留被剪短的 {dur_s:.2f}s ({dur_f}f) 镜头闪帧 '
                        f'(02 {_tc(oa, fps)}..{_tc(ob, fps)}, 源 [{src_a},{src_b}) 属于原镜头 [{sh_a},{sh_b}))，'
                        '无字幕覆盖，属于 P0 级跳切闪帧。'
                    ),
                })
            # P1 advisory: same-shot jump cuts (a join inside the SAME camera shot!)
            for j in range(len(run['rows']) - 1):
                r0, r1 = run['rows'][j], run['rows'][j + 1]
                jf = int(r0['end'])
                if jf in joins_set:
                    s0_end = int(r0['src'] + (r0['end'] - r0['start']))
                    s1_start = int(r1['src'])
                    del_f = max(0, s1_start - s0_end)
                    same_shot_jump_cuts.append({
                        'join_frame': jf,
                        'timecode': _tc(jf, fps),
                        'shot_index': int(run['shot']),
                        'shot_class': sh.get('class'),
                        'deleted_source_range': [s0_end, s1_start],
                        'deleted_seconds': round(del_f / fps, 3),
                    })

    # ------------------------------------------------------------------
    # Pixel-level independent verification (opening, joins, outro)
    # ------------------------------------------------------------------
    pixel_checked = False
    vpath_str = str(video_path) if video_path else ''
    if pixel_check and vpath_str and Path(vpath_str).is_file() and total_out > 0:
        # 1) Opening 1.5s pixel check (static title card & pure black fade-in)
        open_len = min(total_out, int(round(1.5 * fps)))
        open_frames = _decode_output_gray_range(vpath_str, edit, 0, open_len, fps)
        if open_frames is not None and len(open_frames) >= 10:
            pixel_checked = True
            first_sub_start = min((sa for sa, sb in sub_spans if sb > 0), default=total_out)
            uncap_prefix = min(len(open_frames), max(0, first_sub_start))
            min_black_n = max(4, int(round(0.10 * fps)))
            if uncap_prefix >= min_black_n:
                open_lumas = open_frames[:uncap_prefix].mean(axis=(1, 2))
                black_run = 0
                for lv in open_lumas:
                    if float(lv) < 12.0:
                        black_run += 1
                    else:
                        break
                if black_run >= min_black_n:
                    p0_defects.append({
                        'code': 'opening_black_fade_leak',
                        'severity': 'P0',
                        'output_range': [0, black_run],
                        'frames': black_run,
                        'seconds': round(black_run / fps, 3),
                        'timecode': _tc(0, fps),
                        'reason': f'成片开头第 0 帧存在 {black_run}f ({black_run / fps:.2f}s) 纯黑/极暗无字幕画面，片头渐黑未切干净。',
                    })
            min_card_n = max(15, int(round(0.60 * fps)))
            if uncap_prefix >= min_card_n:
                card_stats = _check_static_card(open_frames[:uncap_prefix], require_non_black=False)
                if card_stats is not None:
                    p0_defects.append({
                        'code': 'opening_static_title_card',
                        'severity': 'P0',
                        'output_range': [0, uncap_prefix],
                        'frames': uncap_prefix,
                        'seconds': round(uncap_prefix / fps, 3),
                        'timecode': _tc(0, fps),
                        'stats': card_stats,
                        'reason': (
                            f'成片开头前 {uncap_prefix / fps:.2f}s 无字幕且画面完全静止 '
                            f'(帧差中位={card_stats["median_diff"]}, 亮度={card_stats["luma_mean"]})，判定为未切净的片头标题卡/静帧包装。'
                        ),
                    })

        # 2) Independent pixel-diff flash scan around every join (catches flashes even if scenes.json missed a cut!)
        half_f = max(5, int(round(0.55 * fps)))
        for jf in joins:
            lo = max(0, jf - half_f)
            hi = min(total_out, jf + half_f)
            j_frames = _decode_output_gray_range(vpath_str, edit, lo, hi, fps, w=96, h=54)
            if j_frames is None or len(j_frames) < 6:
                continue
            j_diffs = np.abs(j_frames[1:] - j_frames[:-1]).mean(axis=(1, 2))
            rel_jf = jf - lo
            cut_indices = [i + 1 for i, d in enumerate(j_diffs) if float(d) >= 15.0]
            # Collapse consecutive high-diff frames (e.g. 2-frame transition) into peaks
            peaks: list[int] = []
            for ci in cut_indices:
                if peaks and ci - peaks[-1] <= 2:
                    if float(j_diffs[ci - 1]) > float(j_diffs[peaks[-1] - 1]):
                        peaks[-1] = ci
                else:
                    peaks.append(ci)
            # Check if join itself is a hard visual cut AND another hard visual cut lies <0.50s away
            join_is_cut = any(abs(p - rel_jf) <= 2 for p in peaks)
            if join_is_cut:
                for p in peaks:
                    if abs(p - rel_jf) <= 2:
                        continue
                    isl_lo = lo + min(rel_jf, p)
                    isl_hi = lo + max(rel_jf, p)
                    isl_f = isl_hi - isl_lo
                    if 0 < isl_f < flash_thresh_f and not _has_subtitle(isl_lo, isl_hi, sub_spans):
                        # Avoid duplicating if shot-level cut_flash_sliver already caught the exact same window
                        already = any(
                            d.get('code') == 'cut_flash_sliver'
                            and overlaps(isl_lo, isl_hi, d['output_range'][0], d['output_range'][1])
                            for d in p0_defects
                        )
                        if not already:
                            p0_defects.append({
                                'code': 'pixel_detected_flash_sliver',
                                'severity': 'P0',
                                'output_range': [isl_lo, isl_hi],
                                'frames': isl_f,
                                'seconds': round(isl_f / fps, 3),
                                'timecode': _tc(isl_lo, fps),
                                'join_frame': jf,
                                'reason': (
                                    f'像素帧差独立复扫在剪口 {_tc(jf, fps)} 旁发现 {isl_f / fps:.2f}s ({isl_f}f) '
                                    f'异镜头闪帧 ({_tc(isl_lo, fps)}..{_tc(isl_hi, fps)})，无字幕覆盖。'
                                ),
                            })

            # P0-2b: Unexpected pure-black frame drop at cut join (bright context outside [rel_jf-2, rel_jf+2))
            frame_lumas = j_frames.mean(axis=(1, 2))
            jw_lo = max(0, rel_jf - 2)
            jw_hi = min(len(frame_lumas), rel_jf + 2)
            black_rel = [i for i in range(jw_lo, jw_hi) if float(frame_lumas[i]) < 12.0]
            if black_rel:
                outer_left = frame_lumas[:max(1, rel_jf - 3)]
                outer_right = frame_lumas[min(len(frame_lumas) - 1, rel_jf + 3):]
                has_bright_ctx = (
                    (len(outer_left) > 0 and float(outer_left.mean()) >= 24.0)
                    or (len(outer_right) > 0 and float(outer_right.mean()) >= 24.0)
                )
                blk_lo = lo + black_rel[0]
                blk_hi = lo + black_rel[-1] + 1
                in_approved_dark = any(overlaps(blk_lo, blk_hi, da, db) for da, db in dark_spans)
                if has_bright_ctx and not in_approved_dark:
                    p0_defects.append({
                        'code': 'join_black_frame_leak',
                        'severity': 'P0',
                        'output_range': [blk_lo, blk_hi],
                        'frames': blk_hi - blk_lo,
                        'seconds': round((blk_hi - blk_lo) / fps, 3),
                        'timecode': _tc(jf, fps),
                        'join_frame': jf,
                        'min_luma': round(float(min(frame_lumas[i] for i in black_rel)), 2),
                        'reason': (
                            f'剪口 {_tc(jf, fps)} 邻域发现 {blk_hi - blk_lo} 帧异常纯黑/断帧画面 '
                            f'({_tc(blk_lo, fps)}..{_tc(blk_hi, fps)})，且周边为正常明亮镜头、不在已核准暗景列表内。'
                        ),
                    })

        # 3) Outro static credit/title card check (allows natural fade-to-black where mean_luma < 8.0)
        outro_len = min(total_out, int(round(1.5 * fps)))
        outro_lo = max(0, total_out - outro_len)
        outro_frames = _decode_output_gray_range(vpath_str, edit, outro_lo, total_out, fps)
        if outro_frames is not None and len(outro_frames) >= max(20, int(round(0.80 * fps))):
            last_sub_end = max((sb for sa, sb in sub_spans if sa < total_out), default=0)
            uncap_tail = total_out - max(outro_lo, last_sub_end)
            if uncap_tail >= max(20, int(round(0.80 * fps))):
                tail_slice = outro_frames[-uncap_tail:]
                card_stats = _check_static_card(tail_slice, require_non_black=True)
                if card_stats is not None:
                    p0_defects.append({
                        'code': 'outro_static_card',
                        'severity': 'P0',
                        'output_range': [total_out - uncap_tail, total_out],
                        'frames': uncap_tail,
                        'seconds': round(uncap_tail / fps, 3),
                        'timecode': _tc(total_out - uncap_tail, fps),
                        'stats': card_stats,
                        'reason': (
                            f'成片结尾最后 {uncap_tail / fps:.2f}s 无字幕且画面完全静止非黑屏 '
                            f'(帧差中位={card_stats["median_diff"]}, 亮度={card_stats["luma_mean"]})，疑似未切净的片尾字幕卡/版权卡。'
                        ),
                    })

    # ------------------------------------------------------------------
    # P1 Advisory: Marker hygiene check
    # ------------------------------------------------------------------
    if isinstance(snap, dict) and isinstance(snap.get('markers'), dict):
        min_pregap_f = max(10, int(round(0.20 * fps)))
        sorted_ms = sorted((int(k), v) for k, v in snap['markers'].items())
        for mf, m in sorted_ms:
            cd = str(m.get('customData') or '')
            dur = int(m.get('duration') or 1)
            is_no_dub_region = (
                ('no-dub-' in cd and not cd.endswith('-onset') and 'no-subtitle:' in cd)
                or m.get('name') in ('不配音', '开口前空档（不配音）')
            )
            if is_no_dub_region and dur < min_pregap_f:
                marker_issues.append({
                    'code': 'micro_no_dub_gap_marker',
                    'frame': mf,
                    'timecode': _tc(mf, fps),
                    'duration_frames': dur,
                    'name': m.get('name'),
                    'reason': f'不配音标记仅 {dur}f (<{min_pregap_f}f / 0.20s)，属于微空档碎标。',
                })
        cluster_w = int(round(0.60 * fps))
        for i in range(len(sorted_ms) - 2):
            f0, f2 = sorted_ms[i][0], sorted_ms[i + 2][0]
            if f2 - f0 <= cluster_w:
                marker_issues.append({
                    'code': 'stacked_markers_cluster',
                    'frames': [sorted_ms[i][0], sorted_ms[i + 1][0], sorted_ms[i + 2][0]],
                    'timecode': _tc(f0, fps),
                    'reason': f'0.60s 内连续堆积 3 个标记起点（{_tc(f0, fps)}）。',
                })

    if same_shot_jump_cuts:
        p1_advisories.append({
            'code': 'same_shot_jump_cuts',
            'count': len(same_shot_jump_cuts),
            'items': same_shot_jump_cuts,
        })
    if marker_issues:
        p1_advisories.append({
            'code': 'marker_hygiene',
            'count': len(marker_issues),
            'items': marker_issues,
        })

    return {
        'schema': 'editorial-qc-v1',
        **({'edit_sha256': edit_sha256} if edit_sha256 else {}),
        'fps': fps,
        'total_output_frames': total_out,
        'total_duration': _tc(total_out, fps),
        'pixel_checked': pixel_checked,
        'p0_pass': len(p0_defects) == 0,
        'p0_defect_count': len(p0_defects),
        'p0_defects': p0_defects,
        'p1_advisories': p1_advisories,
        'same_shot_jump_cuts': same_shot_jump_cuts,
        'short_visible_shots': short_visible_shots,
        'marker_issues': marker_issues,
        'join_count': len(joins),
        'visible_shot_count': len(runs),
    }


def render_quick_check_html(
    qc: dict[str, Any],
    *,
    edit: dict,
    video_path: str | Path,
    snap: dict | None = None,
    dest_html: Path,
    title: str = '粗剪 P0 30秒可视快检单',
) -> Path:
    """Generate a self-contained offline HTML visual quick-check sheet with embedded thumbnails."""
    fps = float(qc['fps'])
    total_out = int(qc['total_output_frames'])
    vpath = str(video_path)
    joins = sorted(set(int(x) for x in (edit.get('joins') or [])))
    jump_by_jf = {int(x['join_frame']): x for x in (qc.get('same_shot_jump_cuts') or [])}

    def _thumb_card(label: str, out_f: int, highlight: bool = False) -> str:
        f_clamped = max(0, min(max(0, total_out - 1), int(out_f)))
        src_f = _output_to_source(edit, f_clamped)
        b64 = _decode_rgb_b64(vpath, src_f, fps) if (vpath and Path(vpath).is_file()) else ''
        border = '2px solid #ef4444' if highlight else '1px solid #374151'
        img_tag = f'<img src="data:image/jpeg;base64,{b64}" style="width:200px;height:112px;display:block;border-radius:4px;" />' if b64 else '<div style="width:200px;height:112px;background:#1f2937;"></div>'
        return (
            f'<div style="display:inline-block;margin:4px;padding:4px;background:#111827;border:{border};border-radius:6px;vertical-align:top;">'
            f'{img_tag}'
            f'<div style="font-size:11px;color:#e5e7eb;margin-top:4px;">{html.escape(label)}<br/>02:{_tc(f_clamped, fps)} (s:{src_f})</div>'
            f'</div>'
        )

    status_bg = '#065f46' if qc['p0_pass'] else '#991b1b'
    status_txt = 'P0 硬门禁通过（零片头残留 / 零剪口闪帧）' if qc['p0_pass'] else f'P0 硬门禁未通过（拦截 {qc["p0_defect_count"]} 项严重问题）'

    p0_html = ''
    if qc['p0_defects']:
        items_li = ''.join(
            f'<li><b>[{html.escape(d["code"])}]</b> {html.escape(d.get("timecode", ""))} — {html.escape(d.get("reason", ""))}</li>'
            for d in qc['p0_defects']
        )
        p0_html = f'<div style="background:#450a0a;border:1px solid #ef4444;padding:12px;border-radius:8px;margin:12px 0;"><h3>P0 拦截清单</h3><ul>{items_li}</ul></div>'

    open_cards = ''.join([
        _thumb_card('片头 0.00s', 0, highlight=not qc['p0_pass']),
        _thumb_card('片头 +0.50s', int(round(0.5 * fps))),
        _thumb_card('片头 +1.00s', int(round(1.0 * fps))),
        _thumb_card('片尾 -1.00s', max(0, total_out - int(round(1.0 * fps)))),
        _thumb_card('片尾末帧', max(0, total_out - 2)),
    ])

    join_blocks = []
    for idx, jf in enumerate(joins):
        badge = ''
        if jf in jump_by_jf:
            jj = jump_by_jf[jf]
            badge = f' <span style="background:#92400e;color:#fef3c7;padding:2px 6px;border-radius:4px;font-size:12px;">同机位跳切（删 {jj["deleted_seconds"]:.2f}s）</span>'
        cards = ''.join([
            _thumb_card('剪口前 -0.20s', max(0, jf - int(round(0.20 * fps)))),
            _thumb_card('剪口前 -1f', max(0, jf - 1)),
            _thumb_card('剪口 +0.00s', jf, highlight=True),
            _thumb_card('剪口 +0.20s', min(total_out - 1, jf + int(round(0.20 * fps)))),
            _thumb_card('剪口 +0.50s', min(total_out - 1, jf + int(round(0.50 * fps)))),
        ])
        join_blocks.append(f'<div style="margin:10px 0;padding:8px;background:#1f2937;border-radius:8px;"><div><b>剪口 #{idx + 1}</b> · {_tc(jf, fps)} (out={jf}){badge}</div>{cards}</div>')

    color_hex = {
        'Blue': '#3b82f6', 'Cyan': '#06b6d4', 'Pink': '#ec4899',
        'Purple': '#a855f7', 'Cream': '#f5f5dc',
    }
    marker_rows = ''
    if isinstance(snap, dict) and isinstance(snap.get('markers'), dict):
        for mf, m in sorted((int(k), v) for k, v in snap['markers'].items()):
            col = str(m.get('color') or 'Blue')
            dot = f'<span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:{color_hex.get(col, "#3b82f6")};margin-right:6px;"></span>{html.escape(col)}'
            marker_rows += (
                f'<tr><td>{_tc(mf, fps)}</td><td>{mf}</td><td>{dot}</td><td>{int(m.get("duration", 1))}f</td>'
                f'<td>{html.escape(str(m.get("name", "")))}</td><td>{html.escape(str(m.get("note", ""))[:90])}</td></tr>'
            )

    doc = f'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" /><title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;background:#0b1120;color:#f3f4f6;margin:20px;}}
table{{border-collapse:collapse;width:100%;font-size:13px;}}
th,td{{border:1px solid #374151;padding:6px 8px;text-align:left;}}
th{{background:#1e293b;}}
</style></head><body>
<h2>{html.escape(title)}</h2>
<div style="background:{status_bg};padding:12px 16px;border-radius:8px;font-weight:bold;font-size:16px;">{status_txt}</div>
<p>总时长：{qc["total_duration"]}（{total_out} 帧 @ {fps:g}fps） · 剪口数：{qc["join_count"]} · 可见镜头数：{qc["visible_shot_count"]} · 同机位跳切：{len(qc["same_shot_jump_cuts"])} · 像素复扫：{"已启用" if qc["pixel_checked"] else "仅结构"}</p>
{p0_html}
<h3>1. 片头与片尾实拍图</h3>
<div>{open_cards}</div>
<h3>2. 全片短镜头清单（&lt; 2.0s）</h3>
<table><tr><th>时码</th><th>时长</th><th>镜头类</th><th>被剪短?</th><th>贴剪口?</th><th>有字幕?</th></tr>
{"".join(f"<tr><td>{s['timecode']}</td><td>{s['seconds']:.2f}s ({s['frames']}f)</td><td>{s['shot_class']}</td><td>{'是' if s['truncated'] else '否'}</td><td>{'是' if s['touches_join'] else '否'}</td><td>{'是' if s['has_subtitle'] else '否'}</td></tr>" for s in qc['short_visible_shots']) or '<tr><td colspan="6">无 &lt;2.0s 镜头</td></tr>'}
</table>
<h3>3. 全部剪口前后实拍图（{len(joins)} 处）</h3>
{"".join(join_blocks) or '<p>无删剪剪口</p>'}
<h3>4. 全片标记清单</h3>
<table><tr><th>时码</th><th>帧</th><th>颜色</th><th>时长</th><th>名称</th><th>说明</th></tr>{marker_rows or '<tr><td colspan="6">无标记</td></tr>'}</table>
</body></html>'''
    dest_html.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_html.with_suffix('.tmp.html')
    tmp.write_text(doc, encoding='utf-8')
    safe_replace(tmp, dest_html)
    return dest_html


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='op', required=True)
    c = sub.add_parser('check')
    c.add_argument('--course', type=Path, required=True)
    c.add_argument('--run', type=Path, required=True)
    c.add_argument('--output', type=Path, default=None)
    c.add_argument('--html', type=Path, default=None)
    c.add_argument('--no-pixel', action='store_true')
    args = p.parse_args()

    course = load(args.course)
    run = args.run.resolve()
    edit = load(run / 'edit.json')
    scenes = load(run / 'scenes.json') if (run / 'scenes.json').is_file() else None
    snap_p = next((run / n for n in ('picture-final.sdk.json', 'anchored.sdk.json', '02.sdk.json') if (run / n).is_file()), None)
    snap = load(snap_p) if snap_p else None
    srt_p = run / 'edited.srt' if (run / 'edited.srt').is_file() else None
    video_p = (course.get('source') or {}).get('path')
    fps = _parse_fps((course.get('source') or {}).get('rate') or 50)

    qc = analyze_editorial_qc(
        edit=edit, scenes=scenes, snap=snap, srt_path=srt_p,
        video_path=video_p, fps=fps, pixel_check=(not args.no_pixel),
    )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        tmp = args.output.with_suffix('.tmp.json')
        tmp.write_text(json.dumps(qc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        safe_replace(tmp, args.output)
    if args.html and video_p:
        render_quick_check_html(qc, edit=edit, video_path=video_p, snap=snap, dest_html=args.html)
    print(json.dumps(qc, ensure_ascii=False, indent=2))
    return 0 if qc['p0_pass'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
