#!/usr/bin/env python3
"""Deterministic acoustic + phonetic + voiceprint + multimodal boundary adjudication engine.

100% general RC16 rules, zero hardcoded course frames:
  - `plan-perception`: slices local WAVs (direct from source-mix.npy) + compact visual strips for visual review +
    rich acoustic context (RMS valleys, 20ms Omni CTC bursts, CAM++ voice scores, SRT cues, shot cuts)
    for either `subscription` parallel Flash workers or `api` REST workers.
  - `adjudicate`: fuses verified multimodal observations with 20ms Omni CTC, per-frame RMS silence
    valleys, CAM++ anti-truncation guard, and anti-flash <1s shot-cut pull-back -> `approved-boundaries.json`.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import wave

import numpy as np
from PIL import Image, ImageDraw

from course_plan import check_source, frame_cues, load, merge_ranges, overlaps, require, sha
from frame_rates import frame_sample_boundary
from evidence_integrity import (
    AcousticEdge,
    FrameDecodeError,
    ObservationIntegrityError,
    PIPELINE_REMEDIATION_STATUS,
    VERIFIED_CONTENT_KINDS,
    decode_exact_frame_rgb,
    decode_exact_frame_rgb_batch,
    detect_segment_conflicts,
    find_first_voiced_edge,
    find_last_voiced_edge,
    measured_energy_spans,
    resolve_packaging_expected_media,
    verify_observation_media,
    walk_back_onset_edge,
)
from interpretation_review import caption_gaps
from local_acoustics import extract_pcm_and_rms
from obs_contracts import (
    ContractViolationError,
    PENDING_REVIEW_REGISTRY,
    atomic_write_json,
    local_join_obs_filename,
    parse_perception_plan,
    parse_fps_fraction,
    require_explicit_bool,
    resolve_local_join_obs_path,
    resolve_merged_local_joins,
    validate_local_join_obs,
    validate_mid_packaging_obs,
    validate_pending_review_item,
    window_media_hashes,
)
from resolve_revision import remaining
from short_shots import from_retained, source_spans, trim_kind, visible_runs
import ffmpeg_env
import observability as obs


PROTECTED_CONTENT_TYPES = frozenset({
    'laughter', 'applause', 'interaction', 'archival_playback', 'overlap_interpretation',
    'tibetan_recitation', 'tibetan_in_chinese_lecture', 'mantra',
})
TIBETAN_MANTRA_CONTENT_TYPES = frozenset({
    'tibetan_recitation', 'tibetan_in_chinese_lecture', 'mantra',
})
_MANTRA_RE = re.compile(r'mantra|咒|心咒|念咒|真言|嗡玛呢|om\s+mani', re.I)
_TIBETAN_RECIT_RE = re.compile(r'tibetan|chant|recit|sutra|念诵|念经|偈|颂|藏文|藏语|经文', re.I)
_LANG_SWITCH_CUE_RE = re.compile(
    r'用藏语|用藏文|藏语.{0,4}(?:回答|讲|说)|藏文.{0,4}(?:回答|讲|说)'
    r'|用汉语.{0,4}(?:回答|讲)|用中文.{0,4}(?:回答|讲)|用英语.{0,4}(?:回答|讲)'
)


from editorial_rules import (
    classify_protected_audio_kind as _er_classify_protected_audio,
    is_explicit_captioned_mantra as _er_is_explicit_captioned_mantra,
    resolve_course_languages as _er_resolve_course_languages,
)


def detect_protected_tibetan_and_mantra_events(
    raw_segments: list[dict],
    cues: list[dict],
    fps: float,
    *,
    min_duration_s: float = 0.8,
    lecturer_lang: str = '',
) -> list[dict]:
    """Detect protected Tibetan recitation / mantra spans (safe on both Chinese & Tibetan lectures).

    Uses editorial_rules single source of truth:
      - In Tibetan-primary lectures (`lecturer_lang == 'bo'`), plain spoken Tibetan NEVER triggers
        a false-positive flood; explicit chanting/recitation/mantra evidence is required.
      - Explicitly tagged captioned mantras (`is_explicit_captioned_mantra`) keep protection instead
        of being wiped by `remaining(..., cue_spans)`.
    """
    min_frames = max(1, int(round(min_duration_s * fps)))
    cue_spans = [[int(c['start']), int(c['end'])] for c in cues]
    lec_code = str(lecturer_lang or '').strip().lower()
    found: list[dict] = []
    for seg in raw_segments:
        sa, sb = int(seg['start']), int(seg['end'])
        if sb - sa < min_frames:
            continue
        ct = str(seg.get('content_type') or '')
        # Playback is protected as playback, not inferred to be live recitation
        # merely because its soundtrack or summary contains Tibetan/mantras.
        if ct == 'archival_playback':
            continue
        spk = str(seg.get('speaker') or '')
        lang = str(seg.get('language') or '').lower()
        summary = str(seg.get('summary') or '')
        explicit = ct in TIBETAN_MANTRA_CONTENT_TYPES
        if seg.get('repeat_interpretation') and not explicit:
            continue
        er_kind = _er_classify_protected_audio(
            raw_kind=ct,
            content_type=ct,
            summary=summary,
            language=lang,
            lecturer_lang=lec_code or 'zh',
        )
        if er_kind not in ('mantra', 'tibetan_recitation') and not explicit:
            continue
        if not explicit and spk not in ('lecturer', 'crowd', 'mixed', 'other', ''):
            continue
        is_mantra = (er_kind == 'mantra') or (ct == 'mantra')
        keep_captioned = explicit or _er_is_explicit_captioned_mantra(seg)
        uncap_spans = [
            [ua, ub] for ua, ub in remaining(sa, sb, cue_spans)
            if (ub - ua) >= min_frames
        ]
        target_spans = uncap_spans if uncap_spans else ([[sa, sb]] if keep_captioned else [])
        if not target_spans:
            continue
        kind = 'mantra' if is_mantra else 'tibetan_recitation'
        protected_audio_kind = 'mantra' if is_mantra else 'tibetan-in-chinese-lecture'
        for ua, ub in target_spans:
            found.append({
                'source_frames': [ua, ub],
                'kind': kind,
                'protected_audio_kind': protected_audio_kind,
                'speaker': spk or 'lecturer',
                'language': lang or 'bo',
                'summary': summary or ('念咒（不配音·保留原声）' if is_mantra else '藏文念诵（不配音·保留原声）'),
                'window_id': seg.get('window_id', ''),
                'obs_path': seg.get('obs_path', ''),
                'explicit_captioned_mantra': keep_captioned and not uncap_spans,
                'detected_via': 'explicit_content_type' if explicit else 'uncaptioned_chinese_subtitle_gap',
            })
    return found


def detect_explicit_language_switch_cues(cues: list[dict]) -> list[dict]:
    """Find Chinese subtitle cues that explicitly announce switching spoken language (e.g. '我用藏语来回答')."""
    hits: list[dict] = []
    for idx, c in enumerate(cues, 1):
        text = ' '.join(c.get('lines') or [c.get('text') or c.get('name') or '']).strip()
        if _LANG_SWITCH_CUE_RE.search(text):
            hits.append({
                'cue_id': str(c.get('id') or idx),
                'start_frame': int(c['start']),
                'end_frame': int(c['end']),
                'text': text,
                'marker_label': f'语言切换声明（{text[:16]}）',
            })
    return hits
DELETABLE_CONTENT_TYPES = frozenset({
    'repeat_interpretation', 'subtitle_gap_cleanup', 'silence_gap',
})


def _parse_fps(rate) -> float:
    return float(Fraction(str(rate)))


def _atomic_json(path: Path, data) -> None:
    atomic_write_json(path, data)


def _norm_role(raw: str | None, lang: str | None = None, is_repeat: bool = False) -> str:
    if is_repeat:
        return 'interpreter'
    t = str(raw or '').strip().lower()
    if any(k in t for k in ('interpret', 'translat', '译员', '口译')):
        return 'interpreter'
    if any(k in t for k in ('lecturer', 'main_speaker', 'khenpo', 'teacher', '主讲', '堪布', '师父')):
        return 'lecturer'
    if any(k in t for k in ('host', 'moderator', 'mc', '主持')):
        return 'host'
    if any(k in t for k in ('audience', 'question', 'student', '观众', '听众', '提问')):
        return 'audience'
    if any(k in t for k in ('multiple', 'both', 'overlap', '多方', '重叠')):
        return 'multiple'
    if any(k in t for k in ('none', 'silence', 'silent', '无声', '静音')):
        return 'none'
    if t == 'other':
        return 'other'
    if lang and str(lang).lower() in ('bo', 'bod', 'tib', '藏语'):
        return 'lecturer'
    return 'other'


def _write_wav_slice(pcm: np.ndarray, fps: float, lo: int, hi: int, dest: Path) -> float:
    rate = parse_fps_fraction(fps)
    s0 = max(0, frame_sample_boundary(lo, rate, 16000))
    s1 = min(len(pcm), frame_sample_boundary(hi, rate, 16000))
    seg = pcm[s0:s1]
    i16 = np.clip(seg * 32767.0, -32768.0, 32767.0).astype('<i2')
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix('.tmp.wav')
    with wave.open(str(tmp), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(i16.tobytes())
    tmp.replace(dest)
    return round(len(i16) / 16000.0, 3)


def _extract_frame_pil(video_path: str, frame: int, fps: float, w: int = 240, h: int = 135) -> Image.Image:
    """Decode one exact source frame; raises FrameDecodeError on failure (never returns a gray placeholder)."""
    return decode_exact_frame_rgb(video_path, frame, fps, width=w, height=h)


def _load_cached_scene_pics(run_dir: Path) -> dict[int, str]:
    """Index already-extracted Stage 0 scene-evidence JPEGs by frame so plan-perception avoids redundant slow SSD FFmpeg seeks!"""
    out: dict[int, str] = {}
    se_p = run_dir / 'scene-evidence.json'
    if not se_p.is_file():
        return out
    try:
        se = load(se_p)
        for row in se.get('windows') or []:
            for pic in row.get('picture') or []:
                f = pic.get('frame')
                p = pic.get('path')
                if isinstance(f, int) and p and Path(p).is_file():
                    out[f] = p
    except Exception:
        pass
    return out


def _build_frame_strip(
    video_path: str,
    frames: list[int],
    fps: float,
    lo: int,
    dest: Path,
    *,
    cols: int = 6,
    cached_pics: dict[int, str] | None = None,
    allow_approx_cache: bool = False,
    predecoded_frames: list[Image.Image] | None = None,
) -> None:
    tw, th, lh = 240, 135, 22
    rows = max(1, (len(frames) + cols - 1) // cols)
    canvas = Image.new('RGB', (cols * tw, rows * (th + lh)), (24, 24, 24))
    draw = ImageDraw.Draw(canvas)
    cached_map = cached_pics or {}
    cached_keys = sorted(cached_map.keys()) if (cached_map and allow_approx_cache) else []

    resolved_slots: list[tuple[int, int, int, str | None]] = []
    miss_indices: list[int] = []
    miss_frames: list[int] = []
    for idx, f in enumerate(frames):
        actual_f = f
        hit_path = cached_map.get(f)
        # Key decision/intro/boundary strips NEVER substitute approximate +/-0.35s cached frames!
        if hit_path is None and allow_approx_cache and cached_keys:
            near = min(cached_keys, key=lambda k: abs(k - f))
            if abs(near - f) <= int(round(0.35 * fps)):
                hit_path = cached_map[near]
                actual_f = near
        if hit_path and Path(hit_path).is_file():
            resolved_slots.append((idx, f, actual_f, hit_path))
        else:
            resolved_slots.append((idx, f, f, None))
            miss_indices.append(idx)
            miss_frames.append(f)

    miss_img_by_idx: dict[int, Image.Image] = {}
    if miss_frames:
        if predecoded_frames is not None and len(predecoded_frames) == len(miss_frames):
            dec_imgs = predecoded_frames
        else:
            dec_imgs = decode_exact_frame_rgb_batch(video_path, miss_frames, fps, width=tw, height=th)
        for slot_idx, im in zip(miss_indices, dec_imgs):
            miss_img_by_idx[slot_idx] = im

    tiles = []
    for idx, f, actual_f, hit_path in resolved_slots:
        if hit_path is not None:
            with Image.open(hit_path) as im:
                im_rgb = im.convert('RGB')
                im_rgb.thumbnail((tw, th))
                tile = Image.new('RGB', (tw, th), (0, 0, 0))
                tile.paste(im_rgb, ((tw - im_rgb.width) // 2, (th - im_rgb.height) // 2))
                tiles.append((idx, f, actual_f, tile))
        else:
            tiles.append((idx, f, actual_f, miss_img_by_idx[idx]))

    for idx, req_f, actual_f, img in sorted(tiles, key=lambda x: x[0]):
        r, c = divmod(idx, cols)
        x0, y0 = c * tw, r * (th + lh)
        canvas.paste(img, (x0, y0))
        rel_s = (actual_f - lo) / fps
        lbl = f'f={actual_f} ({rel_s:+.2f}s)' if actual_f == req_f else f'f={actual_f} [req={req_f}] ({rel_s:+.2f}s)'
        draw.text((x0 + 6, y0 + th + 4), lbl, fill=(235, 235, 235))

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix('.tmp.png')
    canvas.save(tmp, format='PNG', optimize=True)
    tmp.replace(dest)


def _scan_luma_range(video_path: str, a: int, b: int, fps: float) -> list[dict]:
    """Fast local luma probe on [a, b) via ffmpeg raw gray8 so opening fade-ins are pinpointed frame-accurately."""
    if b <= a or b - a > 300:
        return []
    ts = max(0.0, (a - 0.5) / fps)
    n = b - a
    ff_bin = ffmpeg_env.ffmpeg_bin()
    raw = subprocess.run(
        [
            ff_bin, '-v', 'error', '-nostdin', '-threads', '2',
            '-ss', f'{ts:.6f}', '-i', str(video_path),
            '-an', '-sn', '-frames:v', str(n),
            '-vf', 'scale=64:36,format=gray',
            '-f', 'rawvideo', '-',
        ],
        capture_output=True, check=True, timeout=60,
        env=ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff_bin),
    ).stdout
    frame_bytes = 64 * 36
    out = []
    for i in range(min(n, len(raw) // frame_bytes)):
        arr = np.frombuffer(raw[i * frame_bytes:(i + 1) * frame_bytes], dtype=np.uint8)
        out.append({'frame': a + i, 'mean_luma': round(float(arr.mean()), 2)})
    return out


def _detect_fade_candidates(course: dict, run_dir: Path, shots: list[dict], first_cue_start: int) -> list[dict]:
    """Detect opening & post-packaging linear dark fade-ins via source-cleanup.json + fast local gray8 luma probes."""
    cleanup_p = run_dir / 'source-cleanup.json'
    cleanup = load(cleanup_p) if cleanup_p.is_file() else {}
    fps = _parse_fps(course['source']['rate'])
    total_frames = int(course['source']['frames'])
    video_path = course['source']['path']

    def _analyze_ramp(luma: list[dict]) -> dict | None:
        if len(luma) < 6:
            return None
        # Find deepest dark trough (< 24) that subsequently ramps cleanly to bright plateau (>= 42)
        min_idx = int(np.argmin([r['mean_luma'] for r in luma[:max(5, len(luma) - 5)]]))
        y0 = luma[min_idx]['mean_luma']
        after = luma[min_idx:]
        if len(after) < 5 or y0 >= 28.0:
            return None
        ymax = max(r['mean_luma'] for r in after)
        if ymax < 42.0:
            return None
        tail_vals = [r['mean_luma'] for r in after[-min(15, max(4, len(after) // 3)):]]
        plateau = float(np.median(tail_vals))
        thresh = max(38.0, plateau * 0.94)
        bright_f = None
        for idx in range(len(after) - 2):
            if (after[idx]['mean_luma'] >= thresh
                    and after[idx + 1]['mean_luma'] >= thresh * 0.97
                    and after[idx + 2]['mean_luma'] >= thresh * 0.97):
                bright_f = after[idx]['frame']
                break
        st_f = after[0]['frame']
        if bright_f is None or bright_f <= st_f:
            return None
        first_non_dark_f = next((r['frame'] for r in after if r['mean_luma'] >= 12.0), None)
        dark_tail_hi = (first_non_dark_f + 2) if first_non_dark_f is not None else st_f
        return {
            'fade_start_frame': st_f,
            'suggested_bright_frame': bright_f,
            'first_non_dark_frame': first_non_dark_f,
            'start_luma': y0,
            'plateau_luma': round(plateau, 2),
            'luma_samples': [
                r for i, r in enumerate(after)
                if r['frame'] <= dark_tail_hi
                or (r['frame'] <= bright_f + 10 and (i % 2 == 0 or abs(r['frame'] - bright_f) <= 4))
            ],
        }

    probe_windows: list[tuple[int, int]] = []
    for de in cleanup.get('dark_entries', []):
        rng = de.get('range') or []
        if len(rng) == 2:
            probe_windows.append((int(rng[0]), min(total_frames, int(rng[0]) + int(round(2.5 * fps)))))
    for sh in shots:
        if sh['start'] <= min(total_frames - 1, first_cue_start + int(round(3.0 * fps))):
            probe_windows.append((int(sh['start']), min(total_frames, int(sh['start']) + int(round(2.5 * fps)))))
    # Always probe around first_cue_start (-2.5s .. +2.5s) to catch mid-shot fade-to-black -> fade-in after packaged intro!
    if first_cue_start >= int(round(1.5 * fps)):
        lo_c = max(0, first_cue_start - int(round(2.5 * fps)))
        hi_c = min(total_frames, first_cue_start + int(round(2.5 * fps)))
        probe_windows.append((lo_c, hi_c))

    candidates = []
    seen_starts = set()
    for lo, hi in sorted(set(probe_windows)):
        if hi - lo < 8:
            continue
        luma = _scan_luma_range(video_path, lo, min(hi, lo + 280), fps)
        cand = _analyze_ramp(luma)
        if cand and not any(abs(cand['fade_start_frame'] - s) <= 10 for s in seen_starts):
            seen_starts.add(cand['fade_start_frame'])
            candidates.append(cand)
    candidates.sort(key=lambda c: c['fade_start_frame'])
    return candidates


def _build_shadow_targeted_plan(
    *,
    course_path: Path,
    run_dir: Path,
    sdk: dict,
    shots: list[dict],
    cues: list[dict],
    gaps: list[tuple[int, int]],
    voice_doc: dict,
    fade_cands: list[dict],
    intro_task: dict | None,
    full_windows: list[dict],
    fps: float,
    total_frames: int,
) -> dict:
    """Compute a shadow-only targeted perception plan without altering active full-clip windows."""
    raw_spans: list[tuple[int, int, str]] = []
    pad_cand = int(round(4.0 * fps))
    pad_gap = int(round(2.0 * fps))

    # 1. Opening intro / dark fade windows + ending tail (always mandatory)
    if intro_task:
        raw_spans.append((int(intro_task['source_frames'][0]), int(intro_task['source_frames'][1]), 'intro'))
    else:
        raw_spans.append((0, min(total_frames, int(round(10.0 * fps))), 'opening_guard'))
    for fc in fade_cands:
        raw_spans.append((
            max(0, int(fc['fade_start_frame']) - pad_gap),
            min(total_frames, int(fc['suggested_bright_frame']) + pad_gap),
            'dark_fade',
        ))
    raw_spans.append((max(0, total_frames - int(round(10.0 * fps))), total_frames, 'ending_guard'))

    # 2. Upstream interpretation-candidates.json (if already generated)
    cand_path = run_dir / 'interpretation-candidates.json'
    mandatory_candidates: list[list[int]] = []
    if cand_path.is_file():
        cand_doc = load(cand_path)
        for row in cand_doc.get('candidates') or []:
            sf = row.get('source_frames') or row.get('frames')
            if isinstance(sf, list) and len(sf) == 2:
                a, b = int(sf[0]), int(sf[1])
                mandatory_candidates.append([a, b])
                raw_spans.append((max(0, a - pad_cand), min(total_frames, b + pad_cand), 'interpretation_candidate'))

    # 3. Uncaptioned subtitle gaps >= 1.0s
    min_gap_f = int(round(1.0 * fps))
    for ga, gb in gaps:
        if gb - ga >= min_gap_f:
            raw_spans.append((max(0, ga - pad_gap), min(total_frames, gb + pad_gap), 'subtitle_gap'))

    # 4. CAM++ low-confidence or non-lecturer voiceprint windows
    for vm in voice_doc.get('voice_matches') or []:
        scores = vm.get('scores') or []
        if not scores:
            continue
        top_role = scores[0][0]
        margin = float(vm.get('best_margin', 1.0))
        if top_role != 'lecturer' or margin < 0.15:
            raw_spans.append((
                max(0, int(vm['start']) - pad_gap),
                min(total_frames, int(vm['end']) + pad_gap),
                f'voice_{top_role}' if top_role != 'lecturer' else 'voice_low_margin',
            ))

    # 5. Non-lecturer or hinted shots from scenes.json
    for s in shots:
        if s.get('class') != 'lecturer' or s.get('interpretation_hint'):
            raw_spans.append((
                max(0, int(s['start']) - pad_gap),
                min(total_frames, int(s['end']) + pad_gap),
                f"shot_{s.get('class', 'hint')}",
            ))

    # Merge overlapping/nearby spans (coalesce gaps <= 3s)
    coalesce_f = int(round(3.0 * fps))
    merged: list[dict] = []
    for a, b, reason in sorted(raw_spans, key=lambda r: (r[0], r[1])):
        a, b = max(0, a), min(total_frames, b)
        if a >= b:
            continue
        if merged and a <= merged[-1]['source_frames'][1] + coalesce_f:
            merged[-1]['source_frames'][1] = max(merged[-1]['source_frames'][1], b)
            if reason not in merged[-1]['reasons']:
                merged[-1]['reasons'].append(reason)
        else:
            merged.append({'source_frames': [a, b], 'reasons': [reason]})

    # Split any overly long merged region into <= 42s chunks
    max_chunk_f = max(int(round(6.0 * fps)), min(int(round(42.0 * fps)), int(math.floor(total_frames * 0.47))))
    targeted_windows = []
    for region in merged:
        lo, hi = region['source_frames']
        pos = lo
        while pos < hi:
            nxt = min(hi, pos + max_chunk_f)
            targeted_windows.append({
                'window_id': f'tw{len(targeted_windows):02d}',
                'source_frames': [pos, nxt],
                'duration_s': round((nxt - pos) / fps, 3),
                'reasons': list(region['reasons']),
            })
            pos = nxt

    def _is_covered(span_a: int, span_b: int) -> bool:
        return any(w['source_frames'][0] <= span_a and w['source_frames'][1] >= span_b for w in targeted_windows)

    uncovered = [c for c in mandatory_candidates if not _is_covered(c[0], c[1])]
    full_frames = sum(w['source_frames'][1] - w['source_frames'][0] for w in full_windows)
    targeted_frames = sum(w['source_frames'][1] - w['source_frames'][0] for w in targeted_windows)
    total_s = total_frames / fps if fps > 0 else 0.0
    targeted_s = targeted_frames / fps if fps > 0 else 0.0
    full_s = full_frames / fps if fps > 0 else 0.0

    shadow = {
        'schema': 'shadow-targeted-perception-plan-v1',
        'mode': 'shadow_only',
        'active_execution_unchanged': True,
        'course_path': str(course_path.resolve()),
        'course_sha256': sha(course_path),
        'baseline_fingerprint': sdk['fingerprint'],
        'fps': fps,
        'total_frames': total_frames,
        'full_clip_windows': len(full_windows),
        'targeted_windows': len(targeted_windows),
        'full_clip_seconds': round(full_s, 3),
        'targeted_seconds': round(targeted_s, 3),
        'coverage_ratio': round(targeted_frames / max(1, total_frames), 4),
        'reduction_ratio': round(1.0 - (targeted_frames / max(1, full_frames)), 4),
        'mandatory_candidates_count': len(mandatory_candidates),
        'all_interpretation_candidates_covered': len(uncovered) == 0,
        'uncovered_candidates': uncovered,
        'source_duration_seconds': round(total_s, 3),
        'windows': targeted_windows,
    }
    _atomic_json(run_dir / 'evidence' / 'perception' / 'shadow-targeted-plan.json', shadow)
    return shadow


_COURSE_FOCUSED_CUE = re.compile(
    r'[ཀ-ྼ]{2,}|嗡[嘛玛班阿]|唵[嘛玛]|班[杂匝]萨埵|梭哈|'
    r'(?:一起|跟我|开始|接下来|大家)(?:来)?(?:念|诵|祈请|鼓掌)|'
    r'(?:请|现在|我们先|下面)(?:一起来)?(?:念诵|唱诵|诵持)|'
    r'(?:念一遍|念三遍|念108遍)|'
    r'(?:听得见吗|听清了吗|请.{0,6}(?:提问|发言|递给|拿过来)|[（(【](?:笑声|掌声|藏语|念诵))'
)


def _standard_course_windows(total_frames, fps, shots, cues, gaps, valleys, dark_entries, short_core, pad):
    """Partition every frame into a focused AV core or a regular locally bounded listening core."""
    guard = round(4 * fps)
    edge = round(12 * fps)
    risks = [(0, edge), (total_frames - edge, total_frames)]
    risks += [(s['start'], s['end']) for s in shots if s.get('class') != 'lecturer']
    risks += [(a - guard, b + guard) for a, b in gaps if b - a >= round(2.5 * fps)]
    risks += [(a - guard, b + guard) for a, b in valleys if b - a >= round(4.0 * fps)]
    risks += [(c['start'] - guard, c['end'] + guard) for c in cues if _COURSE_FOCUSED_CUE.search(c['text'])]
    risks += [(a - guard, b + guard) for a, b in dark_entries]
    focused = merge_ranges([[max(0, a), min(total_frames, b)] for a, b in risks if a < total_frames and b > 0])
    # Absorb short bridges into one AV task when they fit the focused limit.
    combined = []
    for a, b in focused:
        if combined and (a - combined[-1][1] < round(12 * fps)
                         or (a - combined[-1][1] < round(24 * fps) and b - combined[-1][0] <= short_core)):
            combined[-1][1] = b
        else:
            combined.append([a, b])
    intervals = [(a, b, True) for a, b in combined]
    intervals.extend((a, b, False) for a, b in remaining(0, total_frames, combined))
    out = []
    long_core = math.floor(180 * fps) - 2 * pad
    for a, b, is_focus in sorted(intervals):
        limit = short_core if is_focus else long_core
        count = max(1, math.ceil((b - a) / limit))
        use_long_first = not is_focus and count > 1 and (b - a) / count < round(114 * fps)
        for i in range(count):
            c0 = a + i * limit if use_long_first else a + (b - a) * i // count
            c1 = min(b, c0 + limit) if use_long_first else a + (b - a) * (i + 1) // count
            lo, hi = max(0, c0 - pad), min(total_frames, c1 + pad)
            audio_only = not is_focus and any(
                s.get('class') == 'lecturer' and s['start'] <= lo < hi <= s['end'] for s in shots
            )
            out.append((c0, c1, lo, hi, 'audio_only' if audio_only else 'audio_visual',
                        'focused' if is_focus else 'regular'))
    return out


def _course_adaptive_enabled(route, shots, total_frames, fps):
    return bool(
        route and route['video_subprofile'] in ('course.standard', 'course.ppt_heavy')
        and route['interpretation'] == 'absent' and route['cut_scope'] == 'edges_and_anomaly_silence_only'
        and shots and any(s.get('class') == 'lecturer' for s in shots)
        and total_frames >= round(120 * fps)
    )


def plan_perception(
    course_path: Path,
    run_dir: Path,
    *,
    core_seconds: float = 36.0,
    pad_seconds: float = 3.0,
    shadow_targeted: bool = False,
) -> dict:
    """Build a contiguous set of Stage 2 review cores with padded local evidence."""
    t0 = time.time()
    course = load(course_path)
    fps = _parse_fps(course['source']['rate'])
    total_frames = int(course['source']['frames'])
    video_path = course['source']['path']

    sdk = load(run_dir / '01.sdk.json')
    scenes = load(run_dir / 'scenes.json')
    shots = scenes['shots']
    cues_raw = frame_cues(check_source(course), Fraction(course['source']['rate']), total_frames)
    cues = [{'id': str(c.id), 'start': int(a), 'end': int(b), 'text': ' '.join(c.lines)} for a, b, c in cues_raw]
    gaps = caption_gaps([[c['start'], c['end']] for c in cues], total_frames)

    pcm, rms, _fps, _tf = extract_pcm_and_rms(course, run_dir)
    ac_dir = run_dir / 'evidence' / 'acoustics'
    valleys_doc = load(ac_dir / 'silence-valleys.json') if (ac_dir / 'silence-valleys.json').is_file() else {'valleys': []}
    valleys = valleys_doc.get('valleys', [])
    ctc_doc = load(ac_dir / 'boundary-ctc.json') if (ac_dir / 'boundary-ctc.json').is_file() else {'boundaries': {}}
    vs_p = run_dir / 'evidence' / 'decisions' / 'same-course-voice-scores.json'
    voice_doc = load(vs_p) if vs_p.is_file() else {'voice_matches': [], 'references': {}}
    from content_contract import resolve_content_route
    route = resolve_content_route(course, required=False)
    adaptive = _course_adaptive_enabled(route, shots, total_frames, fps)
    cleanup_p = run_dir / 'source-cleanup.json'
    cleanup_doc = load(cleanup_p) if cleanup_p.is_file() else {}

    # Cap window duration to strictly <= (core_seconds + 2*pad_seconds, default 42s) AND < 44% of clip
    # so observability.audit_review_outputs() always gets 0 warnings and no window ever exceeds 42s!
    max_win_s = min(core_seconds + 2 * pad_seconds, max(12.0, (total_frames / fps) * 0.44))
    hard_cap_f = min(
        int(math.floor(max_win_s * fps)),
        max(int(round(6.0 * fps)), int(math.floor(total_frames * 0.47))),
    )
    eff_pad_s = min(pad_seconds, max_win_s * 0.12)
    pad_f = int(round(eff_pad_s * fps))
    max_core_f = max(int(round(6.0 * fps)), hard_cap_f - 2 * pad_f)
    search_slack_f = min(int(round(3.0 * fps)), max(0, (max_core_f - int(round(6.0 * fps))) // 2))
    core_f = max(int(round(6.0 * fps)), max_core_f - search_slack_f)

    # Choose split points preferring midpoints of captioned speech blocks (so subtitle gap boundaries stay interior!)
    splits = [0]
    pos = 0
    while pos + max_core_f < total_frames:
        target = pos + core_f
        # Prefer a cue midpoint within [target - slack, pos + max_core_f] so padded window never exceeds hard_cap_f
        search_lo = max(pos + int(round(6.0 * fps)), target - search_slack_f)
        search_hi = min(total_frames - int(round(4.0 * fps)), pos + max_core_f)
        chosen = min(target, pos + max_core_f)
        best_dist = 10**9
        for c in cues:
            mid = (c['start'] + c['end']) // 2
            if search_lo <= mid <= search_hi:
                d = abs(mid - target)
                if d < best_dist:
                    best_dist = d
                    chosen = mid
        if chosen <= pos or chosen - pos > max_core_f:
            chosen = min(total_frames, pos + max_core_f)
        splits.append(chosen)
        pos = chosen
    if splits[-1] < total_frames:
        splits.append(total_frames)

    # Flatten Omni CTC bursts for fast lookup
    all_bursts = []
    for b_label, b_info in (ctc_doc.get('boundaries') or {}).items():
        for br in b_info.get('bursts') or []:
            all_bursts.append({
                'label': b_label, 'start': int(br['start']), 'end': int(br['end']), 'text': br.get('text', ''),
            })
    all_bursts.sort(key=lambda x: (x['start'], x['end']))

    media_dir = run_dir / 'evidence' / 'perception' / 'media'
    media_dir.mkdir(parents=True, exist_ok=True)
    cached_scene_pics = _load_cached_scene_pics(run_dir)

    windows_spec = []
    for idx, (c0, c1) in enumerate(zip(splits, splits[1:])):
        lo = max(0, c0 - pad_f)
        hi = min(total_frames, c1 + pad_f)
        # Hard guard: ensure (hi - lo) <= hard_cap_f (<= 42s and < 48% of clip)
        max_span_f = hard_cap_f
        if hi - lo > max_span_f:
            excess = (hi - lo) - max_span_f
            lo = min(c0, lo + excess // 2)
            hi = max(c1, lo + max_span_f)
            if hi > total_frames:
                hi = total_frames
                lo = max(0, hi - max_span_f)
        wid = f'w{idx:02d}'
        windows_spec.append((wid, c0, c1, lo, hi, 'audio_visual', 'focused'))
    if adaptive:
        windows_spec = [
            (f'w-course-{c0}-{c1}', c0, c1, lo, hi, media_mode, window_kind)
            for c0, c1, lo, hi, media_mode, window_kind in _standard_course_windows(
                total_frames, fps, shots, cues, gaps, valleys,
                [r['range'] for r in cleanup_doc.get('dark_entries', []) if len(r.get('range') or []) == 2],
                max_core_f, pad_f,
            )
        ]

    def _pick_window_sample_frames(lo: int, hi: int) -> list[int]:
        win_shots = [s for s in shots if overlaps(lo, hi, s['start'], s['end'])]
        cached_in_win = sorted(f for f in cached_scene_pics if lo <= f < hi)
        if len(cached_in_win) >= 2:
            if len(cached_in_win) > 4:
                idxs = [int(round(i * (len(cached_in_win) - 1) / 3.0)) for i in range(4)]
                return [cached_in_win[i] for i in idxs]
            return cached_in_win
        key_frames = set(cached_in_win)
        for s in win_shots:
            sa, sb = max(lo, s['start']), min(hi - 1, s['end'] - 1)
            key_frames.add((sa + sb) // 2)
        for k in range(4):
            if len(key_frames) >= 4:
                break
            key_frames.add(min(hi - 1, lo + int(((k + 0.5) / 4.0) * (hi - lo))))
        if len(key_frames) < min(4, max(1, hi - lo)):
            for k in range(4):
                if len(key_frames) >= min(4, max(1, hi - lo)):
                    break
                key_frames.add(min(hi - 1, lo + int((k / 3.0) * max(0, hi - lo - 1))))
        s_frames = sorted(key_frames)
        if len(s_frames) > 4:
            idxs = [int(round(i * (len(s_frames) - 1) / 3.0)) for i in range(4)]
            s_frames = [s_frames[i] for i in idxs]
        return s_frames

    window_sample_map: dict[str, list[int]] = {}
    window_miss_slices: dict[str, tuple[int, int]] = {}
    all_window_miss_frames: list[int] = []
    for wid, _c0, _c1, lo, hi, media_mode, _window_kind in windows_spec:
        if media_mode == 'audio_only':
            continue
        sf_list = _pick_window_sample_frames(lo, hi)
        window_sample_map[wid] = sf_list
        misses = [f for f in sf_list if not (f in cached_scene_pics and Path(cached_scene_pics[f]).is_file())]
        if misses:
            start_pos = len(all_window_miss_frames)
            all_window_miss_frames.extend(misses)
            window_miss_slices[wid] = (start_pos, len(all_window_miss_frames))

    predecoded_window_misses = (
        decode_exact_frame_rgb_batch(video_path, all_window_miss_frames, fps, width=240, height=135)
        if all_window_miss_frames else []
    )

    def _materialize_window(spec):
        wid, c0, c1, lo, hi, media_mode, window_kind = spec
        wav_p = media_dir / f'{wid}_{lo}_{hi}.wav'
        png_p = media_dir / f'{wid}_{lo}_{hi}.png'
        dur_s = _write_wav_slice(pcm, fps, lo, hi, wav_p)

        win_shots = [s for s in shots if overlaps(lo, hi, s['start'], s['end'])]
        sample_frames = window_sample_map.get(wid, [])
        picture = {}
        if media_mode == 'audio_visual':
            miss_sl = window_miss_slices.get(wid)
            pre_imgs = predecoded_window_misses[miss_sl[0]:miss_sl[1]] if miss_sl is not None else None
            _build_frame_strip(
                video_path, sample_frames, fps, lo, png_p,
                cols=4, cached_pics=cached_scene_pics, predecoded_frames=pre_imgs,
            )
            picture = {'strip_path': str(png_p.resolve()), 'strip_sha256': sha(png_p)}

        w_cues = [
            {
                'id': c['id'],
                'source_frames': [c['start'], c['end']],
                'rel_s': [round((c['start'] - lo) / fps, 2), round((c['end'] - lo) / fps, 2)],
                'text': c['text'],
            }
            for c in cues if overlaps(lo, hi, c['start'], c['end'])
        ]
        w_gaps = [
            {
                'source_frames': [ga, gb],
                'rel_s': [round((ga - lo) / fps, 2), round((gb - lo) / fps, 2)],
                'dur_s': round((gb - ga) / fps, 2),
            }
            for ga, gb in gaps if overlaps(lo, hi, ga, gb)
        ]
        w_shots = [
            {
                'source_frames': [s['start'], s['end']],
                'rel_s': [round((max(lo, s['start']) - lo) / fps, 2), round((min(hi, s['end']) - lo) / fps, 2)],
                'class': s['class'],
            }
            for s in win_shots
        ]
        w_voice = [
            {
                'source_frames': [vm['start'], vm['end']],
                'rel_s': [round((vm['start'] - lo) / fps, 2), round((vm['end'] - lo) / fps, 2)],
                'top_role': vm['scores'][0][0],
                'top_score': vm['scores'][0][1],
                'margin': vm['best_margin'],
            }
            for vm in (voice_doc.get('voice_matches') or [])
            if vm.get('scores') and overlaps(lo, hi, vm['start'], vm['end'])
        ]
        w_bursts = [
            {
                'source_frames': [b['start'], b['end']],
                'rel_s': [round((b['start'] - lo) / fps, 2), round((b['end'] - lo) / fps, 2)],
                'text': b['text'][:80],
            }
            for b in all_bursts if overlaps(lo, hi, b['start'], b['end'])
        ]
        w_valleys = [
            [round((va - lo) / fps, 2), round((vb - lo) / fps, 2)]
            for va, vb in valleys if overlaps(lo, hi, va, vb) and (vb - va) >= int(round(0.14 * fps))
        ]
        return {
            'window_id': wid,
            'core_frames': [c0, c1],
            'source_frames': [lo, hi],
            'core_rel_s': [round((c0 - lo) / fps, 2), round((c1 - lo) / fps, 2)],
            'duration_s': dur_s,
            'wav_path': str(wav_p.resolve()),
            'wav_sha256': sha(wav_p),
            **picture,
            **({'media_mode': media_mode, 'window_kind': window_kind} if adaptive else {}),
            'sampled_frames': sample_frames,
            'cues': w_cues,
            'gaps': w_gaps,
            'shots': w_shots,
            'voice_hints': w_voice,
            'ctc_bursts': w_bursts,
            'silence_valleys_rel_s': w_valleys[:40],
        }

    with ThreadPoolExecutor(max_workers=min(6, max(1, len(windows_spec)))) as pool:
        windows = list(pool.map(_materialize_window, windows_spec))

    # Opening packaging / fade-in inspection task (if uncaptioned intro OR detected dark fade near opening!)
    first_cue_start = cues[0]['start'] if cues else total_frames
    fade_cands = _detect_fade_candidates(course, run_dir, shots, first_cue_start)
    intro_task = None
    if first_cue_start >= int(round(1.5 * fps)) or fade_cands:
        intro_end = min(
            total_frames,
            max(
                first_cue_start + int(round(4.0 * fps)),
                max((fc['suggested_bright_frame'] + int(round(3.0 * fps)) for fc in fade_cands), default=0),
            ),
        )
        # Keep intro WAV <= 42s and < 47% of clip
        max_intro_f = min(int(round(42.0 * fps)), int(math.floor(total_frames * 0.46)))
        intro_end = min(intro_end, max_intro_f)
        intro_wav = media_dir / f'intro_0_{intro_end}.wav'
        intro_dur = _write_wav_slice(pcm, fps, 0, intro_end, intro_wav)

        # Sample fine frames across opening shots & fade ramps (up to 12 frames)
        if_pts = set([0, min(intro_end - 1, max(1, first_cue_start))])
        for s in shots:
            if s['start'] < intro_end:
                if_pts.add(s['start'])
                if s['start'] > 0:
                    if_pts.add(s['start'] - 1)
                if_pts.add(min(intro_end - 1, (s['start'] + min(s['end'], intro_end)) // 2))
        for fc in fade_cands:
            for off in (0, 5, 15, 25):
                f_try = fc['fade_start_frame'] + off
                if 0 <= f_try < intro_end:
                    if_pts.add(f_try)
            bf = fc['suggested_bright_frame']
            for off in (-3, -1, 0, 2):
                if 0 <= bf + off < intro_end:
                    if_pts.add(bf + off)
        if_sorted = sorted(if_pts)
        if len(if_sorted) > 12:
            # Always keep fade boundaries + shot cuts, subsample evenly to 12
            must = {0}
            for fc in fade_cands:
                must.update([fc['fade_start_frame'], max(0, fc['suggested_bright_frame'] - 1), fc['suggested_bright_frame']])
            for s in shots:
                if 0 < s['start'] < intro_end:
                    must.add(s['start'] - 1)
                    must.add(s['start'])
            must = {x for x in must if 0 <= x < intro_end}
            rem = [x for x in if_sorted if x not in must]
            need = max(0, 12 - len(must))
            if need and rem:
                step = max(1, len(rem) // need)
                must.update(rem[::step][:need])
            if_sorted = sorted(must)[:12]

        intro_png = media_dir / f'intro_0_{intro_end}.png'
        _build_frame_strip(video_path, if_sorted, fps, 0, intro_png, cols=6)
        intro_task = {
            'task_id': 'intro',
            'source_frames': [0, intro_end],
            'duration_s': intro_dur,
            'first_cue_start': first_cue_start,
            'wav_path': str(intro_wav.resolve()),
            'wav_sha256': sha(intro_wav),
            'strip_path': str(intro_png.resolve()),
            'strip_sha256': sha(intro_png),
            'sampled_frames': if_sorted,
            'opening_shots': [s for s in shots if s['start'] < intro_end],
            'fade_candidates': fade_cands,
            'opening_cues': [c for c in cues if c['start'] < intro_end][:5],
        }

    # Full-clip packaging & dark-fade inspection tasks (W4):
    # Covers opening intro/fade PLUS every mid-clip `other` shot, dark_entry, and >=2s uncaptioned luma jump!
    packaging_tasks: list[dict] = []
    if intro_task is not None:
        packaging_tasks.append({**intro_task, 'kind': 'opening_intro', 'candidate_range': intro_task['source_frames']})
    intro_covered_end = int(intro_task['source_frames'][1]) if intro_task is not None else 0

    last_cue_end = max((c['end'] for c in cues), default=total_frames)
    outro_start = last_cue_end
    has_outro = total_frames - outro_start >= int(round(2.0 * fps))
    raw_pkg_cands: list[tuple[int, int, str]] = []
    for s in shots:
        sa, sb = int(s['start']), int(s['end'])
        if s.get('class') == 'other' and sb > intro_covered_end:
            raw_pkg_cands.append((max(intro_covered_end, sa), sb, 'other_shot'))
    for de in cleanup_doc.get('dark_entries') or []:
        rng = de.get('range') or []
        if len(rng) == 2 and int(rng[1]) > intro_covered_end:
            raw_pkg_cands.append((max(intro_covered_end, int(rng[0])), int(rng[1]), 'dark_entry'))
    min_pkg_gap_f = int(round(2.0 * fps))
    for ga, gb in gaps:
        if gb - ga >= min_pkg_gap_f and gb > intro_covered_end:
            # Skip gaps already covered by an `other` shot or `dark_entry`
            if any(overlaps(ga, gb, ca, cb) for ca, cb, _ in raw_pkg_cands):
                continue
            # Probe start vs midpoint luma jump to detect uncaptioned mid-clip chapter cards / black interludes
            if Path(video_path).is_file():
                try:
                    l_pre = _scan_luma_range(video_path, max(0, ga - 3), min(total_frames, ga + 4), fps)
                    l_mid = _scan_luma_range(video_path, (ga + gb) // 2, min(total_frames, (ga + gb) // 2 + 4), fps)
                    if l_pre and l_mid:
                        y_pre = float(np.mean([r['mean_luma'] for r in l_pre]))
                        y_mid = float(np.mean([r['mean_luma'] for r in l_mid]))
                        if abs(y_mid - y_pre) >= 24.0 or y_mid <= 22.0:
                            raw_pkg_cands.append((max(intro_covered_end, ga), gb, 'uncaptioned_luma_jump'))
                except Exception:
                    pass

    # Dedicated outro windows cover the tail independently of brightness/classification.
    if has_outro:
        raw_pkg_cands = [(a, min(b, outro_start), k) for a, b, k in raw_pkg_cands if a < outro_start]

    # Merge nearby packaging candidates and materialize exact +-3f dense strips + WAVs
    pkg_pad_f = int(round(1.5 * fps))
    merged_pkg: list[tuple[int, int, str]] = []
    for ca, cb, kind in sorted(raw_pkg_cands, key=lambda x: (x[0], x[1])):
        if cb <= ca:
            continue
        if merged_pkg and ca <= merged_pkg[-1][1] + int(round(0.5 * fps)):
            pa, pb, pk = merged_pkg[-1]
            merged_pkg[-1] = (pa, max(pb, cb), pk if pk == 'other_shot' else kind)
        else:
            merged_pkg.append((ca, cb, kind))

    max_pkg_span_f = min(int(round(42.0 * fps)), max(int(round(6.0 * fps)), int(math.floor(total_frames * 0.46))))
    if has_outro:
        tail_step = max(1, max_pkg_span_f - 2 * pkg_pad_f)
        merged_pkg.extend((a, min(total_frames, a + tail_step), 'outro_packaging')
                          for a in range(outro_start, total_frames, tail_step))
    import packaging_probe

    for p_idx, (ca, cb, p_kind) in enumerate(merged_pkg, start=1):
        p_lo = max(0, ca - pkg_pad_f)
        p_hi = min(total_frames, cb + pkg_pad_f)
        if p_hi - p_lo > max_pkg_span_f:
            p_hi = min(total_frames, p_lo + max_pkg_span_f)
        tid = f'pkg-{p_idx:02d}'
        pwav = media_dir / f'{tid}_{p_lo}_{p_hi}.wav'
        pdur = _write_wav_slice(pcm, fps, p_lo, p_hi, pwav)
        probe_res = packaging_probe.probe_packaging_transitions(
            video_path, p_lo, p_hi, fps, total_frames,
            ca=ca, cb=cb,
        )
        chunks = packaging_probe.select_packaging_strip_frame_chunks(
            p_lo, p_hi, total_frames,
            ca=ca, cb=cb,
            transition_frames=list(probe_res.get('transition_frames') or []),
            max_frames=18,
        )
        if not chunks:
            chunks = [[min(max(p_lo, ca), max(0, p_hi - 1))]]
        strip_paths: list[str] = []
        strip_sha256s: list[str] = []
        for ch_idx, chunk in enumerate(chunks):
            suffix = '' if ch_idx == 0 else f'-part{ch_idx + 1}'
            ppng = media_dir / f'{tid}_{p_lo}_{p_hi}{suffix}.png'
            _build_frame_strip(video_path, chunk, fps, p_lo, ppng, cols=6, allow_approx_cache=False)
            strip_paths.append(str(ppng.resolve()))
            strip_sha256s.append(sha(ppng))
        p_frames = sorted({f for ch in chunks for f in ch})
        luma_head = _scan_luma_range(video_path, max(0, ca - 3), min(total_frames, ca + 12), fps) if Path(video_path).is_file() else []
        luma_tail = _scan_luma_range(video_path, max(0, cb - 12), min(total_frames, cb + 4), fps) if Path(video_path).is_file() else []
        packaging_tasks.append({
            'task_id': tid,
            'kind': p_kind,
            'candidate_range': [ca, cb],
            'source_frames': [p_lo, p_hi],
            'duration_s': pdur,
            'wav_path': str(pwav.resolve()),
            'wav_sha256': sha(pwav),
            'strip_path': strip_paths[0],
            'strip_sha256': strip_sha256s[0],
            'strip_paths': strip_paths,
            'strip_sha256s': strip_sha256s,
            'sampled_frames': p_frames,
            'sampled_frame_chunks': chunks,
            'transition_hints': list(probe_res.get('transition_hints') or []),
            'luma_head': luma_head,
            'luma_tail': luma_tail,
            'overlapping_cues': [c for c in cues if overlaps(p_lo, p_hi, c['start'], c['end'])][:4],
        })

    from category_router import (
        resolve_profile,
        detect_subtitled_tibetan_recitation_clues,
        detect_audio_interaction_clues,
        prompt_guidance_for_profile,
    )
    routed_prof = resolve_profile(course)
    subtitled_tibetan_clues = (
        detect_subtitled_tibetan_recitation_clues(cues)
        if routed_prof.get('tibetan_recitation_policy', {}).get('detect_subtitled')
        else []
    )
    audio_interaction_clues = (
        detect_audio_interaction_clues(cues)
        if routed_prof.get('interaction_detection_mode') == 'audio_and_caption_only'
        else []
    )
    plan = {
        'schema': 'perception-plan-v2',
        **({'content_route': route} if route else {}),
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'profile_routing': {
            'category': routed_prof['category'],
            'subprofile': routed_prof['subprofile'],
            'difficulty_tier': routed_prof['difficulty_tier'],
            'cut_scope': routed_prof['cut_scope'],
            'interaction_detection_mode': routed_prof['interaction_detection_mode'],
            'guidance': prompt_guidance_for_profile(routed_prof),
        },
        'subtitled_tibetan_clues': subtitled_tibetan_clues,
        'audio_interaction_clues': audio_interaction_clues,
        'course_path': str(course_path.resolve()),
        'course_sha256': sha(course_path),
        'baseline_fingerprint': sdk['fingerprint'],
        'scenes_sha256': sha(run_dir / 'scenes.json'),
        'fps': fps,
        **({'rate': str(Fraction(course['source']['rate']))} if adaptive else {}),
        'total_frames': total_frames,
        'window_count': len(windows),
        **({'window_strategy': 'standard-course-v1',
            'audio_only_window_count': sum(w['media_mode'] == 'audio_only' for w in windows),
            'window_strip_count': sum(bool(w.get('strip_path')) for w in windows)} if adaptive else {}),
        'packaging_task_count': len(packaging_tasks),
        'elapsed_seconds': round(time.time() - t0, 3),
        'intro_task': intro_task,
        'packaging_tasks': packaging_tasks,
        'windows': windows,
    }
    _atomic_json(run_dir / 'evidence' / 'perception' / 'plan.json', plan)
    if shadow_targeted:
        shadow = _build_shadow_targeted_plan(
            course_path=course_path,
            run_dir=run_dir,
            sdk=sdk,
            shots=shots,
            cues=cues,
            gaps=gaps,
            voice_doc=voice_doc,
            fade_cands=fade_cands,
            intro_task=intro_task,
            full_windows=windows,
            fps=fps,
            total_frames=total_frames,
        )
        plan['shadow_targeted'] = {
            'path': str((run_dir / 'evidence' / 'perception' / 'shadow-targeted-plan.json').resolve()),
            'targeted_windows': shadow['targeted_windows'],
            'reduction_ratio': shadow['reduction_ratio'],
            'all_interpretation_candidates_covered': shadow['all_interpretation_candidates_covered'],
        }
    return plan


# ---------------------------------------------------------------------------
# Acoustic & phonetic boundary helpers (pure deterministic signal processing)
# ---------------------------------------------------------------------------

def _rms_db(rms: np.ndarray) -> np.ndarray:
    return 20.0 * np.log10(np.maximum(rms.astype(np.float64), 1e-7))


def _find_nearest_valley(
    valleys: list[list[int]],
    target: int,
    lo_bound: int,
    hi_bound: int,
) -> list[int] | None:
    best = None
    best_dist = 10**9
    for va, vb in valleys:
        if vb <= lo_bound or va >= hi_bound:
            continue
        if va <= target <= vb:
            return [va, vb]
        d = min(abs(target - va), abs(target - vb))
        if d < best_dist:
            best_dist = d
            best = [va, vb]
    return best


def _last_voiced_frame_before(db: np.ndarray, pos: int, lo_bound: int, *, thresh_db: float = -38.0) -> AcousticEdge:
    """Scan backwards from pos to find last voiced frame > thresh_db with explicit AcousticEdge status."""
    return find_last_voiced_edge(db, pos, lo_bound, thresh_db=thresh_db)


def _first_voiced_frame_after(
    db: np.ndarray,
    pos: int,
    hi_bound: int,
    *,
    thresh_db: float = -38.0,
    min_run: int = 3,
) -> AcousticEdge:
    """Scan forward from pos to find first sustained energy onset with explicit AcousticEdge status."""
    return find_first_voiced_edge(db, pos, hi_bound, thresh_db=thresh_db, min_run=min_run)


def _walk_back_onset(
    db: np.ndarray,
    anchor_frame: int | None,
    lo_bound: int,
    fps: float,
    *,
    floor_db: float | None = None,
    max_back_s: float = 0.12,
    rise_above_floor_db: float = 4.0,
) -> AcousticEdge:
    """Public module-level onset walk-back returning unified AcousticEdge (never silently returning fallback ints)."""
    return walk_back_onset_edge(
        db,
        anchor_frame,
        lo_bound,
        fps,
        floor_db=floor_db,
        max_back_s=max_back_s,
        rise_above_floor_db=rise_above_floor_db,
    )


_INTERACTIVE_CUE_RE = re.compile(
    r'(\?|？|问一下|问一问|请问|是否|一致吗|对不对|同意吗|有没有|觉得呢|怎么样|怎么看|请.*问|吗[？?。！!]?$)'
)
_INTERACTIVE_TAGS = frozenset({
    'interactive_facilitation',
    'question_to_audience',
    'dialogue_coordination',
})


def _detect_interactive_signals(
    seg: dict,
    all_segments: list[dict],
    raw_events: list[dict],
    cues: list[dict],
    fps: float,
) -> list[str]:
    """D6 P0 multi-signal trigger: identify interpreter segments that may be live Q&A facilitation."""
    sa = int(seg['start'])
    sb = int(seg['end'])
    signals: list[str] = []

    # Signal 1: audience speech or interaction event adjacent within <= 3.0s (follows OR precedes)
    follow_lo = sb - int(round(0.5 * fps))
    follow_hi = sb + int(round(3.0 * fps))
    if any(
        s is not seg
        and not s.get('repeat_interpretation')
        and overlaps(follow_lo, follow_hi, int(s['start']), int(s['end']))
        and (s.get('speaker') == 'audience' or s.get('content_type') == 'interaction')
        for s in all_segments
    ) or any(
        overlaps(follow_lo, follow_hi, int(ev['source_frames'][0]), int(ev['source_frames'][1]))
        and (ev.get('kind') == 'interaction' or ev.get('speaker') == 'audience')
        for ev in raw_events
    ):
        signals.append('audience_follows')

    prec_lo = sa - int(round(3.0 * fps))
    prec_hi = sa + int(round(0.5 * fps))
    if any(
        s is not seg
        and not s.get('repeat_interpretation')
        and overlaps(prec_lo, prec_hi, int(s['start']), int(s['end']))
        and (s.get('speaker') == 'audience' or s.get('content_type') == 'interaction')
        for s in all_segments
    ) or any(
        overlaps(prec_lo, prec_hi, int(ev['source_frames'][0]), int(ev['source_frames'][1]))
        and (ev.get('kind') == 'interaction' or ev.get('speaker') == 'audience')
        for ev in raw_events
    ):
        signals.append('audience_precedes')

    # Signal 2: preceding or boundary-overlapping Chinese cue carries an interrogative / delegation cue
    cue_lo = sa - int(round(4.0 * fps))
    cue_hi = sa + int(round(1.5 * fps))
    if any(
        (
            (cue_lo <= int(c['end']) <= cue_hi)
            or (int(c['start']) <= sa < int(c['end']))
        )
        and _INTERACTIVE_CUE_RE.search(str(c.get('text') or ''))
        for c in cues
    ):
        signals.append('preceding_question_cue')

    # Signal 3: rapid interactive lecturer <-> interpreter/audience exchange (< 2s lecturer turn within +-10s)
    ex_lo = sa - int(round(10.0 * fps))
    ex_hi = sb + int(round(10.0 * fps))
    short_lec_max = int(round(2.0 * fps))
    nearby = [
        s for s in all_segments
        if overlaps(ex_lo, ex_hi, int(s['start']), int(s['end']))
        and s.get('content_type') not in ('silence', 'silence_gap', 'applause', 'laughter')
    ]
    nearby.sort(key=lambda x: (int(x['start']), int(x['end'])))
    for i, mid_s in enumerate(nearby):
        if mid_s.get('speaker') == 'lecturer' and 0 < (int(mid_s['end']) - int(mid_s['start'])) < short_lec_max:
            left_is_other = i > 0 and nearby[i - 1].get('speaker') in ('interpreter', 'audience', 'host')
            right_is_other = (i + 1) < len(nearby) and nearby[i + 1].get('speaker') in ('interpreter', 'audience', 'host')
            if left_is_other and right_is_other:
                signals.append('rapid_interactive_exchange')
                break

    # Signal 4: perception worker explicitly tagged interactive facilitation / coordination
    tag_vals: list[str] = []
    for k in ('content_type', 'interaction_tag', 'tag', 'summary'):
        v = seg.get(k)
        if isinstance(v, str) and v.strip():
            tag_vals.append(v.strip().lower())
    raw_tags = seg.get('tags')
    if isinstance(raw_tags, list):
        tag_vals.extend(str(t).strip().lower() for t in raw_tags if str(t).strip())
    if any(tag in val for val in tag_vals for tag in _INTERACTIVE_TAGS):
        signals.append('llm_interactive_tag')

    return signals


def _snap_exact_shot_start(video_path: str, sc: int, fps: float, total_frames: int) -> int:
    """Verify exact 1-frame camera cut boundary via tiny 5-frame gray8 diff (eliminates PySceneDetect +/-1 frame flash)."""
    lo = max(0, sc - 3)
    hi = min(total_frames, sc + 2)
    n = hi - lo
    if n < 3:
        return sc
    try:
        ts = max(0.0, (lo - 0.5) / fps)
        ff_bin = ffmpeg_env.ffmpeg_bin()
        raw = subprocess.run(
            [
                ff_bin, '-v', 'error', '-nostdin', '-threads', '1',
                '-ss', f'{ts:.6f}', '-i', str(video_path),
                '-an', '-sn', '-frames:v', str(n),
                '-vf', 'scale=64:36,format=gray',
                '-f', 'rawvideo', '-',
            ],
            capture_output=True, check=True, timeout=20,
            env=ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff_bin),
        ).stdout
        fb = 64 * 36
        frames = [np.frombuffer(raw[i * fb:(i + 1) * fb], dtype=np.uint8).astype(np.float32) for i in range(min(n, len(raw) // fb))]
        if len(frames) < 3:
            return sc
        diffs = [float(np.mean(np.abs(frames[i] - frames[i - 1]))) for i in range(1, len(frames))]
        best_i = int(np.argmax(diffs))
        if diffs[best_i] >= 12.0:
            return lo + best_i + 1
    except Exception:
        pass
    return sc


def _refine_left_edge(
    raw_a: int,
    raw_b: int,
    typ: str,
    *,
    db: np.ndarray,
    valleys: list[list[int]],
    ctc_tokens: list[dict],
    shot_cuts: list[int],
    cues: list[dict],
    protected_spans: list[list[int]],
    fps: float,
    total_frames: int,
    video_path: str | None = None,
    edge_info: dict | None = None,
) -> tuple[int, int]:
    """Deterministically lock (release_f, cut_a) using RMS valleys, Omni CTC, anti-micro-leak, and <1s shot-cut pull-back."""
    search_lo = max(1 if typ == 'repeat_interpretation' else 0, raw_a - int(round(1.6 * fps)))
    search_hi = min(raw_b - int(round(0.25 * fps)), raw_a + int(round(1.2 * fps)))

    # Clamp search_lo / hard_lo strictly after any protected event ending near raw_a
    hard_lo = 1 if typ == 'repeat_interpretation' else 0
    for pa, pb in protected_spans:
        if pb <= raw_a + int(round(0.5 * fps)):
            if pb > search_lo:
                search_lo = pb
            if pb > hard_lo:
                hard_lo = pb

    valley = _find_nearest_valley(valleys, raw_a, search_lo, search_hi)
    # Never jump forward >= 0.45s over strong uncaptioned speech, and NEVER jump backward >= 0.35s
    # across loud lecturer speech into an earlier mid-sentence pause (P0-7).
    forward_speech_blocked = False
    backward_speech_blocked = False
    if (
        valley is not None
        and typ == 'repeat_interpretation'
        and valley[0] - raw_a >= int(round(0.45 * fps))
        and not any(overlaps(raw_a, valley[0], c['start'], c['end']) for c in cues)
        and len(db[raw_a:valley[0]]) > 0
        and float(np.max(db[raw_a:valley[0]])) > -28.0
        and float(np.mean(db[raw_a:valley[0]] > -34.0)) >= 0.50
    ):
        valley = None
        forward_speech_blocked = True
    elif (
        valley is not None
        and typ == 'repeat_interpretation'
        and raw_a - valley[1] >= int(round(0.35 * fps))
        and len(db[valley[1]:raw_a]) > 0
        and float(np.max(db[valley[1]:raw_a])) > -30.0
        and float(np.mean(db[valley[1]:raw_a] > -35.0)) >= 0.45
    ):
        valley = None
        backward_speech_blocked = True
    rel_edge = AcousticEdge(frame=None, found=False, status='not_found')
    if valley is not None:
        va, vb = valley
        va_eff = max(va, hard_lo)
        # Last voiced frame right before effective valley start
        rel_edge = _last_voiced_frame_before(db, va_eff, max(0, va_eff - int(round(0.4 * fps))), thresh_db=-38.0)
        release_f = rel_edge.frame if (rel_edge.found and rel_edge.frame is not None) else max(0, va_eff)
        # Keep natural acoustic tail (~3 frames = 60ms) inside silence valley, never crossing hard_lo!
        cut_a = max(hard_lo, min(vb, max(release_f, va_eff + min(3, max(0, (vb - va_eff) // 2)))))
    else:
        # No deep valley: check if [raw_a - 0.6s, raw_a) is loud lecturer speech so argmin doesn't pull back 0.6s into it
        back_lo = max(search_lo, raw_a - int(round(0.6 * fps)))
        if (
            not backward_speech_blocked
            and typ == 'repeat_interpretation'
            and raw_a - back_lo >= int(round(0.20 * fps))
            and len(db[back_lo:raw_a]) > 0
            and float(np.max(db[back_lo:raw_a])) > -30.0
            and float(np.mean(db[back_lo:raw_a] > -35.0)) >= 0.45
        ):
            backward_speech_blocked = True
        # Pick minimum-energy frame near raw_a (stay tight if forward or backward speech blocked)
        w_lo = max(search_lo, raw_a - int(round((0.15 if backward_speech_blocked else 0.6) * fps)))
        w_hi = min(search_hi, raw_a + int(round((0.15 if forward_speech_blocked else 0.6) * fps)))
        if w_hi > w_lo:
            rel_idx = int(np.argmin(db[w_lo:w_hi]))
            cut_a = w_lo + rel_idx
        else:
            cut_a = max(1 if typ == 'repeat_interpretation' else 0, raw_a)
        rel_edge = _last_voiced_frame_before(db, cut_a, max(0, cut_a - int(round(0.4 * fps))), thresh_db=-38.0)
        release_f = rel_edge.frame if (rel_edge.found and rel_edge.frame is not None) else cut_a

    # Anti-Micro-Leak Left Trim:
    # If there is a brief (<= 0.55s) uncaptioned burst right before cut_a separated from earlier retained speech
    # by a clean >= 0.14s silence valley, and preceding cue's substantive speech already ended before that valley,
    # pull cut_a back into that preceding silence valley so tiny 'Uh'/'嗯'/'Now' interpreter fillers don't survive!
    pre_valleys = [
        v for v in valleys
        if (cut_a - int(round(1.0 * fps))) <= v[0] and v[1] < cut_a
        and (v[1] - v[0]) >= int(round(0.14 * fps))
    ]
    if pre_valleys:
        pv = pre_valleys[-1]
        burst_len = cut_a - pv[1]
        # Only pull back if the intervening burst is short (<= 0.55s) and strictly outside protected spans & after any cue body start
        if 0 < burst_len <= int(round(0.55 * fps)):
            in_prot = any(overlaps(pv[0], cut_a, pa, pb) for pa, pb in protected_spans)
            # Check Omni CTC: ensure NO Chinese/Tibetan multi-token burst inside [pv[1], cut_a)
            burst_toks = [t for t in ctc_tokens if pv[1] <= t['frame'] < cut_a]
            has_cjk_or_tib = any(
                any(('\u4e00' <= ch <= '\u9fff') or ('\u0f00' <= ch <= '\u0fff') for ch in (t.get('text') or ''))
                for t in burst_toks
            )
            # Only pull back if it does not cross before a cue start (preserving caption_overhang geometry a < cut_a < b)
            crosses_cue_start = any(pv[0] < c['start'] < cut_a for c in cues)
            if (not in_prot) and (not has_cjk_or_tib) and (not crosses_cue_start):
                cand_a = min(pv[1], pv[0] + min(3, max(0, (pv[1] - pv[0]) // 2)))
                if cand_a > (0 if typ == 'repeat_interpretation' else -1):
                    # Verify overhang geometry if overlapping a cue
                    over_ok = all(c['start'] < cand_a < c['end'] <= raw_b for c in cues if overlaps(cand_a, raw_b, c['start'], c['end']))
                    if over_ok or typ != 'repeat_interpretation':
                        cut_a = cand_a
                        rel_edge = _last_voiced_frame_before(db, pv[0], max(0, pv[0] - int(round(0.3 * fps))), thresh_db=-38.0)
                        release_f = rel_edge.frame if (rel_edge.found and rel_edge.frame is not None) else max(0, pv[0])

    # Anti-Flash <1s Shot-Cut Pull-Back (100% general RC16 picture hygiene):
    # If a camera shot cut `sc` sits < 1.0s before `cut_a` AND [sc, cut_a) has NO retained speech/protected event
    # (only silence/inhale/cough/breath), pull cut_a back to `sc` so we never leave a <1s flash frame!
    near_cuts = [sc for sc in shot_cuts if max(1, cut_a - int(round(1.0 * fps))) <= sc < cut_a]
    for sc in reversed(near_cuts):
        if any(overlaps(sc, cut_a, pa, pb) for pa, pb in protected_spans):
            continue
        if any(sc <= c['start'] < cut_a for c in cues):
            continue
        # Check whether substantive preceding speech ended <= sc + 2 frames:
        # True if there is a silence dip <= -39 dBFS touching [sc - 0.25s, sc + 0.08s] AND no CJK/Tibetan CTC tokens in [sc + 2, cut_a)
        dip_near_sc = any(db[f] <= -39.0 for f in range(max(0, sc - int(round(0.25 * fps))), min(len(db), sc + int(round(0.08 * fps)))))
        post_sc_toks = [t for t in ctc_tokens if sc + 2 <= t['frame'] < cut_a]
        post_sc_cjk_tib = any(
            any(('\u4e00' <= ch <= '\u9fff') or ('\u0f00' <= ch <= '\u0fff') for ch in (t.get('text') or ''))
            for t in post_sc_toks
        )
        # Also reject pull-back if [sc, cut_a) has strong continuous speech (> -28 dBFS for > 55% of frames)
        seg_db = db[sc:cut_a]
        strong_ratio = float(np.mean(seg_db > -28.0)) if len(seg_db) else 0.0
        over_ok = (
            all(c['start'] < sc < c['end'] <= raw_b for c in cues if overlaps(sc, raw_b, c['start'], c['end']))
            if typ == 'repeat_interpretation'
            else not any(overlaps(sc, raw_b, c['start'], c['end']) for c in cues)
        )
        if dip_near_sc and (not post_sc_cjk_tib) and strong_ratio < 0.55 and over_ok:
            # Always snap directly to scenes.json PTS-verified shot cut `sc` (never sc+1 which creates a 1-frame sliver!)
            cut_a = sc
            sc_rel_edge = _last_voiced_frame_before(db, cut_a, max(0, cut_a - int(round(0.5 * fps))), thresh_db=-38.0)
            if sc_rel_edge.found and sc_rel_edge.frame is not None:
                rel_edge = sc_rel_edge
                release_f = min(release_f, sc_rel_edge.frame)
            else:
                release_f = min(release_f, cut_a)
            break

    # Also snap to a shot cut sitting cleanly inside the silence valley right after cut_a (e.g. cut_a=195, shot_cut=200 inside same valley)
    valley_at_a = next((v for v in valleys if v[0] <= cut_a <= v[1]), None)
    if valley_at_a is not None:
        in_val_cuts = [sc for sc in shot_cuts if cut_a <= sc <= min(valley_at_a[1], release_f + int(round(0.30 * fps)))]
        if in_val_cuts:
            sc = in_val_cuts[0]
            over_ok = (
                all(c['start'] < sc < c['end'] <= raw_b for c in cues if overlaps(sc, raw_b, c['start'], c['end']))
                if typ == 'repeat_interpretation'
                else not any(overlaps(sc, raw_b, c['start'], c['end']) for c in cues)
            )
            if over_ok:
                cut_a = sc

    # Final safety clamps (never cross preceding protected event hard_lo!)
    cut_a = max(hard_lo, cut_a)
    if typ == 'repeat_interpretation':
        cut_a = max(1, cut_a)
    release_f = max(0, min(release_f, cut_a))
    # Cap retained_postroll strictly <= 1.8s (frozen speech_junctions.py requires <= 2.0s)
    max_post = int(round(1.8 * fps))
    if cut_a - release_f > max_post:
        release_f = cut_a - max_post
    if edge_info is not None:
        edge_info['release_edge'] = rel_edge.to_dict()
    return int(release_f), int(cut_a)


def _refine_right_edge(
    cut_a: int,
    raw_b: int,
    typ: str,
    *,
    db: np.ndarray,
    valleys: list[list[int]],
    ctc_tokens: list[dict],
    shot_cuts: list[int],
    cues: list[dict],
    protected_spans: list[list[int]],
    voice_matches: list[dict],
    next_retained_start: int | None,
    fps: float,
    total_frames: int,
    edge_info: dict | None = None,
) -> tuple[int, int]:
    """Deterministically lock (cut_b, next_onset_f) with CAM++ anti-truncation guard & explicit AcousticEdge status."""
    b_est = raw_b
    voiceprint_ambiguous = False

    # 1. CAM++ Voiceprint Anti-Truncation Guard (general P0-2!):
    # Never stop a repeat_interpretation delete inside a strong uncaptioned interpreter voiceprint run.
    if typ == 'repeat_interpretation' and voice_matches:
        mid_tol = max(15, int(round(0.5 * fps)))
        for vm in sorted(voice_matches, key=lambda r: r['start']):
            scores = vm.get('scores') or []
            if not scores:
                continue
            margin = float(vm.get('best_margin') or 0.0)
            va, vb = int(vm['start']), int(vm['end'])
            if overlaps(b_est - mid_tol, b_est + mid_tol, va, vb) and margin < 0.06:
                voiceprint_ambiguous = True
            if scores[0][0] != 'interpreter' or margin < 0.06:
                continue
            if va < b_est + mid_tol and (vb - b_est) >= mid_tol:
                # Only extend across [b_est, vb) if uncaptioned & unprotected
                if (not any(overlaps(b_est, vb, c['start'], c['end']) for c in cues)
                        and not any(overlaps(b_est, vb, pa, pb) for pa, pb in protected_spans)):
                    b_est = min(total_frames, vb)

    # Bound search before any protected span starting near/after b_est
    hard_hi = total_frames
    for pa, pb in protected_spans:
        if pa >= cut_a + int(round(0.3 * fps)) and pa < hard_hi:
            if pa >= b_est - int(round(0.8 * fps)):
                hard_hi = min(hard_hi, pa)

    # Also bound before the next cue's voiced start (do not chop into following cue body)
    next_cues = [c for c in cues if c['start'] >= cut_a and c['end'] > b_est - int(round(0.5 * fps))]
    next_cue = next((c for c in next_cues if c['start'] >= b_est - int(round(1.0 * fps))), None)

    search_lo = max(cut_a + int(round(0.25 * fps)), b_est - int(round(1.2 * fps)))
    search_hi = min(hard_hi, b_est + int(round(2.2 * fps)))
    if next_cue is not None:
        # Don't search deep inside the next cue past its first 1.5s
        search_hi = min(search_hi, next_cue['start'] + int(round(1.5 * fps)))

    valley = _find_nearest_valley(valleys, b_est, search_lo, search_hi)
    interp_end_edge = AcousticEdge(frame=None, found=False, status='not_found')
    if valley is not None:
        va, vb = valley
        # Guard against pulling back into an internal breath pause inside repeat_interpretation speech
        # when b_est directly abuts a protected event (e.g. laughter/applause starting with no deep silence gap):
        # if [vb, b_est) contains >=0.35s of loud uncaptioned non-lecturer speech, do not abandon it!
        if (
            typ == 'repeat_interpretation'
            and hard_hi <= b_est + int(round(0.15 * fps))
            and (b_est - vb) >= int(round(0.35 * fps))
            and not any(overlaps(vb, b_est, c['start'], c['end']) for c in cues)
            and not any(overlaps(vb, b_est, pa, pb) for pa, pb in protected_spans)
        ):
            seg_db = db[max(0, vb):min(len(db), b_est)]
            loud_speech = (
                len(seg_db) >= int(round(0.35 * fps))
                and float(np.max(seg_db)) > -28.0
                and float(np.mean(seg_db > -34.0)) >= 0.30
            )
            strong_lecturer = any(
                overlaps(vb, b_est, int(vm['start']), int(vm['end']))
                and (vm.get('scores') or [])
                and vm['scores'][0][0] == 'lecturer'
                and float(vm.get('best_margin') or 0.0) >= 0.08
                for vm in (voice_matches or [])
            )
            if loud_speech and not strong_lecturer:
                valley = None
    if valley is not None:
        va, vb = valley
        # First sustained speech onset right at/after valley end (explicit AcousticEdge!)
        onset_edge = _first_voiced_frame_after(db, max(va, vb - 2), min(total_frames, vb + int(round(1.5 * fps))), thresh_db=-38.0, min_run=3)
        interp_end_edge = _last_voiced_frame_before(db, va, max(cut_a, va - int(round(0.3 * fps))), thresh_db=-38.0)
        interp_end = interp_end_edge.frame if (interp_end_edge.found and interp_end_edge.frame is not None) else max(cut_a, va)
        next_onset_f = onset_edge.frame if (onset_edge.found and onset_edge.frame is not None) else min(total_frames, vb)
        # Snap to a shot cut inside the clean silence valley if present!
        valley_cuts = [sc for sc in shot_cuts if max(cut_a + 5, interp_end) <= sc <= next_onset_f]
        if valley_cuts:
            cut_b = valley_cuts[-1]
        elif onset_edge.found and onset_edge.frame is not None:
            # W5 (Decision 2A): zero artificial lead=4f subtraction! Walk back gently to soft consonant onset.
            wb = _walk_back_onset(db, onset_edge.frame, max(interp_end, va), fps)
            cut_b = max(interp_end, wb.frame if (wb.found and wb.frame is not None) else onset_edge.frame)
            next_onset_f = cut_b
        else:
            cut_b = max(interp_end, min(vb, next_onset_f))
    else:
        # No deep valley: pick minimum energy point near b_est (stay tight near hard_hi when abutting protected event)
        near_back = int(round(0.25 * fps)) if hard_hi <= b_est + int(round(0.15 * fps)) else int(round(0.5 * fps))
        w_lo = max(search_lo, b_est - near_back)
        w_hi = min(search_hi, b_est + int(round(0.5 * fps)))
        # Include b_est itself when w_hi == b_est so an exact dip at hard_hi is eligible
        hi_incl = min(len(db), w_hi + 1) if w_hi == hard_hi else min(len(db), w_hi)
        cut_b = (w_lo + int(np.argmin(db[w_lo:hi_incl]))) if hi_incl > w_lo else min(hard_hi, b_est)
        onset_edge = _first_voiced_frame_after(db, cut_b, min(total_frames, cut_b + int(round(1.0 * fps))), thresh_db=-38.0, min_run=2)
        next_onset_f = onset_edge.frame if (onset_edge.found and onset_edge.frame is not None) else min(total_frames, cut_b)

    if voiceprint_ambiguous and onset_edge.status == 'found':
        onset_edge = AcousticEdge(
            frame=onset_edge.frame,
            found=onset_edge.found,
            status='voiceprint_ambiguous',
            peak_db=onset_edge.peak_db,
            floor_db=onset_edge.floor_db,
        )

    # Phase 3 W2: allow symmetric caption_head_overhang (<= 2s silent cue head) ONLY when onset_edge is verified
    # and [cue.start, cut_b) is genuinely silent (max dB <= -38); otherwise preserve safe pull-back to cue.start!
    max_head_trim_f = int(round(2.0 * fps))
    allow_head_overhang = (
        typ == 'repeat_interpretation'
        and onset_edge.found
        and onset_edge.status == 'found'
    )
    head_overhang_cues: list[dict] = []
    blocking_heads: list[int] = []
    for c in cues:
        ca, cb = c['start'], c['end']
        if cut_a <= ca < cut_b < cb:
            head_len = cut_b - ca
            head_silent = (len(db[ca:cut_b]) == 0) or (float(np.max(db[ca:cut_b])) <= -38.0)
            if allow_head_overhang and 0 < head_len <= max_head_trim_f and cut_b <= next_onset_f < cb and head_silent:
                head_overhang_cues.append({
                    'cue_id': str(c['id']),
                    'baseline_range': [ca, cb],
                    'measured_caption_speech_start_frame': int(next_onset_f),
                })
            else:
                blocking_heads.append(ca)
    if blocking_heads and cut_b <= next_onset_f:
        cut_b = min(blocking_heads)
        head_overhang_cues = [h for h in head_overhang_cues if h['baseline_range'][0] < cut_b]
        # P0-9: recompute next_onset_f from pulled-back cut_b so no false pre_speech_gap is created on spoken cues!
        re_onset = _first_voiced_frame_after(db, cut_b, min(total_frames, cut_b + int(round(1.5 * fps))), thresh_db=-38.0, min_run=2)
        if re_onset.found and re_onset.frame is not None:
            next_onset_f = re_onset.frame
            onset_edge = re_onset
        else:
            next_onset_f = cut_b

    # Strictly clamp cut_b <= next_onset_f <= hard_hi
    next_onset_f = min(total_frames, max(cut_b, next_onset_f))
    cut_b = min(cut_b, hard_hi, next_onset_f)
    # If cut reaches within <= 0.6s of EOF with no remaining cues/protected events, snap cleanly to EOF
    if total_frames - cut_b <= int(round(0.6 * fps)) and not any(c['end'] > cut_b for c in cues) and not any(pb > cut_b for _pa, pb in protected_spans):
        cut_b = total_frames
        next_onset_f = total_frames
        onset_edge = AcousticEdge(frame=total_frames, found=True, status='found')
    if edge_info is not None:
        edge_info['onset_edge'] = onset_edge.to_dict()
        edge_info['interp_end_edge'] = interp_end_edge.to_dict()
        edge_info['voiceprint_ambiguous'] = voiceprint_ambiguous
        edge_info['caption_head_overhang_cues'] = head_overhang_cues
    return int(cut_b), int(next_onset_f)


@dataclass(frozen=True)
class AdjudicationContext:
    """Explicit read-only input context for all adjudicate() phases (v3 P0-3).

    Preserves native dict/list/ndarray semantics (no list->tuple distortion) while marking
    numpy acoustic arrays read-only (write=False) and retaining exact rational fps (Fraction).
    """
    course_path: Path
    run_dir: Path
    perc_dir: Path
    course: dict
    sdk: dict
    plan: dict
    shots: list[dict]
    shot_cuts: list[int]
    cues: list[dict]
    fps: Fraction
    total_frames: int
    pcm: np.ndarray
    rms: np.ndarray
    db: np.ndarray
    valleys: list[dict]
    ctc_tokens: list[dict]
    voice_matches: list[dict]


def _load_adjudication_context(course_path: Path, run_dir: Path) -> AdjudicationContext:
    """Load course, SDK, perception plan, and required acoustic arrays (fail-closed if PCM missing)."""
    course = load(course_path)
    fps = parse_fps_fraction(course['source']['rate'])
    total_frames = int(course['source']['frames'])
    sdk = load(run_dir / '01.sdk.json')
    scenes = load(run_dir / 'scenes.json')
    shots = scenes['shots']
    shot_cuts = [int(s['start']) for s in shots[1:]]
    cues_raw = frame_cues(check_source(course), fps, total_frames)
    cues = [{'id': str(c.id), 'start': int(a), 'end': int(b), 'text': ' '.join(c.lines)} for a, b, c in cues_raw]

    perc_dir = run_dir / 'evidence' / 'perception'
    plan_p = perc_dir / 'plan.json'
    require(plan_p.is_file(), f'Missing {plan_p}; run boundary_adjudicator.py plan-perception first')
    plan = parse_perception_plan(load(plan_p)) if course.get('content_route') else load(plan_p)
    require(plan.get('baseline_fingerprint') == sdk['fingerprint'], 'perception plan baseline_fingerprint mismatch')
    if plan.get('window_strategy'):
        require(plan.get('scenes_sha256') == sha(run_dir / 'scenes.json'), 'perception plan scenes changed; replan Stage 2')
        require(plan['total_frames'] == total_frames and parse_fps_fraction(plan['rate']) == fps,
                'perception plan source grid changed; replan Stage 2')

    ac_dir = run_dir / 'evidence' / 'acoustics'
    pcm_p = ac_dir / 'source-mix.npy'
    if not pcm_p.is_file():
        raise FileNotFoundError(
            f'Missing required acoustic PCM file {pcm_p}; silent fallback to np.zeros(0) is forbidden'
        )
    pcm = np.load(pcm_p)
    rms = np.load(ac_dir / 'source-frame-rms.npy')
    pcm.setflags(write=False)
    rms.setflags(write=False)
    db = _rms_db(rms)
    db.setflags(write=False)
    valleys = (load(ac_dir / 'silence-valleys.json') if (ac_dir / 'silence-valleys.json').is_file() else {}).get('valleys', [])
    ctc_doc = load(ac_dir / 'boundary-ctc.json') if (ac_dir / 'boundary-ctc.json').is_file() else {'boundaries': {}}
    ctc_tokens = sorted(
        [tk for b_info in (ctc_doc.get('boundaries') or {}).values() for tk in (b_info.get('tokens') or [])],
        key=lambda x: x['frame'],
    )
    vs_p = run_dir / 'evidence' / 'decisions' / 'same-course-voice-scores.json'
    voice_matches = (load(vs_p) if vs_p.is_file() else {}).get('voice_matches', [])
    return AdjudicationContext(
        course_path=course_path, run_dir=run_dir, perc_dir=perc_dir,
        course=course, sdk=sdk, plan=plan, shots=shots, shot_cuts=shot_cuts,
        cues=cues, fps=fps, total_frames=total_frames,
        pcm=pcm, rms=rms, db=db, valleys=valleys,
        ctc_tokens=ctc_tokens, voice_matches=voice_matches,
    )


def _covering_windows(
    win_records: list[dict], fps: float | Fraction, a: int, b: int, *, strict_left: bool = False,
) -> tuple[list[int], list[str], list[str]]:
    """Find minimal covering perception window(s) for interval [a, b)."""
    fps_f = float(fps)
    need_a = max(0, a - 1) if (strict_left and a > 0) else a
    singles = [w for w in win_records if w['source_frames'][0] <= need_a and b <= w['source_frames'][1]]
    if singles:
        w = min(singles, key=lambda x: x['source_frames'][1] - x['source_frames'][0])
        return w['source_frames'], [w['window_id']], [w['obs_path']]
    hits = [w for w in win_records if overlaps(need_a, max(need_a + 1, b), w['source_frames'][0], w['source_frames'][1])]
    if not hits:
        hits = [win_records[0]]
    u_lo = min(w['source_frames'][0] for w in hits)
    u_hi = max(w['source_frames'][1] for w in hits)
    pad_loc = max(5, int(round(1.5 * fps_f)))
    t_lo = max(u_lo, min(need_a, a - pad_loc))
    t_hi = min(u_hi, max(b, b + pad_loc))
    if strict_left and a > 0 and t_lo >= a:
        t_lo = max(u_lo, a - 1)
    if t_hi <= b and b < u_hi:
        t_hi = min(u_hi, b + 1)
    return [t_lo, t_hi], [w['window_id'] for w in hits], [w['obs_path'] for w in hits]


def _load_verified_local_obs(
    run_dir: Path, subdir_name: str, pattern: str, *, course: dict | None = None,
) -> list[tuple[Path, dict]]:
    """Load local followup observations from evidence/<subdir_name> with mandatory three-way SHA256."""
    d = run_dir / 'evidence' / subdir_name
    if not d.is_dir():
        return []
    from content_contract import require_observation_policy
    loaded: list[tuple[Path, dict]] = []
    for p in sorted(d.glob(pattern)):
        if p.name.startswith('._'):
            continue
        rec = load(p)
        if course and course.get('content_route'):
            require_observation_policy(course, rec)
        verify_observation_media(rec, None, context=f'{subdir_name}/{p.name}', obs_path=p, run_dir=run_dir)
        res = rec.get('result') if isinstance(rec.get('result'), dict) else rec
        loaded.append((p.resolve(), res))
    return loaded


def _resolve_local_onset(
    onset_resolutions: list[tuple[Path, dict]], cut_id: str, cut_b: int,
) -> tuple[Path, dict] | None:
    """Match a local onset observation strictly by boundary_frame (falling back to cut_id only if boundary_frame absent)."""
    for op, ores in onset_resolutions:
        bf = ores.get('boundary_frame')
        if bf is not None and abs(int(bf) - int(cut_b)) <= 2:
            return op, ores
    for op, ores in onset_resolutions:
        if ores.get('boundary_frame') is None and ores.get('cut_id') == cut_id:
            return op, ores
    return None


def _phase1a_load_window_observations(ctx: AdjudicationContext) -> dict:
    """Phase 1a: Load and verify every planned window observation (three-way live disk SHA256 + explicit bools)."""
    fps_f = float(ctx.fps)
    win_records: list[dict] = []
    raw_segments: list[dict] = []
    unclipped_segments: list[dict] = []
    raw_events: list[dict] = []
    dialogue_transitions: list[dict] = []
    models_used: set[str] = set()
    backends_used: set[str] = set()
    issues: list[dict] = []
    from content_contract import require_observation_policy

    for w in ctx.plan['windows']:
        wid = w['window_id']
        obs_p = ctx.perc_dir / f'obs-{wid}.json'
        if not obs_p.is_file():
            issues.append({'window_id': wid, 'reason': f'missing observation file {obs_p.name}'})
            continue
        rec = load(obs_p)
        res = rec.get('result') if isinstance(rec.get('result'), dict) else rec
        audio_only = w.get('media_mode') == 'audio_only'
        if audio_only:
            lo, hi = w['source_frames']
            require(any(s.get('class') == 'lecturer' and s['start'] <= lo < hi <= s['end'] for s in ctx.shots),
                    f'{wid}: audio-only review must be inside one Stage 1 lecturer shot')
        require_observation_policy(getattr(ctx, 'course', {}), rec)
        try:
            verify_observation_media(
                rec,
                window_media_hashes(w, context=f'stage2 window {wid}'),
                context=f'stage2 window {wid}',
                require_all_expected=True,
                strict_exact_set=audio_only,
                obs_path=obs_p,
                run_dir=ctx.run_dir,
            )
        except ObservationIntegrityError as exc:
            issues.append({'window_id': wid, 'reason': str(exc)})
            continue
        if res.get('audio_observed') is not True:
            issues.append({'window_id': wid, 'reason': 'audio_observed is not true'})
            continue
        if res.get('boundary_clear') is not True:
            issues.append({'window_id': wid, 'reason': 'boundary_clear is not true', 'uncertainties': res.get('uncertainties')})
            continue

        lo, hi = w['source_frames']
        c0, c1 = w['core_frames']
        if w.get('window_kind') == 'regular':
            spans = merge_ranges([
                [max(c0, lo + round(float(seg['start_s']) * fps_f)),
                 min(c1, lo + round(float(seg['end_s']) * fps_f))]
                for seg in res['segments']
                if float(seg['end_s']) > (c0 - lo) / fps_f and float(seg['start_s']) < (c1 - lo) / fps_f
            ])
            # Rounded model timestamps can differ slightly at the edges. Full core
            # coverage must still be accounted for by speech, silence or an event.
            if not spans or any(b - a > round(0.75 * fps_f) for a, b in remaining(c0, c1, spans)):
                issues.append({'window_id': wid, 'reason': 'regular-course observation does not account for the core'})
                continue
        models_used.add(str(rec.get('model') or 'flash'))
        backends_used.add(str(rec.get('backend') or 'subscription'))
        win_records.append({
            'window_id': wid,
            'core_frames': [c0, c1],
            'source_frames': [lo, hi],
            'obs_path': str(obs_p.resolve()),
            'obs_sha256': sha(obs_p),
            'wav_path': w['wav_path'],
            'wav_sha256': w['wav_sha256'],
            **({k: w[k] for k in ('strip_path', 'strip_sha256') if k in w}),
            **({'media_mode': 'audio_only'} if audio_only else {}),
            'audio_observed': require_explicit_bool(res, 'audio_observed', context=f'window {wid}'),
            'boundary_clear': require_explicit_bool(res, 'boundary_clear', context=f'window {wid}'),
            'subtitle_audio_consistent': require_explicit_bool(res, 'subtitle_audio_consistent', context=f'window {wid}'),
        })

        cue_spans_all = [[int(c['start']), int(c['end'])] for c in ctx.cues]
        langs_cfg: dict[str, Any] = {}
        if isinstance(ctx.course, dict):
            if isinstance(ctx.course.get('languages'), dict):
                langs_cfg.update(ctx.course['languages'])
            if isinstance(ctx.course.get('source_languages'), dict):
                langs_cfg.update(ctx.course['source_languages'])
        sl_path = ctx.run_dir / 'source-languages.json'
        if sl_path.is_file():
            try:
                sl_doc = load(sl_path)
                if isinstance(sl_doc, dict) and isinstance(sl_doc.get('languages'), dict):
                    langs_cfg.update(sl_doc['languages'])
            except Exception:
                pass

        def _extract_lang_set(val) -> set[str]:
            if isinstance(val, str):
                s = val.strip().lower()
                return {s} if s and s != 'none' else set()
            if isinstance(val, dict):
                s = str(val.get('code') or '').strip().lower()
                return {s} if s and s != 'none' else set()
            if isinstance(val, list):
                out: set[str] = set()
                for x in val:
                    out |= _extract_lang_set(x)
                return out
            return set()

        lec_langs = _extract_lang_set(langs_cfg.get('lecturer'))
        sub_langs = _extract_lang_set(langs_cfg.get('subtitle'))
        interp_langs = _extract_lang_set(langs_cfg.get('interpreter'))

        for seg in res.get('segments') or []:
            s_a = lo + int(round(float(seg.get('start_s', 0.0)) * fps_f))
            s_b = lo + int(round(float(seg.get('end_s', 0.0)) * fps_f))
            u_a, u_b = max(lo, min(hi, s_a)), max(lo, min(hi, s_b))
            ctype = str(seg.get('content_type') or 'speech').strip().lower()
            is_rep = bool(seg.get('repeat_interpretation')) or ctype == 'repeat_interpretation'
            ov_ret = bool(seg.get('overlaps_with_retained')) or ctype == 'overlap_interpretation'
            if ov_ret:
                is_rep = False
                ctype = 'overlap_interpretation'
            spk = _norm_role(seg.get('speaker'), seg.get('language'), is_rep and not ov_ret)
            # Safety net: uncaptioned consecutive interpreter speech in the interpreter's target language
            # (e.g. translating an audience member's Chinese question into English for the hall) is
            # still repeat interpretation even if the multimodal model only set repeat_interpretation=true
            # for lecturer replies. Never promote protected interactions, overlaps, or captioned segments;
            # when interp_langs is known, require seg_lang in interp_langs so third languages are not mispromoted.
            if (
                spk == 'interpreter'
                and not ov_ret
                and not is_rep
                and ctype not in PROTECTED_CONTENT_TYPES
                and ctype not in ('silence', 'silence_gap', 'none')
                and (u_b - u_a) >= int(round(1.0 * fps_f))
            ):
                seg_lang = str(seg.get('language') or '').strip().lower()
                if interp_langs:
                    is_interp_lang = seg_lang in interp_langs
                elif lec_langs or sub_langs:
                    is_interp_lang = bool(seg_lang) and seg_lang != 'none' and seg_lang not in (lec_langs | sub_langs)
                else:
                    is_interp_lang = False
                if is_interp_lang:
                    uncap_f = sum(rb - ra for ra, rb in remaining(u_a, u_b, cue_spans_all))
                    if uncap_f >= int(round(0.6 * (u_b - u_a))):
                        is_rep = True
                        ctype = 'repeat_interpretation'
            seg_base = {
                'raw_start': u_a, 'raw_end': u_b,
                'speaker': spk, 'language': seg.get('language'),
                'content_type': ctype, 'repeat_interpretation': is_rep,
                'overlaps_with_retained': ov_ret,
                'interaction_tag': seg.get('interaction_tag') or seg.get('tag'),
                'tags': seg.get('tags') if isinstance(seg.get('tags'), list) else [],
                'summary': (seg.get('summary') or seg.get('reason') or f'{spk} {ctype}').strip(),
                'window_id': wid, 'obs_path': str(obs_p.resolve()), 'audio_only': audio_only,
            }
            if u_b > u_a:
                unclipped_segments.append({'start': u_a, 'end': u_b, **seg_base})
            ca, cb = max(c0, min(c1, s_a)), max(c0, min(c1, s_b))
            if cb > ca:
                raw_segments.append({'start': ca, 'end': cb, **seg_base})

        for ev in res.get('events') or []:
            ea = max(lo, min(hi, lo + int(round(float(ev.get('start_s', 0.0)) * fps_f))))
            eb = max(lo, min(hi, lo + int(round(float(ev.get('end_s', 0.0)) * fps_f))))
            if eb <= ea or not (c0 <= (ea + eb) / 2.0 <= c1):
                continue
            ek_raw = str(ev.get('kind') or 'interaction').strip().lower()
            ev_sum = (ev.get('summary') or ev.get('reason') or f'现场{ek_raw}').strip()
            if 'archiv' in ek_raw or '资料' in ek_raw or '录像' in ek_raw:
                ek = 'archival_playback'
            else:
                er_k = _er_classify_protected_audio(
                    raw_kind=ek_raw,
                    summary=ev_sum,
                    language=str(ev.get('language') or ''),
                    lecturer_lang=(next(iter(lec_langs)) if lec_langs else 'zh'),
                )
                if er_k in ('laughter', 'applause', 'mantra', 'tibetan_recitation'):
                    ek = er_k
                else:
                    ek = 'interaction'
            raw_events.append({
                'source_frames': [ea, eb], 'kind': ek, 'reported_kind': ek_raw,
                'speaker': _norm_role(ev.get('speaker') or ('audience' if ek in ('laughter', 'applause') else 'other')),
                'summary': ev_sum,
                'window_id': wid, 'obs_path': str(obs_p.resolve()),
            })

        for dt in res.get('dialogue_transitions') or []:
            df = lo + int(round(float(dt.get('time_s', 0.0)) * fps_f))
            if c0 <= df < c1:
                dialogue_transitions.append({
                    'source_frame': df, 'mode_before': dt.get('mode_before'),
                    'mode_after': dt.get('mode_after'),
                    'speech_evidence': dt.get('speech_evidence') or '',
                    'visual_evidence': '' if audio_only else (dt.get('visual_evidence') or ''),
                    **({'visual_review_pending': True} if audio_only else {}),
                    'window_id': wid, 'obs_path': str(obs_p.resolve()),
                })

    require(not issues, f'Perception observations incomplete or uncertain: {json.dumps(issues, ensure_ascii=False)}')
    return {
        'win_records': win_records,
        'win_by_id': {w['window_id']: w for w in win_records},
        'raw_segments': raw_segments,
        'unclipped_segments': unclipped_segments,
        'raw_events': raw_events,
        'dialogue_transitions': dialogue_transitions,
        'models_used': sorted(models_used),
        'backends_used': sorted(backends_used),
    }


def _phase1b_resolve_window_conflicts(ctx: AdjudicationContext, win_res: dict) -> dict:
    """Phase 1b: Detect overlapping-window conflicts, apply obs-conflict-*.json non-destructively, verify coverage."""
    raw_segments = list(win_res['raw_segments'])
    raw_events = list(win_res['raw_events'])
    win_records = win_res['win_records']
    conflicts = detect_segment_conflicts(win_res['unclipped_segments'], fps=float(ctx.fps))

    if conflicts:
        conf_dir = ctx.run_dir / 'evidence' / 'conflict-review'
        conf_resolutions: list[tuple[Path, dict]] = []
        if conf_dir.is_dir():
            from content_contract import require_observation_policy
            ctx_course = getattr(ctx, 'course', None)
            for cp in sorted(conf_dir.glob('obs-conflict-*.json')):
                if cp.name.startswith('._'):
                    continue
                crec = load(cp)
                if isinstance(ctx_course, dict) and ctx_course.get('content_route'):
                    require_observation_policy(ctx_course, crec)
                verify_observation_media(crec, None, context=f'conflict-review/{cp.name}', obs_path=cp, run_dir=ctx.run_dir)
                cres = crec.get('result') if isinstance(crec.get('result'), dict) else crec
                csf = cres.get('source_frames')
                if (
                    cres.get('audio_observed') is True
                    and isinstance(csf, list) and len(csf) == 2 and all(type(x) is int for x in csf) and csf[0] < csf[1]
                    and isinstance(cres.get('resolved_repeat_interpretation'), bool)
                    and str(cres.get('resolved_speaker') or '').strip()
                    and str(cres.get('resolved_content_type') or '').strip()
                    and str(cres.get('reason') or '').strip()
                ):
                    conf_resolutions.append((cp.resolve(), cres))

        unresolved_conflicts = []
        for cf in conflicts:
            ca, cb = int(cf['source_frames'][0]), int(cf['source_frames'][1])
            matched_cf = next(
                ((cp, cres) for cp, cres in conf_resolutions if int(cres['source_frames'][0]) <= ca and cb <= int(cres['source_frames'][1])),
                None,
            )
            if matched_cf is None:
                unresolved_conflicts.append(cf)
                continue
            cp, cres = matched_cf
            ctype = str(cres['resolved_content_type']).strip().lower()
            ov_ret = bool(cres.get('overlaps_with_retained')) or ctype == 'overlap_interpretation'
            is_rep = (bool(cres['resolved_repeat_interpretation']) or ctype == 'repeat_interpretation') and not ov_ret
            if ov_ret:
                ctype = 'overlap_interpretation'
            spk = _norm_role(cres.get('resolved_speaker'), cres.get('resolved_language'), is_rep and not ov_ret)
            wid_ref = (cf.get('windows') or [win_records[0]['window_id']])[0]
            reason_txt = str(cres.get('reason') or f'conflict resolved: {spk} {ctype}').strip()

            sliced_segs = []
            for seg in raw_segments:
                if not overlaps(seg['start'], seg['end'], ca, cb):
                    sliced_segs.append(seg)
                else:
                    if seg['start'] < ca:
                        sliced_segs.append({**seg, 'end': ca, 'raw_end': min(seg['raw_end'], ca)})
                    if seg['end'] > cb:
                        sliced_segs.append({**seg, 'start': cb, 'raw_start': max(seg['raw_start'], cb)})
            sliced_segs.append({
                'start': ca, 'end': cb, 'raw_start': ca, 'raw_end': cb,
                'speaker': spk, 'language': cres.get('resolved_language'),
                'content_type': ctype, 'repeat_interpretation': is_rep,
                'overlaps_with_retained': ov_ret, 'interaction_tag': cres.get('interaction_tag'),
                'tags': [], 'summary': reason_txt, 'window_id': wid_ref, 'obs_path': str(cp),
            })
            raw_segments = sliced_segs
            sliced_events = []
            for ev in raw_events:
                ea, eb = int(ev['source_frames'][0]), int(ev['source_frames'][1])
                if not overlaps(ea, eb, ca, cb):
                    sliced_events.append(ev)
                else:
                    if ea < ca:
                        sliced_events.append({**ev, 'source_frames': [ea, ca]})
                    if eb > cb:
                        sliced_events.append({**ev, 'source_frames': [cb, eb]})
            raw_events = sliced_events
            if ctype in ('applause', 'laughter', 'archival_playback', 'interaction'):
                raw_events.append({
                    'source_frames': [ca, cb], 'kind': ctype, 'speaker': spk,
                    'summary': reason_txt, 'window_id': wid_ref, 'obs_path': str(cp),
                })

        if unresolved_conflicts:
            _atomic_json(ctx.run_dir / 'evidence' / 'pending-reviews.json', {
                'schema': 'pending-reviews-v1',
                'remediation_status': PIPELINE_REMEDIATION_STATUS,
                'baseline_fingerprint': ctx.sdk['fingerprint'],
                'items': unresolved_conflicts,
            })
            raise ObservationIntegrityError(
                f'Conflicting overlapping window observations ({len(unresolved_conflicts)}); refusing union pass: '
                + json.dumps(unresolved_conflicts[:5], ensure_ascii=False)
            )
        pend_p = ctx.run_dir / 'evidence' / 'pending-reviews.json'
        if pend_p.is_file():
            try:
                old_pend = load(pend_p)
                kept_items = [it for it in (old_pend.get('items') or []) if it.get('kind') != 'observation_conflict']
                if len(kept_items) != len(old_pend.get('items') or []):
                    _atomic_json(pend_p, {
                        'schema': 'pending-reviews-v1',
                        'remediation_status': PIPELINE_REMEDIATION_STATUS,
                        'baseline_fingerprint': ctx.sdk['fingerprint'],
                        'count': len(kept_items),
                        'items': kept_items,
                    })
            except Exception:
                pass

    core_cov = merge_ranges([w['core_frames'] for w in win_records])
    require(core_cov == [[0, ctx.total_frames]], f'Window cores do not cover [0, {ctx.total_frames}]: {core_cov}')
    return {
        **win_res,
        'raw_segments': raw_segments,
        'raw_events': raw_events,
    }


def _measure_opening_lumas(ctx: AdjudicationContext, start_f: int, end_f: int) -> dict[int, float]:
    """Read per-frame gray8 luma on [start_f, end_f) from cached fade_candidates or local video."""
    if end_f <= start_f:
        return {}
    out: dict[int, float] = {}
    intro_task = ((getattr(ctx, 'plan', None) or {}).get('intro_task') or {})
    for fc in intro_task.get('fade_candidates') or []:
        for row in fc.get('luma_samples') or []:
            try:
                out[int(row['frame'])] = float(row['mean_luma'])
            except (KeyError, TypeError, ValueError):
                continue
    if all(f in out for f in range(start_f, end_f)):
        return {f: out[f] for f in range(start_f, end_f)}

    course_doc = getattr(ctx, 'course', None) or {}
    video_path = ((course_doc.get('source') or {}).get('path')) or ''
    if not video_path:
        return out
    vp = Path(str(video_path))
    if not vp.is_file():
        return out
    fps_f = float(getattr(ctx, 'fps', 50.0))
    span_end = min(end_f, start_f + 300)
    try:
        if vp.stat().st_size > 100:
            ts = max(0.0, start_f / fps_f)
            n = span_end - start_f
            ff_bin = ffmpeg_env.ffmpeg_bin()
            raw = subprocess.run(
                [
                    ff_bin, '-nostdin', '-v', 'error', '-threads', '2',
                    '-ss', f'{ts:.9f}', '-i', str(vp),
                    '-map', '0:v:0', '-an', '-sn', '-frames:v', str(n),
                    '-vf', 'scale=128:72,format=gray', '-pix_fmt', 'gray',
                    '-f', 'rawvideo', 'pipe:1',
                ],
                capture_output=True, check=True, timeout=30,
                env=ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff_bin),
            ).stdout
            fb_bytes = 128 * 72
            count = min(n, len(raw) // fb_bytes)
            if count > 0:
                arr = np.frombuffer(raw[:count * fb_bytes], dtype=np.uint8).reshape(count, 72, 128).astype(np.float32)
                lumas = arr.mean(axis=(1, 2))
                for i in range(count):
                    out[start_f + i] = round(float(lumas[i]), 2)
                return out
    except Exception:
        pass
    try:
        for row in _scan_luma_range(str(vp), start_f, span_end, fps_f):
            out[int(row['frame'])] = float(row['mean_luma'])
    except Exception:
        pass
    return out


def _resolve_course_opening_dark_exit(
    ctx: AdjudicationContext,
    *,
    fa: int,
    fb: int,
    observed_bright_frame: int,
    first_aud_ref: int | None,
    iscope_hi: int,
) -> dict[str, Any]:
    """Course-only pre-detection trimming silent dark fade tails before Stage 6 opening_black_fade_leak."""
    if _resolve_course_video_category(getattr(ctx, 'course', None)) != 'course':
        return {'fb': fb, 'first_aud_eff': first_aud_ref}

    fps_f = float(getattr(ctx, 'fps', 50.0))
    total_f = int(getattr(ctx, 'total_frames', iscope_hi))
    cues = getattr(ctx, 'cues', None) or []
    first_sub_start = min((int(c['start']) for c in cues), default=total_f)
    open_len = min(max(0, total_f - fb), int(round(1.5 * fps_f)))
    uncap_prefix = min(open_len, max(0, first_sub_start - fb))
    min_black_n = max(4, int(round(0.10 * fps_f)))
    if uncap_prefix < min_black_n:
        return {'fb': fb, 'first_aud_eff': first_aud_ref}

    probe_hi = min(first_sub_start, fb + uncap_prefix, observed_bright_frame, iscope_hi)
    if probe_hi <= fb:
        return {'fb': fb, 'first_aud_eff': first_aud_ref}
    luma_by_f = _measure_opening_lumas(ctx, fb, probe_hi)
    black_run = 0
    for f in range(fb, probe_hi):
        if f not in luma_by_f:
            break
        if float(luma_by_f[f]) < 12.0:
            black_run += 1
        else:
            break
    if black_run < min_black_n:
        return {'fb': fb, 'first_aud_eff': first_aud_ref}

    cand_fb = min(fb + black_run, first_sub_start, observed_bright_frame, iscope_hi - 1)
    if cand_fb <= fb:
        return {'fb': fb, 'first_aud_eff': first_aud_ref}

    db = getattr(ctx, 'db', None)
    if db is None or len(db) < cand_fb:
        return {'fb': fb, 'first_aud_eff': first_aud_ref}
    ctc_tokens = getattr(ctx, 'ctc_tokens', None) or []
    voiced_idx = [f for f in range(fb, cand_fb) if float(db[f]) > -38.0]
    ctc_hits = [int(tk['frame']) for tk in ctc_tokens if fb <= int(tk['frame']) < cand_fb]
    speech_blockers = sorted(set(voiced_idx) | set(ctc_hits))
    if not speech_blockers:
        max_db = round(float(np.max(db[fb:cand_fb])), 2)
        first_aud_eff = max(first_aud_ref, cand_fb) if first_aud_ref is not None else cand_fb
        return {
            'fb': cand_fb,
            'first_aud_eff': first_aud_eff,
            'silent_dark_tail_trimmed': True,
            'raw_first_required_audio_frame': first_aud_ref,
            'verified_dark_exit_frame': cand_fb,
            'max_trimmed_audio_db': max_db,
            'opening_dark_speech_overlap': False,
        }

    first_voiced = speech_blockers[0]
    rem_black = black_run - (first_voiced - fb)
    if first_voiced > fb and rem_black < min_black_n:
        max_db = round(float(np.max(db[fb:first_voiced])), 2)
        first_aud_eff = max(first_aud_ref, first_voiced) if first_aud_ref is not None else first_voiced
        return {
            'fb': first_voiced,
            'first_aud_eff': first_aud_eff,
            'silent_dark_tail_trimmed': True,
            'partial_silent_dark_trim': True,
            'raw_first_required_audio_frame': first_aud_ref,
            'verified_dark_exit_frame': first_voiced,
            'max_trimmed_audio_db': max_db,
            'opening_dark_speech_overlap': False,
        }

    return {
        'fb': fb,
        'first_aud_eff': first_aud_ref,
        'opening_dark_speech_overlap': True,
    }


def _expected_packaging_media(task_dict: dict) -> dict[str, str]:
    """Build strict expected {path: sha256} map via evidence_integrity.resolve_packaging_expected_media."""
    entries = resolve_packaging_expected_media(task_dict, require_existing_for_fallback=True)
    return {e['path']: e['sha256'] for e in entries}


def _adjudicate_opening_packaging(ctx: AdjudicationContext) -> list[dict]:
    """Adjudicate opening packaged_intro and source_fade cuts from obs-intro.json."""
    opening_cuts: list[dict] = []
    if not ctx.plan.get('intro_task'):
        return opening_cuts
    intro_obs_p = ctx.perc_dir / 'obs-intro.json'
    require(intro_obs_p.is_file(), f'Missing opening observation {intro_obs_p}; run intro perception worker first')
    irec = load(intro_obs_p)
    ires = irec.get('result') if isinstance(irec.get('result'), dict) else irec
    itask = ctx.plan['intro_task']
    verify_observation_media(
        irec,
        {itask['wav_path']: itask['wav_sha256'], itask['strip_path']: itask['strip_sha256']},
        context='stage2 intro',
        require_all_expected=True,
        obs_path=intro_obs_p,
        run_dir=ctx.run_dir,
    )
    iscope = itask['source_frames']
    if ires.get('packaging_observed') is True:
        last_pkg = int(ires['last_packaging_frame'])
        first_ret = int(ires['first_retained_frame'])
        first_aud = int(ires.get('first_required_audio_frame', first_ret))
        if (
            ires.get('source_fade_observed') is True
            and ires.get('fade_start_frame') is not None
            and last_pkg < int(ires['fade_start_frame']) < first_ret
        ):
            first_ret = int(ires['fade_start_frame'])
        elif (
            ires.get('source_fade_observed') is True
            and ires.get('fade_start_frame') is not None
            and ires.get('host_or_gift_in_intro') is False
        ):
            fa_cand = int(ires['fade_start_frame'])
            # Merge sandwiched uncaptioned/pre-speech opening title cards [first_ret, fade_start_frame)
            # directly into opening-packaged-intro so a title slide between montage and fade-in is never left uncut.
            if (
                first_ret < fa_cand <= first_aud < iscope[1]
                and not any(overlaps(first_ret, fa_cand, c['start'], c['end']) for c in ctx.cues)
            ):
                first_ret = fa_cand
                last_pkg = fa_cand - 1
        intro_aud_ok = ires.get('audio_observed') is True
        intro_frame_ok = ires.get('frame_accurate_observed') is True
        require(
            0 <= last_pkg < first_ret <= first_aud < iscope[1]
            and ires.get('host_or_gift_in_intro') is False
            and intro_frame_ok and intro_aud_ok,
            'Invalid packaged_intro observation '
            '(requires 0 <= last_packaging_frame < first_retained_frame <= first_required_audio_frame < scope[1], '
            f'host_or_gift_in_intro=False, audio_observed=True, frame_accurate_observed=True): {ires}',
        )
        opening_cuts.append({
            'id': 'opening-packaged-intro', 'source_frames': [0, first_ret],
            'purpose': 'packaged_intro', 'speaker': 'other', 'reviewed_range': iscope,
            'window_ids': ['intro'], 'obs_paths': [str(intro_obs_p.resolve())],
            'last_packaging_frame': last_pkg, 'first_retained_frame': first_ret,
            'first_required_audio_frame': first_aud,
            'retained_opening_role': _norm_role(ires.get('retained_opening_role') or 'lecturer'),
            'host_intro_and_gifts_preserved': bool(ires.get('host_or_gift_in_intro') is False),
            'packaging_absent_after_cut': bool(last_pkg < first_ret),
            'frame_accurate': intro_frame_ok, 'packaging_confirmed': bool(ires.get('packaging_observed') is True),
            'audio_observed': intro_aud_ok, 'boundary_verified': bool(intro_aud_ok and intro_frame_ok),
            'audio_basis': ires.get('summary') or '逐帧核准片头包装退场，未切现场主持/主讲/赠礼',
            'picture_basis': ires.get('picture_summary') or ires.get('summary') or '逐帧核准片头包装退场',
            'semantic_basis': ires.get('summary') or '片头包装及摘录音乐，非正文发言，精准删至首个现场帧',
        })
    if ires.get('source_fade_observed') is True:
        fa, fb = int(ires['fade_start_frame']), int(ires['first_stable_bright_frame'])
        first_aud_ref = int(ires['first_required_audio_frame']) if ires.get('first_required_audio_frame') is not None else None
        observed_bright_frame = fb
        # Audio always bounds the trim, including old visual-priority observations.
        safe_limits = [int(c['start']) for c in ctx.cues[:1]]
        if first_aud_ref is not None:
            safe_limits.append(first_aud_ref)
        if safe_limits:
            fb = min(fb, *safe_limits)
        if opening_cuts and fb <= opening_cuts[-1]['source_frames'][1]:
            fa = fb
        elif opening_cuts and fa < opening_cuts[-1]['source_frames'][1]:
            fa = opening_cuts[-1]['source_frames'][1]
        dark_res: dict[str, Any] = {'fb': fb, 'first_aud_eff': first_aud_ref}
        if fa <= fb < observed_bright_frame:
            dark_res = _resolve_course_opening_dark_exit(
                ctx,
                fa=fa,
                fb=fb,
                observed_bright_frame=observed_bright_frame,
                first_aud_ref=first_aud_ref,
                iscope_hi=int(iscope[1]),
            )
            fb = int(dark_res['fb'])
        eff_first_aud_ref = dark_res.get('first_aud_eff', first_aud_ref)
        if dark_res.get('silent_dark_tail_trimmed') and opening_cuts and opening_cuts[-1].get('id') == 'opening-packaged-intro':
            if int(opening_cuts[-1].get('first_required_audio_frame', 0)) < fb:
                opening_cuts[-1]['first_required_audio_frame'] = fb
        crosses_first_aud = bool(eff_first_aud_ref is not None and fb > eff_first_aud_ref)
        if fa < fb:
            fade_aud_ok = ires.get('audio_observed') is True
            fade_pic_ok = ires.get('stable_picture_verified') is True
            fade_frame_ok = ires.get('frame_accurate_observed') is True
            require(
                0 <= fa < fb < iscope[1] and fade_pic_ok and fade_frame_ok and fade_aud_ok,
                f'Invalid source_fade observation (requires audio_observed=True, stable_picture_verified=True, frame_accurate_observed=True): {ires}',
            )
            first_cue = min(ctx.cues, key=lambda c: c['start']) if ctx.cues else None
            crosses_cue = bool(first_cue and fb > int(first_cue['start']))
            overlapping_cues = [
                {k: c.get(k) for k in ('id', 'start', 'end', 'text')}
                for c in ctx.cues if overlaps(fa, fb, c['start'], c['end'])
            ]
            needs_human = False
            fade_rec = {
                'id': 'opening-source-fade', 'source_frames': [fa, fb],
                'purpose': 'source_fade', 'speaker': 'other', 'reviewed_range': iscope,
                'window_ids': ['intro'], 'obs_paths': [str(intro_obs_p.resolve())],
                'first_stable_bright_frame': observed_bright_frame, 'stable_picture_verified': fade_pic_ok,
                'audio_preserving_cut': fb < observed_bright_frame,
                'retained_audio_frame': fb if fb < observed_bright_frame else None,
                'crosses_first_required_audio': crosses_first_aud,
                'first_required_audio_frame': eff_first_aud_ref,
                'clipped_audio_frames': max(0, fb - max(fa, eff_first_aud_ref)) if crosses_first_aud else 0,
                'crosses_first_subtitle': crosses_cue,
                'overlapping_subtitles': overlapping_cues,
                'allow_audio_clip_confirmed': ires.get('allow_audio_clip_confirmed') is True,
                'needs_human_review': needs_human,
                'visual_boundary_verified': True,
                'frame_accurate': fade_frame_ok, 'audio_observed': fade_aud_ok,
                'boundary_verified': not needs_human,
                'audio_basis': ires.get('fade_summary') or '仅裁切首音前淡入前缀，保留完整开场原声',
                'picture_basis': ires.get('fade_summary') or f'稳定亮帧为 {observed_bright_frame}；裁切止于 {fb} 以保留首音',
                'semantic_basis': ires.get('fade_summary') or f'淡入裁切止于 {fb}，首音与字幕完整保留',
            }
            if dark_res.get('silent_dark_tail_trimmed'):
                fade_rec['silent_dark_tail_trimmed'] = True
                fade_rec['raw_first_required_audio_frame'] = dark_res.get('raw_first_required_audio_frame')
                fade_rec['verified_dark_exit_frame'] = dark_res.get('verified_dark_exit_frame')
                fade_rec['max_trimmed_audio_db'] = dark_res.get('max_trimmed_audio_db')
                if dark_res.get('partial_silent_dark_trim'):
                    fade_rec['partial_silent_dark_trim'] = True
            if dark_res.get('opening_dark_speech_overlap'):
                fade_rec['opening_dark_speech_overlap'] = True
            opening_cuts.append(fade_rec)
        elif dark_res.get('opening_dark_speech_overlap') and opening_cuts:
            opening_cuts[-1]['opening_dark_speech_overlap'] = True
    return opening_cuts


def _phase2_adjudicate_packaging(ctx: AdjudicationContext) -> dict:
    """Phase 2: Adjudicate opening packaged_intro/source_fade and W4 mid-lecture packaging tasks."""
    opening_cuts = _adjudicate_opening_packaging(ctx)
    mid_packaging_cuts: list[dict] = []
    pending: list[dict] = []

    opening_end = max((c['source_frames'][1] for c in opening_cuts), default=0)

    followup_plan_p = ctx.perc_dir / 'packaging-followup-plan.json'
    followup_tasks_by_id: dict[str, dict] = {}
    if followup_plan_p.is_file():
        fplan = load(followup_plan_p)
        for ft in fplan.get('tasks') or []:
            if isinstance(ft, dict) and ft.get('task_id'):
                followup_tasks_by_id[str(ft['task_id'])] = ft

    for pt in ctx.plan.get('packaging_tasks') or []:
        tid = str(pt.get('task_id') or '')
        if tid == 'intro' or pt.get('kind') == 'opening_intro':
            continue
        pkg_obs_p = ctx.perc_dir / f'obs-{tid}.json'
        if not pkg_obs_p.is_file():
            pending.append({
                'kind': 'packaging_review', 'priority': 'P0', 'task_id': tid,
                'packaging_kind': pt.get('kind'), 'candidate_range': pt.get('candidate_range'),
                'source_frames': pt.get('source_frames'),
                'wav_path': pt.get('wav_path'), 'strip_path': pt.get('strip_path'),
                **({'strip_paths': pt['strip_paths']} if pt.get('strip_paths') else {}),
                'reason': f'Missing mid-clip packaging observation {pkg_obs_p.name} (W4)',
            })
            continue
        prec = load(pkg_obs_p)
        ft = followup_tasks_by_id.get(tid)
        expected_media = None
        if ft is not None:
            ft_exp = _expected_packaging_media(ft)
            if ft_exp:
                expected_media = ft_exp
        if expected_media is None:
            expected_media = _expected_packaging_media(pt)
        verify_observation_media(
            prec, expected_media,
            context=f'stage2 packaging {tid}', require_all_expected=True,
            strict_exact_set=True,
            obs_path=pkg_obs_p, run_dir=ctx.run_dir,
        )
        pres = prec.get('result') if isinstance(prec.get('result'), dict) else prec
        pscope = pt['source_frames']
        try:
            validate_mid_packaging_obs(pres, scope=pscope, context=f'stage2 packaging {tid}')
        except ContractViolationError as exc:
            pending.append({
                'kind': 'packaging_review', 'priority': 'P0', 'task_id': tid,
                'packaging_kind': pt.get('kind'), 'candidate_range': pt.get('candidate_range'),
                'source_frames': pscope, 'wav_path': pt.get('wav_path'), 'strip_path': pt.get('strip_path'),
                'reason': f'Invalid or unrecognized mid-clip packaging observation in {pkg_obs_p.name}: {exc}',
            })
            continue
        pdec = str(pres.get('decision') or '').strip().lower()
        paud_ok = pres.get('audio_observed') is True
        pframe_ok = pres.get('frame_accurate_observed') is True
        if pdec == 'chapter_card':
            if pres.get('cut_start_frame') is not None and pres.get('cut_end_frame') is not None:
                ca, cb = int(pres['cut_start_frame']), int(pres['cut_end_frame'])
            else:
                ca, cb = int(pres['delete_range'][0]), int(pres['delete_range'][1])
            mid_packaging_cuts.append({
                'id': f'pkg-{tid}-chapter-card', 'source_frames': [ca, cb],
                'purpose': 'chapter_card', 'speaker': 'none', 'actual_speakers': ['none'],
                'user_authorized_trim': True, 'packaging_caption_only': bool(pres.get('packaging_caption_only', False)),
                **({'prerecorded_end_card': True} if pt.get('kind') == 'outro_packaging'
                   and pres.get('prerecorded_end_card') is True else {}),
                'reviewed_range': pscope, 'window_ids': [tid], 'obs_paths': [str(pkg_obs_p.resolve())],
                'audio_observed': paud_ok, 'boundary_verified': bool(paud_ok and pframe_ok),
                'audio_basis': pres.get('summary') or f'中段章节包装卡 [{ca},{cb}) 原声核查无正文发言',
                'picture_basis': pres.get('picture_summary') or pres.get('summary') or f'逐帧核准中段章节包装卡 [{ca},{cb})',
                'semantic_basis': pres.get('summary') or f'中段章节包装卡 [{ca},{cb})，非现场开示正文，精准删除',
            })
        elif pdec == 'source_fade':
            fa, fb = int(pres['fade_start_frame']), int(pres['first_stable_bright_frame'])
            fpic_ok = pres.get('stable_picture_verified') is True
            mid_packaging_cuts.append({
                'id': f'pkg-{tid}-source-fade', 'source_frames': [fa, fb],
                'purpose': 'source_fade', 'speaker': 'other',
                'reviewed_range': pscope, 'window_ids': [tid], 'obs_paths': [str(pkg_obs_p.resolve())],
                'first_stable_bright_frame': fb, 'stable_picture_verified': fpic_ok,
                'frame_accurate': pframe_ok, 'audio_observed': paud_ok,
                'boundary_verified': bool(paud_ok and fpic_ok and pframe_ok),
                'audio_basis': pres.get('fade_summary') or pres.get('summary') or f'中段源片渐黑 [{fa},{fb}) 核查无正文损失',
                'picture_basis': pres.get('fade_summary') or pres.get('summary') or f'逐帧亮度核准渐黑至首个稳定亮帧 {fb}',
                'semantic_basis': pres.get('fade_summary') or pres.get('summary') or f'遵循源片渐黑例外，删至首个稳定亮帧 {fb}',
            })

    return {
        'opening_cuts': opening_cuts,
        'opening_end': opening_end,
        'mid_packaging_cuts': mid_packaging_cuts,
        'pending': pending,
    }


def _check_packaging_audio_conflicts(win_res, pkg_res, plan=None):
    """A dedicated card verdict can override text heuristics, never explicit live audio."""
    keep = []
    for cut in pkg_res['mid_packaging_cuts']:
        if cut.get('purpose') != 'chapter_card':
            keep.append(cut)
            continue
        a, b = cut['source_frames']
        # Only an independently observed non-live card can remove prerecorded
        # playback. Ordinary instructional inserts remain protected everywhere
        # else, and an explicit live segment/event always blocks this exception.
        archive_spans = merge_ranges([
            [max(a, s['start']), min(b, s['end'])]
            for s in win_res['raw_segments']
            if s.get('content_type') == 'archival_playback'
            and s.get('speaker') in ('other', 'none')
            and not s.get('overlaps_with_retained')
            and overlaps(a, b, s['start'], s['end'])
        ]) if ((cut.get('packaging_caption_only') is True or cut.get('prerecorded_end_card') is True)
               and cut.get('audio_observed') is True
               and cut.get('boundary_verified') is True) else []

        def is_card_playback(kind, lo, hi):
            return (kind == 'archival_playback' and bool(archive_spans)
                    and not remaining(max(a, lo), min(b, hi), archive_spans))

        conflicts = [s for s in win_res['raw_segments']
                     if overlaps(a, b, s['start'], s['end'])
                     and not (s.get('speaker') in ('other', 'none')
                              and not s.get('overlaps_with_retained')
                              and is_card_playback(s.get('content_type'), s['start'], s['end']))
                     and (s.get('content_type') in PROTECTED_CONTENT_TYPES
                          or s.get('overlaps_with_retained')
                          or (s.get('content_type') == 'speech'
                              and s.get('speaker') in ('lecturer', 'host', 'audience')))]
        conflicts += [e for e in win_res['raw_events']
                      if e.get('reported_kind', e.get('kind')) in PROTECTED_CONTENT_TYPES
                      and overlaps(a, b, *e['source_frames'])
                      and not is_card_playback(e.get('reported_kind', e.get('kind')), *e['source_frames'])]
        if conflicts:
            tid = next(iter(cut.get('window_ids') or []), cut['id'])
            task = next((t for t in (plan or {}).get('packaging_tasks', []) if t.get('task_id') == tid), {})
            pkg_res['pending'].append({'kind': 'packaging_review', 'priority': 'P0',
                'task_id': tid, 'source_frames': task.get('source_frames', [a, b]),
                'candidate_range': [a, b], 'packaging_kind': task.get('kind'),
                'wav_path': task.get('wav_path'), 'strip_path': task.get('strip_path'),
                'cut_id': cut['id'],
                'reason': '包装判定与明确现场发言/念诵/互动观察冲突，须局部复核，不能覆盖原声保护'})
        else:
            keep.append(cut)
    pkg_res['mid_packaging_cuts'] = keep


def _phase3_collect_protected_and_candidates(
    ctx: AdjudicationContext,
    win_res: dict,
    opening_end: int,
    inter_resolutions: list[tuple[Path, dict]],
) -> dict:
    """Phase 3: Collect protected_spans and merge raw deletable candidates with D6 interactive Q&A gate."""
    fps_f = float(ctx.fps)
    raw_segments = sorted(win_res['raw_segments'], key=lambda s: (s['start'], s['end']))
    raw_events = list(win_res['raw_events'])
    pending: list[dict] = []

    protected_spans = [ev['source_frames'] for ev in raw_events]
    is_course = _resolve_course_video_category(getattr(ctx, 'course', None)) == 'course'
    if is_course:
        protected_spans.extend([shot['start'], shot['end']] for shot in ctx.shots
                               if shot.get('insert_kind') == 'tea_drinking')
    for seg in raw_segments:
        visual_sip = is_course and not seg.get('audio_only') and 'tea_drinking' in seg.get('tags', [])
        if visual_sip or seg['content_type'] in PROTECTED_CONTENT_TYPES or seg['overlaps_with_retained']:
            # P0-10: use trimmed core/conflict-resolved [start, end], NEVER untrimmed raw_start/raw_end!
            protected_spans.append([int(seg['start']), int(seg['end'])])
    # P0-11: also protect verified Tibetan recitation / mantra spans from being cut in Phase 4!
    lang_info_p3 = _er_resolve_course_languages(getattr(ctx, 'course', None), getattr(ctx, 'run_dir', None))
    for tev in detect_protected_tibetan_and_mantra_events(raw_segments, ctx.cues, fps_f, lecturer_lang=lang_info_p3['lecturer']):
        protected_spans.append(list(tev['source_frames']))
    protected_spans = merge_ranges(protected_spans)

    raw_dels: list[dict] = []
    for seg in raw_segments:
        if seg['end'] <= opening_end:
            continue
        sa, sb = max(opening_end, seg['start']), seg['end']
        if sb <= sa:
            continue
        is_del = (seg['repeat_interpretation'] and not seg['overlaps_with_retained']) or (
            seg['content_type'] in ('subtitle_gap_cleanup', 'silence_gap') and seg['speaker'] in ('none', 'other')
        )
        if not is_del:
            continue
        if seg.get('audio_only'):
            continue
        typ = 'repeat_interpretation' if seg['repeat_interpretation'] else 'subtitle_gap_cleanup'

        extra_obs_paths: list[str] = []
        if typ == 'repeat_interpretation':
            inter_sigs = _detect_interactive_signals(seg, raw_segments, raw_events, ctx.cues, fps_f)
            if inter_sigs:
                matched_inter = None
                for ip, ires in inter_resolutions:
                    isf = ires.get('source_frames')
                    if isinstance(isf, list) and len(isf) == 2 and overlaps(sa, sb, int(isf[0]), int(isf[1])):
                        matched_inter = (ip, ires)
                        break
                if matched_inter is not None:
                    ip, ires = matched_inter
                    dec = str(ires.get('decision') or '').strip().lower()
                    if dec == 'keep_interaction':
                        raw_events.append({
                            'source_frames': [sa, sb], 'kind': 'interaction', 'speaker': 'interpreter',
                            'summary': str(ires.get('reason') or seg['summary']).strip(),
                            'window_id': seg['window_id'], 'obs_path': str(ip),
                        })
                        protected_spans = merge_ranges([*protected_spans, [sa, sb]])
                        continue
                    elif dec == 'delete_repeat':
                        extra_obs_paths.append(str(ip))
                    else:
                        pending.append({
                            'kind': 'interactive_chain_review', 'priority': 'P0',
                            'source_frames': [sa, sb], 'window_id': seg['window_id'], 'signals': inter_sigs,
                            'reason': f'obs-inter decision invalid ({dec!r}); requires explicit keep_interaction or delete_repeat',
                        })
                        continue
                else:
                    pending.append({
                        'kind': 'interactive_chain_review', 'priority': 'P0',
                        'source_frames': [sa, sb], 'window_id': seg['window_id'],
                        'obs_path': seg['obs_path'], 'signals': inter_sigs, 'summary': seg['summary'],
                        'reason': f'D6 interactive Q&A signals triggered ({", ".join(inter_sigs)}); routed for explicit Agent review before deletion',
                    })
                    continue

        for ra, rb in remaining(sa, sb, protected_spans):
            if rb - ra >= int(round(0.20 * fps_f)):
                raw_dels.append({
                    'start': ra, 'end': rb, 'purpose': typ, 'summary': seg['summary'],
                    'window_ids': [seg['window_id']], 'obs_paths': [seg['obs_path'], *extra_obs_paths],
                })

    raw_dels.sort(key=lambda r: (r['start'], r['end']))
    merged_dels: list[dict] = []
    merge_tol = int(round(1.0 * fps_f))
    interp_pause_tol = int(round(4.0 * fps_f))
    for d in raw_dels:
        if merged_dels:
            prev = merged_dels[-1]
            gap_between = d['start'] - prev['end']
            both_interp = (prev['purpose'] == 'repeat_interpretation' and d['purpose'] == 'repeat_interpretation')
            tol = interp_pause_tol if both_interp else merge_tol
            if gap_between <= tol:
                has_prot = any(overlaps(prev['end'], d['start'], pa, pb) for pa, pb in protected_spans)
                has_cue = any(overlaps(prev['end'], d['start'], c['start'], c['end']) for c in ctx.cues)
                has_retained_seg = (
                    gap_between > 0
                    and any(
                        overlaps(prev['end'], d['start'], s['start'], s['end'])
                        and not s.get('repeat_interpretation')
                        and s.get('content_type') not in ('silence', 'silence_gap')
                        for s in raw_segments
                    )
                )
                if not has_prot and not has_cue and not has_retained_seg:
                    prev['end'] = max(prev['end'], d['end'])
                    if d['purpose'] == 'repeat_interpretation':
                        prev['purpose'] = 'repeat_interpretation'
                    if d['summary'] not in prev['summary']:
                        prev['summary'] = prev['summary'] + '；' + d['summary']
                    for wid in d['window_ids']:
                        if wid not in prev['window_ids']:
                            prev['window_ids'].append(wid)
                    for op in d['obs_paths']:
                        if op not in prev['obs_paths']:
                            prev['obs_paths'].append(op)
                    continue
        merged_dels.append(d)

    return {
        'raw_segments': raw_segments,
        'raw_events': raw_events,
        'protected_spans': protected_spans,
        'merged_dels': merged_dels,
        'pending': pending,
    }


def _coalesce_touching_speech_cuts(
    cuts: list[dict], cut_meta: dict[str, dict], cues: list[dict],
) -> tuple[list[dict], dict[str, dict]]:
    """Coalesce adjacent zero-gap same-purpose speech cuts without enclosed cues and enforce non-overlap."""
    coalesced: list[dict] = []
    out_meta = {k: dict(v) for k, v in cut_meta.items()}
    for c in cuts:
        c_copy = dict(c)
        if coalesced:
            prev = coalesced[-1]
            pa, pb = int(prev['source_frames'][0]), int(prev['source_frames'][1])
            ca, cb = int(c_copy['source_frames'][0]), int(c_copy['source_frames'][1])
            if (
                pb == ca
                and prev.get('purpose') == c_copy.get('purpose')
                and prev.get('purpose') in ('repeat_interpretation', 'subtitle_gap_cleanup')
                and not any(pa <= cue['start'] and cue['end'] <= cb for cue in cues)
            ):
                prev['source_frames'] = [pa, cb]
                ps = prev.get('reviewed_range') or [pa, pb]
                cs = c_copy.get('reviewed_range') or [ca, cb]
                prev['reviewed_range'] = [min(int(ps[0]), int(cs[0])), max(int(ps[1]), int(cs[1]))]
                prev['window_ids'] = list(dict.fromkeys([*(prev.get('window_ids') or []), *(c_copy.get('window_ids') or [])]))
                prev['obs_paths'] = list(dict.fromkeys([*(prev.get('obs_paths') or []), *(c_copy.get('obs_paths') or [])]))
                prev['actual_next_onset_frame'] = c_copy.get('actual_next_onset_frame', cb)
                prev['onset_edge'] = c_copy.get('onset_edge')
                prev['next_speaker'] = c_copy.get('next_speaker', prev.get('next_speaker'))
                prev['audio_observed'] = bool(prev.get('audio_observed') and c_copy.get('audio_observed'))
                prev['boundary_verified'] = bool(prev.get('boundary_verified') and c_copy.get('boundary_verified'))
                if c_copy.get('semantic_basis') and c_copy['semantic_basis'] not in (prev.get('semantic_basis') or ''):
                    prev['semantic_basis'] = f"{prev.get('semantic_basis', '')}；{c_copy['semantic_basis']}"
                rel_f = prev.get('actual_substantive_end_frame', pa)
                nxt_on = prev.get('actual_next_onset_frame', cb)
                prev['audio_basis'] = f'独立多模态原声听辨 + 20ms Omni CTC + 逐帧RMS静音谷 + CAM++声纹联合核定（收音={rel_f}, 删区=[{pa},{cb}), 下句起声={nxt_on}）：{prev["semantic_basis"]}'
                prev['picture_basis'] = f'删口前后原帧采样图与镜头切点核对无闪帧/错画：{prev["semantic_basis"]}'
                pid, cid = str(prev['id']), str(c_copy['id'])
                pm, cm = out_meta.get(pid, {}), out_meta.get(cid, {})
                out_meta[pid] = {
                    'next_seg': cm.get('next_seg'),
                    'cut_aud_ok': bool(pm.get('cut_aud_ok') and cm.get('cut_aud_ok')),
                    'cut_bnd_ok': bool(pm.get('cut_bnd_ok') and cm.get('cut_bnd_ok')),
                }
                continue
        coalesced.append(c_copy)

    for a_c, b_c in zip(coalesced, coalesced[1:]):
        require(a_c['source_frames'][1] <= b_c['source_frames'][0], f'Overlapping cuts: {a_c["id"]} vs {b_c["id"]}')
    return coalesced, out_meta


def _snap_cut_flash_edges(
    ctx: AdjudicationContext,
    win_records: list[dict],
    cand_res: dict,
    *,
    release_f: int,
    cut_a: int,
    cut_b: int,
    next_onset_f: int,
    typ: str,
) -> tuple[int, int, int, int]:
    """Eliminate <=0.45s truncated-shot flash slivers on BOTH left and right edges of repeat_interpretation cuts."""
    if typ != 'repeat_interpretation' or cut_a >= cut_b:
        return release_f, cut_a, cut_b, next_onset_f
    fps_f = float(ctx.fps)
    flash_f = int(round(0.45 * fps_f))
    min_reaction_keep_f = int(round(0.80 * fps_f))
    raw_segments = cand_res['raw_segments']
    raw_events = cand_res['raw_events']
    shots = ctx.shots or []

    def _no_retained_speech_in(a: int, b: int) -> bool:
        if any(overlaps(a, b, c['start'], c['end']) for c in ctx.cues):
            return False
        return not any(
            overlaps(a, b, s['start'], s['end'])
            and (
                s.get('overlaps_with_retained')
                or (
                    not s.get('repeat_interpretation')
                    and s.get('content_type') not in ('laughter', 'applause', 'silence', 'silence_gap')
                )
            )
            for s in raw_segments
        )

    # 1) Right-edge anti-flash snap: deleted majority of ending shot, <=0.45s tail left before shot cut
    end_shot = next((sh for sh in shots if int(sh['start']) < cut_b < int(sh['end'])), None)
    if end_shot is not None:
        sh_a, sh_b = int(end_shot['start']), int(end_shot['end'])
        tail_len = sh_b - cut_b
        del_in_shot = cut_b - max(cut_a, sh_a)
        if 0 < tail_len <= flash_f and del_in_shot > tail_len and sh_b <= ctx.total_frames and _no_retained_speech_in(cut_b, sh_b):
            ov_ev = [ev for ev in raw_events if overlaps(cut_b, sh_b, ev['source_frames'][0], ev['source_frames'][1])]
            if all(ev.get('kind') in ('laughter', 'applause') and (int(ev['source_frames'][1]) - sh_b) >= min_reaction_keep_f for ev in ov_ev):
                snap_scope, _, _ = _covering_windows(win_records, ctx.fps, cut_a, sh_b, strict_left=True)
                if snap_scope[0] < cut_a < sh_b <= snap_scope[1]:
                    cut_b = sh_b
                    next_onset_f = max(next_onset_f, sh_b)

    # 2) Left-edge anti-flash snap: deleted majority of starting shot, <=0.45s head left after shot cut
    start_shot = next((sh for sh in shots if int(sh['start']) < cut_a < int(sh['end'])), None)
    if start_shot is not None:
        sh_a, sh_b = int(start_shot['start']), int(start_shot['end'])
        head_len = cut_a - sh_a
        del_in_shot = min(cut_b, sh_b) - cut_a
        if 0 < head_len <= flash_f and del_in_shot > head_len and sh_a > 0 and _no_retained_speech_in(sh_a, cut_a):
            ov_ev = [ev for ev in raw_events if overlaps(sh_a, cut_a, ev['source_frames'][0], ev['source_frames'][1])]
            if all(ev.get('kind') in ('laughter', 'applause') and (sh_a - int(ev['source_frames'][0])) >= min_reaction_keep_f for ev in ov_ev):
                snap_scope, _, _ = _covering_windows(win_records, ctx.fps, sh_a, cut_b, strict_left=True)
                if snap_scope[0] < sh_a < cut_b <= snap_scope[1]:
                    cut_a = sh_a
                    release_f = min(release_f, sh_a)

    return release_f, cut_a, cut_b, next_onset_f


def _phase4_refine_and_coalesce_cuts(
    ctx: AdjudicationContext, win_res: dict, pkg_res: dict, cand_res: dict,
) -> dict:
    """Phase 4: Refine every deletable cut boundary via RMS/CTC/CAM++/shot-cuts and coalesce touching cuts."""
    fps_f = float(ctx.fps)
    cuts = [dict(c) for c in pkg_res['opening_cuts']]
    cuts.sort(key=lambda c: c['source_frames'])
    cut_meta: dict[str, dict] = {}
    mid_packaging_cuts = pkg_res['mid_packaging_cuts']
    protected_spans = cand_res['protected_spans']
    raw_segments = cand_res['raw_segments']
    win_records = win_res['win_records']
    win_by_id = win_res['win_by_id']

    for idx, d in enumerate(cand_res['merged_dels']):
        raw_a, raw_b, typ = d['start'], d['end'], d['purpose']
        if typ == 'repeat_interpretation' and raw_a == 0:
            if raw_b <= int(round(0.5 * fps_f)):
                continue
            raw_a = 1

        edge_info_l: dict = {}
        edge_info_r: dict = {}
        release_f, cut_a = _refine_left_edge(
            raw_a, raw_b, typ,
            db=ctx.db, valleys=ctx.valleys, ctc_tokens=ctx.ctc_tokens, shot_cuts=ctx.shot_cuts,
            cues=ctx.cues, protected_spans=protected_spans, fps=fps_f, total_frames=ctx.total_frames,
            video_path=ctx.course['source']['path'], edge_info=edge_info_l,
        )
        cut_b, next_onset_f = _refine_right_edge(
            cut_a, raw_b, typ,
            db=ctx.db, valleys=ctx.valleys, ctc_tokens=ctx.ctc_tokens, shot_cuts=ctx.shot_cuts,
            cues=ctx.cues, protected_spans=protected_spans, voice_matches=ctx.voice_matches,
            next_retained_start=None, fps=fps_f, total_frames=ctx.total_frames, edge_info=edge_info_r,
        )

        release_f, cut_a, cut_b, next_onset_f = _snap_cut_flash_edges(
            ctx, win_records, cand_res,
            release_f=release_f, cut_a=cut_a, cut_b=cut_b, next_onset_f=next_onset_f, typ=typ,
        )

        if cuts and cut_a < cuts[-1]['source_frames'][1]:
            cut_a = cuts[-1]['source_frames'][1]
            release_f = min(release_f, cut_a)
        for mcut in mid_packaging_cuts:
            ma, mb = int(mcut['source_frames'][0]), int(mcut['source_frames'][1])
            if overlaps(cut_a, cut_b, ma, mb):
                if ma <= cut_a and cut_b <= mb:
                    cut_a = cut_b
                elif cut_a < ma < cut_b <= mb:
                    cut_b = ma
                elif ma <= cut_a < mb < cut_b:
                    cut_a = mb
                    release_f = min(release_f, cut_a)
                elif cut_a < ma and mb < cut_b:
                    cut_b = ma

        if typ == 'repeat_interpretation':
            onset_edge_r = edge_info_r.get('onset_edge') or {}
            head_ok_edge = bool(onset_edge_r.get('found') is True and onset_edge_r.get('status') == 'found')
            max_head_trim_f = int(round(2.0 * fps_f))
            changed = True
            while changed and cut_a < cut_b:
                changed = False
                for c in ctx.cues:
                    if not overlaps(cut_a, cut_b, c['start'], c['end']):
                        continue
                    ca, cb = c['start'], c['end']
                    if cut_a <= ca:
                        head_silent = (len(ctx.db[ca:cut_b]) == 0) or (float(np.max(ctx.db[ca:cut_b])) <= -38.0)
                        if head_ok_edge and cut_b < cb and 0 < (cut_b - ca) <= max_head_trim_f and cut_b <= next_onset_f < cb and head_silent:
                            continue
                        cut_b = min(cut_b, ca)
                        changed = True
                    elif cb > cut_b:
                        ext_silent = (
                            cut_b < cb <= len(ctx.db)
                            and float(np.max(ctx.db[cut_b:cb])) <= -38.0
                        )
                        can_ext = (
                            cb <= next_onset_f
                            and ext_silent
                            and not any(overlaps(cut_b, cb, pa, pb) for pa, pb in protected_spans)
                            and not any(c2['id'] != c['id'] and overlaps(cut_b, cb, c2['start'], c2['end']) for c2 in ctx.cues)
                            and not any(
                                s['start'] < cb and s['end'] > cut_b
                                and s['speaker'] in ('lecturer', 'host', 'audience')
                                and s['content_type'] == 'speech'
                                for s in raw_segments
                            )
                        )
                        if can_ext:
                            cut_b = cb
                            next_onset_f = max(next_onset_f, cb)
                            changed = True
                        else:
                            cut_a = max(cut_a, cb)
                            changed = True
            if release_f > cut_a:
                release_f = cut_a
            if cut_a - release_f > int(round(1.8 * fps_f)):
                release_f = cut_a - int(round(1.8 * fps_f))
            if cut_b - cut_a < int(round(0.25 * fps_f)) or cut_a <= 0:
                continue
        else:
            pieces = remaining(cut_a, cut_b, [[c['start'], c['end']] for c in ctx.cues])
            if not pieces:
                continue
            cut_a, cut_b = max(pieces, key=lambda x: x[1] - x[0])
            if cut_b - cut_a < int(round(0.40 * fps_f)):
                continue

        scope, wids, opaths = _covering_windows(win_records, ctx.fps, cut_a, cut_b, strict_left=(typ == 'repeat_interpretation'))
        if typ == 'repeat_interpretation' and not (scope[0] < cut_a < cut_b <= scope[1]):
            continue

        next_seg = next(
            (s for s in raw_segments
             if s['end'] > cut_b and s['start'] <= cut_b + int(round(2.5 * fps_f))
             and not s['repeat_interpretation'] and s.get('content_type') not in ('silence', 'silence_gap')),
            None,
        )
        next_speaker = next_seg['speaker'] if next_seg else 'lecturer'
        if next_speaker not in ('lecturer', 'host', 'audience'):
            has_cue_after = any(cut_b - int(round(0.2 * fps_f)) <= c['start'] <= cut_b + int(round(2.0 * fps_f)) for c in ctx.cues)
            if has_cue_after or next_speaker != 'other':
                next_speaker = 'lecturer'

        cut_id = f'cut-{idx:03d}-{typ[:3]}'
        cut_aud_ok = bool(wids) and all(win_by_id[wid]['audio_observed'] is True for wid in wids if wid in win_by_id)
        cut_bnd_ok = bool(wids) and all(win_by_id[wid]['boundary_clear'] is True for wid in wids if wid in win_by_id)
        cuts.append({
            'id': cut_id, 'source_frames': [cut_a, cut_b], 'purpose': typ,
            'speaker': 'interpreter' if typ == 'repeat_interpretation' else 'other',
            'reviewed_range': scope, 'window_ids': wids,
            'obs_paths': list(dict.fromkeys([*opaths, *(d.get('obs_paths') or [])])),
            'actual_substantive_end_frame': release_f, 'actual_next_onset_frame': next_onset_f,
            'release_edge': edge_info_l.get('release_edge'), 'onset_edge': edge_info_r.get('onset_edge'),
            'next_speaker': next_speaker, 'audio_observed': cut_aud_ok,
            'boundary_verified': bool(cut_aud_ok and cut_bnd_ok),
            'audio_basis': f'独立多模态原声听辨 + 20ms Omni CTC + 逐帧RMS静音谷 + CAM++声纹联合核定（收音={release_f}, 删区=[{cut_a},{cut_b}), 下句起声={next_onset_f}）：{d["summary"]}',
            'picture_basis': f'删口前后原帧采样图与镜头切点核对无闪帧/错画：{d["summary"]}',
            'semantic_basis': d['summary'],
        })
        cut_meta[cut_id] = {'next_seg': next_seg, 'cut_aud_ok': cut_aud_ok, 'cut_bnd_ok': cut_bnd_ok}

    cuts.extend(dict(c) for c in mid_packaging_cuts)
    cuts.sort(key=lambda c: c['source_frames'])
    cuts, cut_meta = _coalesce_touching_speech_cuts(cuts, cut_meta, ctx.cues)
    return {'cuts': cuts, 'cut_meta': cut_meta}


def _verify_packaging_or_opening_onset(
    ctx: AdjudicationContext,
    *,
    win_records: list[dict],
    protected_spans: list[list[int]],
    onset_resolutions: list[tuple[Path, dict]],
    boundary_frame: int,
    next_cut_a: int,
    cut_id: str,
    is_opening: bool,
    opening_role: str = 'lecturer',
    cut_range: list[int] | None = None,
    prepend_obs_paths: list[str] | None = None,
) -> tuple[dict, dict | None, dict | None]:
    """Verify resumed onset after an opening cut or mid-clip packaging cut (returns onset_rec, pregap_rec, pending_item)."""
    fps_f = float(ctx.fps)
    search_hi = min(next_cut_a, boundary_frame + int(round(8.0 * fps_f)))
    edge = _first_voiced_frame_after(ctx.db, boundary_frame, search_hi, thresh_db=-38.0, min_run=3)
    onset_f = edge.frame if (edge.found and edge.frame is not None) else boundary_frame
    if is_opening:
        if ctx.cues and ctx.cues[0]['start'] >= boundary_frame and ctx.cues[0]['start'] < onset_f:
            onset_f = ctx.cues[0]['start']
    else:
        next_cues = [cue for cue in ctx.cues if cue['start'] >= boundary_frame]
        if next_cues and next_cues[0]['start'] < onset_f:
            onset_f = next_cues[0]['start']
    onset_f = min(next_cut_a - 1, max(boundary_frame, onset_f))

    min_pregap_f = max(10, int(round(0.20 * fps_f)))

    def _can_pg(cand_f: int) -> bool:
        return (
            (not is_opening or opening_role == 'lecturer')
            and (cand_f - boundary_frame) >= min_pregap_f
            and not any(boundary_frame <= cue['start'] and cue['end'] <= cand_f for cue in ctx.cues)
            and not any(cue['start'] < boundary_frame and cand_f < cue['end'] for cue in ctx.cues)
            and not any(overlaps(boundary_frame, cand_f, pa, pb) for pa, pb in protected_spans)
        )

    raw_onset_f = onset_f
    can_pg = _can_pg(onset_f)
    if not can_pg:
        onset_f = boundary_frame
    scope, wids, opaths = _covering_windows(win_records, ctx.fps, boundary_frame, min(ctx.total_frames, onset_f + 2))
    if scope[1] <= onset_f:
        scope = [scope[0], min(ctx.total_frames, onset_f + max(25, int(round(0.5 * fps_f))))]
    if prepend_obs_paths:
        opaths = list(dict.fromkeys([*prepend_obs_paths, *opaths]))

    dsp_spans = measured_energy_spans(ctx.db, onset_f, min(next_cut_a, onset_f + int(round(1.2 * fps_f))), thresh_db=-38.0, min_run=2)
    local_on = _resolve_local_onset(onset_resolutions, cut_id, boundary_frame)
    pending_item = None
    verified_speech_ranges: list[list[int]] = []
    if local_on is not None and local_on[1].get('onset_verified') is True:
        raw_onset_f = min(next_cut_a - 1, max(boundary_frame, int(local_on[1]['onset_frame'])))
        onset_f = raw_onset_f
        can_pg = _can_pg(onset_f)
        if not can_pg:
            onset_f = boundary_frame
        scope, wids, opaths = _covering_windows(win_records, ctx.fps, boundary_frame, min(ctx.total_frames, onset_f + 2))
        if scope[1] <= onset_f:
            scope = [scope[0], min(ctx.total_frames, onset_f + max(25, int(round(0.5 * fps_f))))]
        if prepend_obs_paths:
            opaths = list(dict.fromkeys([*prepend_obs_paths, *opaths]))
        opaths = [str(local_on[0]), *opaths] if is_opening else list(dict.fromkeys([str(local_on[0]), *opaths]))
        dsp_spans = measured_energy_spans(ctx.db, onset_f, min(next_cut_a, onset_f + int(round(1.2 * fps_f))), thresh_db=-38.0, min_run=2)
        if (is_opening or (0 < raw_onset_f - boundary_frame < min_pregap_f)) and dsp_spans and not any(a <= onset_f < b for a, b in dsp_spans):
            dsp_spans = [[min(dsp_spans[0][0], onset_f), dsp_spans[0][1]], *dsp_spans[1:]]
        obs_sr = [
            [int(r[0]), int(r[1])]
            for r in (local_on[1].get('audible_speech_ranges') or [])
            if isinstance(r, list) and len(r) == 2 and int(r[1]) > int(r[0])
        ]
        if any(a <= onset_f < b for a, b in dsp_spans):
            verified_speech_ranges = dsp_spans
        elif any(a <= onset_f < b for a, b in obs_sr):
            verified_speech_ranges = obs_sr
        elif 0 < raw_onset_f - boundary_frame < min_pregap_f and obs_sr and any(a <= raw_onset_f < b for a, b in obs_sr):
            verified_speech_ranges = [[min(obs_sr[0][0], onset_f), obs_sr[0][1]], *obs_sr[1:]]
        else:
            verified_speech_ranges = [[onset_f, min(next_cut_a, onset_f + max(25, int(round(0.5 * fps_f))))]]
        verified = True
    else:
        micro_gap_collapsed = (not can_pg and 0 < raw_onset_f - boundary_frame < min_pregap_f)
        check_f = raw_onset_f if micro_gap_collapsed else onset_f
        verified = bool(edge.found and edge.status == 'found' and any(a <= check_f < b for a, b in dsp_spans))
        if verified:
            if micro_gap_collapsed and dsp_spans and not any(a <= onset_f < b for a, b in dsp_spans):
                verified_speech_ranges = [[min(dsp_spans[0][0], onset_f), dsp_spans[0][1]], *dsp_spans[1:]]
            else:
                verified_speech_ranges = dsp_spans
        if not verified:
            if is_opening:
                pending_item = {
                    'kind': 'onset_unresolved', 'cut_id': 'opening', 'boundary_frame': boundary_frame,
                    'onset_edge': edge.to_dict(), 'dsp_energy_spans': dsp_spans,
                    'reason': f'Opening onset not verified (status={edge.status}); requires local onset observation',
                }
            else:
                pending_item = {
                    'kind': 'onset_unresolved', 'priority': 'P0',
                    'cut_id': cut_id or f'mid-pkg-{boundary_frame}',
                    'cut_range': list(cut_range or []), 'boundary_frame': boundary_frame,
                    'candidate_onset_frame': onset_f, 'onset_edge': edge.to_dict(), 'dsp_energy_spans': dsp_spans,
                    'reason': f'Mid-clip packaging cut {cut_id} resumed onset not verified (status={edge.status}); requires local onset observation',
                }

    reason_s = (
        f'片头删剪后原声与RMS能量上升沿核定开场真实开口（frame={onset_f}）'
        if is_opening else
        f'片中包装删剪（{cut_id}）后原声与RMS能量上升沿核定真实续讲开口（frame={onset_f}）'
    )
    onset_rec = {
        'onset_frame': onset_f, 'reviewed_range': scope, 'window_ids': wids, 'obs_paths': opaths,
        'onset_verified': verified, 'onset_edge': edge.to_dict(),
        'dsp_energy_spans': dsp_spans, 'audible_speech_ranges': verified_speech_ranges if verified else [],
        'reason': reason_s,
    }
    pregap_rec = {'source_frames': [boundary_frame, onset_f], 'onset_frame': onset_f, **onset_rec} if (can_pg and (onset_f - boundary_frame) >= min_pregap_f) else None
    return onset_rec, pregap_rec, pending_item


def _phase5_verify_outer_onsets(
    ctx: AdjudicationContext,
    win_res: dict,
    pkg_res: dict,
    cand_res: dict,
    refined_res: dict,
    onset_resolutions: list[tuple[Path, dict]],
) -> dict:
    """Phase 5: Verify resumed-speech onsets ONLY at outer right boundaries of contiguous deleted blocks."""
    fps_f = float(ctx.fps)
    cuts = refined_res['cuts']
    cut_meta = refined_res['cut_meta']
    win_records = win_res['win_records']
    protected_spans = cand_res['protected_spans']
    opening_cuts = pkg_res['opening_cuts']
    opening_end = pkg_res['opening_end']
    opening_cut_ids = {str(c.get('id') or '') for c in opening_cuts}
    mid_pkg_cut_ids = {str(c.get('id') or '') for c in pkg_res['mid_packaging_cuts']}

    onsets: dict[str, dict] = {}
    pre_speech_gaps: list[dict] = []
    pending: list[dict] = []

    if 0 < opening_end < ctx.total_frames:
        opening_next_cut_a = min(
            (int(c['source_frames'][0]) for c in cuts if int(c['source_frames'][0]) >= opening_end),
            default=ctx.total_frames,
        )
        if opening_end < opening_next_cut_a:
            opening_role = next((c.get('retained_opening_role') for c in opening_cuts if c.get('retained_opening_role')), 'lecturer')
            orec, pgrec, pitem = _verify_packaging_or_opening_onset(
                ctx, win_records=win_records, protected_spans=protected_spans,
                onset_resolutions=onset_resolutions, boundary_frame=opening_end,
                next_cut_a=opening_next_cut_a, cut_id='opening', is_opening=True, opening_role=opening_role,
            )
            onsets[str(orec['onset_frame'])] = orec
            if pgrec is not None:
                pre_speech_gaps.append(pgrec)
            if pitem is not None:
                pending.append(pitem)

    for cut_i, c in enumerate(cuts):
        cid = str(c.get('id') or '')
        cut_a, cut_b = int(c['source_frames'][0]), int(c['source_frames'][1])
        meta = cut_meta.get(cid) or {}
        next_seg = meta.get('next_seg')
        cut_aud_ok = bool(meta.get('cut_aud_ok', c.get('audio_observed')))
        cut_bnd_ok = bool(meta.get('cut_bnd_ok', c.get('boundary_verified')))
        if cid in opening_cut_ids:
            continue
        next_cut_a = int(cuts[cut_i + 1]['source_frames'][0]) if cut_i + 1 < len(cuts) else ctx.total_frames
        if cut_b <= 0 or cut_b >= ctx.total_frames or cut_b >= next_cut_a:
            continue

        if cid in mid_pkg_cut_ids:
            mrec, mpg, mpitem = _verify_packaging_or_opening_onset(
                ctx, win_records=win_records, protected_spans=protected_spans,
                onset_resolutions=onset_resolutions, boundary_frame=cut_b,
                next_cut_a=next_cut_a, cut_id=cid, is_opening=False,
                cut_range=c['source_frames'], prepend_obs_paths=list(c.get('obs_paths') or []),
            )
            onsets[str(mrec['onset_frame'])] = mrec
            if mpg is not None:
                pre_speech_gaps.append(mpg)
            if mpitem is not None:
                pending.append(mpitem)
            continue

        if c.get('next_speaker') == 'lecturer':
            min_pregap_f = max(10, int(round(0.20 * fps_f)))
            onset_edge_d = c.get('onset_edge') or {'frame': None, 'found': False, 'status': 'not_found'}
            raw_on_f = min(next_cut_a - 1, max(cut_b, int(c.get('actual_next_onset_frame', cut_b))))
            on_f = raw_on_f
            can_pregap = (
                (on_f - cut_b) >= min_pregap_f
                and not any(cut_b <= cue['start'] and cue['end'] <= on_f for cue in ctx.cues)
                and not any(cue['start'] < cut_a and on_f < cue['end'] for cue in ctx.cues)
                and not any(overlaps(cut_b, on_f, pa, pb) for pa, pb in protected_spans)
            )
            if not can_pregap:
                on_f = cut_b
            on_scope, on_wids, on_opaths = _covering_windows(win_records, ctx.fps, max(0, cut_b), min(ctx.total_frames, on_f + 2))
            if on_scope[1] <= on_f:
                on_scope = [on_scope[0], min(ctx.total_frames, on_f + max(25, int(round(0.5 * fps_f))))]

            dsp_spans = measured_energy_spans(ctx.db, on_f, min(next_cut_a, on_f + int(round(1.2 * fps_f))), thresh_db=-38.0, min_run=2)
            local_on = _resolve_local_onset(onset_resolutions, cid, cut_b)
            if local_on is not None and local_on[1].get('onset_verified') is True:
                raw_on_f = min(next_cut_a - 1, max(cut_b, int(local_on[1]['onset_frame'])))
                on_f = raw_on_f
                can_pregap = (
                    (on_f - cut_b) >= min_pregap_f
                    and not any(cut_b <= cue['start'] and cue['end'] <= on_f for cue in ctx.cues)
                    and not any(cue['start'] < cut_a and on_f < cue['end'] for cue in ctx.cues)
                    and not any(overlaps(cut_b, on_f, pa, pb) for pa, pb in protected_spans)
                )
                if not can_pregap:
                    on_f = cut_b
                on_scope, on_wids, on_opaths = _covering_windows(win_records, ctx.fps, max(0, cut_b), min(ctx.total_frames, on_f + 2))
                if on_scope[1] <= on_f:
                    on_scope = [on_scope[0], min(ctx.total_frames, on_f + max(25, int(round(0.5 * fps_f))))]
                on_opaths = [str(local_on[0]), *on_opaths]
                dsp_spans = measured_energy_spans(ctx.db, on_f, min(next_cut_a, on_f + int(round(1.2 * fps_f))), thresh_db=-38.0, min_run=2)
                onset_verified = bool(dsp_spans) or bool(local_on[1].get('audible_speech_ranges'))
                aud_ranges = [list(r) for r in (local_on[1].get('audible_speech_ranges') or dsp_spans)]
                if aud_ranges and not any(a <= on_f < b for a, b in aud_ranges):
                    aud_ranges[0][0] = min(aud_ranges[0][0], on_f)
            else:
                edge_ok = bool(onset_edge_d.get('found') is True and onset_edge_d.get('status') == 'found')
                has_obs_speech = (next_seg is not None and cut_aud_ok and cut_bnd_ok)
                micro_gap_collapsed = (not can_pregap and 0 < raw_on_f - cut_b < min_pregap_f)
                check_f = raw_on_f if micro_gap_collapsed else on_f
                span_covers_onset = any(a <= check_f < b for a, b in dsp_spans)
                onset_verified = bool(edge_ok and has_obs_speech and span_covers_onset)
                if onset_verified:
                    if micro_gap_collapsed and dsp_spans and not any(a <= on_f < b for a, b in dsp_spans):
                        aud_ranges = [[min(dsp_spans[0][0], on_f), dsp_spans[0][1]], *dsp_spans[1:]]
                    else:
                        aud_ranges = dsp_spans
                else:
                    aud_ranges = []
                if not onset_verified:
                    pending.append({
                        'kind': 'onset_unresolved', 'priority': 'P0',
                        'cut_id': cid, 'cut_range': [cut_a, cut_b], 'boundary_frame': cut_b,
                        'candidate_onset_frame': on_f, 'onset_edge': onset_edge_d, 'dsp_energy_spans': dsp_spans,
                        'reason': f'Onset after {cid} not verified (status={onset_edge_d.get("status")}, energy_covers={span_covers_onset}); requires local obs-onset review',
                    })

            onset_rec = {
                'onset_frame': on_f, 'reviewed_range': on_scope, 'window_ids': on_wids, 'obs_paths': on_opaths,
                'onset_verified': onset_verified, 'onset_edge': onset_edge_d,
                'dsp_energy_spans': dsp_spans, 'audible_speech_ranges': aud_ranges,
                'reason': f'原声听辨 + RMS能量上升沿 + Omni CTC联合核定主讲真实开口（frame={on_f}）',
            }
            onsets[str(on_f)] = onset_rec
            if can_pregap and (on_f - cut_b) >= min_pregap_f:
                pre_speech_gaps.append({'source_frames': [cut_b, on_f], 'onset_frame': on_f, **onset_rec})

    return {
        'cuts': cuts,
        'cut_spans': merge_ranges([c['source_frames'] for c in cuts]),
        'onsets': onsets,
        'pre_speech_gaps': pre_speech_gaps,
        'pending': pending,
    }


def _phase6a_build_retained_roles_and_events(
    ctx: AdjudicationContext, cand_res: dict, onset_res: dict,
) -> dict:
    """Phase 6a: Partition [0, total_frames] into contiguous retained_roles and clean non-overlapping events."""
    fps_f = float(ctx.fps)
    raw_segments = cand_res['raw_segments']
    raw_events = cand_res['raw_events']
    cuts = onset_res['cuts']
    cut_spans = onset_res['cut_spans']
    onsets = onset_res['onsets']
    pre_speech_gaps = onset_res['pre_speech_gaps']
    pregap_spans = merge_ranges([pg['source_frames'] for pg in pre_speech_gaps])

    role_pts = {0, ctx.total_frames}
    for s in raw_segments:
        role_pts.add(s['start'])
        role_pts.add(s['end'])
    for c in cuts:
        role_pts.add(c['source_frames'][0])
        role_pts.add(c['source_frames'][1])
    for pg in pre_speech_gaps:
        role_pts.add(pg['source_frames'][0])
        role_pts.add(pg['source_frames'][1])
    for on_s in onsets:
        on_i = int(on_s)
        role_pts.add(on_i)
        role_pts.add(min(ctx.total_frames, on_i + int(round(1.0 * fps_f))))

    non_speech_ctypes = frozenset({'applause', 'laughter', 'silence_gap', 'subtitle_gap_cleanup', 'archival_playback'})
    cue_roles: dict[str, str] = {}
    for c in ctx.cues:
        ca, cb = c['start'], c['end']
        votes: dict[str, int] = {}
        fallback_votes: dict[str, int] = {}
        for s in raw_segments:
            if not overlaps(ca, cb, s['start'], s['end']):
                continue
            ov = min(cb, s['end']) - max(ca, s['start'])
            sp = s['speaker'] if s['speaker'] in ('lecturer', 'host', 'audience', 'other') else 'lecturer'
            fallback_votes[sp] = fallback_votes.get(sp, 0) + ov
            lang_s = str(s.get('language') or '').strip().lower()
            if s.get('content_type') not in non_speech_ctypes and lang_s != 'none' and not s.get('repeat_interpretation'):
                votes[sp] = votes.get(sp, 0) + ov
        use_votes = votes or fallback_votes
        cue_roles[c['id']] = max(use_votes.items(), key=lambda kv: kv[1])[0] if use_votes else 'lecturer'
        role_pts.add(ca)
        role_pts.add(cb)

    sorted_pts = sorted(p for p in role_pts if 0 <= p <= ctx.total_frames)
    retained_roles: list[dict] = []
    for a, b in zip(sorted_pts, sorted_pts[1:]):
        if b <= a:
            continue
        mid = (a + b) / 2.0
        hit_cue = next((c for c in ctx.cues if c['start'] <= mid < c['end']), None)
        if hit_cue is not None:
            spk = cue_roles[hit_cue['id']]
            reason = f'原声核实{spk}发言，与原中文字幕对应：{hit_cue["text"][:40]}'
            gap_etype = 'host' if spk == 'host' else 'substantive_speech'
        else:
            hit_segs = [s for s in raw_segments if s['start'] <= mid < s['end']]
            if hit_segs:
                s0 = hit_segs[0]
                spk = s0['speaker']
                if spk == 'interpreter' and not s0['overlaps_with_retained']:
                    spk = 'other'
                elif spk == 'interpreter' and s0['overlaps_with_retained']:
                    spk = 'multiple'
                reason = s0['summary']
                ct = s0['content_type']
                gap_etype = (
                    'substantive_speech' if ct == 'archival_playback'
                    else ct if ct in ('laughter', 'applause', 'interaction')
                    else 'host' if spk == 'host' else 'speech_release'
                )
            else:
                spk, reason, gap_etype = 'lecturer', '原声核实保留片断', 'speech_release'
        if hit_cue is None and any(int(on_s) <= a < b <= min(ctx.total_frames, int(on_s) + int(round(1.0 * fps_f))) for on_s in onsets):
            spk, gap_etype, reason = 'lecturer', 'substantive_speech', '原声精确核定的主讲实际开口及连续实义发言'
        if retained_roles and retained_roles[-1]['speaker'] == spk and retained_roles[-1]['gap_exception_type'] == gap_etype and retained_roles[-1]['source_frames'][1] == a:
            retained_roles[-1]['source_frames'][1] = b
        else:
            retained_roles.append({'source_frames': [a, b], 'speaker': spk, 'reason': reason, 'gap_exception_type': gap_etype})

    retained_events: list[dict] = []
    laughter_events: list[dict] = []
    cue_spans = [[c['start'], c['end']] for c in ctx.cues]
    lang_info_p6 = _er_resolve_course_languages(getattr(ctx, 'course', None), getattr(ctx, 'run_dir', None))
    tib_mantra_events = detect_protected_tibetan_and_mantra_events(
        raw_segments, ctx.cues, fps_f, lecturer_lang=lang_info_p6['lecturer'],
    )
    seg_ns_events = [
        {
            'source_frames': [int(s['start']), int(s['end'])],
            'kind': str(s['content_type']),
            'speaker': str(s.get('speaker') or 'audience'),
            'summary': str(s.get('summary') or f"现场{s['content_type']}"),
            'window_id': s.get('window_id', ''),
            'obs_path': s.get('obs_path', ''),
        }
        for s in raw_segments
        if str(s.get('content_type') or '') in ('laughter', 'applause')
        and int(s['end']) - int(s['start']) >= int(round(0.8 * fps_f))
    ]
    all_raw_events = tib_mantra_events + list(raw_events) + seg_ns_events
    for ev in all_raw_events:
        ea, eb = ev['source_frames']
        for ra, rb in remaining(ea, eb, cut_spans):
            if rb - ra < int(round(0.15 * fps_f)):
                continue
            for pa, pb in remaining(ra, rb, pregap_spans):
                if pb <= pa:
                    continue
                ek = ev['kind']
                if ek in ('tibetan_recitation', 'tibetan_in_chinese_lecture', 'mantra'):
                    etype = 'substantive_speech'
                    ev_purpose = 'mantra' if ek == 'mantra' else 'tibetan_recitation'
                else:
                    etype = ek if ek in ('laughter', 'applause', 'interaction') else 'substantive_speech'
                    ev_purpose = ek if ek in ('laughter', 'applause', 'interaction') else 'speech'
                ev_spk = ev['speaker']
                # Per edit-finishing.md: laughter/applause overlapping captioned speech is protected from
                # deletion via laughter_events, while only uncaptioned spans outside cues become no-dub
                # protected turns in scope.json (so captioned cues stay dubbable for source-merge & target merge).
                if ek == 'laughter':
                    laughter_events.append({
                        'source_frames': [pa, pb], 'window_id': ev['window_id'],
                        'obs_path': ev['obs_path'], 'reason': ev['summary'],
                    })
                keep_full_mantra = bool(ek == 'mantra' and (ev.get('explicit_captioned_mantra') or _er_is_explicit_captioned_mantra(ev)))
                ev_subspans = (
                    [[pa, pb]]
                    if keep_full_mantra
                    else (
                        remaining(pa, pb, cue_spans)
                        if ek in ('laughter', 'applause', 'tibetan_recitation', 'tibetan_in_chinese_lecture', 'mantra')
                        else [[pa, pb]]
                    )
                )
                for sa, sb in ev_subspans:
                    if sb - sa < int(round(0.15 * fps_f)):
                        continue
                    ov_cues = [c for c in ctx.cues if overlaps(sa, sb, c['start'], c['end'])]
                    sub_spk = cue_roles.get(ov_cues[0]['id'], ev_spk) if (ov_cues and ev_purpose != 'interaction') else ev_spk
                    rec = {
                        'source_frames': [sa, sb], 'speaker': sub_spk, 'actual_speakers': [sub_spk],
                        'purpose': ev_purpose, 'exception_type': etype, 'reason': ev['summary'],
                        'window_id': ev['window_id'], 'obs_path': ev['obs_path'],
                    }
                    if ev.get('protected_audio_kind'):
                        rec['protected_audio_kind'] = ev['protected_audio_kind']
                    retained_events.append(rec)

    if retained_events:
        ev_pts = sorted({f for e in retained_events for f in e['source_frames']})
        clean_ev = []
        for a, b in zip(ev_pts, ev_pts[1:]):
            hits = [e for e in retained_events if e['source_frames'][0] <= a < b <= e['source_frames'][1]]
            if hits:
                best = min(hits, key=lambda e: e['source_frames'][1] - e['source_frames'][0])
                clean_ev.append({**best, 'source_frames': [a, b]})
        retained_events = clean_ev

    return {
        'retained_roles': retained_roles,
        'retained_events': retained_events,
        'laughter_events': laughter_events,
    }


def _valid_local_delete_span(
    sres: dict,
    sa: int,
    sb: int,
    cues: list[dict],
    fps_f: float,
    retained_events: list[dict],
) -> bool:
    """Enforce boundary_review.apply_reviews() predicates (lines 98-118) before admitting a local_delete."""
    if not (
        sres.get('meaningful_content_lost') is False
        and sres.get('effective_event_lost') is False
        and isinstance(sres.get('no_effective_audio'), bool)
    ):
        return False
    no_eff_audio = sres.get('no_effective_audio') is True
    if any(
        overlaps(sa, sb, e['source_frames'][0], e['source_frames'][1])
        and (
            e.get('purpose') == 'interaction'
            or (e.get('purpose') in ('laughter', 'applause') and not no_eff_audio)
        )
        for e in retained_events
    ):
        return False
    b_role = str(sres.get('boundary_role') or 'empty')
    if b_role == 'release':
        mae = sres.get('measured_audio_end_frame')
        if type(mae) is not int or mae > sa:
            return False
    elif b_role == 'onset':
        onf = sres.get('lecturer_onset_frame')
        asr = sres.get('audible_speech_ranges') or []
        if type(onf) is not int or onf < sb:
            return False
        if not any(isinstance(v, list) and len(v) == 2 and int(v[0]) <= onf < int(v[1]) for v in asr):
            return False
    else:
        if b_role != 'empty' or sres.get('no_effective_audio') is not True:
            return False
    hit_cues = [c for c in cues if overlaps(sa, sb, c['start'], c['end'])]
    if hit_cues:
        if not (
            len(hit_cues) == 1
            and hit_cues[0]['start'] < sa
            and hit_cues[0]['end'] == sb
            and (sb - sa) <= 2.0 * fps_f
            and sres.get('caption_tail_trim') == [sa, sb]
        ):
            return False
    return True


def _is_verified_local_join_obs(run_dir: Path, new_a: int, new_b: int, *, course: dict | None = None) -> bool:
    join_p = resolve_local_join_obs_path(run_dir, new_a, new_b)
    if not join_p.is_file():
        return False
    try:
        jdoc = load(join_p)
        if course and course.get('content_route'):
            from content_contract import require_observation_policy
            require_observation_policy(course, jdoc)
        verify_observation_media(jdoc, None, context=f'local-join/{join_p.name}', obs_path=join_p, run_dir=run_dir)
        jr = jdoc.get('result') if isinstance(jdoc.get('result'), dict) else jdoc
        validate_local_join_obs(jr, boundary_frame=new_b, cut_range=[new_a, new_b], context=f'local-join/{join_p.name}')
        return (
            all(jr.get(k) is True for k in (
                'junction_verified', 'audio_observed', 'speech_release_intact',
                'next_onset_intact', 'picture_continuity_checked',
            ))
            and jr.get('residual_interpretation') is False
            and not (jr.get('issues') or [])
        )
    except ObservationIntegrityError:
        raise
    except ValueError as exc:
        if 'policy_digest' in str(exc):
            raise
        return False
    except Exception:
        return False


def _is_p0_reaction_flash_sliver(
    lo_s: int,
    hi_s: int,
    sh: dict,
    s_vc: str,
    ov_cues: list,
    cut_spans: list[list[int]],
    retained_events: list[dict],
    fps_f: float,
) -> bool:
    """True when a <0.50s truncated shot sliver touching a cut tries to keep solely for continuing background reaction."""
    if s_vc not in ('laughter', 'applause') or ov_cues:
        return False
    if (hi_s - lo_s) >= int(round(0.50 * fps_f)):
        return False
    if not (lo_s > int(sh['start']) or hi_s < int(sh['end'])):
        return False
    if not any(ca == hi_s or cb == lo_s for ca, cb in cut_spans):
        return False
    return any(
        e.get('purpose') in ('laughter', 'applause')
        and overlaps(lo_s, hi_s, e['source_frames'][0], e['source_frames'][1])
        and (max(0, lo_s - int(e['source_frames'][0])) + max(0, int(e['source_frames'][1]) - hi_s)) >= int(round(0.80 * fps_f))
        for e in retained_events
    )


def _p0_flash_pending_item(
    lo_s: int, hi_s: int, sh: dict, tk: str, s_vc: str,
    dsp_energy: list, ov_ev: list, wids: list, fps_f: float,
) -> dict:
    return {
        'kind': 'short_clip_review', 'priority': 'P0', 'bucket': 'P0_flash_sliver_rejected_keep',
        'source_frames': [lo_s, hi_s], 'shot_range': [sh['start'], sh['end']],
        'shot_class': sh['class'], 'trim_kind': tk,
        'frames': hi_s - lo_s, 'seconds': round((hi_s - lo_s) / fps_f, 3),
        'dsp_energy_spans': dsp_energy, 'overlapping_cues': [],
        'overlapping_events': ov_ev[:2], 'window_ids': wids,
        'reason': f'P0 flash_sliver_cannot_keep_for_background_reaction: [{lo_s},{hi_s}) ({s_vc} continues >=0.80s on adjacent shot)',
    }


def _phase6b_route_short_clips(
    ctx: AdjudicationContext,
    win_res: dict,
    onset_res: dict,
    role_res: dict,
    short_resolutions: list[tuple[Path, dict]],
) -> dict:
    """Phase 6b: W3 short-clip routing (zero blind-signing, explicit obs-short-*.json verification)."""
    fps_f = float(ctx.fps)
    win_records = win_res['win_records']
    retained_events = role_res['retained_events']
    kept_spans = remaining(0, ctx.total_frames, onset_res['cut_spans'])
    sim_retained = []
    out_cur = 0
    for ka, kb in kept_spans:
        for sh in ctx.shots:
            sa, sb = max(ka, sh['start']), min(kb, sh['end'])
            if sa < sb:
                sim_retained.append([sa, sb, out_cur, 1])
                out_cur += (sb - sa)

    local_keeps: list[dict] = []
    local_deletes: list[dict] = []
    pending: list[dict] = []
    seen_local: list[list[int]] = []

    for run in visible_runs(from_retained(sim_retained), ctx.shots):
        sh = ctx.shots[run['shot']]
        tk = trim_kind(run, sh, ctx.fps)
        if tk is None:
            continue
        spans = source_spans(run)
        lo_s, hi_s = min(a for a, _ in spans), max(b for _, b in spans)
        if any(overlaps(lo_s, hi_s, x, y) for x, y in seen_local):
            continue
        seen_local.append([lo_s, hi_s])
        scope, wids, opaths = _covering_windows(win_records, ctx.fps, lo_s, hi_s)
        dsp_energy = measured_energy_spans(ctx.db, lo_s, hi_s, thresh_db=-38.0, min_run=2)
        ov_cues = [c['text'] for c in ctx.cues if overlaps(lo_s, hi_s, c['start'], c['end'])]
        ov_ev = [e['reason'] for e in retained_events if overlaps(lo_s, hi_s, e['source_frames'][0], e['source_frames'][1])]
        w0 = next(w for w in win_records if w['window_id'] == wids[0])

        matched_short = next(
            (
                (sp_path, sres) for sp_path, sres in short_resolutions
                if isinstance(sres.get('source_frames'), list) and len(sres['source_frames']) == 2
                and int(sres['source_frames'][0]) <= lo_s and hi_s <= int(sres['source_frames'][1])
            ),
            None,
        )
        if matched_short is not None:
            sp_path, sres = matched_short
            s_dec = str(sres.get('decision') or '').strip().lower()
            s_vc = str(sres.get('verified_content') or '').strip().lower()
            s_reason = str(sres.get('reason') or sres.get('retained_content') or '').strip()
            if s_dec == 'keep' and s_vc in VERIFIED_CONTENT_KINDS and s_reason:
                if _is_p0_reaction_flash_sliver(lo_s, hi_s, sh, s_vc, ov_cues, onset_res['cut_spans'], retained_events, fps_f):
                    pending.append(_p0_flash_pending_item(lo_s, hi_s, sh, tk, s_vc, dsp_energy, ov_ev, wids, fps_f))
                    continue
                aud_ranges = (
                    sres.get('audible_speech_ranges')
                    if isinstance(sres.get('audible_speech_ranges'), list) and sres.get('audible_speech_ranges')
                    else (dsp_energy if s_vc in ('speech', 'laughter', 'applause') else [])
                )
                local_keeps.append({
                    'source_frames': [lo_s, hi_s], 'shot_range': [sh['start'], sh['end']],
                    'shot_class': sh['class'], 'trim_kind': tk,
                    'reviewed_range': sres.get('reviewed_range') or scope,
                    'window_ids': wids, 'obs_path': str(sp_path), 'obs_paths': [str(sp_path), *opaths],
                    'picture_path': sres.get('picture_path') or w0.get('strip_path'),
                    'verified_content': s_vc, 'dsp_energy_spans': dsp_energy,
                    'audible_speech_ranges': aud_ranges, 'retained_content': s_reason, 'reason': s_reason,
                })
                continue
            if s_dec == 'delete' and s_reason:
                # For cut-split multi-span runs (P0-4), admit each contiguous retained span separately
                # so local_deletes NEVER cross an already-deleted interior cut.
                del_spans = [list(sp) for sp in spans] if len(spans) > 1 else [[lo_s, hi_s]]
                if all(_valid_local_delete_span(sres, int(sa), int(sb), ctx.cues, fps_f, retained_events) for sa, sb in del_spans):
                    obs_sr = [
                        [int(v[0]), int(v[1])]
                        for v in (sres.get('audible_speech_ranges') or [])
                        if isinstance(v, list) and len(v) == 2 and int(v[1]) > int(v[0])
                    ]
                    for sa, sb in del_spans:
                        ld_entry = {
                            'source_frames': [int(sa), int(sb)], 'shot_range': [sh['start'], sh['end']],
                            'shot_class': sh['class'], 'trim_kind': tk,
                            'reviewed_range': sres.get('reviewed_range') or scope,
                            'window_ids': wids, 'obs_path': str(sp_path), 'obs_paths': [str(sp_path), *opaths],
                            'picture_path': sres.get('picture_path') or w0.get('strip_path'),
                            'boundary_role': str(sres.get('boundary_role') or 'empty'),
                            'no_effective_audio': sres['no_effective_audio'],
                            'measured_audio_end_frame': sres.get('measured_audio_end_frame'),
                            'lecturer_onset_frame': sres.get('lecturer_onset_frame'),
                            'caption_tail_trim': sres.get('caption_tail_trim'),
                            'reason': s_reason,
                        }
                        if ld_entry['boundary_role'] == 'onset' and obs_sr:
                            ld_entry['audible_speech_ranges'] = obs_sr
                        local_deletes.append(ld_entry)
                    continue

        bucket = 'A_zero_energy_visual_check' if (not dsp_energy and not ov_ev and not ov_cues) else 'B_energy_or_event_needs_local_obs'
        pending.append({
            'kind': 'short_clip_review', 'priority': 'P0', 'bucket': bucket,
            'source_frames': [lo_s, hi_s], 'shot_range': [sh['start'], sh['end']],
            'shot_class': sh['class'], 'trim_kind': tk,
            'frames': hi_s - lo_s, 'seconds': round((hi_s - lo_s) / fps_f, 3),
            'dsp_energy_spans': dsp_energy, 'overlapping_cues': ov_cues[:2],
            'overlapping_events': ov_ev[:2], 'window_ids': wids,
            'reason': f'Short clip [{lo_s},{hi_s}) ({tk}) requires local obs-short-*.json with verified_content in VERIFIED_CONTENT_KINDS or explicit delete decision',
        })

    # Trim coarse 42s-window applause/laughter spillover outside verified empty local_deletes (non-mutating)
    empty_del_spans = [ld['source_frames'] for ld in local_deletes if ld.get('no_effective_audio') is True]
    if empty_del_spans:
        trimmed_events = []
        for e in retained_events:
            if e.get('purpose') in ('laughter', 'applause'):
                for ra, rb in remaining(e['source_frames'][0], e['source_frames'][1], empty_del_spans):
                    if rb > ra:
                        trimmed_events.append({**e, 'source_frames': [ra, rb]})
            else:
                trimmed_events.append(e)
        trimmed_laughter = [
            {**le, 'source_frames': [ra, rb]}
            for le in (role_res.get('laughter_events') or [])
            for ra, rb in remaining(le['source_frames'][0], le['source_frames'][1], empty_del_spans)
            if rb > ra
        ]
    else:
        trimmed_events = list(retained_events)
        trimmed_laughter = list(role_res.get('laughter_events') or [])

    # Single source of truth (mirrors boundary_review.apply_reviews): any local_delete(s) whose
    # merged delete interval [new_a, new_b] alters one or more speech-junction cuts requires a
    # range-bound assembled join observation obs-local-join-f{new_a:06d}-{new_b:06d}.json.
    all_cuts = list(onset_res.get('cuts') or [])
    rep_cuts = [c for c in all_cuts if c.get('purpose') == 'repeat_interpretation']
    merged_groups = resolve_merged_local_joins(
        [c['source_frames'] for c in all_cuts],
        [(c, c['source_frames']) for c in rep_cuts],
        [(idx, ld['source_frames']) for idx, ld in enumerate(local_deletes)],
    )
    grouped_ld_indices: set[int] = set()
    for grp in merged_groups:
        new_a, new_b = grp['target_range']
        ld_ranges = grp['local_delete_ranges']
        grouped_ld_indices.update(grp['local_delete_indices'])
        min_la = min(r[0] for r in ld_ranges)
        max_lb = max(r[1] for r in ld_ranges)
        aff_cuts = grp['affected_junction_keys']
        if not _is_verified_local_join_obs(ctx.run_dir, new_a, new_b, course=getattr(ctx, 'course', None)):
            expected_fname = local_join_obs_filename(new_a, new_b)
            pending.append({
                'kind': 'local_join_review',
                'priority': 'P0',
                'source_frames': [min_la, max_lb],
                'local_delete_ranges': ld_ranges,
                'cut_range': [new_a, new_b],
                'boundary_frame': new_b,
                'cut_id': str(aff_cuts[0]['id']),
                'affected_cut_ids': [str(c['id']) for c in aff_cuts],
                'reason': (
                    f'Local deletion(s) {ld_ranges} extend/merge repeat_interpretation cut(s) '
                    f'{grp["affected_junction_ranges"]} -> [{new_a},{new_b}); '
                    f'assembled join observation {expected_fname} required'
                ),
            })

    # P0-2: standalone or non-repeat-cut-adjacent local_deletes immediately preceding a retained
    # lecturer turn also create a new delete->keep seam requiring onset verification.
    if local_deletes:
        all_del_merged = merge_ranges([
            *[c['source_frames'] for c in all_cuts],
            *[ld['source_frames'] for ld in local_deletes],
        ])
        ret_roles_list = list(role_res.get('retained_roles') or [])
        verified_onsets = onset_res.get('onsets') or {}
        for ta, tb in all_del_merged:
            member_idxs = [i for i, ld in enumerate(local_deletes) if overlaps(ta, tb, ld['source_frames'][0], ld['source_frames'][1])]
            if not member_idxs or any(i in grouped_ld_indices for i in member_idxs):
                continue
            if tb >= ctx.total_frames:
                continue
            if any(e['source_frames'][0] <= tb < e['source_frames'][1] for e in trimmed_events):
                continue
            role_after = next((r.get('speaker') for r in ret_roles_list if r['source_frames'][0] <= tb < r['source_frames'][1]), None)
            if role_after not in ('lecturer', 'other'):
                continue
            if str(tb) in verified_onsets and verified_onsets[str(tb)].get('onset_verified') is True:
                continue
            right_lds = [local_deletes[i] for i in member_idxs if int(local_deletes[i]['source_frames'][1]) == tb]
            if right_lds and right_lds[0].get('boundary_role') == 'onset' and right_lds[0].get('lecturer_onset_frame') == tb:
                continue
            if not _is_verified_local_join_obs(ctx.run_dir, ta, tb, course=getattr(ctx, 'course', None)):
                ld_ranges = [local_deletes[i]['source_frames'] for i in member_idxs]
                expected_fname = local_join_obs_filename(ta, tb)
                pending.append({
                    'kind': 'local_join_review',
                    'priority': 'P0',
                    'source_frames': [min(r[0] for r in ld_ranges), max(r[1] for r in ld_ranges)],
                    'local_delete_ranges': ld_ranges,
                    'cut_range': [ta, tb],
                    'boundary_frame': tb,
                    'cut_id': f'local-del-{ta}-{tb}',
                    'reason': (
                        f'Local deletion(s) {ld_ranges} (merged [{ta},{tb})) precede retained lecturer speech; '
                        f'assembled join observation {expected_fname} required to verify resumed onset'
                    ),
                })

    return {
        'local_keeps': local_keeps,
        'local_deletes': local_deletes,
        'retained_events': trimmed_events,
        'laughter_events': trimmed_laughter,
        'pending': pending,
    }


def _resolve_course_video_category(course: dict | None) -> str | None:
    if not isinstance(course, dict):
        return None
    if course.get('content_route'):
        from content_contract import resolve_content_route
        return resolve_content_route(course)['video_category']
    try:
        from category_router import canonical_category, resolve_profile
        sp = str(course.get('video_subprofile') or course.get('subprofile') or '').strip()
        if sp and '.' in sp:
            cat = canonical_category(sp.split('.', 1)[0])
            if cat:
                return cat
        for key in ('video_category', 'content', 'course'):
            cat = canonical_category(course.get(key))
            if cat:
                return cat
        return resolve_profile(course).get('category')
    except Exception:
        return None


def _phase7_build_and_refine_anchors(
    ctx: AdjudicationContext, cand_res: dict, pkg_res: dict, onset_res: dict,
) -> dict:
    """Phase 7: Compute CTC+CAM++ waveform-locked speaker & non-speech anchors and apply obs-anchor-refine-*.json."""
    fps_f = float(ctx.fps)
    video_category = _resolve_course_video_category(getattr(ctx, 'course', None))
    raw_anchors = _build_speaker_anchors(
        raw_segments=cand_res['raw_segments'],
        cut_spans=onset_res['cut_spans'],
        opening_end=pkg_res['opening_end'],
        db=ctx.db, pcm=ctx.pcm, fps=fps_f, total_frames=ctx.total_frames,
        cues=ctx.cues, ctc_tokens=ctx.ctc_tokens,
        video_category=video_category,
    )
    anchor_ref_dir = ctx.run_dir / 'evidence' / 'anchors'
    anchor_refinements: list[tuple[Path, dict]] = []
    if anchor_ref_dir.is_dir():
        from content_contract import require_observation_policy
        ctx_course = getattr(ctx, 'course', None)
        for ap in sorted(p for p in anchor_ref_dir.glob('obs-anchor-refine-*.json') if not p.name.startswith('._')):
            arec = load(ap)
            if isinstance(ctx_course, dict) and ctx_course.get('content_route'):
                require_observation_policy(ctx_course, arec)
            verify_observation_media(arec, None, context=f'anchors/{ap.name}', obs_path=ap, run_dir=ctx.run_dir)
            ares = arec.get('result') if isinstance(arec.get('result'), dict) else arec
            if ares.get('audio_observed') is True and (
                isinstance(ares.get('refined_source_frame'), int) or ares.get('skip_anchor') is True
            ):
                anchor_refinements.append((ap.resolve(), ares))

    pregap_onsets = [int(pg['onset_frame']) for pg in (onset_res.get('pre_speech_gaps') or []) if 'onset_frame' in pg]
    verified_onsets = [
        (int(k), v) for k, v in (onset_res.get('onsets') or {}).items()
        if isinstance(v, dict) and v.get('onset_verified') is True
    ]
    pending_onset_boundaries = {
        int(it['boundary_frame'])
        for it in (onset_res.get('pending') or [])
        if it.get('kind') == 'onset_unresolved' and it.get('boundary_frame') is not None
    }
    used_ar_indices: set[int] = set()
    speaker_anchors: list[dict] = []
    pending: list[dict] = []
    for raw_sa in raw_anchors:
        sa = dict(raw_sa)
        # If a same-role post-cut resume coincides with an already-verified Phase 5 onset (or pending onset_unresolved), reuse it cleanly!
        if sa.get('from_speaker') == sa.get('to_speaker') and sa.get('needs_agent_refinement'):
            est_f = int(sa['est_source_frame'])
            if any(abs(est_f - pb) <= int(round(0.5 * fps_f)) for pb in pending_onset_boundaries):
                continue
            matched_vo = next(
                ((of, ov) for of, ov in verified_onsets if abs(of - est_f) <= int(round(2.0 * fps_f))),
                None,
            )
            if matched_vo is not None:
                of, ov = matched_vo
                sa['source_frame'] = of
                sa['needs_agent_refinement'] = False
                sa['method'] = 'phase5_verified_onset'
                if ov.get('obs_paths'):
                    sa['obs_path'] = ov['obs_paths'][0]
        if sa.get('needs_agent_refinement'):
            est_f = int(sa['source_frame'])
            tol = int(round(3.0 * fps_f))
            # P1-4: exact est_source_frame match first, then nearest unused within +/-3.0s
            cand_ars = [
                (abs(int(ares.get('est_source_frame', ares.get('refined_source_frame', est_f))) - est_f), idx, ap, ares)
                for idx, (ap, ares) in enumerate(anchor_refinements)
                if idx not in used_ar_indices
                and abs(int(ares.get('est_source_frame', ares.get('refined_source_frame', est_f))) - est_f) <= tol
            ]
            cand_ars.sort(key=lambda t: (t[0], t[1]))
            matched_ar = (cand_ars[0][1], cand_ars[0][2], cand_ars[0][3]) if cand_ars else None
            if matched_ar is not None:
                ar_idx, ap, ares = matched_ar
                used_ar_indices.add(ar_idx)
                if ares.get('skip_anchor') is True:
                    continue
                sa['source_frame'] = max(0, min(ctx.total_frames - 1, int(ares['refined_source_frame'])))
                sa['refinement_obs_path'] = str(ap)
                sa['needs_agent_refinement'] = False
                sa['method'] = 'local_agent_acoustic_refine'
                if ares.get('reason'):
                    sa['reason'] = str(ares['reason']).strip()
            else:
                pending.append({
                    'kind': 'anchor_refinement', 'priority': 'P1',
                    'source_frame': sa['source_frame'], 'est_source_frame': sa['est_source_frame'],
                    'from_speaker': sa['from_speaker'], 'to_speaker': sa['to_speaker'],
                    'method': sa['method'], 'onset_edge': sa.get('onset_edge'),
                    'ambiguity_kind': sa.get('ambiguity_kind'),
                    'reason': (
                        sa.get('ambiguity_reason')
                        or f'Speaker anchor at {sa["source_frame"]} fell back to {sa["method"]}; requires local 4s acoustic refinement'
                    ),
                })
        # Deduplicate speaker-resume anchor if a verified pre_speech_gap onset already sits nearby:
        # same-speaker post-cut resume within <=0.60s (avoids stacked duplicate anchors after a cut),
        # cross-speaker transitions within <=8 frames.
        same_spk_resume = (sa.get('from_speaker') == sa.get('to_speaker'))
        dedupe_tol = max(8, int(round(0.60 * fps_f))) if same_spk_resume else 8
        if sa.get('kind') != 'no_subtitle_interaction' and any(abs(int(sa['source_frame']) - pg_on) <= dedupe_tol for pg_on in pregap_onsets):
            continue
        speaker_anchors.append(sa)

    speaker_anchors.sort(key=lambda r: (int(r['source_frame']), 0 if r.get('kind') == 'no_subtitle_interaction' else 1))
    return {'speaker_anchors': speaker_anchors, 'pending': pending}


def adjudicate(course_path: Path, run_dir: Path) -> dict:
    """Fuse verified multimodal window observations + local acoustics/CTC/CAM++ into approved-boundaries.json."""
    ctx = _load_adjudication_context(course_path, run_dir)
    from content_contract import require_matching_route, require_observation_policy
    require_matching_route(ctx.course, ctx.plan)
    if ctx.course.get('content_route'):
        packaging = [ctx.plan.get('intro_task'), *(ctx.plan.get('packaging_tasks') or [])]
        for item in packaging:
            if item and (obs_path := ctx.perc_dir / f"obs-{item['task_id']}.json").is_file():
                require_observation_policy(ctx.course, load(obs_path))
    win_raw = _phase1a_load_window_observations(ctx)
    win_res = _phase1b_resolve_window_conflicts(ctx, win_raw)
    pkg_res = _phase2_adjudicate_packaging(ctx)
    _check_packaging_audio_conflicts(win_res, pkg_res, ctx.plan)

    inter_resolutions = _load_verified_local_obs(run_dir, 'interaction-review', 'obs-inter-*.json', course=ctx.course)
    onset_resolutions = _load_verified_local_obs(run_dir, 'onset-review', 'obs-onset-*.json', course=ctx.course)
    short_resolutions = _load_verified_local_obs(run_dir, 'short-review', 'obs-short-*.json', course=ctx.course)

    cand_res = _phase3_collect_protected_and_candidates(ctx, win_res, pkg_res['opening_end'], inter_resolutions)
    refined_res = _phase4_refine_and_coalesce_cuts(ctx, win_res, pkg_res, cand_res)
    onset_res = _phase5_verify_outer_onsets(ctx, win_res, pkg_res, cand_res, refined_res, onset_resolutions)
    role_res = _phase6a_build_retained_roles_and_events(ctx, cand_res, onset_res)
    short_res = _phase6b_route_short_clips(ctx, win_res, onset_res, role_res, short_resolutions)
    anchor_res = _phase7_build_and_refine_anchors(ctx, cand_res, pkg_res, onset_res)

    pending_reviews = [
        *pkg_res['pending'],
        *cand_res['pending'],
        *onset_res['pending'],
        *short_res['pending'],
        *anchor_res['pending'],
    ]
    _atomic_json(run_dir / 'evidence' / 'pending-reviews.json', {
        'schema': 'pending-reviews-v1',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'baseline_fingerprint': ctx.sdk['fingerprint'],
        'count': len(pending_reviews),
        'items': pending_reviews,
    })

    approved = {
        'schema': 'approved-boundaries-v1',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'course_path': str(course_path.resolve()),
        'course_sha256': sha(course_path),
        'video_category': _resolve_course_video_category(ctx.course),
        'baseline_fingerprint': ctx.sdk['fingerprint'],
        'scenes_sha256': sha(run_dir / 'scenes.json'),
        'observed_at': datetime.now(timezone.utc).isoformat(),
        'models': win_res['models_used'],
        'backends': win_res['backends_used'],
        'method': 'multimodal-perception + local-RMS + OmniCTC-20ms + CAM++-voiceprint',
        'fps': float(ctx.fps),
        'total_frames': ctx.total_frames,
        'windows': win_res['win_records'],
        'cuts': onset_res['cuts'],
        'human_review_alerts': [
            {'kind': 'opening_source_fade_audio_clip', 'priority': 'P0', **c}
            for c in pkg_res['opening_cuts'] if c.get('needs_human_review')
        ],
        'retained_roles': role_res['retained_roles'],
        'retained_events': short_res['retained_events'],
        'laughter_events': short_res['laughter_events'],
        'onsets': onset_res['onsets'],
        'pre_speech_gaps': onset_res['pre_speech_gaps'],
        'local_keeps': short_res['local_keeps'],
        'local_deletes': short_res['local_deletes'],
        'dialogue_transitions': win_res['dialogue_transitions'],
        'speaker_anchors': anchor_res['speaker_anchors'],
        'pending_reviews': pending_reviews,
    }
    from content_contract import resolve_content_route, validate_edit_contract
    route = resolve_content_route(ctx.course, required=False)
    validate_edit_contract(route, approved)
    if route:
        approved['content_route'] = route
    _atomic_json(run_dir / 'evidence' / 'approved-boundaries.json', approved)
    return approved


PREPARE_FOLLOWUP_KINDS = frozenset({
    'packaging_review',
    'observation_conflict',
    'short_clip_review',
    'local_join_review',
    'interactive_chain_review',
    'onset_unresolved',
    'anchor_refinement',
})


def prepare_followup_evidence(course_path: Path, run_dir: Path) -> dict:
    """Materialize exact-frame dense strips + local WAVs for all items in evidence/pending-reviews.json."""
    t0 = time.time()
    course = load(course_path)
    fps = _parse_fps(course['source']['rate'])
    total_frames = int(course['source']['frames'])
    video_path = course['source']['path']
    pend_p = run_dir / 'evidence' / 'pending-reviews.json'
    require(pend_p.is_file(), f'Missing {pend_p}; run adjudicate first')
    pend_doc = load(pend_p)
    items = pend_doc.get('items') or []

    pcm_p = run_dir / 'evidence' / 'acoustics' / 'source-mix.npy'
    if not pcm_p.is_file():
        raise FileNotFoundError(
            f'Missing required acoustic PCM file {pcm_p}; silent fallback to np.zeros(0) is forbidden'
        )
    pcm = np.load(pcm_p)

    short_tasks = []
    local_join_tasks = []
    inter_tasks = []
    onset_tasks = []
    anchor_tasks = []
    conflict_tasks = []
    packaging_tasks = []
    can_decode = Path(video_path).is_file() and Path(video_path).stat().st_size > 100

    for idx, it in enumerate(items):
        validate_pending_review_item(it, context=f'prepare_followup_evidence[{idx}]')
        kind = it.get('kind')
        if kind == 'packaging_review':
            tid = str(it['task_id'])
            sa, sb = int(it['source_frames'][0]), int(it['source_frames'][1])
            pdir = run_dir / 'evidence' / 'perception'
            wav_p = Path(it['wav_path']) if it.get('wav_path') and Path(it['wav_path']).is_file() else (pdir / f'{tid}.wav')
            if not wav_p.is_file():
                _write_wav_slice(pcm, fps, sa, sb, wav_p)
            strip_paths: list[str] = []
            strip_sha256s: list[str] = []
            sampled_frames: list[int] = []
            sampled_frame_chunks: list[list[int]] = []
            transition_hints: list[dict] = []
            if can_decode:
                import packaging_probe
                reprobe = packaging_probe.reprobe_packaging_followup(
                    video_path, sa, sb, fps, total_frames,
                    dest_png=pdir / f'{tid}-followup.png',
                    strip_builder=lambda vp, frames, f_fps, f_lo, dst, **kw: _build_frame_strip(
                        vp, frames, f_fps, f_lo, dst, cols=6, allow_approx_cache=False
                    ),
                )
                strip_paths = list(reprobe.get('strip_paths') or [])
                strip_sha256s = list(reprobe.get('strip_sha256s') or [])
                sampled_frames = list(reprobe.get('sampled_frames') or [])
                sampled_frame_chunks = list(reprobe.get('sampled_frame_chunks') or [])
                transition_hints = list(reprobe.get('transition_hints') or [])
            if not strip_paths:
                png_p = Path(it['strip_path']) if it.get('strip_path') and Path(it['strip_path']).is_file() else (pdir / f'{tid}.png')
                if png_p.is_file():
                    strip_paths = [str(png_p.resolve())]
                    strip_sha256s = [sha(png_p)]
            packaging_tasks.append({
                'task_id': tid,
                'packaging_kind': it.get('packaging_kind'),
                'candidate_range': it.get('candidate_range'),
                'source_frames': [sa, sb],
                'reason': it.get('reason') or '',
                'wav_path': str(wav_p.resolve()) if wav_p.is_file() else None,
                'wav_sha256': sha(wav_p) if wav_p.is_file() else None,
                'strip_path': strip_paths[0] if strip_paths else None,
                'strip_sha256': strip_sha256s[0] if strip_sha256s else None,
                'strip_paths': strip_paths,
                'strip_sha256s': strip_sha256s,
                'sampled_frames': sampled_frames,
                'sampled_frame_chunks': sampled_frame_chunks,
                'transition_hints': transition_hints,
            })
        elif kind == 'observation_conflict':
            sa, sb = int(it['source_frames'][0]), int(it['source_frames'][1])
            cdir = run_dir / 'evidence' / 'conflict-review'
            w_lo = max(0, sa - int(round(6.0 * fps)))
            w_hi = min(total_frames, sb + int(round(6.0 * fps)))
            wav_p = cdir / 'media' / f'conflict_f{sa:06d}_{sb:06d}.wav'
            dur_s = _write_wav_slice(pcm, fps, w_lo, w_hi, wav_p) if len(pcm) else 0.0
            picks = sorted({max(0, min(total_frames - 1, sa + round(i * max(1, sb - sa) / 5.0))) for i in range(6)})
            png_p = cdir / 'media' / f'conflict_f{sa:06d}_{sb:06d}.png'
            if can_decode and picks:
                _build_frame_strip(video_path, picks, fps, w_lo, png_p, cols=3, allow_approx_cache=False)
            conflict_tasks.append({
                'task_id': f'conflict-f{sa:06d}-{sb:06d}',
                'source_frames': [sa, sb],
                'context_frames': [w_lo, w_hi],
                'windows': it.get('windows') or [],
                'claims': it.get('claims') or [],
                'reason': it.get('reason') or '',
                'wav_path': str(wav_p.resolve()) if wav_p.is_file() else None,
                'wav_sha256': sha(wav_p) if wav_p.is_file() else None,
                'strip_path': str(png_p.resolve()) if png_p.is_file() else None,
                'strip_sha256': sha(png_p) if png_p.is_file() else None,
                'wav_duration_s': dur_s,
            })
        elif kind == 'short_clip_review':
            lo_s, hi_s = int(it['source_frames'][0]), int(it['source_frames'][1])
            sdir = run_dir / 'evidence' / 'short-review'
            w_lo = max(0, lo_s - int(round(1.0 * fps)))
            w_hi = min(total_frames, hi_s + int(round(1.0 * fps)))
            wav_p = sdir / 'media' / f'short_{idx:03d}_{lo_s}_{hi_s}.wav'
            dur_s = _write_wav_slice(pcm, fps, w_lo, w_hi, wav_p) if len(pcm) else 0.0
            f_lo = max(0, lo_s - 3)
            f_hi = min(total_frames - 1, hi_s + 2)
            span_f = list(range(f_lo, f_hi + 1))
            if len(span_f) > 16:
                picks = sorted({f_lo + round(i * (f_hi - f_lo) / 15.0) for i in range(16)})
            else:
                picks = span_f
            png_p = sdir / 'media' / f'short_{idx:03d}_{lo_s}_{hi_s}.png'
            if can_decode and picks:
                _build_frame_strip(video_path, picks, fps, lo_s, png_p, cols=4, allow_approx_cache=False)
            short_tasks.append({
                'task_id': f'short-{idx:03d}',
                'bucket': it.get('bucket'),
                'source_frames': [lo_s, hi_s],
                'shot_range': it.get('shot_range'),
                'reviewed_range': [w_lo, w_hi],
                'sampled_frames': picks,
                'wav_path': str(wav_p.resolve()) if wav_p.is_file() else None,
                'wav_sha256': sha(wav_p) if wav_p.is_file() else None,
                'strip_path': str(png_p.resolve()) if png_p.is_file() else None,
                'strip_sha256': sha(png_p) if png_p.is_file() else None,
                'wav_duration_s': dur_s,
            })
        elif kind == 'local_join_review':
            la, lb = int(it['source_frames'][0]), int(it['source_frames'][1])
            ca = min(int(it['cut_range'][0]), la)
            bf = max(int(it['cut_range'][1]), lb, int(it['boundary_frame']))
            sdir = run_dir / 'evidence' / 'short-review'
            l0, l1 = max(0, ca - int(round(3.0 * fps))), ca
            r0, r1 = bf, min(total_frames, bf + int(round(6.0 * fps)))
            wav_p = sdir / 'media' / f'local_join_f{ca:06d}_{bf:06d}.wav'
            sr = 16000
            if len(pcm):
                seg_l = pcm[max(0, int(round(l0 / fps * sr))):min(len(pcm), int(round(l1 / fps * sr)))]
                seg_r = pcm[max(0, int(round(r0 / fps * sr))):min(len(pcm), int(round(r1 / fps * sr)))]
                stitched = np.concatenate([seg_l, seg_r]) if (len(seg_l) or len(seg_r)) else np.zeros(0, dtype=np.float32)
                wav_p.parent.mkdir(parents=True, exist_ok=True)
                with wave.open(str(wav_p), 'wb') as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    wf.writeframes((np.clip(stitched, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes())
                dur_s = round(len(stitched) / sr, 3)
            else:
                dur_s = 0.0
            picks_l = [max(0, ca - 1 - k * 3) for k in range(5, -1, -1)]
            picks_r = [min(total_frames - 1, bf + k * 3) for k in range(6)]
            picks = sorted(set(picks_l + picks_r))
            png_p = sdir / 'media' / f'local_join_f{ca:06d}_{bf:06d}.png'
            if can_decode and picks:
                _build_frame_strip(video_path, picks, fps, l0, png_p, cols=6, allow_approx_cache=False)
            local_join_tasks.append({
                'task_id': f'local-join-f{ca:06d}-{bf:06d}',
                'cut_id': it.get('cut_id'),
                'cut_range': [ca, bf],
                'source_frames': [la, lb],
                'local_delete_ranges': it.get('local_delete_ranges') or [[la, lb]],
                'boundary_frame': bf,
                'left_frames': [l0, l1],
                'right_frames': [r0, r1],
                'wav_path': str(wav_p.resolve()) if wav_p.is_file() else None,
                'wav_sha256': sha(wav_p) if wav_p.is_file() else None,
                'strip_path': str(png_p.resolve()) if png_p.is_file() else None,
                'strip_sha256': sha(png_p) if png_p.is_file() else None,
                'wav_duration_s': dur_s,
            })
        elif kind == 'interactive_chain_review':
            sa, sb = int(it['source_frames'][0]), int(it['source_frames'][1])
            idir = run_dir / 'evidence' / 'interaction-review'
            w_lo = max(0, sa - int(round(3.0 * fps)))
            w_hi = min(total_frames, sb + int(round(3.0 * fps)))
            wav_p = idir / 'media' / f'inter_{idx:03d}_{sa}_{sb}.wav'
            dur_s = _write_wav_slice(pcm, fps, w_lo, w_hi, wav_p) if len(pcm) else 0.0
            picks = sorted({max(0, min(total_frames - 1, sa + round(i * max(1, sb - sa) / 5.0))) for i in range(6)})
            png_p = idir / 'media' / f'inter_{idx:03d}_{sa}_{sb}.png'
            if can_decode and picks:
                _build_frame_strip(video_path, picks, fps, w_lo, png_p, cols=3, allow_approx_cache=False)
            inter_tasks.append({
                'task_id': f'inter-{idx:03d}',
                'source_frames': [sa, sb],
                'context_frames': [w_lo, w_hi],
                'signals': it.get('signals') or [],
                'wav_path': str(wav_p.resolve()) if wav_p.is_file() else None,
                'wav_sha256': sha(wav_p) if wav_p.is_file() else None,
                'strip_path': str(png_p.resolve()) if png_p.is_file() else None,
                'strip_sha256': sha(png_p) if png_p.is_file() else None,
                'wav_duration_s': dur_s,
            })
        elif kind == 'onset_unresolved':
            bf = int(it.get('boundary_frame', 0))
            odir = run_dir / 'evidence' / 'onset-review'
            w_lo = max(0, bf - int(round(1.0 * fps)))
            w_hi = min(total_frames, bf + int(round(2.5 * fps)))
            wav_p = odir / 'media' / f'onset_{idx:03d}_{bf}.wav'
            dur_s = _write_wav_slice(pcm, fps, w_lo, w_hi, wav_p) if len(pcm) else 0.0
            onset_tasks.append({
                'task_id': f'onset-{idx:03d}',
                'cut_id': it.get('cut_id'),
                'boundary_frame': bf,
                'context_frames': [w_lo, w_hi],
                'onset_edge': it.get('onset_edge'),
                'wav_path': str(wav_p.resolve()) if wav_p.is_file() else None,
                'wav_sha256': sha(wav_p) if wav_p.is_file() else None,
                'wav_duration_s': dur_s,
            })
        elif kind == 'anchor_refinement':
            sf = int(it.get('source_frame', 0))
            adir = run_dir / 'evidence' / 'anchors'
            w_lo = max(0, sf - int(round(2.0 * fps)))
            w_hi = min(total_frames, sf + int(round(2.0 * fps)))
            wav_p = adir / 'media' / f'anchor_{idx:03d}_{sf}.wav'
            dur_s = _write_wav_slice(pcm, fps, w_lo, w_hi, wav_p) if len(pcm) else 0.0
            anchor_tasks.append({
                'task_id': f'anchor-{idx:03d}',
                'source_frame': sf,
                'from_speaker': it.get('from_speaker'),
                'to_speaker': it.get('to_speaker'),
                'context_frames': [w_lo, w_hi],
                'wav_path': str(wav_p.resolve()) if wav_p.is_file() else None,
                'wav_sha256': sha(wav_p) if wav_p.is_file() else None,
                'wav_duration_s': dur_s,
            })

    if short_tasks:
        _atomic_json(run_dir / 'evidence' / 'short-review' / 'short-plan.json', {'schema': 'short-plan-v1', 'tasks': short_tasks})
    if local_join_tasks:
        _atomic_json(run_dir / 'evidence' / 'short-review' / 'local-join-plan.json', {'schema': 'local-join-plan-v1', 'tasks': local_join_tasks})
    if inter_tasks:
        _atomic_json(run_dir / 'evidence' / 'interaction-review' / 'interaction-plan.json', {'schema': 'interaction-plan-v1', 'tasks': inter_tasks})
    if onset_tasks:
        _atomic_json(run_dir / 'evidence' / 'onset-review' / 'onset-plan.json', {'schema': 'onset-plan-v1', 'tasks': onset_tasks})
    if anchor_tasks:
        _atomic_json(run_dir / 'evidence' / 'anchors' / 'anchor-refine-plan.json', {'schema': 'anchor-refine-plan-v1', 'tasks': anchor_tasks})
    if conflict_tasks:
        _atomic_json(run_dir / 'evidence' / 'conflict-review' / 'conflict-plan.json', {'schema': 'conflict-plan-v1', 'tasks': conflict_tasks})
    if packaging_tasks:
        _atomic_json(run_dir / 'evidence' / 'perception' / 'packaging-followup-plan.json', {'schema': 'packaging-followup-plan-v1', 'tasks': packaging_tasks})

    return {
        'schema': 'followup-evidence-v1',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'packaging_tasks': len(packaging_tasks),
        'conflict_tasks': len(conflict_tasks),
        'short_tasks': len(short_tasks),
        'local_join_tasks': len(local_join_tasks),
        'interaction_tasks': len(inter_tasks),
        'onset_tasks': len(onset_tasks),
        'anchor_tasks': len(anchor_tasks),
        'elapsed_seconds': round(time.time() - t0, 3),
    }


_NON_LEXICAL_PREP_RE = re.compile(
    r'(clears?\s+throat|throat\s*clear|cough|prepares?\s+to\s+answer|adjusts?\s+mic|mic\s+check|'
    r'清嗓|咳嗽|准备回答|试麦|调整话筒)',
    re.IGNORECASE,
)


def _chinese_speaker_anchor_name(
    from_spk: str,
    to_spk: str,
    *,
    same_role_resume: bool = False,
    video_category: str | None = None,
) -> str:
    """Human-readable plain-Chinese DaVinci marker label (never raw English role enums).

    Uses category-aware phrasing so speeches/courses never receive Q&A labels like '堪布开始回答' or '回答结束·观众发言'.
    """
    role_cn = {'host': '主持人', 'lecturer': '堪布', 'audience': '观众', 'other': '现场'}
    if from_spk == 'opening':
        return {'host': '主持人开场', 'lecturer': '堪布开场', 'audience': '观众开场'}.get(to_spk, '现场开场')
    if same_role_resume or from_spk == to_spk:
        return {'lecturer': '堪布恢复讲话', 'host': '主持人恢复讲话', 'audience': '观众恢复发言'}.get(to_spk, '恢复讲话')

    cat = None
    if video_category:
        try:
            from category_router import canonical_category
            cat = canonical_category(str(video_category))
        except Exception:
            cat = str(video_category).strip().lower()

    if cat in ('speech', 'course'):
        verb = '演讲' if cat == 'speech' else '讲课'
        pair_map = {
            ('host', 'audience'): '现场观众发言',
            ('host', 'lecturer'): f'堪布开始{verb}',
            ('audience', 'lecturer'): f'堪布继续{verb}',
            ('lecturer', 'audience'): '现场观众插话/互动',
            ('lecturer', 'host'): '主持人发言',
            ('audience', 'host'): '观众发言结束·主持人发言',
        }
    else:
        pair_map = {
            ('host', 'audience'): '观众开始提问',
            ('host', 'lecturer'): '堪布开始讲话',
            ('audience', 'lecturer'): '堪布开始回答',
            ('lecturer', 'audience'): '回答结束·观众发言',
            ('lecturer', 'host'): '回答结束·主持人发言',
            ('audience', 'host'): '提问结束·主持人发言',
        }
    if (from_spk, to_spk) in pair_map:
        return pair_map[(from_spk, to_spk)]
    return f'{role_cn.get(from_spk, "现场")}转{role_cn.get(to_spk, "发言")}'


def _build_speaker_anchors(
    *,
    raw_segments: list[dict],
    cut_spans: list[list[int]],
    opening_end: int,
    db: np.ndarray,
    pcm: np.ndarray,
    fps: float,
    total_frames: int,
    cues: list[dict] | None = None,
    ctc_tokens: list[dict] | None = None,
    video_category: str | None = None,
) -> list[dict]:
    """Compute CTC+CAM++ waveform-locked opening, speaker-transition, and retained applause/laughter anchors."""
    speak_types = frozenset({'speech', 'interaction'})
    speak_roles = frozenset({'lecturer', 'host', 'audience'})
    non_speech_types = frozenset({'applause', 'laughter'})
    sr = 16000
    cues_sorted = sorted(list(cues or []), key=lambda c: (int(c['start']), int(c['end'])))
    ctc_frames = sorted(
        int(t['frame']) for t in (ctc_tokens or [])
        if isinstance(t, dict) and t.get('frame') is not None
        and str(t.get('text') or t.get('token') or '').strip() != ''
    )

    # 1. Collect retained non-speech (applause/laughter) spans from Stage 2 raw_segments
    raw_ns_rows: list[dict] = []
    for s in sorted(raw_segments, key=lambda x: (int(x['start']), int(x['end']))):
        if s.get('content_type') not in non_speech_types:
            continue
        sa = max(opening_end, int(s['start']))
        sb = min(total_frames, int(s['end']))
        if sb <= sa:
            continue
        for ra, rb in remaining(sa, sb, cut_spans):
            if rb - ra < int(round(0.40 * fps)):
                continue
            raw_ns_rows.append({
                'start': ra, 'end': rb,
                'content_type': str(s['content_type']),
                'summary': s.get('summary') or str(s['content_type']),
                'window_id': s.get('window_id'),
                'obs_path': s.get('obs_path'),
            })
    # P1-1: Merge adjacent retained applause/laughter rows within <= 2.0s if no cut or subtitle cue separates them
    cue_spans_all = [[int(c['start']), int(c['end'])] for c in (cues or [])]
    ns_rows: list[dict] = []
    for row in raw_ns_rows:
        if (
            ns_rows
            and ns_rows[-1]['content_type'] == row['content_type']
            and row['start'] - ns_rows[-1]['end'] <= int(round(2.0 * fps))
            and not any(a < row['start'] and b > ns_rows[-1]['end'] for a, b in cut_spans)
            and not any(a < row['start'] and b > ns_rows[-1]['end'] for a, b in cue_spans_all)
        ):
            ns_rows[-1]['end'] = max(ns_rows[-1]['end'], row['end'])
        else:
            ns_rows.append(dict(row))
    ns_spans = merge_ranges([[r['start'], r['end']] for r in ns_rows])
    min_ns_anchor_f = int(round(1.5 * fps))
    significant_ns_spans = [
        [r['start'], r['end']] for r in ns_rows if (r['end'] - r['start']) >= min_ns_anchor_f
    ]

    def _separated_by_cut_or_ns(prev_end: int, next_start: int) -> bool:
        if next_start <= prev_end:
            return False
        if any(a < next_start and b > prev_end for a, b in cut_spans):
            return True
        if any(na < next_start and nb > prev_end for na, nb in significant_ns_spans):
            return True
        return False

    # 2. Build speaking turns, splitting same-role turns across deleted cuts or >=1.5s applause/laughter
    turns: list[dict] = []
    for s in sorted(raw_segments, key=lambda x: (int(x['start']), int(x['end']))):
        if s.get('repeat_interpretation'):
            continue
        if s.get('content_type') not in speak_types:
            continue
        spk = s.get('speaker')
        if spk not in speak_roles:
            continue
        if str(s.get('language') or '').strip().lower() == 'none':
            continue
        if s.get('overlaps_with_retained'):
            continue
        sa = max(opening_end, int(s['start']))
        sb = min(total_frames, int(s['end']))
        if sb <= sa:
            continue
        summary_s = str(s.get('summary') or f'{spk} speech')
        for ra, rb in remaining(sa, sb, cut_spans):
            # P0-12: suppress <0.35s micro-interjections (e.g. '嗯'/'好') from causing paired blue-marker storms
            if rb - ra < int(round(0.35 * fps)):
                continue
            if turns and turns[-1]['speaker'] == spk and not _separated_by_cut_or_ns(turns[-1]['end'], ra):
                turns[-1]['end'] = max(turns[-1]['end'], rb)
                turns[-1]['sub_segments'].append({'start': ra, 'end': rb, 'summary': summary_s})
            else:
                turns.append({
                    'start': ra,
                    'end': rb,
                    'speaker': spk,
                    'summary': summary_s,
                    'window_id': s.get('window_id'),
                    'obs_path': s.get('obs_path'),
                    'sub_segments': [{'start': ra, 'end': rb, 'summary': summary_s}],
                })

    if not turns:
        return []

    # Required CAM++ speaker embedding extractor (local ONNX CPU; fail-closed, ZERO silent fallback!)
    import sherpa_onnx
    from setup_env import locate_campplus, models_root

    camp_p = locate_campplus(models_root())
    if camp_p is None or not Path(camp_p).is_file():
        raise FileNotFoundError(
            f'Required CAM++ ONNX model missing under {models_root()} for speaker-anchor refinement; '
            'silent fallback to ext=None is forbidden'
        )
    if pcm is None or len(pcm) == 0:
        raise ValueError('Non-empty 16kHz PCM array is required for CAM++ speaker-anchor refinement')
    cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(camp_p), num_threads=4, provider='cpu',
    )
    ext = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)

    def _emb(sf: int, ef: int) -> np.ndarray | None:
        if ext is None or pcm is None or len(pcm) == 0:
            return None
        i0 = max(0, int(round(sf / fps * sr)))
        i1 = min(len(pcm), int(round(ef / fps * sr)))
        if i1 - i0 < int(0.25 * sr):
            return None
        stream = ext.create_stream()
        stream.accept_waveform(sr, pcm[i0:i1].astype(np.float32))
        stream.input_finished()
        if not ext.is_ready(stream):
            return None
        vec = np.asarray(ext.compute(stream), dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        return (vec / norm) if norm > 1e-9 else None

    def _cos(a: np.ndarray | None, b: np.ndarray | None) -> float:
        return float(np.dot(a, b)) if (a is not None and b is not None) else 0.0

    def _find_bursts(lo_f: int, hi_f: int) -> tuple[list[tuple[int, int]], float, float]:
        sub = db[lo_f:hi_f]
        if len(sub) < 5:
            return [], -48.0, -38.0
        floor = float(np.percentile(sub, 10))
        thresh = min(-32.0, max(-42.0, floor + 10.0))
        v = (sub > thresh).copy()
        max_dip = max(2, int(round(0.08 * fps)))
        i = 0
        while i < len(v):
            if not v[i]:
                j = i
                while j < len(v) and not v[j]:
                    j += 1
                if i > 0 and j < len(v) and (j - i) <= max_dip:
                    v[i:j] = True
                i = j
            else:
                i += 1
        min_burst = max(3, int(round(0.12 * fps)))
        bursts = []
        i = 0
        while i < len(v):
            if v[i]:
                j = i
                while j < len(v) and v[j]:
                    j += 1
                if j - i >= min_burst:
                    bursts.append((lo_f + i, lo_f + j))
                i = j
            else:
                i += 1
        return bursts, floor, thresh

    def _first_ctc_onset(lo_f: int, hi_f: int, target_f: int, floor_db: float) -> AcousticEdge | None:
        if not ctc_frames:
            return None
        # Look for first CTC phonetic token near target_f inside [lo_f, hi_f)
        win_lo = max(lo_f, target_f - int(round(0.6 * fps)))
        win_hi = min(hi_f, target_f + int(round(1.2 * fps)))
        hits = [f for f in ctc_frames if win_lo <= f < win_hi]
        if not hits:
            return None
        tok_f = hits[0]
        # Walk back at most 0.35s from the first phonetic token to capture consonant attack without sliding into breath/applause
        wb_lo = max(lo_f, tok_f - int(round(0.35 * fps)))
        edge = _walk_back_onset(db, tok_f, wb_lo, fps, floor_db=floor_db)
        if edge.found and edge.frame is not None:
            return edge
        return AcousticEdge(frame=tok_f, found=True, status='found', peak_db=float(db[min(len(db) - 1, tok_f)]))

    def _first_cue_in_turn(t_start: int, t_end: int) -> dict | None:
        for c in cues_sorted:
            cs, ce = int(c['start']), int(c['end'])
            if ce <= t_start + int(round(0.15 * fps)):
                continue
            if cs >= t_end:
                break
            if cs >= t_start - int(round(0.5 * fps)):
                return c
        return None

    anchors_out: list[dict] = []

    # 3. Rule A: Opening first-speaker anchor (idx == 0) -- covers Q&A host opening AND single-lecturer talks!
    first_t = turns[0]
    first_est = max(opening_end, int(first_t['start']))
    first_lo = max(opening_end, first_est - int(round(0.5 * fps)))
    first_hi = min(total_frames, int(first_t['end']), first_est + int(round(2.5 * fps)))
    first_chosen = first_est
    first_method = 'opening_rms_onset'
    first_edge = AcousticEdge(frame=first_est, found=True, status='found', peak_db=float(db[min(len(db) - 1, first_est)]))
    if first_hi > first_lo + 5:
        f_bursts, f_floor, _ = _find_bursts(first_lo, first_hi)
        already_voiced_at_open = (
            first_est < len(db)
            and float(db[first_est]) > -36.0
            and opening_end > 0
            and first_est == opening_end
        )
        if already_voiced_at_open:
            first_chosen = first_est
            first_method = 'opening_rms_onset'
        else:
            ctc_e = _first_ctc_onset(first_lo, first_hi, first_est, f_floor)
            if ctc_e is not None and ctc_e.frame is not None and abs(ctc_e.frame - first_est) <= int(round(1.0 * fps)):
                first_chosen = ctc_e.frame
                first_edge = ctc_e
                first_method = 'ctc_rms_onset'
            elif f_bursts:
                near_b = min(f_bursts, key=lambda b: abs(b[0] - first_est))
                wb_e = _walk_back_onset(db, near_b[0], first_lo, fps, floor_db=f_floor)
                if wb_e.found and wb_e.frame is not None:
                    first_chosen = wb_e.frame
                    first_edge = wb_e
                elif float(db[min(len(db) - 1, first_est)]) > -38.0:
                    first_chosen = first_est
        first_chosen = max(opening_end, min(total_frames - 1, int(first_chosen)))
        if any(a <= first_chosen < b for a, b in cut_spans):
            first_chosen = first_est
    anchors_out.append({
        'source_frame': first_chosen,
        'est_source_frame': first_est,
        'from_speaker': 'opening',
        'to_speaker': first_t['speaker'],
        'kind': 'speaker_boundary',
        'name': _chinese_speaker_anchor_name('opening', first_t['speaker'], video_category=video_category),
        'resume_same_speaker': False,
        'method': first_method,
        'onset_edge': first_edge.to_dict(),
        'needs_agent_refinement': False,
        'campp_sim_prev': 0.0,
        'campp_sim_next': 1.0,
        'reason': first_t['summary'],
        'window_id': first_t.get('window_id'),
        'obs_path': first_t.get('obs_path'),
    })

    # 4. Rule B: Retained >= 1.5s applause/laughter non-speech entry anchors (reusing Stage 2 observations!)
    for nr in ns_rows:
        if nr['end'] - nr['start'] < min_ns_anchor_f:
            continue
        ns_start = int(nr['start'])
        ns_end = int(nr['end'])
        # Clamp start after any preceding subtitle cue ending within [ns_start, ns_start + 1.0s] so we never split a caption
        for c in cues_sorted:
            cs, ce = int(c['start']), int(c['end'])
            if cs <= ns_start < ce and (ce - ns_start) <= int(round(1.0 * fps)):
                ns_start = max(ns_start, ce)
            elif cs > ns_start and cs < ns_end:
                ns_end = min(ns_end, cs)
                break
        if ns_end - ns_start < int(round(1.2 * fps)):
            continue
        if any(int(c['start']) <= ns_start < int(c['end']) for c in cues_sorted):
            continue
        if any(a <= ns_start < b for a, b in cut_spans):
            continue
        ct = nr['content_type']
        label_cn = '现场笑声（不配音）' if ct == 'laughter' else '现场掌声（不配音）'
        anchors_out.append({
            'source_frame': ns_start,
            'source_end_frame': ns_end,
            'est_source_frame': int(nr['start']),
            'from_speaker': 'speech',
            'to_speaker': 'audience',
            'kind': 'no_subtitle_interaction',
            'content_type': ct,
            'name': label_cn,
            'method': 'stage2_nonspeech_entry',
            'onset_edge': {'frame': ns_start, 'found': True, 'status': 'found'},
            'needs_agent_refinement': False,
            'campp_sim_prev': 0.0,
            'campp_sim_next': 0.0,
            'reason': f'Stage 2 听辨保留无字幕{label_cn}（{round((ns_end - ns_start) / fps, 2)}s）：{nr["summary"]}',
            'window_id': nr.get('window_id'),
            'obs_path': nr.get('obs_path'),
        })

    # 5. Rules C & D: Speaker-transition & post-cut/post-reaction resume anchors (idx >= 1)
    for idx in range(1, len(turns)):
        prev_t, cur_t = turns[idx - 1], turns[idx]
        est = int(cur_t['start'])
        gap_between = est - int(prev_t['end'])
        same_role_resume = (prev_t['speaker'] == cur_t['speaker'])

        # Check non-lexical prep / throat-clearing before first caption in cur_t (fixes #17 -5s bug!)
        first_cue = _first_cue_in_turn(int(cur_t['start']), int(cur_t['end']))
        prep_skipped = False
        ambiguity_kind = None
        ambiguity_reason = None
        if first_cue is not None:
            fc_start = int(first_cue['start'])
            if (fc_start - est) >= int(round(1.5 * fps)):
                lead_subs = [
                    ss for ss in (cur_t.get('sub_segments') or [])
                    if int(ss['start']) < fc_start
                ]
                lead_text = ' '.join(str(ss.get('summary') or '') for ss in lead_subs)
                if _NON_LEXICAL_PREP_RE.search(lead_text):
                    est = fc_start
                    prep_skipped = True
                elif (fc_start - est) <= int(round(8.0 * fps)) and not same_role_resume:
                    ambiguity_kind = 'short_prep_before_caption'
                    ambiguity_reason = (
                        f'Speaker `{cur_t["speaker"]}` has {round((fc_start - est) / fps, 2)}s uncaptioned audio '
                        f'before first subtitle cue ({fc_start}); verify whether to anchor short response or formal onset'
                    )

        # Check if applause/laughter immediately preceded this speaker onset
        preceding_ns_end = None
        for na, nb in ns_spans:
            if prev_t['end'] - int(round(1.0 * fps)) <= na and nb <= est + int(round(1.0 * fps)):
                preceding_ns_end = max(preceding_ns_end or 0, nb)

        # Build clean reference embeddings away from the transition boundary
        p_hi = min(int(prev_t['end']), est - int(round(1.5 * fps)))
        p_lo = max(int(prev_t['start']), p_hi - int(round(8.0 * fps)))
        if p_hi - p_lo < int(round(0.8 * fps)):
            p_lo, p_hi = int(prev_t['start']), int(prev_t['end'])
        n_lo = max(est, est + int(round(1.5 * fps)))
        n_hi = min(int(cur_t['end']), n_lo + int(round(8.0 * fps)))
        if n_hi - n_lo < int(round(0.8 * fps)):
            n_lo, n_hi = est, int(cur_t['end'])

        ep = _emb(p_lo, p_hi)
        en = _emb(n_lo, n_hi)

        if prep_skipped:
            lo_f = max(opening_end, est - int(round(0.6 * fps)))
        elif preceding_ns_end is not None:
            lo_f = max(opening_end, preceding_ns_end - int(round(0.25 * fps)))
        elif gap_between < int(round(1.5 * fps)):
            lo_f = max(opening_end, int(prev_t['start']) + int(round(0.5 * fps)), est - int(round(3.0 * fps)))
        else:
            lo_f = max(opening_end, int(prev_t['end']), est - int(round(1.5 * fps)))
        hi_f = min(total_frames, int(cur_t['end']), est + int(round(3.0 * fps)))

        chosen = est
        best_sp, best_sn = 0.0, 0.0
        method_tag = 'multimodal_est'
        wb_edge = AcousticEdge(frame=None, found=False, status='not_found')

        if hi_f > lo_f + 5:
            bursts, floor, _thresh = _find_bursts(lo_f, hi_f)
            # Prefer 20ms Omni CTC phonetic onset when available near est (or near first_cue if aligned)
            ctc_target = int(first_cue['start']) if (first_cue is not None and abs(int(first_cue['start']) - est) <= int(round(1.0 * fps))) else est
            ctc_edge = _first_ctc_onset(lo_f, hi_f, ctc_target, floor)
            ctc_accepted = False
            if ctc_edge is not None and ctc_edge.frame is not None and (prep_skipped or same_role_resume or preceding_ns_end is not None or abs(ctc_edge.frame - ctc_target) <= int(round(0.8 * fps))):
                cand_f = ctc_edge.frame
                eb = _emb(cand_f, min(hi_f, cand_f + int(round(2.0 * fps))))
                sp_c, sn_c = (_cos(eb, ep), _cos(eb, en)) if (eb is not None and ep is not None and en is not None) else (0.0, 0.0)
                # P0-12: reject CTC snap if CAM++ clearly says it belongs to the PREVIOUS speaker's tail!
                if same_role_resume or eb is None or ep is None or en is None or (sp_c - sn_c) < 0.15:
                    chosen = cand_f
                    wb_edge = ctc_edge
                    method_tag = 'ctc_rms_onset'
                    best_sp, best_sn = sp_c, sn_c
                    ctc_accepted = True
            if not ctc_accepted and not same_role_resume and ext is not None and ep is not None and en is not None and bursts:
                scored = []
                for ba, bb in bursts:
                    eb = _emb(ba, min(bb, ba + int(round(2.5 * fps))))
                    if eb is None:
                        continue
                    sp, sn = _cos(eb, ep), _cos(eb, en)
                    scored.append((ba, bb, sp, sn))
                if scored:
                    valid_ks = [
                        k for k, (_ba, _bb, sp, sn) in enumerate(scored)
                        if sn >= 0.22 and (sn - sp) >= 0.15
                    ]
                    if valid_ks:
                        best_k = max(
                            valid_ks,
                            key=lambda k: (
                                sum(s[2] - s[3] for s in scored[:k])
                                + sum(s[3] - s[2] for s in scored[k:])
                            ),
                        )
                        win_ba, win_bb, best_sp, best_sn = scored[best_k]
                        if preceding_ns_end is not None and (win_bb - win_ba) > int(round(2.5 * fps)):
                            step = max(5, int(round(0.25 * fps)))
                            probe_w = int(round(1.0 * fps))
                            for pf in range(win_ba, max(win_ba + 1, win_bb - probe_w), step):
                                peb = _emb(pf, min(win_bb, pf + probe_w))
                                if peb is not None:
                                    psp, psn = _cos(peb, ep), _cos(peb, en)
                                    if psn >= 0.30 and (psn - psp) >= 0.15:
                                        win_ba, best_sp, best_sn = pf, psp, psn
                                        break
                        wb_edge = _walk_back_onset(db, win_ba, lo_f, fps, floor_db=floor)
                        if wb_edge.found and wb_edge.frame is not None:
                            chosen = wb_edge.frame
                            method_tag = 'campp_rms_onset'
            elif not ctc_accepted and bursts:
                near = min(bursts, key=lambda b: abs(b[0] - est))
                wb_edge = _walk_back_onset(db, near[0], lo_f, fps, floor_db=floor)
                if wb_edge.found and wb_edge.frame is not None:
                    chosen = wb_edge.frame
                    method_tag = 'rms_onset'
            if same_role_resume and method_tag == 'multimodal_est' and est < len(db) and float(db[est]) > -38.0:
                chosen = est
                wb_edge = AcousticEdge(frame=est, found=True, status='found', peak_db=float(db[est]))
                method_tag = 'post_cut_rms_onset'

        # Applause-tail drift guard: if applause immediately preceded and onset drifted >1.0s past est without CTC, request local refinement
        if (
            preceding_ns_end is not None
            and method_tag != 'ctc_rms_onset'
            and abs(chosen - est) > int(round(1.0 * fps))
        ):
            ambiguity_kind = ambiguity_kind or 'applause_tail_drift'
            ambiguity_reason = ambiguity_reason or (
                f'Onset after applause drifted {round((chosen - est) / fps, 2)}s from Stage 2 est ({est}); '
                'requires local 4s acoustic verification'
            )

        chosen = max(opening_end, min(total_frames - 1, int(chosen)))
        if any(a <= chosen < b for a, b in cut_spans):
            chosen = est

        prev_spk = prev_t['speaker']
        cur_spk = cur_t['speaker']
        is_resume = (prev_spk in ('audience', 'host') and cur_spk == 'lecturer') or (same_role_resume and cur_spk == 'lecturer')
        kind = 'interaction_resume' if is_resume else 'speaker_boundary'
        name = _chinese_speaker_anchor_name(prev_spk, cur_spk, same_role_resume=same_role_resume, video_category=video_category)
        needs_refine = bool(
            method_tag == 'multimodal_est'
            or not wb_edge.found
            or wb_edge.status != 'found'
            or ambiguity_kind is not None
        )
        anchors_out.append({
            'source_frame': chosen,
            'est_source_frame': est,
            'from_speaker': prev_spk,
            'to_speaker': cur_spk,
            'kind': kind,
            'name': name,
            'resume_same_speaker': bool(same_role_resume),
            'method': method_tag,
            'onset_edge': wb_edge.to_dict(),
            'needs_agent_refinement': needs_refine,
            **({'ambiguity_kind': ambiguity_kind, 'ambiguity_reason': ambiguity_reason} if ambiguity_kind else {}),
            'campp_sim_prev': round(best_sp, 4),
            'campp_sim_next': round(best_sn, 4),
            'reason': cur_t['summary'],
            'window_id': cur_t.get('window_id'),
            'obs_path': cur_t.get('obs_path'),
        })

    anchors_out.sort(key=lambda r: (int(r['source_frame']), 0 if r.get('kind') == 'no_subtitle_interaction' else 1))
    return anchors_out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    pp = sub.add_parser('plan-perception', help='Slice <=42s local WAVs + visual strips + acoustic context for perception')
    pp.add_argument('--course', type=Path, required=True)
    pp.add_argument('--run', type=Path, required=True)
    pp.add_argument('--core-seconds', type=float, default=36.0)
    pp.add_argument('--pad-seconds', type=float, default=3.0)
    pp.add_argument('--shadow-targeted', action='store_true',
                    help='Emit shadow-only targeted perception comparison plan without changing active full-clip windows')

    adj = sub.add_parser('adjudicate', help='Deterministically fuse multimodal observations + local acoustics into approved-boundaries.json')
    adj.add_argument('--course', type=Path, required=True)
    adj.add_argument('--run', type=Path, required=True)

    pf = sub.add_parser('prepare-followup', help='Materialize exact-frame dense strips + local WAVs for evidence/pending-reviews.json')
    pf.add_argument('--course', type=Path, required=True)
    pf.add_argument('--run', type=Path, required=True)

    args = p.parse_args()
    if args.cmd == 'plan-perception':
        res = plan_perception(
            args.course.resolve(), args.run.resolve(),
            core_seconds=args.core_seconds, pad_seconds=args.pad_seconds,
            shadow_targeted=args.shadow_targeted,
        )
        summary = {
            'plan': str((args.run.resolve() / 'evidence' / 'perception' / 'plan.json')),
            'windows': res['window_count'],
            'packaging_tasks': res.get('packaging_task_count', 0),
            'has_intro_task': res['intro_task'] is not None,
            'elapsed_seconds': res['elapsed_seconds'],
        }
        if 'shadow_targeted' in res:
            summary['shadow_targeted'] = res['shadow_targeted']
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif args.cmd == 'adjudicate':
        res = adjudicate(args.course.resolve(), args.run.resolve())
        print(json.dumps({
            'remediation_status': res.get('remediation_status'),
            'approved': str((args.run.resolve() / 'evidence' / 'approved-boundaries.json')),
            'cuts': len(res['cuts']),
            'retained_events': len(res['retained_events']),
            'onsets': len(res['onsets']),
            'pre_speech_gaps': len(res['pre_speech_gaps']),
            'local_keeps': len(res['local_keeps']),
            'local_deletes': len(res.get('local_deletes') or []),
            'pending_reviews': len(res.get('pending_reviews') or []),
        }, ensure_ascii=False, indent=2))
    elif args.cmd == 'prepare-followup':
        res = prepare_followup_evidence(args.course.resolve(), args.run.resolve())
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    obs.traced_cli(main, 'boundary_adjudicator.py')
