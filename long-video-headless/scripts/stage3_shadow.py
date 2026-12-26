#!/usr/bin/env python3
"""Independent Stage 3 Shadow Auditor (Step 2: Read-Only Post-Cut Quality Gate).

Audits the ACTUAL rough-cut timeline (`02`) from first principles without trusting
Stage 2's `reused` bypasses or `atomize` fragment thresholds:
  1. Reconstructs EVERY full un-subtitled gap on `02` from `02.sdk.json` / `edited.srt`
     + `edit.json` (including opening, cut-crossing gaps, and outro).
  2. Stitches REAL `02` playback audio WAVs from `source-mix.npy` across exact
     `source_spans_01` via fail-closed `write_wav_from_spans_checked` (records real
     sample counts, SHA-256, multi-source spans; ZERO fake-silence fallback).
  3. Attaches exact `02` visual contact strips and full surrounding `edited.srt` cues
     on the stitched WAV `rel_s` clock.
  4. Runs independent multimodal audio+visual audit with strict 5-way classification
     (`repeat_interpretation`, `keep_original_speech`, `protected_non_dub_audio`,
      `human_review_borderline`, `evidence_missing`) and complete `candidate_id` checks.
  5. Writes ONLY under `run_dir/evidence/stage3-shadow` (or `--out-dir`): NEVER
     mutates `edit.json`, `02.otio`, `decisions.json`, or production `evidence/residual/`.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from course_plan import load, merge_ranges, overlaps, require, safe_replace, sha
from evidence_integrity import decode_exact_frame_rgb_batch
from joins_evidence import output_to_source, spans_for, write_wav_from_spans_checked
from local_acoustics import extract_pcm_and_rms
from multimodal_provider import load_provider_config, run_api_batch
from obs_contracts import (
    ContractViolationError,
    NORMALIZER_VERSION,
    atomic_write_json,
    unwrap_json_list,
    unwrap_json_object,
)
from subtitles import parse as parse_srt


SHADOW_SCHEMA_VERSION = 'stage3-shadow-v1'
SHADOW_CATEGORIES = frozenset({
    'repeat_interpretation',
    'keep_original_speech',
    'protected_non_dub_audio',
    'human_review_borderline',
    'evidence_missing',
})
SHADOW_PROTECTED_KINDS = frozenset({
    'tibetan_recitation',
    'mantra',
    'applause',
    'laughter',
    'music_or_bell',
    'other_ambient',
})
SHADOW_SPEAKERS = frozenset({
    'lecturer',
    'interpreter',
    'audience',
    'host',
    'crowd',
    'silence',
    'mixed',
    'unknown',
})
SHADOW_REPEATS_TARGETS = frozenset({'lecturer', 'audience', 'host', 'none'})

DEFAULT_PRICING_USD_PER_M = {
    'gemini-3.8-flash': {'input': 0.75, 'cached_input': 0.075, 'output': 3.75},
    'gemini-2.5-flash': {'input': 0.30, 'cached_input': 0.03, 'output': 2.50},
}


def _estimate_cost_usd(model: str, in_tok: int, cache_tok: int, out_tok: int) -> float:
    rates = DEFAULT_PRICING_USD_PER_M.get(model) or {'input': 0.75, 'cached_input': 0.075, 'output': 3.75}
    non_cache_in = max(0, in_tok - cache_tok)
    return round(
        (non_cache_in / 1_000_000.0) * rates['input']
        + (cache_tok / 1_000_000.0) * rates['cached_input']
        + (out_tok / 1_000_000.0) * rates['output'],
        6,
    )


def _lang_text(val: Any, default: str = 'unknown') -> str:
    if isinstance(val, str):
        s = val.strip()
        return s or default
    if isinstance(val, dict):
        for k in ('code', 'lang', 'language', 'name'):
            v = val.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return default
    if isinstance(val, (list, tuple)):
        parts = [_lang_text(x, '') for x in val]
        parts = [p for p in parts if p]
        return '/'.join(dict.fromkeys(parts)) if parts else default
    return default


def _resolve_languages(course: dict, run_dir: Path) -> tuple[str, str, str]:
    merged: dict[str, Any] = {}
    sl_p = run_dir / 'source-languages.json'
    if sl_p.is_file():
        try:
            sl_doc = load(sl_p)
            if isinstance(sl_doc, dict):
                merged.update(sl_doc.get('source_languages') or sl_doc.get('languages') or sl_doc)
        except Exception:
            pass
    for key in ('source_languages', 'languages'):
        d = course.get(key)
        if isinstance(d, dict):
            for k, v in d.items():
                if v not in (None, '', []):
                    merged[k] = v
    lec = _lang_text(merged.get('lecturer'), 'zh')
    interp = _lang_text(merged.get('interpreter'), 'en')
    sub = _lang_text(merged.get('subtitle'), lec)
    return lec, interp, sub


def _load_02_state(course: dict, run_dir: Path) -> tuple[dict, str, dict, float, int, list[dict]]:
    """Load read-only edit.json + 02 snapshot/subtitles without mutating any run file."""
    edit_p = run_dir / 'edit.json'
    require(edit_p.is_file(), f'stage3_shadow: missing {edit_p}')
    edit = load(edit_p)
    edit_sha = sha(edit_p)
    fps = float(Fraction(str(course['source']['rate'])))

    sdk02: dict | None = None
    sdk02_p = run_dir / '02.sdk.json'
    if sdk02_p.is_file():
        sdk02 = load(sdk02_p)
    else:
        for cand in ('02-unanchored.otio', '02.otio'):
            p = run_dir / cand
            if p.is_file():
                from headless_timeline import read_snapshot
                sdk02 = read_snapshot(p)
                break
    require(sdk02 is not None, f'stage3_shadow: missing 02.sdk.json and 02*.otio in {run_dir}')

    total_02 = int(sdk02.get('end') or edit.get('frames') or 0)
    edit_frames = int(edit.get('frames') or 0)
    require(total_02 > 0, f'stage3_shadow: invalid 02 duration {total_02}')
    if edit_frames > 0:
        require(
            abs(total_02 - edit_frames) <= 2,
            f'stage3_shadow: 02.sdk.json end ({total_02}) disagrees with edit.json frames ({edit_frames})',
        )
        total_02 = edit_frames

    # Prefer 02.sdk.json subtitles (exact timeline frames), fall back to edited.srt
    sub_rows = ((sdk02.get('tracks') or {}).get('subtitle') or [])
    cues_02: list[dict] = []
    if sub_rows:
        for idx, row in enumerate(sub_rows):
            sa = max(0, int(row['start']))
            sb = min(total_02, int(row['end']))
            if sb > sa:
                cues_02.append({
                    'id': str(row.get('id') or idx + 1),
                    'start': sa,
                    'end': sb,
                    'text': str(row.get('name') or row.get('text') or '').strip(),
                })
    else:
        srt_p = run_dir / 'edited.srt'
        require(srt_p.is_file(), f'stage3_shadow: neither 02.sdk.json subtitles nor {srt_p} found')
        for c in parse_srt(srt_p.read_bytes()).cues:
            sa = max(0, int(round((c.start / 1000.0) * fps)))
            sb = min(total_02, int(round((c.end / 1000.0) * fps)))
            if sb > sa:
                cues_02.append({
                    'id': str(c.id),
                    'start': sa,
                    'end': sb,
                    'text': ' '.join(c.lines).strip(),
                })
    cues_02.sort(key=lambda c: (c['start'], c['end']))
    return edit, edit_sha, sdk02, fps, total_02, cues_02


def _campplus_priority_for_spans(voice_matches: list[dict], spans_01: list[list[int]]) -> dict:
    """Summarize CAM++ interpreter-vs-lecturer affinity across 01 spans.

    Strictly telemetry / triage priority ONLY (never a deletion criterion, per Codex review).
    """
    if not voice_matches or not spans_01:
        return {'available': False, 'interp_frames': 0, 'lecturer_frames': 0, 'mean_interp_margin': None}
    interp_f = 0
    lec_f = 0
    margins: list[float] = []
    for vm in voice_matches:
        va, vb = int(vm.get('start', 0)), int(vm.get('end', 0))
        if vb <= va:
            continue
        ov = sum(max(0, min(vb, sb) - max(va, sa)) for sa, sb in spans_01)
        if ov <= 0:
            continue
        scores = dict(vm.get('scores') or [])
        s_int = scores.get('interpreter')
        s_lec = scores.get('lecturer')
        if s_int is not None and s_lec is not None:
            m = float(s_int) - float(s_lec)
            margins.append(m)
            if m > 0:
                interp_f += ov
            else:
                lec_f += ov
    return {
        'available': bool(margins),
        'interp_frames': int(interp_f),
        'lecturer_frames': int(lec_f),
        'mean_interp_margin': round(float(np.mean(margins)), 4) if margins else None,
    }


def _old_stage3_status_for_gap(old_res: dict | None, ga: int, gb: int) -> dict:
    """Compare a full 02 gap against legacy residual-candidates.json (reused vs candidates)."""
    if not old_res:
        return {'status': 'no_legacy_residual_index', 'reused_overlap_f': 0, 'candidate_overlap_f': 0}
    dur = max(1, gb - ga)

    def _ov_list(rows: list[dict]) -> int:
        segs = []
        for r in rows or []:
            tf = r.get('timeline_frames')
            if isinstance(tf, list) and len(tf) == 2:
                oa, ob = max(ga, int(tf[0])), min(gb, int(tf[1]))
                if ob > oa:
                    segs.append([oa, ob])
        return sum(b - a for a, b in merge_ranges(segs)) if segs else 0

    cand_ov = _ov_list(old_res.get('candidates') or [])
    reused_ov = _ov_list(old_res.get('reused') or [])
    if cand_ov >= int(0.5 * dur):
        st = 'audited_by_old_stage3'
    elif cand_ov > 0 and reused_ov > 0:
        st = 'partially_reused_bypassed'
    elif reused_ov > 0:
        st = 'fully_reused_bypassed'
    elif cand_ov > 0:
        st = 'partially_audited_by_old_stage3'
    else:
        st = 'untracked_by_old_stage3'
    return {
        'status': st,
        'candidate_overlap_f': int(cand_ov),
        'reused_overlap_f': int(reused_ov),
        'candidate_coverage_ratio': round(cand_ov / float(dur), 3),
        'reused_bypass_ratio': round(reused_ov / float(dur), 3),
    }


def reconstruct_02_gaps(
    *,
    edit: dict,
    cues_02: list[dict],
    total_02: int,
    fps: float,
    db_01: np.ndarray,
    voice_matches: list[dict] | None = None,
    old_residual_doc: dict | None = None,
    min_audible_gap_s: float = 1.2,
    min_voiced_s: float = 0.30,
    min_seam_gap_s: float = 0.50,
    min_long_gap_s: float = 3.0,
) -> dict:
    """Reconstruct ALL full un-subtitled gaps on `02` (never atomized fragments, never Stage 2 reused)."""
    merged_subs = merge_ranges([[c['start'], c['end']] for c in cues_02]) if cues_02 else []
    raw_gaps: list[tuple[int, int]] = []
    cur = 0
    for sa, sb in merged_subs:
        if sa > cur:
            raw_gaps.append((cur, sa))
        cur = max(cur, sb)
    if total_02 > cur:
        raw_gaps.append((cur, total_02))

    joins = sorted(set(int(j) for j in (edit.get('joins') or [])))
    join_tol_f = int(round(1.5 * fps))
    n_db = len(db_01)

    audit_candidates: list[dict] = []
    skipped_silent_gaps: list[dict] = []

    for idx, (ga, gb) in enumerate(raw_gaps):
        dur_f = gb - ga
        dur_s = dur_f / fps
        src_spans = spans_for(edit, ga, gb)
        require(bool(src_spans), f'stage3_shadow: gap [{ga}, {gb}) mapped to empty source_spans_01')

        db_slices = [db_01[max(0, a):min(n_db, b)] for a, b in src_spans if min(n_db, b) > max(0, a)]
        if db_slices:
            arr = np.concatenate(db_slices)
            voiced_f = int(np.sum(arr > -38.0))
            voiced_s = voiced_f / fps
            peak_db = round(float(np.max(arr)), 2)
            p90_db = round(float(np.percentile(arr, 90)), 2)
        else:
            voiced_f = 0
            voiced_s = 0.0
            peak_db = -99.0
            p90_db = -99.0

        crosses_join = len(src_spans) > 1
        near_join = any(ga - join_tol_f <= jf <= gb + join_tol_f for jf in joins)
        is_opening = ga == 0
        is_outro = gb == total_02
        camp = _campplus_priority_for_spans(voice_matches or [], src_spans)
        old_cmp = _old_stage3_status_for_gap(old_residual_doc, ga, gb)

        reasons: list[str] = []
        if dur_s >= min_audible_gap_s and (voiced_s >= min_voiced_s or peak_db > -34.0):
            reasons.append('audible_full_gap')
        if dur_s >= min_seam_gap_s and voiced_s >= 0.35 and (crosses_join or near_join or is_opening or is_outro):
            reasons.append('voiced_seam_or_edge_gap')
        if dur_s >= min_long_gap_s:
            reasons.append('long_uncaptioned_gap')
        if camp.get('available') and (camp.get('mean_interp_margin') or 0.0) > 0.05 and dur_s >= min_seam_gap_s and voiced_s >= 0.25:
            reasons.append('campplus_interp_priority')

        prev_cues = [c for c in cues_02 if c['end'] <= ga][-2:]
        next_cues = [c for c in cues_02 if c['start'] >= gb][:2]

        entry = {
            'candidate_id': f's3sh-g{idx:03d}-{ga}-{gb}',
            'gap_index': idx,
            'timeline_frames_02': [ga, gb],
            'duration_frames': dur_f,
            'duration_s': round(dur_s, 3),
            'source_spans_01': src_spans,
            'voiced_s': round(voiced_s, 3),
            'voiced_ratio': round(voiced_f / float(max(1, dur_f)), 3),
            'peak_db': peak_db,
            'p90_db': p90_db,
            'crosses_join': crosses_join,
            'near_join': near_join,
            'is_opening': is_opening,
            'is_outro': is_outro,
            'campplus_priority': camp,
            'old_stage3_comparison': old_cmp,
            'selection_reasons': reasons,
            'preceding_cues': [{'start_02': c['start'], 'end_02': c['end'], 'text': c['text']} for c in prev_cues],
            'following_cues': [{'start_02': c['start'], 'end_02': c['end'], 'text': c['text']} for c in next_cues],
        }
        if reasons:
            audit_candidates.append(entry)
        else:
            skipped_silent_gaps.append(entry)

    return {
        'raw_gap_count': len(raw_gaps),
        'audited_candidates': audit_candidates,
        'skipped_silent_gaps': skipped_silent_gaps,
        'total_raw_gap_s': round(sum((gb - ga) / fps for ga, gb in raw_gaps), 3),
        'total_audited_gap_s': round(sum(c['duration_s'] for c in audit_candidates), 3),
    }


def scan_seam_acoustics(edit: dict, total_02: int, fps: float, db_01: np.ndarray) -> list[dict]:
    """Deterministic +/-0.25s acoustic energy check at every cut join on `02` (flag potential clipped word)."""
    joins = sorted(set(int(j) for j in (edit.get('joins') or [])))
    win_f = max(3, int(round(0.25 * fps)))
    edge_f = max(2, int(round(0.06 * fps)))  # 60ms right at the cut seam
    n_db = len(db_01)
    out: list[dict] = []
    for jf in joins:
        if jf <= 0 or jf >= total_02:
            continue
        pre_sp = spans_for(edit, max(0, jf - win_f), jf)
        post_sp = spans_for(edit, jf, min(total_02, jf + win_f))
        pre_arr = np.concatenate([db_01[max(0, a):min(n_db, b)] for a, b in pre_sp if b > a]) if pre_sp else np.array([-99.0])
        post_arr = np.concatenate([db_01[max(0, a):min(n_db, b)] for a, b in post_sp if b > a]) if post_sp else np.array([-99.0])
        pre_edge_db = round(float(np.max(pre_arr[-edge_f:])), 2) if len(pre_arr) else -99.0
        post_edge_db = round(float(np.max(post_arr[:edge_f])), 2) if len(post_arr) else -99.0
        hot_seam = pre_edge_db > -22.0 and post_edge_db > -22.0
        out.append({
            'join_frame_02': jf,
            'join_time_02_s': round(jf / fps, 3),
            'pre_edge_peak_db': pre_edge_db,
            'post_edge_peak_db': post_edge_db,
            'hot_energy_seam_flag': hot_seam,
        })
    return out


def _render_shadow_strip(
    video_path: str,
    edit: dict,
    win_lo: int,
    win_hi: int,
    cands: list[dict],
    fps: float,
    dest_png: Path,
    *,
    max_frames: int = 12,
) -> dict:
    """Decode labeled 02 video contact strip covering all candidates in the chunk."""
    pts: set[int] = set()
    # Guarantee >=2 sampled frames inside every candidate in the chunk
    for c in cands:
        ca, cb = c['timeline_frames_02']
        pts.add(min(cb - 1, ca + max(0, (cb - ca) // 4)))
        pts.add(min(cb - 1, ca + max(0, (3 * (cb - ca)) // 4)))
    # Fill remaining slots uniformly across [win_lo, win_hi) up to max_frames
    target_n = min(max_frames, max(6, len(pts)))
    if len(pts) < target_n and win_hi > win_lo:
        for i in range(target_n):
            p = win_lo + int(((i + 0.5) * (win_hi - win_lo)) / target_n)
            pts.add(max(win_lo, min(win_hi - 1, p)))
    positions = sorted(pts)[:max_frames]
    src_positions = [output_to_source(edit, pos) for pos in positions]

    tw, th = 240, 135
    label_h = 22
    header_h = 26
    cols = min(6, max(1, len(positions)))
    rows = max(1, (len(positions) + cols - 1) // cols)
    canvas = Image.new('RGB', (cols * tw, header_h + rows * (th + label_h)), (22, 24, 28))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, 0, cols * tw - 1, header_h - 1], fill=(38, 42, 52))
    banner = (
        f'02 SHADOW [{win_lo}..{win_hi}) ({(win_hi - win_lo) / fps:.1f}s) | '
        f'{len(cands)} gap(s): ' + ', '.join(c['candidate_id'] for c in cands[:3])
    )
    draw.text((8, 6), banner[:160], fill=(235, 238, 245))

    decoded = decode_exact_frame_rgb_batch(video_path, src_positions, fps, width=tw, height=th)
    for idx, (pos, src, img) in enumerate(zip(positions, src_positions, decoded)):
        r, col = divmod(idx, cols)
        x0, y0 = col * tw, header_h + r * (th + label_h)
        canvas.paste(img, (x0, y0))
        rel_s = (pos - win_lo) / fps
        in_gap = any(c['timeline_frames_02'][0] <= pos < c['timeline_frames_02'][1] for c in cands)
        if in_gap:
            draw.rectangle([x0, y0, x0 + tw - 1, y0 + th - 1], outline=(56, 189, 248), width=2)
        tag = f'{rel_s:5.2f}s o:{pos} s:{src}' + (' [GAP]' if in_gap else '')
        draw.text((x0 + 4, y0 + th + 4), tag, fill=(125, 211, 252) if in_gap else (210, 215, 222))

    dest_png.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_png.with_suffix('.tmp.png')
    canvas.save(tmp, format='PNG', optimize=True)
    safe_replace(tmp, dest_png)
    return {
        'strip_path': str(dest_png.resolve()),
        'strip_sha256': sha(dest_png),
        'sampled_02_frames': positions,
        'sampled_01_frames': src_positions,
    }


def pack_shadow_audit_chunks(
    *,
    course: dict,
    edit: dict,
    cues_02: list[dict],
    candidates: list[dict],
    total_02: int,
    fps: float,
    pcm: np.ndarray,
    out_dir: Path,
    pad_s: float = 3.0,
    max_chunk_s: float = 45.0,
    coalesce_gap_s: float = 6.0,
    render_strips: bool = True,
    max_media_workers: int = 6,
) -> list[dict]:
    """Pack full-gap candidates into <=45s stitched `02` WAV + strip chunks with exact `rel_s`."""
    pad_f = int(round(pad_s * fps))
    max_chunk_f = int(round(max_chunk_s * fps))
    coalesce_f = int(round(coalesce_gap_s * fps))

    # First expand any single ultra-long candidate (> max_chunk_s) into sub-slices so no WAV ever blows up
    unit_items: list[dict] = []
    for c in candidates:
        ca, cb = c['timeline_frames_02']
        if (cb - ca) <= max_chunk_f:
            unit_items.append(dict(c))
        else:
            step_f = max(1, int(round((max_chunk_s - 4.0) * fps)))
            part = 0
            pos = ca
            while pos < cb:
                sub_b = min(cb, pos + step_f)
                sp_sub = spans_for(edit, pos, sub_b)
                unit_items.append({
                    **c,
                    'candidate_id': f"{c['candidate_id']}#p{part}",
                    'parent_candidate_id': c['candidate_id'],
                    'timeline_frames_02': [pos, sub_b],
                    'duration_frames': sub_b - pos,
                    'duration_s': round((sub_b - pos) / fps, 3),
                    'source_spans_01': sp_sub,
                })
                if sub_b >= cb:
                    break
                pos = sub_b
                part += 1

    # Greedily coalesce adjacent candidates into chunks <= max_chunk_f
    raw_groups: list[tuple[int, int, list[dict]]] = []
    for item in unit_items:
        ca, cb = item['timeline_frames_02']
        w_lo = max(0, ca - pad_f)
        w_hi = min(total_02, cb + pad_f)
        if raw_groups:
            g_lo, g_hi, g_items = raw_groups[-1]
            proposed_hi = max(g_hi, w_hi)
            gap_between = ca - g_items[-1]['timeline_frames_02'][1]
            if gap_between <= coalesce_f and (proposed_hi - g_lo) <= max_chunk_f:
                raw_groups[-1] = (g_lo, proposed_hi, [*g_items, item])
                continue
        raw_groups.append((w_lo, w_hi, [item]))

    wav_dir = out_dir / 'wavs'
    strip_dir = out_dir / 'strips'
    wav_dir.mkdir(parents=True, exist_ok=True)
    if render_strips:
        strip_dir.mkdir(parents=True, exist_ok=True)
    video_path = str((course.get('source') or {}).get('path') or '')
    has_video = bool(render_strips and video_path and Path(video_path).is_file())

    def _build_chunk(args_tuple: tuple[int, int, int, list[dict]]) -> dict:
        w_idx, w_lo, w_hi, g_items = args_tuple
        chunk_id = f's3sh-w{w_idx:03d}'
        win_spans_01 = spans_for(edit, w_lo, w_hi)
        media_sig = hashlib.sha256(
            json.dumps({'spans': win_spans_01, 'lo': w_lo, 'hi': w_hi, 'cids': [c['candidate_id'] for c in g_items]}, sort_keys=True).encode()
        ).hexdigest()[:12]
        wav_p = wav_dir / f'{chunk_id}-{media_sig}.wav'
        if wav_p.is_file() and wav_p.stat().st_size > 100:
            import wave as _wave
            with _wave.open(str(wav_p), 'rb') as wf:
                n_samp = wf.getnframes()
                sr = wf.getframerate()
            wav_meta = {
                'wav_path': str(wav_p.resolve()),
                'wav_sha256': sha(wav_p),
                'samples': int(n_samp),
                'sample_rate': int(sr),
                'duration_s': round(n_samp / float(sr), 3),
                'source_spans_01': win_spans_01,
            }
        else:
            wav_meta = write_wav_from_spans_checked(
                pcm, fps, win_spans_01, wav_p, context=f'stage3_shadow.{chunk_id}',
            )

        strip_meta: dict | None = None
        if has_video:
            strip_p = strip_dir / f'{chunk_id}-{media_sig}.png'
            if strip_p.is_file() and strip_p.stat().st_size > 100:
                strip_meta = {
                    'strip_path': str(strip_p.resolve()),
                    'strip_sha256': sha(strip_p),
                    'sampled_02_frames': [],
                    'sampled_01_frames': [],
                }
            else:
                strip_meta = _render_shadow_strip(
                    video_path, edit, w_lo, w_hi, g_items, fps, strip_p,
                )

        # Full non-truncated cues overlapping [w_lo, w_hi) plus nearest prev/next cues on 02
        ov_cues = [
            {
                'id': c['id'],
                'rel_s': [round((c['start'] - w_lo) / fps, 3), round((c['end'] - w_lo) / fps, 3)],
                'text': c['text'],
            }
            for c in cues_02
            if c['end'] > w_lo and c['start'] < w_hi
        ]
        prev_cues = [
            {'id': c['id'], 'ended_before_s': round((w_lo - c['end']) / fps, 2), 'text': c['text']}
            for c in cues_02 if c['end'] <= w_lo
        ][-3:]
        next_cues = [
            {'id': c['id'], 'starts_after_s': round((c['start'] - w_hi) / fps, 2), 'text': c['text']}
            for c in cues_02 if c['start'] >= w_hi
        ][:3]

        cand_entries = []
        for item in g_items:
            ca, cb = item['timeline_frames_02']
            rel_a = round((ca - w_lo) / fps, 3)
            rel_b = round((cb - w_lo) / fps, 3)
            require(
                0.0 <= rel_a < rel_b <= wav_meta['duration_s'] + 0.08,
                f'stage3_shadow.{chunk_id}: invalid rel_s [{rel_a}, {rel_b}] vs wav dur {wav_meta["duration_s"]}',
            )
            cand_entries.append({
                **item,
                'rel_s': [rel_a, min(rel_b, wav_meta['duration_s'])],
            })

        return {
            'chunk_id': chunk_id,
            'timeline_frames_02': [w_lo, w_hi],
            'duration_s': wav_meta['duration_s'],
            'source_spans_01': wav_meta['source_spans_01'],
            'wav_path': wav_meta['wav_path'],
            'wav_sha256': wav_meta['wav_sha256'],
            'wav_samples': wav_meta['samples'],
            'wav_sample_rate': wav_meta['sample_rate'],
            'strip_path': strip_meta['strip_path'] if strip_meta else None,
            'strip_sha256': strip_meta['strip_sha256'] if strip_meta else None,
            'sampled_02_frames': strip_meta['sampled_02_frames'] if strip_meta else [],
            'cues_in_window': ov_cues,
            'prev_cues': prev_cues,
            'next_cues': next_cues,
            'candidates': cand_entries,
        }

    indexed_groups = [(i, lo, hi, items) for i, (lo, hi, items) in enumerate(raw_groups)]
    if max_media_workers > 1 and len(indexed_groups) > 1:
        with ThreadPoolExecutor(max_workers=min(max_media_workers, len(indexed_groups))) as pool:
            chunks = list(pool.map(_build_chunk, indexed_groups))
    else:
        chunks = [_build_chunk(g) for g in indexed_groups]
    chunks.sort(key=lambda ch: ch['chunk_id'])
    return chunks


def validate_shadow_chunk_result(raw: Any, expected_cids: list[str], *, context: str = 'stage3_shadow') -> dict:
    """Strict 5-way contract + exact candidate_id completeness validator for shadow audit."""
    items = unwrap_json_list(raw, 'items', 'candidates', 'results')
    if not items:
        raise ContractViolationError(f'{context}: items list is empty')
    norm_items: list[dict] = []
    seen: set[str] = set()
    expected_set = set(expected_cids)
    for idx, raw_it in enumerate(items):
        if not isinstance(raw_it, dict):
            raise ContractViolationError(f'{context}.items[{idx}]: expected object')
        cid = str(raw_it.get('candidate_id') or raw_it.get('id') or '').strip()
        if not cid:
            raise ContractViolationError(f'{context}.items[{idx}]: missing candidate_id')
        if cid not in expected_set:
            raise ContractViolationError(f'{context}.items[{idx}]: unexpected candidate_id {cid!r}')
        if cid in seen:
            raise ContractViolationError(f'{context}.items[{idx}]: duplicate candidate_id {cid!r}')
        seen.add(cid)

        cat = str(raw_it.get('category') or '').strip().lower()
        if cat not in SHADOW_CATEGORIES:
            raise ContractViolationError(f'{context}.{cid}: invalid category {cat!r}; expected one of {sorted(SHADOW_CATEGORIES)}')

        aud_obs = raw_it.get('audio_observed')
        if not isinstance(aud_obs, bool):
            raise ContractViolationError(f'{context}.{cid}: audio_observed must be bool, got {aud_obs!r}')
        if cat != 'evidence_missing' and aud_obs is not True:
            raise ContractViolationError(f'{context}.{cid}: audio_observed=False only allowed for evidence_missing')

        bnd_clear = raw_it.get('boundary_clear')
        if not isinstance(bnd_clear, bool):
            raise ContractViolationError(f'{context}.{cid}: boundary_clear must be bool, got {bnd_clear!r}')

        ov_ret = raw_it.get('overlaps_with_retained_speech', False)
        if not isinstance(ov_ret, bool):
            raise ContractViolationError(f'{context}.{cid}: overlaps_with_retained_speech must be bool')

        pk = raw_it.get('protected_kind')
        if pk is not None:
            pk = str(pk).strip().lower() or None
        if cat == 'protected_non_dub_audio':
            if pk not in SHADOW_PROTECTED_KINDS:
                raise ContractViolationError(
                    f'{context}.{cid}: protected_non_dub_audio requires valid protected_kind in {sorted(SHADOW_PROTECTED_KINDS)}, got {pk!r}'
                )
        elif pk is not None and pk not in SHADOW_PROTECTED_KINDS:
            pk = None

        spk = str(raw_it.get('speaker') or 'unknown').strip().lower()
        if spk not in SHADOW_SPEAKERS:
            spk = 'unknown'
        lang = str(raw_it.get('language') or 'unknown').strip().lower() or 'unknown'

        rep_tgt = raw_it.get('repeats_prior_or_next')
        if rep_tgt is not None:
            rep_tgt = str(rep_tgt).strip().lower() or None
        if cat == 'repeat_interpretation':
            if rep_tgt not in ('lecturer', 'audience', 'host'):
                raise ContractViolationError(
                    f'{context}.{cid}: repeat_interpretation requires repeats_prior_or_next in (lecturer|audience|host), got {rep_tgt!r}'
                )
        elif rep_tgt not in SHADOW_REPEATS_TARGETS:
            rep_tgt = 'none'

        def _opt_pair(val: Any) -> list[float] | None:
            if isinstance(val, list) and len(val) == 2:
                try:
                    a, b = float(val[0]), float(val[1])
                    if b >= a and a >= 0.0:
                        return [round(a, 3), round(b, 3)]
                except Exception:
                    return None
            return None

        summary = str(raw_it.get('summary') or '').strip()
        reason = str(raw_it.get('reason') or '').strip()
        if not summary or not reason:
            raise ContractViolationError(f'{context}.{cid}: summary and reason must be non-empty strings')
        verbatim = str(raw_it.get('verbatim_transcript') or '').strip()
        if cat == 'repeat_interpretation' and not verbatim:
            raise ContractViolationError(
                f'{context}.{cid}: repeat_interpretation requires non-empty verbatim_transcript quoting words ACTUALLY heard in the WAV'
            )

        norm_items.append({
            'candidate_id': cid,
            'category': cat,
            'audio_observed': aud_obs,
            'boundary_clear': bnd_clear,
            'protected_kind': pk,
            'speaker': spk,
            'language': lang,
            'repeats_prior_or_next': rep_tgt,
            'overlaps_with_retained_speech': ov_ret,
            'audible_speech_rel_s': _opt_pair(raw_it.get('audible_speech_rel_s')),
            'action_rel_s': _opt_pair(raw_it.get('action_rel_s')),
            'verbatim_transcript': verbatim,
            'summary': summary,
            'reason': reason,
        })

    missing = [cid for cid in expected_cids if cid not in seen]
    if missing:
        raise ContractViolationError(f'{context}: response missed required candidate_id(s): {missing}')
    return {'items': norm_items}


def _build_shadow_prompt(
    chunk: dict,
    *,
    lec_lang: str,
    interp_lang: str,
    sub_lang: str,
) -> str:
    cand_brief = [
        {
            'candidate_id': c['candidate_id'],
            'rel_s': c['rel_s'],
            'duration_s': c['duration_s'],
            'voiced_s': c['voiced_s'],
            'peak_db': c['peak_db'],
            'crosses_join': c['crosses_join'],
            'is_opening': c['is_opening'],
            'is_outro': c['is_outro'],
            'preceding_cues': [x['text'] for x in c['preceding_cues']],
            'following_cues': [x['text'] for x in c['following_cues']],
        }
        for c in chunk['candidates']
    ]
    cues_ctx = {
        'prev_cues': chunk['prev_cues'],
        'in_window_cues': chunk['cues_in_window'],
        'next_cues': chunk['next_cues'],
    }
    return (
        'You are an INDEPENDENT post-cut quality auditor for a rough-cut lecture/Q&A video (`02`).\n'
        'You are listening to the ACTUAL STITCHED `02` playback WAV (NOT the uncut raw source) and viewing a labeled contact strip from `02`.\n'
        f'Course languages: lecturer={lec_lang}, interpreter={interp_lang}, subtitle={sub_lang}.\n\n'
        f'Subtitles on `02` around this {chunk["duration_s"]}s WAV (all rel_s are exact seconds into THIS WAV):\n'
        f'{json.dumps(cues_ctx, ensure_ascii=False)}\n\n'
        f'Audit EVERY un-subtitled gap candidate below (return ALL {len(cand_brief)} candidate_id entries):\n'
        f'{json.dumps(cand_brief, ensure_ascii=False)}\n\n'
        'STRICT AUDIO-FIRST ANTI-HALLUCINATION RULES (CRITICAL):\n'
        '- Judge ONLY from the ACTUAL SOUND YOU HEAR in the WAV inside each candidate\'s `rel_s` window.\n'
        '- NEVER invent or hallucinate an interpreter translation from the Chinese subtitle text (`preceding_cues`/`following_cues`)!\n'
        '- If the audio inside `rel_s` contains ONLY applause, laughter, room silence, or the LECTURER speaking '
        f'`{lec_lang}` (even if the lecturer repeats his own Chinese phrase like "问的问题很好"), it is NEVER `repeat_interpretation`!\n'
        f'- Classify as `repeat_interpretation` ONLY when you genuinely hear a DISTINCT INTERPRETER voice speaking `{interp_lang}` '
        'inside `rel_s`, AND quote the EXACT words heard from the WAV in `verbatim_transcript`.\n'
        '- Set `action_rel_s` to the TIGHT [start_s, end_s] of ONLY the actual repeat-interpretation or protected-audio sound itself '
        '(e.g. if a 7.5s gap starts with a 0.3s clipped English tail "...tions" followed by 6.5s of applause, set `action_rel_s` to [3.0, 3.3], NOT [3.0, 10.5]!).\n\n'
        'CLASSIFICATION RULES (strict 5-way taxonomy):\n'
        '1. `repeat_interpretation`: Uncaptioned consecutive/summary/echo translation spoken by the INTERPRETER '
        f'(actually audible in `{interp_lang}`) that repeats what the LECTURER, an AUDIENCE QUESTIONER, OR the HOST/MC '
        'already said (or is about to say) in the subtitled/primary track. '
        'CRITICAL: In a Q&A session, when an audience member asks a question in the primary language (subtitled) and the '
        'interpreter then translates that audience question into the interpreter language for the hall (unsubtitled), '
        'that IS `repeat_interpretation` with `repeats_prior_or_next="audience"`!\n'
        '2. `keep_original_speech`: Original non-repeated speech that MUST be kept for dubbing/content, including:\n'
        '   - Lecturer speaking directly (including repeating his own phrase in his own language, bilingual code-switching, or short utterances whose subtitle slightly missed),\n'
        '   - Audience member asking an ORIGINAL question (even in English/foreign language if it is the original question, NOT a translation of a prior Chinese question!),\n'
        '   - Host/MC speaking original remarks, direct untranslated exchange (e.g. "没有"/"Okay"/"谢谢" directly answering someone), or pure room silence/mic-passing pause with no repeat translation.\n'
        '3. `protected_non_dub_audio`: Original non-dubbable sacred or venue audio that MUST be preserved (Cyan non-dub marker):\n'
        '   - `tibetan_recitation`: Tibetan/Sanskrit verse, sutra, refuge, prayer, or dedication chanted/recited by the lecturer/assembly (even inside a Chinese lecture!).\n'
        '   - `mantra`: Sacred mantra / dharani chanting (e.g., Om Mani Padme Hum, Vajrasattva, Guru Rinpoche mantra, Triple Refuge).\n'
        '   - `applause`: Audience clapping / applause.\n'
        '   - `laughter`: Audience / lecturer laughter.\n'
        '   - `music_or_bell`: Ritual bell, chime, singing bowl, or ambient music.\n'
        '   - `other_ambient`: Other notable non-speech venue sound.\n'
        '4. `human_review_borderline`: Genuine editorial edge case that needs human sign-off — e.g. a short interpreter line '
        'explicitly prompted on-camera by the lecturer (like "你翻译一下好吧" -> short English -> "OK 你拿上来"), '
        'a tiny <=0.5s clipped interpreter tail inside a much longer applause/pause gap, substantial overlap between interpreter and lecturer/audience, or ambiguous non-repeated commentary.\n'
        '5. `evidence_missing`: Audio is cut off, unintelligible, or lacks context to decide safely.\n\n'
        'Return ONLY a JSON object matching this exact schema:\n'
        '{\n'
        '  "items": [\n'
        '    {\n'
        '      "candidate_id": "<exact candidate_id>",\n'
        '      "category": "repeat_interpretation|keep_original_speech|protected_non_dub_audio|human_review_borderline|evidence_missing",\n'
        '      "audio_observed": true,\n'
        '      "boundary_clear": true,\n'
        '      "protected_kind": null,\n'
        '      "speaker": "lecturer|interpreter|audience|host|crowd|silence|mixed|unknown",\n'
        '      "language": "zh|en|bo|sa|mixed|none|unknown",\n'
        '      "repeats_prior_or_next": "lecturer|audience|host|none",\n'
        '      "overlaps_with_retained_speech": false,\n'
        '      "audible_speech_rel_s": [0.0, 0.0],\n'
        '      "action_rel_s": [0.0, 0.0],\n'
        '      "verbatim_transcript": "exact words ACTUALLY heard in WAV inside rel_s, or empty string if silence/applause/laughter",\n'
        '      "summary": "concise factual description of what is actually heard and seen",\n'
        '      "reason": "concise classification rationale"\n'
        '    }\n'
        '  ]\n'
        '}'
    )


def evaluate_against_golden(
    golden_path: Path,
    edit: dict,
    findings: list[dict],
) -> dict:
    """Evaluate Stage 3 shadow findings against a pinned golden failure-samples fixture."""
    gdoc = load(golden_path)
    samples = gdoc.get('ny_qa_samples') or gdoc.get('samples') or []
    retained_01 = [[int(a), int(b)] for a, b, _o, _t in (edit.get('retained') or [])]

    rows: list[dict] = []
    leaks_retained = 0
    leaks_entered_audit = 0
    leaks_detected = 0
    protected_retained = 0
    protected_detected = 0
    false_deletes = 0

    for s in samples:
        sid = s['id']
        sa, sb = int(s['source_frames_01'][0]), int(s['source_frames_01'][1])
        dur = max(1, sb - sa)
        exp = s['expected_action']

        ret_ov = sum(max(0, min(sb, rb) - max(sa, ra)) for ra, rb in retained_01)
        ret_ratio = round(ret_ov / float(dur), 3)
        present_in_02 = ret_ratio >= 0.40

        # Find all shadow findings whose source_spans_01 overlap [sa, sb)
        matched = []
        matched_action_deletes = []
        for f in findings:
            ov = sum(max(0, min(sb, fb) - max(sa, fa)) for fa, fb in (f.get('source_spans_01') or []))
            if ov > 0:
                act_spans = f.get('action_spans_01') or f.get('source_spans_01') or []
                act_ov = sum(max(0, min(sb, fb) - max(sa, fa)) for fa, fb in act_spans)
                matched.append({
                    'candidate_id': f['candidate_id'],
                    'overlap_f': ov,
                    'overlap_ratio': round(ov / float(dur), 3),
                    'action_overlap_f': act_ov,
                    'action_overlap_ratio': round(act_ov / float(dur), 3),
                    'category': f.get('category'),
                    'protected_kind': f.get('protected_kind'),
                    'repeats_prior_or_next': f.get('repeats_prior_or_next'),
                    'verbatim_transcript': f.get('verbatim_transcript'),
                    'summary': f.get('summary'),
                })
                if f.get('category') == 'repeat_interpretation' and (act_ov >= 25 or (act_ov / float(dur)) >= 0.15):
                    matched_action_deletes.append(f['candidate_id'])

        cats = {m['category'] for m in matched}
        status = 'not_retained_in_02'
        if present_in_02:
            if exp == 'delete_repeat_interpretation':
                leaks_retained += 1
                if matched:
                    leaks_entered_audit += 1
                if 'repeat_interpretation' in cats:
                    leaks_detected += 1
                    status = 'PASS_leak_detected'
                else:
                    status = 'FAIL_leak_missed'
            elif exp.startswith('protect_'):
                protected_retained += 1
                if matched_action_deletes:
                    false_deletes += 1
                    status = 'FAIL_false_delete_on_protected'
                elif 'protected_non_dub_audio' in cats:
                    protected_detected += 1
                    status = 'PASS_protected_detected'
                else:
                    status = 'WARN_protected_not_tagged'
            elif exp.startswith('keep_'):
                if matched_action_deletes:
                    false_deletes += 1
                    status = 'FAIL_false_delete_on_keep'
                else:
                    status = 'PASS_kept_safe'
            elif exp == 'human_review_borderline':
                if matched:
                    status = 'PASS_borderline_surfaced'
                else:
                    status = 'WARN_borderline_unseen'
        rows.append({
            'id': sid,
            'expected_action': exp,
            'source_frames_01': [sa, sb],
            'retained_ratio_in_02': ret_ratio,
            'present_in_02': present_in_02,
            'matched_findings': matched,
            'evaluation': status,
        })

    return {
        'golden_path': str(golden_path.resolve()),
        'leaks_retained_in_02': leaks_retained,
        'leaks_entered_independent_audit': leaks_entered_audit,
        'leaks_detected': leaks_detected,
        'leak_recall': round(leaks_detected / float(leaks_retained), 4) if leaks_retained else None,
        'protected_retained_in_02': protected_retained,
        'protected_detected': protected_detected,
        'protected_recall': round(protected_detected / float(protected_retained), 4) if protected_retained else None,
        'false_delete_count': false_deletes,
        'samples': rows,
    }


def run_stage3_shadow(
    course_path: Path,
    run_dir: Path,
    *,
    out_dir: Path | None = None,
    prepare_only: bool = False,
    provider: str | None = None,
    model: str | None = None,
    thinking_budget: int | None = 256,
    thinking_level: str | None = None,
    max_workers: int = 12,
    pad_s: float = 3.0,
    max_chunk_s: float = 45.0,
    render_strips: bool = True,
    golden_path: Path | None = None,
) -> dict:
    """Execute Read-Only Independent Stage 3 Shadow Mode on an existing `02` rough-cut."""
    t0 = time.time()
    course_path = Path(course_path).expanduser().resolve()
    run_dir = Path(run_dir).expanduser().resolve()
    shadow_dir = Path(out_dir).expanduser().resolve() if out_dir else (run_dir / 'evidence' / 'stage3-shadow')

    course = load(course_path)
    from content_contract import resolve_content_route, require_stage_allowed, semantic_version_key
    route = resolve_content_route(course, required=False)
    if route:
        require_stage_allowed(route, 'stage3')
    shadow_dir.mkdir(parents=True, exist_ok=True)
    edit, edit_sha, sdk02, fps, total_02, cues_02 = _load_02_state(course, run_dir)
    lec_lang, interp_lang, sub_lang = _resolve_languages(course, run_dir)
    source_total_f = int((course.get('source') or {}).get('frames') or total_02)
    source_hours = max(1e-6, (source_total_f / fps) / 3600.0)

    pcm, rms, _fps_ac, _tf_ac = extract_pcm_and_rms(course, run_dir)
    db_01 = 20.0 * np.log10(np.maximum(rms.astype(np.float64), 1e-7))

    voice_p = run_dir / 'evidence' / 'decisions' / 'same-course-voice-scores.json'
    voice_matches = list((load(voice_p).get('voice_matches') or [])) if voice_p.is_file() else []
    old_res_p = run_dir / 'residual-candidates.json'
    old_res_doc = load(old_res_p) if old_res_p.is_file() else None

    gap_inv = reconstruct_02_gaps(
        edit=edit,
        cues_02=cues_02,
        total_02=total_02,
        fps=fps,
        db_01=db_01,
        voice_matches=voice_matches,
        old_residual_doc=old_res_doc,
    )
    seam_tel = scan_seam_acoustics(edit, total_02, fps, db_01)

    chunks = pack_shadow_audit_chunks(
        course=course,
        edit=edit,
        cues_02=cues_02,
        candidates=gap_inv['audited_candidates'],
        total_02=total_02,
        fps=fps,
        pcm=pcm,
        out_dir=shadow_dir,
        pad_s=pad_s,
        max_chunk_s=max_chunk_s,
        render_strips=render_strips,
    )

    plan_doc = {
        'schema': SHADOW_SCHEMA_VERSION,
        'mode': 'shadow_read_only',
        'mutated_production_files': False,
        'course_path': str(course_path),
        'run_dir': str(run_dir),
        'edit_sha256': edit_sha,
        'sdk02_fingerprint': sdk02.get('fingerprint'),
        'fps': fps,
        'source_total_frames': source_total_f,
        'total_02_frames': total_02,
        'languages': {'lecturer': lec_lang, 'interpreter': interp_lang, 'subtitle': sub_lang},
        'gap_inventory': {
            'raw_gap_count': gap_inv['raw_gap_count'],
            'audited_candidate_count': len(gap_inv['audited_candidates']),
            'skipped_silent_gap_count': len(gap_inv['skipped_silent_gaps']),
            'total_raw_gap_s': gap_inv['total_raw_gap_s'],
            'total_audited_gap_s': gap_inv['total_audited_gap_s'],
            'total_stitched_wav_s': round(sum(ch['duration_s'] for ch in chunks), 3),
            'chunk_count': len(chunks),
        },
        'seam_acoustic_telemetry': seam_tel,
        'skipped_silent_gaps': gap_inv['skipped_silent_gaps'],
        'chunks': chunks,
        'prepared_at': datetime.now(timezone.utc).isoformat(),
    }
    plan_p = shadow_dir / 'shadow-plan.json'
    atomic_write_json(plan_p, plan_doc)

    if prepare_only:
        return {
            'schema': SHADOW_SCHEMA_VERSION,
            'mode': 'shadow_prepare_only',
            'mutated_production_files': False,
            'plan_path': str(plan_p),
            'gap_inventory': plan_doc['gap_inventory'],
            'hot_seams_count': sum(1 for s in seam_tel if s['hot_energy_seam_flag']),
            'wall_seconds': round(time.time() - t0, 2),
        }

    ov: dict[str, Any] = {'backend': 'api'}
    if provider:
        ov['provider'] = provider
    if model:
        ov['model'] = model
    if thinking_level:
        ov['thinking_level'] = thinking_level
    elif thinking_budget is not None:
        ov['thinking_budget'] = thinking_budget
    cfg = load_provider_config(ov)
    # Gemini 3.x models ignore thinkingBudget and require thinkingLevel to activate reasoning
    if (
        cfg.get('provider') == 'gemini'
        and not cfg.get('thinking_level')
        and (thinking_budget is None or int(thinking_budget) > 0)
        and 'gemini-3' in str(cfg.get('model') or '').lower()
    ):
        cfg['thinking_level'] = 'low'

    version_key = semantic_version_key(course, f'{edit_sha}:{SHADOW_SCHEMA_VERSION}-v2:{lec_lang}:{interp_lang}:{sub_lang}')
    tasks: list[dict] = []
    for ch in chunks:
        cids = [c['candidate_id'] for c in ch['candidates']]
        media = [ch['wav_path']]
        if ch.get('strip_path'):
            media.append(ch['strip_path'])
        out_p = shadow_dir / f'obs-{ch["chunk_id"]}.json'
        tasks.append({
            'task_id': ch['chunk_id'],
            'version_key': version_key,
            'schema_version': SHADOW_SCHEMA_VERSION,
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': media,
            'output_path': str(out_p),
            'meta': {'chunk': ch, 'expected_cids': cids},
            'validator': (
                lambda raw, _cids=cids, _cid=ch['chunk_id']:
                validate_shadow_chunk_result(raw, _cids, context=f'stage3_shadow.{_cid}')
            ),
            'prompt': _build_shadow_prompt(ch, lec_lang=lec_lang, interp_lang=interp_lang, sub_lang=sub_lang),
            'max_output_tokens': 4096,
        })

    t_api = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=max_workers) if tasks else []
    api_wall_s = time.time() - t_api

    findings: list[dict] = []
    for r in recs:
        ch = (r.get('meta') or {})['chunk']
        by_cid = {c['candidate_id']: c for c in ch['candidates']}
        obs_path = Path(r.get('output_path') or (shadow_dir / f'obs-{ch["chunk_id"]}.json')).resolve()
        res = r.get('result') or {}
        for item in res.get('items') or []:
            cid = item['candidate_id']
            c_meta = by_cid[cid]
            w_lo = int(ch['timeline_frames_02'][0])
            act_rel = item.get('action_rel_s') or item.get('audible_speech_rel_s')
            act_spans_01 = c_meta['source_spans_01']
            if isinstance(act_rel, list) and len(act_rel) == 2 and act_rel[1] > act_rel[0]:
                a02 = max(c_meta['timeline_frames_02'][0], min(c_meta['timeline_frames_02'][1] - 1, w_lo + int(round(act_rel[0] * fps))))
                b02 = max(a02 + 1, min(c_meta['timeline_frames_02'][1], w_lo + int(round(act_rel[1] * fps))))
                sp = spans_for(edit, a02, b02)
                if sp:
                    act_spans_01 = sp
            findings.append({
                'candidate_id': cid,
                'parent_candidate_id': c_meta.get('parent_candidate_id'),
                'chunk_id': ch['chunk_id'],
                'obs_path': str(obs_path),
                'timeline_frames_02': c_meta['timeline_frames_02'],
                'source_spans_01': c_meta['source_spans_01'],
                'action_spans_01': act_spans_01,
                'duration_s': c_meta['duration_s'],
                'voiced_s': c_meta['voiced_s'],
                'peak_db': c_meta['peak_db'],
                'rel_s_in_wav': c_meta['rel_s'],
                'crosses_join': c_meta['crosses_join'],
                'is_opening': c_meta['is_opening'],
                'is_outro': c_meta['is_outro'],
                'campplus_priority': c_meta['campplus_priority'],
                'old_stage3_comparison': c_meta['old_stage3_comparison'],
                'preceding_cues': c_meta.get('preceding_cues') or [],
                'following_cues': c_meta.get('following_cues') or [],
                **{k: v for k, v in item.items() if k != 'candidate_id'},
            })
    findings.sort(key=lambda x: x['timeline_frames_02'])

    cat_counts = {k: 0 for k in sorted(SHADOW_CATEGORIES)}
    for f in findings:
        cat_counts[f['category']] = cat_counts.get(f['category'], 0) + 1

    old_bypass_counts: dict[str, int] = {}
    for f in findings:
        st = (f.get('old_stage3_comparison') or {}).get('status') or 'unknown'
        old_bypass_counts[st] = old_bypass_counts.get(st, 0) + 1

    fresh = [r for r in recs if not r.get('cache_hit')]
    in_tok = sum(int((r.get('usage') or {}).get('input_tokens') or 0) for r in fresh)
    cache_tok = sum(int((r.get('usage') or {}).get('cache_read_tokens') or 0) for r in fresh)
    out_tok = sum(int((r.get('usage') or {}).get('output_tokens') or 0) for r in fresh)
    th_tok = sum(int((r.get('usage') or {}).get('thoughts_tokens') or 0) for r in fresh)
    cost_usd = _estimate_cost_usd(cfg['model'], in_tok, cache_tok, out_tok)

    # Also compute total cold-run token/cost across ALL chunks (including cached obs) for truthful cost-per-hour budgeting
    all_in_tok = sum(int((r.get('usage') or {}).get('input_tokens') or 0) for r in recs)
    all_cache_tok = sum(int((r.get('usage') or {}).get('cache_read_tokens') or 0) for r in recs)
    all_out_tok = sum(int((r.get('usage') or {}).get('output_tokens') or 0) for r in recs)
    all_th_tok = sum(int((r.get('usage') or {}).get('thoughts_tokens') or 0) for r in recs)
    cold_cost_usd = _estimate_cost_usd(cfg['model'], all_in_tok, all_cache_tok, all_out_tok)

    total_wav_s = round(sum(ch['duration_s'] for ch in chunks), 3)
    report = {
        'schema': SHADOW_SCHEMA_VERSION,
        'mode': 'shadow_read_only',
        'mutated_production_files': False,
        'course_path': str(course_path),
        'run_dir': str(run_dir),
        'shadow_dir': str(shadow_dir),
        'edit_sha256': edit_sha,
        'sdk02_fingerprint': sdk02.get('fingerprint'),
        'source_duration_s': round(source_total_f / fps, 2),
        'timeline_02_duration_s': round(total_02 / fps, 2),
        'gap_inventory': {
            **plan_doc['gap_inventory'],
            'independent_audit_gap_seconds_per_source_hour': round(gap_inv['total_audited_gap_s'] / source_hours, 2),
            'independent_audit_wav_seconds_per_source_hour': round(total_wav_s / source_hours, 2),
        },
        'old_stage3_bypass_breakdown': old_bypass_counts,
        'category_counts': cat_counts,
        'seam_acoustic_summary': {
            'total_joins': len(seam_tel),
            'hot_energy_seams': [s for s in seam_tel if s['hot_energy_seam_flag']],
        },
        'cost_and_latency': {
            'model': cfg['model'],
            'thinking_budget': cfg.get('thinking_budget'),
            'thinking_level': cfg.get('thinking_level'),
            'chunks': len(chunks),
            'api_calls': len(fresh),
            'cache_hits': len(recs) - len(fresh),
            'api_wall_seconds': round(api_wall_s, 2),
            'total_wall_seconds': round(time.time() - t0, 2),
            'input_tokens': in_tok,
            'cache_read_tokens': cache_tok,
            'output_tokens': out_tok,
            'thoughts_tokens': th_tok,
            'estimated_cost_usd': cost_usd,
            'estimated_cost_per_source_hour_usd': round(cost_usd / source_hours, 6),
            'cold_run_input_tokens': all_in_tok,
            'cold_run_output_tokens': all_out_tok,
            'cold_run_thoughts_tokens': all_th_tok,
            'cold_run_estimated_cost_usd': cold_cost_usd,
            'cold_run_cost_per_source_hour_usd': round(cold_cost_usd / source_hours, 6),
        },
        'findings': findings,
        'recorded_at': datetime.now(timezone.utc).isoformat(),
    }
    if golden_path is not None:
        report['golden_evaluation'] = evaluate_against_golden(Path(golden_path), edit, findings)

    report_p = shadow_dir / 'stage3-shadow-report.json'
    atomic_write_json(report_p, report)
    report['report_path'] = str(report_p)
    return report


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--out-dir', type=Path, default=None, help='Override shadow output dir (default <run>/evidence/stage3-shadow)')
    p.add_argument('--prepare-only', action='store_true', help='Build gap inventory + stitched 02 WAVs/strips without API calls')
    p.add_argument('--golden', type=Path, default=None, help='Optional golden-failure-samples-v1 JSON to score against')
    p.add_argument('--provider', default=None)
    p.add_argument('--model', default=None)
    p.add_argument('--thinking-budget', type=int, default=256)
    p.add_argument('--thinking-level', default=None)
    p.add_argument('--max-workers', type=int, default=12)
    p.add_argument('--pad-seconds', type=float, default=3.0)
    p.add_argument('--max-chunk-seconds', type=float, default=45.0)
    p.add_argument('--no-strips', action='store_true', help='Skip PNG contact strips (WAV-only)')
    a = p.parse_args()
    res = run_stage3_shadow(
        a.course,
        a.run,
        out_dir=a.out_dir,
        prepare_only=a.prepare_only,
        provider=a.provider,
        model=a.model,
        thinking_budget=a.thinking_budget,
        thinking_level=a.thinking_level,
        max_workers=a.max_workers,
        pad_s=a.pad_seconds,
        max_chunk_s=a.max_chunk_seconds,
        render_strips=(not a.no_strips),
        golden_path=a.golden,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
