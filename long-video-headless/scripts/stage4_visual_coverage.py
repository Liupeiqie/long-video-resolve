#!/usr/bin/env python3
"""Stage 4 two-layer visual coverage & frame-exact event verification builder (W6).

Honest two-layer separation (per v3.1 final-review requirement 4):
  - Layer 1 (Full-Clip Browsing Scan): renders contiguous physical browsing contact sheets along 02
    under an explicit sampling_policy (`shot_and_uniform_keyframes`, `max_interval_s`).
    `computed_covered_ranges` and `computed_uncovered_ranges` are computed strictly by script from
    verified on-disk media files (NEVER agent-filled [[0, end_f]]).
  - Layer 2 (Frame-Exact Event Verification): aggregates candidates from Layer-1 browse hits,
    subtitle visual/gesture cues, and intra-shot motion spikes; extracts dense exact-frame strips
    (no approx cache, no gray placeholder) for exact event-frame adjudication (`display`,
    `specific_gesture`, `no_subtitle_interaction`).
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import time

import numpy as np
from PIL import Image, ImageDraw

from course_plan import load, merge_ranges, overlaps, require, sha
from frame_rates import resolve_rate
from evidence_integrity import (
    ObservationIntegrityError,
    PIPELINE_REMEDIATION_STATUS,
    decode_exact_frame_rgb,
    decode_exact_frame_rgb_batch,
    verify_observation_media,
)
from resolve_revision import mapped, remaining
from subtitles import parse


VISUAL_EVENT_CUE_RE = re.compile(
    r'(展示|演示|大家看|请看|你看|屏幕|投影|图上|这张图|这幅|这本书|经书|法本|手势|合十|礼拜|顶礼|指向|表格|示意图|举起|拿出|打开书)'
)
ALLOWED_VISUAL_EVENT_KINDS = frozenset({'display', 'specific_gesture', 'no_subtitle_interaction'})


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def _out_to_src(out_f: int, retained: list[list[int]]) -> int | None:
    for sa, sb, oa, _trk in retained:
        ob = oa + (sb - sa)
        if oa <= out_f < ob:
            return sa + (out_f - oa)
    if retained:
        sa, sb, oa, _trk = retained[-1]
        if out_f == oa + (sb - sa):
            return max(sa, sb - 1)
    return None


def _render_grid(
    tiles: list[tuple[Image.Image, str]],
    dest: Path,
    *,
    cols: int = 4,
    tile_w: int = 240,
    tile_h: int = 135,
    header_text: str = '',
) -> dict:
    banner_h = 26 if header_text else 0
    label_h = 22
    rows = max(1, math.ceil(len(tiles) / cols))
    canvas = Image.new('RGB', (cols * tile_w, banner_h + rows * (tile_h + label_h)), (22, 22, 22))
    draw = ImageDraw.Draw(canvas)
    if header_text:
        draw.rectangle([0, 0, canvas.width - 1, banner_h - 1], fill=(34, 40, 50))
        draw.text((8, 6), header_text[:140], fill=(235, 240, 250))
    for idx, (im, label) in enumerate(tiles):
        r, c = divmod(idx, cols)
        x0 = c * tile_w
        y0 = banner_h + r * (tile_h + label_h)
        canvas.paste(im, (x0, y0))
        draw.text((x0 + 6, y0 + tile_h + 4), label[:36], fill=(235, 235, 235))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix('.tmp.png')
    canvas.save(tmp, format='PNG', optimize=True)
    tmp.replace(dest)
    return {'path': str(dest.resolve()), 'sha256': sha(dest), 'tile_count': len(tiles)}


def build_browsing_scan(
    course_path: Path,
    run_dir: Path,
    *,
    max_interval_s: float = 15.0,
    frames_per_sheet: int = 12,
    motion_mad_threshold: float = 26.0,
) -> dict:
    """Layer 1: Build contiguous physical browsing contact sheets covering [0, end_f) on 02."""
    t0 = time.time()
    course = load(course_path)
    from content_contract import resolve_content_route
    route = resolve_content_route(course, required=False)
    if route:
        max_interval_s = route['stage4_sample_interval_s']
    edit_p = run_dir / 'edit.json'
    snap_p = run_dir / '02.sdk.json'
    require(edit_p.is_file() and snap_p.is_file(), 'edit.json and 02.sdk.json required for Stage 4 browsing scan')
    edit = load(edit_p)
    snap02 = load(snap_p)
    fps = float(resolve_rate(snap02['settings']['timelineFrameRate']))
    start_f = int(snap02['start'])
    end_f = int(snap02['end'])
    retained = edit['retained']
    video_path = course['source']['path']

    # Build keyframes: every V1 clip midpoint + uniform grid every <= max_interval_s
    step_f = max(1, int(round(max_interval_s * fps)))
    kf_set: set[int] = {start_f, max(start_f, end_f - 1)}
    for f in range(start_f, end_f, step_f):
        kf_set.add(f)
    for sa, sb, oa, _trk in retained:
        mid = oa + (sb - sa) // 2
        if start_f <= mid < end_f:
            kf_set.add(mid)
    keyframes = sorted(kf_set)

    # Partition keyframes into contiguous output intervals covering [start_f, end_f)
    n_sheets = max(1, math.ceil(len(keyframes) / max(1, frames_per_sheet)))
    browse_dir = run_dir / 'evidence' / 'anchors' / 'browse'
    sheets = []
    media_files = []
    motion_candidates = []
    prev_arr = None
    prev_out = None
    prev_clip_id = None

    def _clip_index(out_f: int) -> int:
        for i, (sa, sb, oa, _trk) in enumerate(retained):
            if oa <= out_f < oa + (sb - sa):
                return i
        return -1

    kf_pairs = []
    for of in keyframes:
        sf = _out_to_src(of, retained)
        require(sf is not None, f'Could not map 02 frame {of} to 01 source frame')
        kf_pairs.append((of, sf))

    batch_imgs = decode_exact_frame_rgb_batch(
        video_path, [sf for _of, sf in kf_pairs], fps, width=240, height=135
    )
    decoded_by_of: dict[int, tuple[int, Image.Image]] = {
        of: (sf, im) for (of, sf), im in zip(kf_pairs, batch_imgs)
    }

    for s_idx in range(n_sheets):
        k_slice = keyframes[s_idx * frames_per_sheet:(s_idx + 1) * frames_per_sheet]
        if not k_slice:
            continue
        seg_a = start_f if s_idx == 0 else k_slice[0]
        next_first = keyframes[(s_idx + 1) * frames_per_sheet] if (s_idx + 1) * frames_per_sheet < len(keyframes) else end_f
        seg_b = end_f if s_idx == n_sheets - 1 else next_first
        if seg_b <= seg_a:
            seg_b = min(end_f, seg_a + 1)

        tiles = []
        sampled_src = []
        for of in k_slice:
            sf, im = decoded_by_of[of]
            arr = np.asarray(im, dtype=np.float32)
            cid = _clip_index(of)
            if prev_arr is not None and prev_clip_id == cid and prev_out is not None:
                mad = round(float(np.mean(np.abs(arr - prev_arr))), 2)
                if mad >= motion_mad_threshold:
                    motion_candidates.append({
                        'source': 'intra_shot_motion_spike',
                        'output_frames': [prev_out, of],
                        'mad': mad,
                    })
            prev_arr = arr
            prev_out = of
            prev_clip_id = cid
            sampled_src.append(sf)
            tiles.append((im, f'out:{of} src:{sf} ({of / fps:.1f}s)'))

        dest = browse_dir / f'browse_{s_idx:03d}_{seg_a}_{seg_b}.png'
        hdr = f'Stage4 Layer-1 Browse #{s_idx:03d} | 02=[{seg_a},{seg_b}) ({seg_a / fps:.1f}s..{seg_b / fps:.1f}s)'
        meta = _render_grid(tiles, dest, cols=4, header_text=hdr)
        sheet_rec = {
            'sheet_id': f'browse-{s_idx:03d}',
            'output_frames': [seg_a, seg_b],
            'sampled_output_frames': k_slice,
            'sampled_source_frames': sampled_src,
            **meta,
        }
        sheets.append(sheet_rec)
        media_files.append({
            'path': meta['path'],
            'sha256': meta['sha256'],
            'output_frames': [seg_a, seg_b],
        })

    covered = merge_ranges([s['output_frames'] for s in sheets])
    uncovered = remaining(start_f, end_f, covered)
    from category_router import resolve_profile, detect_deictic_gesture_clues, detect_subtitled_tibetan_recitation_clues
    routed_prof = resolve_profile(course)
    edited_srt_p = run_dir / 'edited.srt'
    edited_cues = parse(edited_srt_p.read_bytes()).cues if edited_srt_p.is_file() else []
    deictic_clues = detect_deictic_gesture_clues(edited_cues)
    tibetan_sub_clues = detect_subtitled_tibetan_recitation_clues(edited_cues)
    dialogue_reviews = _dialogue_picture_tasks(run_dir, edit, video_path, retained, start_f, end_f, fps)

    plan = {
        'schema': 'stage4-visual-browse-v1',
        **({'content_route': route, 'policy_digest': route['policy_digest']} if route else {}),
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'profile_routing': {
            'category': routed_prof['category'],
            'subprofile': routed_prof['subprofile'],
            'difficulty_tier': routed_prof['difficulty_tier'],
            'anchor_thresholds': routed_prof.get('anchor_thresholds', {}),
            'interaction_detection_mode': routed_prof.get('interaction_detection_mode'),
        },
        'deictic_gesture_clues': deictic_clues,
        'subtitled_tibetan_clues': tibetan_sub_clues,
        'baseline_fingerprint': snap02['fingerprint'],
        'edit_sha256': sha(edit_p),
        'fps': fps,
        'output_range': [start_f, end_f],
        'sampling_policy': {
            'mode': 'shot_and_uniform_keyframes',
            'max_interval_s': max_interval_s,
            'frames_per_sheet': frames_per_sheet,
            'keyframe_count': len(keyframes),
        },
        'sheet_count': len(sheets),
        'computed_covered_ranges': covered,
        'computed_uncovered_ranges': uncovered,
        'motion_candidates': motion_candidates,
        'sheets': sheets,
        **({'dialogue_reviews': dialogue_reviews} if dialogue_reviews else {}),
        'media_files': media_files,
        'elapsed_seconds': round(time.time() - t0, 3),
    }
    _atomic_json(run_dir / 'evidence' / 'anchors' / 'visual-browse-plan.json', plan)
    return plan


def _dialogue_picture_tasks(run, edit, video_path, retained, start, end, fps):
    approved = run / 'evidence' / 'approved-boundaries.json'
    if not approved.is_file():
        return []
    frames = {}
    for row in load(approved).get('dialogue_transitions', []):
        if not row.get('visual_review_pending') or {row.get('mode_before'), row.get('mode_after')} != {'lecture', 'joke'}:
            continue
        source_frame = row['source_frame']
        if any(a <= source_frame < b for a, b in edit['deleted']):
            continue
        frame = mapped(source_frame, edit['deleted'])
        if start <= frame < end:
            frames.setdefault(frame, row)
    if not frames:
        return []
    offset = max(1, round(0.7 * fps))
    plans = []
    source_frames = []
    for frame, row in sorted(frames.items()):
        sample = sorted({max(start, frame - offset), frame, min(end - 1, frame + offset)})
        src = [_out_to_src(f, retained) for f in sample]
        require(all(f is not None for f in src), f'No source mapping for dialogue frame {frame}')
        source_frames.extend(src)
        plans.append((frame, row, sample))
    images = iter(decode_exact_frame_rgb_batch(video_path, source_frames, fps, width=240, height=135))
    tasks = []
    for frame, row, sample in plans:
        tiles = [(next(images), f'out:{f}') for f in sample]
        path = run / 'evidence' / 'anchors' / 'dialogue' / f'dialogue-{frame}.png'
        tasks.append({'frame': frame, 'speech_evidence': row['speech_evidence'],
                      **_render_grid(tiles, path, cols=3, header_text=f'Dialogue context at 02 frame {frame}')})
    return tasks


def build_event_verification_plan(
    course_path: Path,
    run_dir: Path,
    *,
    browse_hits: list[dict] | None = None,
    dense_frames: int = 12,
    window_half_s: float = 1.5,
) -> dict:
    """Layer 2: Extract exact dense frame strips for every visual-event candidate (cue + motion + browse hits)."""
    t0 = time.time()
    course = load(course_path)
    from content_contract import resolve_content_route
    route = resolve_content_route(course, required=False)
    edit_p = run_dir / 'edit.json'
    snap_p = run_dir / '02.sdk.json'
    srt_p = run_dir / 'edited.srt'
    require(edit_p.is_file() and snap_p.is_file(), 'edit.json and 02.sdk.json required for Layer-2 verification')
    edit = load(edit_p)
    snap02 = load(snap_p)
    rate = resolve_rate(snap02['settings']['timelineFrameRate'])
    fps = float(rate)
    start_f = int(snap02['start'])
    end_f = int(snap02['end'])
    retained = edit['retained']
    video_path = course['source']['path']

    raw_cands: list[dict] = []

    # 1. Layer-1 browse hits
    for bh in (browse_hits or []):
        of = bh.get('output_frames')
        if isinstance(of, list) and len(of) == 2:
            raw_cands.append({'source': 'browse_hit', 'output_frames': [int(of[0]), int(of[1])], 'hint': str(bh.get('hint') or '')})
        elif isinstance(bh.get('frame'), int):
            f = int(bh['frame'])
            raw_cands.append({'source': 'browse_hit', 'output_frames': [max(start_f, f - 10), min(end_f, f + 10)], 'hint': str(bh.get('hint') or '')})

    # 2. Layer-1 motion spikes (from visual-browse-plan.json if present)
    bp_p = run_dir / 'evidence' / 'anchors' / 'visual-browse-plan.json'
    if bp_p.is_file():
        bp = load(bp_p)
        for mc in bp.get('motion_candidates') or []:
            of = mc.get('output_frames')
            if isinstance(of, list) and len(of) == 2:
                raw_cands.append({'source': 'intra_shot_motion_spike', 'output_frames': [int(of[0]), int(of[1])], 'hint': f'mad={mc.get("mad")}'})

    # 3. Subtitle visual/gesture cues on edited.srt
    if srt_p.is_file():
        from course_plan import frame_cues
        cues = frame_cues(parse(srt_p.read_bytes()).cues, rate, end_f)
        for ca, cb, cue in cues:
            txt = ' '.join(cue.lines)
            if VISUAL_EVENT_CUE_RE.search(txt):
                raw_cands.append({'source': 'subtitle_visual_cue', 'output_frames': [int(ca), int(cb)], 'hint': txt[:60]})

    # Coalesce overlapping/nearby candidates within 1.5s
    tol_f = int(round(1.5 * fps))
    merged: list[dict] = []
    for rc in sorted(raw_cands, key=lambda x: (x['output_frames'][0], x['output_frames'][1])):
        a, b = max(start_f, rc['output_frames'][0]), min(end_f, rc['output_frames'][1])
        if b <= a:
            continue
        if merged and a <= merged[-1]['output_frames'][1] + tol_f:
            merged[-1]['output_frames'][1] = max(merged[-1]['output_frames'][1], b)
            if rc['source'] not in merged[-1]['sources']:
                merged[-1]['sources'].append(rc['source'])
            if rc['hint'] and rc['hint'] not in merged[-1]['hints']:
                merged[-1]['hints'].append(rc['hint'])
        else:
            merged.append({'output_frames': [a, b], 'sources': [rc['source']], 'hints': [rc['hint']] if rc['hint'] else []})

    verify_dir = run_dir / 'evidence' / 'anchors' / 'verify'
    half_f = int(round(window_half_s * fps))
    candidates_out = []
    media_files = []
    cand_samples: list[tuple[dict, int, int, int, list[int], list[int]]] = []
    all_verify_srcs: list[int] = []
    for mc in merged:
        a, b = mc['output_frames']
        mid = (a + b) // 2
        w_lo = max(start_f, min(a, mid - half_f))
        w_hi = min(end_f - 1, max(b - 1, mid + half_f))
        if w_hi <= w_lo:
            sample_out = [w_lo]
        else:
            n_pts = min(dense_frames, w_hi - w_lo + 1)
            sample_out = sorted({w_lo + round(i * (w_hi - w_lo) / max(1, n_pts - 1)) for i in range(n_pts)})
        sample_src = []
        for of in sample_out:
            sf = _out_to_src(of, retained)
            require(sf is not None, f'Could not map 02 verify frame {of} to 01')
            sample_src.append(sf)
        all_verify_srcs.extend(sample_src)
        cand_samples.append((mc, mid, w_lo, w_hi, sample_out, sample_src))

    all_verify_imgs = decode_exact_frame_rgb_batch(video_path, all_verify_srcs, fps, width=240, height=135) if all_verify_srcs else []
    img_cursor = 0
    for idx, (mc, mid, w_lo, w_hi, sample_out, sample_src) in enumerate(cand_samples):
        a, b = mc['output_frames']
        n_s = len(sample_out)
        cand_imgs = all_verify_imgs[img_cursor:img_cursor + n_s]
        img_cursor += n_s
        tiles = [
            (im, f'out:{of} ({(of - mid) / fps:+.2f}s) s:{sf}')
            for of, sf, im in zip(sample_out, sample_src, cand_imgs)
        ]

        dest = verify_dir / f'evt_{idx:03d}_{w_lo}_{w_hi}.png'
        hdr = f'Layer-2 Verify evt-{idx:03d} | 02=[{a},{b}) | src={",".join(mc["sources"])}'
        meta = _render_grid(tiles, dest, cols=4, header_text=hdr)
        candidates_out.append({
            'event_candidate_id': f'vevt-{idx:03d}',
            'output_frames': [a, b],
            'verify_window': [w_lo, w_hi + 1],
            'sources': mc['sources'],
            'hints': mc['hints'],
            'sampled_output_frames': sample_out,
            'sampled_source_frames': sample_src,
            **meta,
        })
        media_files.append({'path': meta['path'], 'sha256': meta['sha256'], 'event_candidate_id': f'vevt-{idx:03d}'})

    doc = {
        'schema': 'stage4-event-verify-v1',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'baseline_fingerprint': snap02['fingerprint'],
        'edit_sha256': sha(edit_p),
        'candidate_count': len(candidates_out),
        'candidates': candidates_out,
        'media_files': media_files,
        'elapsed_seconds': round(time.time() - t0, 3),
    }
    _atomic_json(run_dir / 'evidence' / 'anchors' / 'event-verify-plan.json', doc)
    return doc


def compute_verified_visual_coverage(
    vis_doc: dict,
    start_f: int,
    end_f: int,
    *,
    context: str = 'stage4 obs-anchors-visual',
    obs_path: Path | str | None = None,
    run_dir: Path | str | None = None,
) -> dict:
    """Verify Layer-1 on-disk media hashes and compute true covered/uncovered ranges (never agent-filled!)."""
    verified_media = verify_observation_media(vis_doc, None, context=context, obs_path=obs_path, run_dir=run_dir)
    verified_paths = {m['path'] for m in verified_media}
    media_ranges: list[list[int]] = []
    for entry in vis_doc.get('media_files') or []:
        if not isinstance(entry, dict) or not entry.get('path'):
            continue
        p_norm = str(Path(entry['path']).expanduser().resolve())
        rng = entry.get('output_frames')
        if p_norm in verified_paths and isinstance(rng, list) and len(rng) == 2 and all(type(x) is int for x in rng) and rng[0] < rng[1]:
            clamped = [max(start_f, rng[0]), min(end_f, rng[1])]
            if clamped[0] < clamped[1]:
                media_ranges.append(clamped)
    computed_covered = merge_ranges(media_ranges)
    computed_uncovered = remaining(start_f, end_f, computed_covered)
    return {
        'verified_media': verified_media,
        'computed_covered_ranges': computed_covered,
        'computed_uncovered_ranges': computed_uncovered,
        'complete': (len(computed_uncovered) == 0 and bool(verified_media)),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('browse', help='Layer-1 full-clip browsing contact sheets')
    b.add_argument('--course', type=Path, required=True)
    b.add_argument('--run', type=Path, required=True)
    b.add_argument('--max-interval-s', type=float, default=15.0)
    b.add_argument('--frames-per-sheet', type=int, default=12)

    v = sub.add_parser('verify', help='Layer-2 frame-exact event verification strips')
    v.add_argument('--course', type=Path, required=True)
    v.add_argument('--run', type=Path, required=True)
    v.add_argument('--dense-frames', type=int, default=12)

    args = p.parse_args()
    if args.cmd == 'browse':
        res = build_browsing_scan(
            args.course.resolve(), args.run.resolve(),
            max_interval_s=args.max_interval_s, frames_per_sheet=args.frames_per_sheet,
        )
        print(json.dumps({
            'output': str(args.run.resolve() / 'evidence' / 'anchors' / 'visual-browse-plan.json'),
            'sheets': res['sheet_count'],
            'uncovered_ranges': res['computed_uncovered_ranges'],
            'motion_candidates': len(res['motion_candidates']),
            'elapsed_seconds': res['elapsed_seconds'],
        }, ensure_ascii=False, indent=2))
    else:
        res = build_event_verification_plan(
            args.course.resolve(), args.run.resolve(),
            dense_frames=args.dense_frames,
        )
        print(json.dumps({
            'output': str(args.run.resolve() / 'evidence' / 'anchors' / 'event-verify-plan.json'),
            'candidates': res['candidate_count'],
            'elapsed_seconds': res['elapsed_seconds'],
        }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'stage4_visual_coverage.py')
