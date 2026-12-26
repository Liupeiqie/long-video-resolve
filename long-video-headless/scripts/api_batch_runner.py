#!/usr/bin/env python3
"""Standardized, schema-locked API batch runner for long-video-headless.

Eliminates ad-hoc per-stage glue scripts and filename-overwrite bugs when an
orchestrator (e.g. Codex / GPT) drives multimodal perception via REST API
(`gemini-3.8-flash` with default `thinking_budget=0` or `openai_compatible`).

Subcommands (1 command per stage, 100% aligned with deterministic_compiler.py
and boundary_adjudicator.py):
  - `intake`           : probe-intake sample_*.wav (supports both <probe> and <probe>/intake-samples)
  - `stage1`           : W1 suspect cut strips + scene-evidence.json JPG batches -> scenes-obs.json
  - `stage2`           : plan.json windows + intro + W4 packaging -> obs-*.json
  - `stage2-followups` : pending_reviews (onset / interaction / short_clip) -> frame-named obs-*.json
  - `stage3`           : WAV-grouped residual candidates -> obs-res-*.json (dual 01/02 coords + versions)
  - `stage4`           : visual-browse-plan.json sheets (+ insert shots if any) -> obs-anchors-visual.json
  - `stage6`           : join-review/manifest.json (opening:0 + joins) -> obs-<key>.json
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from fractions import Fraction
from frame_rates import resolve_rate
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import wave

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from course_plan import load, require, sha
from evidence_integrity import VERIFIED_CONTENT_KINDS, decode_exact_frame_rgb, decode_exact_frame_rgb_batch, resolve_packaging_expected_media
from multimodal_provider import (
    load_provider_config,
    run_api_batch,
)
from obs_contracts import (
    CONTRACT_SCHEMA_VERSIONS,
    ContractViolationError,
    NORMALIZER_VERSION,
    PENDING_REVIEW_REGISTRY,
    atomic_write_json,
    extract_plan_cue_brief,
    extract_window_picture_paths as _oc_extract_picture_paths,
    parse_fps_fraction,
    parse_perception_plan,
    parse_scene_evidence,
    local_join_obs_filename,
    unwrap_json_list,
    unwrap_json_object,
    validate_anchor_refine_obs,
    validate_anchors_visual_obs,
    validate_conflict_obs,
    validate_dark_entry_obs,
    validate_inserts_obs,
    validate_intake_obs,
    validate_interaction_obs,
    validate_intro_obs,
    validate_join_review_obs,
    validate_local_join_obs,
    validate_mid_packaging_obs,
    validate_onset_obs,
    validate_pending_review_item,
    validate_residual_item_from_api,
    validate_short_clip_obs,
    validate_stage1_cut_obs,
    validate_stage1_shot_batch_obs,
    validate_window_obs,
    validate_dialogue_picture_obs,
    window_media_hashes,
)

STAGE2_FOLLOWUP_KINDS = frozenset({
    'packaging_review',
    'observation_conflict',
    'onset_unresolved',
    'interactive_chain_review',
    'short_clip_review',
    'local_join_review',
    'anchor_refinement',
})
from packaging_probe import format_transition_hints_summary, reprobe_packaging_followup
from resolve_course import auxiliary_layout, auxiliary_scene_ranges
from stage4_visual_coverage import ALLOWED_VISUAL_EVENT_KINDS, _render_grid

DEFAULT_PRICING_USD_PER_M = {
    'gemini-3.8-flash': {'input': 0.75, 'cached_input': 0.075, 'output': 3.75},
    'gemini-2.5-flash': {'input': 0.30, 'cached_input': 0.03, 'output': 2.50},
}


def _write_json(path: Path, data) -> None:
    atomic_write_json(path, data)


def _estimate_cost_usd(model: str, in_tok: int, cache_tok: int, out_tok: int) -> float:
    rates = DEFAULT_PRICING_USD_PER_M.get(model) or {'input': 0.75, 'cached_input': 0.075, 'output': 3.75}
    non_cache_in = max(0, in_tok - cache_tok)
    cost = (
        (non_cache_in / 1_000_000.0) * rates['input']
        + (cache_tok / 1_000_000.0) * rates['cached_input']
        + (out_tok / 1_000_000.0) * rates['output']
    )
    return round(cost, 6)


_LEDGER_LOCK = threading.Lock()


def _append_ledger(run_dir: Path | None, entry: dict) -> None:
    if run_dir is None:
        return
    lp = run_dir / 'observability' / 'api-ledger.jsonl'
    lp.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + '\n'
    with _LEDGER_LOCK:
        with lp.open('a', encoding='utf-8') as fh:
            if os.name != 'nt':
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line)
                fh.flush()
            finally:
                if os.name != 'nt':
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _summarize_batch(
    stage: str,
    records: list[dict],
    cfg: dict,
    wall_s: float,
    run_dir: Path | None = None,
    extra: dict | None = None,
) -> dict:
    fresh = [r for r in records if not r.get('cache_hit')]
    in_tok = sum(int((r.get('usage') or {}).get('input_tokens') or 0) for r in fresh)
    cache_tok = sum(int((r.get('usage') or {}).get('cache_read_tokens') or 0) for r in fresh)
    cand_tok = sum(int((r.get('usage') or {}).get('candidate_tokens') or 0) for r in fresh)
    th_tok = sum(int((r.get('usage') or {}).get('thoughts_tokens') or 0) for r in fresh)
    out_tok = sum(int((r.get('usage') or {}).get('output_tokens') or 0) for r in fresh)
    out = {
        'stage': stage,
        'model': cfg['model'],
        'thinking_budget': cfg.get('thinking_budget'),
        'thinking_level': cfg.get('thinking_level'),
        'completed': len(records),
        'api_calls': len(fresh),
        'cache_hits': len(records) - len(fresh),
        'wall_seconds': round(wall_s, 2),
        'api_seconds_sum': round(sum(float(r.get('wall_seconds') or 0.0) for r in fresh), 2),
        'input_tokens': in_tok,
        'cache_read_tokens': cache_tok,
        'candidate_tokens': cand_tok,
        'thoughts_tokens': th_tok,
        'output_tokens': out_tok,
        'estimated_cost_usd': _estimate_cost_usd(cfg['model'], in_tok, cache_tok, out_tok),
        'recorded_at': datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        out.update(extra)
    skip_ledger = (
        bool(cfg.get('subscription_replay'))
        or cfg.get('provider') in ('subscription', 'prepare_only')
        or cfg.get('backend') in ('subscription', 'prepare_only')
        or str(cfg.get('model') or '') == 'none'
    )
    if not skip_ledger:
        _append_ledger(run_dir, out)
    return out


def _ffmpeg_run_env(bin_path: str | Path | None = None) -> dict[str, str] | None:
    try:
        from ffmpeg_env import ffmpeg_subprocess_env
        return ffmpeg_subprocess_env(bin_path=bin_path)
    except ImportError:
        return None


def _ffmpeg_bin() -> str:
    env_bin = os.environ.get('LV_FFMPEG_BIN', '').strip()
    if env_bin:
        return env_bin
    try:
        from ffmpeg_env import ffmpeg_bin
        return ffmpeg_bin()
    except ImportError:
        return 'ffmpeg'


def _discover_source_wav(out_wav: Path, source_wav: Path | None = None) -> Path | None:
    if source_wav is not None:
        p = Path(source_wav)
        if p.is_file() and p.stat().st_size > 44:
            return p
    cur = out_wav.resolve().parent
    for _ in range(5):
        cand = cur / 'evidence-audio' / 'source-original.wav'
        if cand.is_file() and cand.stat().st_size > 44:
            return cand
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _atomic_tmp_path(dest: Path, suffix: str = '.wav') -> Path:
    return dest.parent / f'.{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp{suffix}'


def _fsync_and_replace(tmp: Path, dest: Path) -> None:
    try:
        with tmp.open('rb') as rf:
            os.fsync(rf.fileno())
    except OSError:
        pass
    os.replace(tmp, dest)


def _slice_from_source_wav(source_wav: Path, spans_s: list[tuple[float, float]], dest: Path) -> bool:
    """Slice one or more (start_s, dur_s) spans directly from 16kHz mono PCM WAV with atomic write."""
    try:
        with wave.open(str(source_wav), 'rb') as wf:
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            if nch != 1 or sw != 2 or sr != 16000 or nframes <= 0:
                return False
            chunks: list[bytes] = []
            for start_s, dur_s in spans_s:
                s0 = max(0, min(nframes, int(round(max(0.0, float(start_s)) * sr))))
                count = max(1, int(round(max(0.2, float(dur_s)) * sr)))
                count = min(count, max(0, nframes - s0))
                if count <= 0:
                    continue
                wf.setpos(s0)
                chunks.append(wf.readframes(count))
            if not chunks:
                return False
    except (wave.Error, OSError, EOFError):
        return False
    tmp = _atomic_tmp_path(dest, '.wav')
    try:
        with wave.open(str(tmp), 'wb') as out_w:
            out_w.setnchannels(1)
            out_w.setsampwidth(2)
            out_w.setframerate(16000)
            for ch in chunks:
                out_w.writeframes(ch)
        _fsync_and_replace(tmp, dest)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _extract_wav_slice(
    video_path: str,
    out_wav: Path,
    start_s: float,
    dur_s: float,
    *,
    source_wav: Path | None = None,
) -> Path:
    if out_wav.is_file() and out_wav.stat().st_size > 1000:
        return out_wav
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    src_w = _discover_source_wav(out_wav, source_wav)
    if src_w is not None and _slice_from_source_wav(src_w, [(max(0.0, start_s), max(0.5, dur_s))], out_wav):
        return out_wav
    tmp = _atomic_tmp_path(out_wav, '.wav')
    try:
        ff = _ffmpeg_bin()
        subprocess.run(
            [
                ff, '-nostdin', '-v', 'error', '-y',
                '-ss', f'{max(0.0, start_s):.3f}',
                '-t', f'{max(0.5, dur_s):.3f}',
                '-i', str(video_path),
                '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le',
                str(tmp),
            ],
            check=True,
            timeout=60,
            env=_ffmpeg_run_env(ff),
        )
        _fsync_and_replace(tmp, out_wav)
    finally:
        tmp.unlink(missing_ok=True)
    return out_wav


def _cfg_from_args(args) -> dict:
    sub_replay = bool(getattr(args, 'subscription_replay', False))
    if getattr(args, 'prepare_only', False) or getattr(args, 'subscription_mode', False):
        return {
            'provider': 'subscription' if getattr(args, 'subscription_mode', False) else 'prepare_only',
            'model': 'none',
            'backend': 'prepare_only',
            'subscription_replay': sub_replay,
        }
    ov = {'backend': 'api'}
    if getattr(args, 'provider', None):
        ov['provider'] = args.provider
    if getattr(args, 'model', None):
        ov['model'] = args.model
    if getattr(args, 'thinking_budget', None) is not None:
        ov['thinking_budget'] = args.thinking_budget
    if getattr(args, 'thinking_level', None):
        ov['thinking_level'] = args.thinking_level
    cfg = load_provider_config(ov)
    cfg['subscription_replay'] = sub_replay
    return cfg


def _media_descriptors(paths: list[str | Path]) -> list[dict]:
    out = []
    seen: set[str] = set()
    for raw in paths:
        p = Path(raw).expanduser().resolve()
        require(p.is_file(), f'Expected media file missing on disk during manifest preparation: {p}')
        ps = str(p)
        if ps not in seen:
            seen.add(ps)
            out.append({'path': ps, 'sha256': sha(p)})
    return out


def _write_expected_manifest(
    run_dir: Path,
    stage: str,
    entries: list[dict],
    scan_globs: list[dict],
    *,
    round_idx: int = 0,
) -> dict:
    exp_dir = Path(run_dir).expanduser().resolve() / 'evidence' / 'replay-expected'
    exp_dir.mkdir(parents=True, exist_ok=True)
    fname = f'{stage}-r{round_idx:02d}.json' if round_idx else f'{stage}.json'
    out_p = exp_dir / fname
    doc = {
        'schema': 'replay-expected-obs-v1',
        'stage': stage,
        'round': int(round_idx),
        'producer': 'api_batch_runner',
        'scan_globs': scan_globs,
        'entries': entries,
    }
    _write_json(out_p, doc)
    return {
        'stage': stage,
        'prepare_only': True,
        'round': int(round_idx),
        'expected_manifest': str(out_p),
        'entries_count': len(entries),
    }


def _safe_slug(s: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]+', '_', str(s)).strip('_') or 'item'


def _unwrap_dict(val) -> dict:
    return unwrap_json_object(val)


def _unwrap_list(val, *keys: str) -> list:
    return unwrap_json_list(val, *keys)


# ---------------------------------------------------------------------------
# Subcommand: intake
# ---------------------------------------------------------------------------

def _discover_intake_wavs(probe_dir: Path) -> list[Path]:
    """Find probe-intake sample_*.wav in <probe_dir>, <probe_dir>/intake-samples, or recursively."""
    for candidate_dir in (probe_dir, probe_dir / 'intake-samples'):
        if candidate_dir.is_dir():
            hits = sorted(candidate_dir.glob('sample_*.wav'))
            if hits:
                return hits
    if probe_dir.is_dir():
        return sorted(probe_dir.rglob('sample_*.wav'))
    return []


def cmd_intake(args) -> dict:
    probe_dir = Path(args.probe_dir)
    wavs = _discover_intake_wavs(probe_dir)
    require(bool(wavs), f'No sample_*.wav found in {probe_dir} (or {probe_dir / "intake-samples"})')
    cfg = _cfg_from_args(args)
    out_dir = wavs[0].parent
    tasks = []
    for w in wavs:
        tasks.append({
            'task_id': w.stem,
            'version_key': 'intake-v1',
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_intake'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': [str(w)],
            'output_path': str(out_dir / f'obs-{w.stem}.json'),
            'postprocess': _unwrap_dict,
            'validator': validate_intake_obs,
            'prompt': (
                f'Listen carefully to audio sample `{w.name}` from a lecture video. '
                'Identify who speaks and in what language(s). Return ONLY JSON:\n'
                '{"audio_observed": true, "speakers": [{"role": "lecturer|interpreter|host|audience|other", '
                '"language": "zh|bo|en|ja|other", "repeat_interpretation": false, "summary": "brief note"}], '
                '"has_interpretation": false, "summary": "one sentence summary"}'
            ),
            'max_output_tokens': 1024,
        })
    if getattr(args, 'prepare_only', False):
        entries = [
            {
                'task_id': str(t['task_id']),
                'obs_path': str(Path(t['output_path']).resolve()),
                'expected_media': _media_descriptors(t['media_paths']),
                'primary_keys': {},
                'version_key': t.get('version_key'),
            }
            for t in tasks
        ]
        return _write_expected_manifest(
            probe_dir,
            'intake',
            entries=entries,
            scan_globs=[{'dir': str(out_dir.resolve()), 'glob': 'obs-sample_*.json'}],
            round_idx=int(getattr(args, 'round', 0) or 0),
        )
    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=min(args.max_workers, len(tasks)))
    return _summarize_batch(
        'intake', recs, cfg, time.time() - t0,
        extra={'sample_dir': str(out_dir), 'samples': [{'file': r['task_id'], 'result': r.get('result')} for r in recs]},
    )


# ---------------------------------------------------------------------------
# Subcommand: stage1
# ---------------------------------------------------------------------------

def _extract_window_picture_paths(win: dict) -> list[str]:
    """Delegate picture extraction to obs_contracts and return resolved existing disk paths."""
    return [str(Path(p).resolve()) for p in _oc_extract_picture_paths(win) if Path(p).is_file()]


def cmd_stage1(args) -> dict:
    run_dir = Path(args.run)
    cfg = _cfg_from_args(args)

    scan_p = run_dir / 'scan.json'
    se_p = run_dir / 'scene-evidence.json'
    require(scan_p.is_file(), f'Missing {scan_p}; run scene_scan first')
    require(se_p.is_file(), f'Missing {se_p}; run scene_evidence first')
    scan = load(scan_p)
    scan_hash = sha(scan_p)
    se = parse_scene_evidence(load(se_p))

    # Check standard stage1-cut-screen.json location (fallback to evidence/scenes/)
    screen_p = run_dir / 'evidence' / 'perception' / 'stage1-cut-screen.json'
    if not screen_p.is_file():
        alt = run_dir / 'evidence' / 'scenes' / 'stage1-cut-screen.json'
        if alt.is_file():
            screen_p = alt
    screen = load(screen_p) if screen_p.is_file() else {}
    version_key = f'{scan_hash}:{screen.get("scan_sha256") or ""}:stage1-v2'

    total_frames = int(scan['source']['frames'])
    candidates = scan.get('candidates') or []
    confirmed_set = {int(c['frame']) for c in candidates if c.get('status') == 'confirmed'}
    pending_set = {int(c['frame']) for c in candidates if c.get('status') != 'confirmed'}
    all_cuts = sorted(confirmed_set | pending_set)
    points = [0, *all_cuts, total_frames]
    n_cand_shots = len(points) - 1

    perc_dir = run_dir / 'evidence' / 'perception'
    perc_dir.mkdir(parents=True, exist_ok=True)

    tasks = []
    # 1. W1 suspect cut strips + pending cut strips
    strip_by_frame: dict[int, str] = {}
    for st in screen.get('strips') or []:
        sp = st.get('path') or st.get('strip_path')
        if sp and Path(sp).is_file() and st.get('frame') is not None:
            strip_by_frame[int(st['frame'])] = str(Path(sp).resolve())
    for row in se.get('windows') or []:
        for st in row.get('strips') or []:
            sp = st.get('path') or st.get('strip_path')
            if sp and Path(sp).is_file() and st.get('frame') is not None:
                strip_by_frame.setdefault(int(st['frame']), str(Path(sp).resolve()))

    req_cut_frames = sorted(pending_set | {int(f) for f in (screen.get('required_review_frames') or [])} | set(strip_by_frame))
    for frame in req_cut_frames:
        sp = strip_by_frame.get(frame)
        if not sp:
            # Find nearest JPGs from scene-evidence.json around frame
            near = []
            for row in se.get('windows') or []:
                sf = row.get('source_frames') or [0, 0]
                if sf[0] <= frame <= sf[1]:
                    near.extend(_extract_window_picture_paths(row))
            media = near[:4]
        else:
            media = [sp]
        require(bool(media), f'Stage 1 cut frame {frame} has no review image in stage1-cut-screen.json or scene-evidence.json')
        tasks.append({
            'task_id': f'stage1-cut-{frame:07d}',
            'version_key': version_key,
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_stage1'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': media,
            'output_path': str(perc_dir / f'obs-stage1-cut-{frame:07d}.json'),
            'meta': {'kind': 'cut', 'frame': frame},
            'postprocess': _unwrap_dict,
            'validator': validate_stage1_cut_obs,
            'prompt': (
                f'Inspect this cut-boundary image around candidate scene cut frame {frame}. '
                'Decide whether this is a REAL camera cut / shot change (`keep`) or a FALSE cut caused by '
                'camera flash, exposure flicker, subtitle pop, or motion blur (`reject`). Return ONLY JSON:\n'
                f'{{"frame": {frame}, "action": "keep|reject", "reason": "concise visual evidence"}}'
            ),
            'max_output_tokens': 512,
        })

    # 2. Candidate shot classification batches using real scene-evidence.json representative JPGs
    # Map each candidate shot index i -> representative JPG from scene-evidence.json windows
    win_by_start: dict[int, dict] = {}
    for row in se.get('windows') or []:
        sf = row.get('source_frames')
        if isinstance(sf, list) and len(sf) == 2:
            win_by_start[int(sf[0])] = row

    shot_reps: list[tuple[int, list[int], str]] = []
    route = resolve_content_route(args.course, required=False) if getattr(args, 'course', None) else None
    is_course = route and route['video_category'] == 'course'
    tea_rule = ''
    if is_course:
        tea_rule = (
            '课程中仅独立的主讲喝茶/喝水镜头（杯沿贴唇且有饮用动作）归为 insert，'
            '另填 "insert_kind":"tea_drinking"，evidence 写明喝茶动作。'
            '桌上有杯、持杯讲话、举杯展示均不算。连续讲课中短暂喝茶仍归 lecturer。\n'
        )
    for i in range(n_cand_shots):
        sa, sb = points[i], points[i + 1]
        row = win_by_start.get(sa)
        if row is None:
            row = next(
                (r for r in (se.get('windows') or []) if isinstance(r.get('source_frames'), list) and r['source_frames'][0] <= sa < r['source_frames'][1]),
                None,
            )
        pics = _extract_window_picture_paths(row) if row else []
        if not pics and i < len(se.get('windows') or []):
            pics = _extract_window_picture_paths(se['windows'][i])
        require(bool(pics), f'Stage 1 candidate shot {i} [{sa},{sb}) missing image in scene-evidence.json')
        # speech_evidence.py generates [a-1, a, a+1, mid] sorted ascending -> pics[-1] is the true shot midpoint
        rep = pics[-1]
        shot_reps.append((i, [sa, sb], rep))

    batch_size = 12
    for b_idx in range(0, len(shot_reps), batch_size):
        chunk = shot_reps[b_idx:b_idx + batch_size]
        media = [rep for _i, _rng, rep in chunk]
        listing = [
            {'image_order': ord_i + 1, 'index': sh_i, 'source_frames': rng}
            for ord_i, (sh_i, rng, _rep) in enumerate(chunk)
        ]
        tasks.append({
            'task_id': f'stage1-shots-{b_idx:04d}',
            'version_key': version_key + ':mantra-outro' + (':course-tea' if is_course else ''),
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_stage1'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': media,
            'output_path': str(perc_dir / f'obs-stage1-shots-{b_idx:04d}.json'),
            'meta': {'kind': 'shot_batch', 'indices': [sh_i for sh_i, _rng, _rep in chunk]},
            'validator': validate_stage1_shot_batch_obs,
            'prompt': (
                f'You are given {len(chunk)} shot images in exact order (image 1 .. image {len(chunk)}).\n'
                f'Shot index mapping: {json.dumps(listing, ensure_ascii=False)}\n'
                f'The source ends at frame {total_frames} (exclusive).\n'
                'Classify EVERY shot index as one of:\n'
                '- `lecturer`: main speaker/host on stage or podium\n'
                '- `audience`: audience members listening, reacting, applauding, or asking questions\n'
                '- `insert`: mid-lecture cut-in slide, book/photo/object close-up, or standalone B-roll displayed during the talk (NEVER opening/closing series intro/outro montage or title cards)\n'
                '- `other`: black/fade frame, opening/closing packaged series intro/outro montage or title card (e.g. 觉醒/社会演讲/大学演讲/Public Speech/credits), chapter card, empty hall, or interpreter-only shot\n'
                '- `outro_packaging`: a visually identifiable post-production Guru Rinpoche mantra (莲师心咒) end card or closing sequence. '
                'This classification excludes the shot from insert assets. Live closing recitation or a video shown during the talk follows its regular class.\n'
                f'{tea_rule}'
                'Return ONLY JSON with EXACTLY one entry per index listed above:\n'
                '{"shots": [{"index": 0, "class": "lecturer|audience|insert|other|outro_packaging", "evidence": "concise visual description"}]}'
            ),
            'max_output_tokens': 2048,
        })

    if getattr(args, 'prepare_only', False):
        union_media: list[str] = []
        for t in tasks:
            union_media.extend(t.get('media_paths') or [])
        obs_p = perc_dir / 'scenes-obs.json'
        return _write_expected_manifest(
            run_dir,
            'stage1',
            entries=[{
                'task_id': 'scenes-obs',
                'obs_path': str(obs_p.resolve()),
                'expected_media': _media_descriptors(union_media),
                'primary_keys': {
                    'scan_sha256': scan_hash,
                    'cut_frames': req_cut_frames,
                    'shot_indices': list(range(n_cand_shots)),
                },
            }],
            scan_globs=[{'dir': str(perc_dir.resolve()), 'glob': 'scenes-obs.json'}],
            round_idx=int(getattr(args, 'round', 0) or 0),
        )

    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=args.max_workers) if tasks else []

    cut_decisions = []
    rejected_frames: set[int] = set()
    shot_map: dict[int, dict] = {}
    outro_indices: set[int] = set()
    all_media: dict[str, str] = {}
    for r in recs:
        for mf in r.get('media_files') or []:
            all_media[mf['path']] = mf['sha256']
        meta = r.get('meta') or {}
        raw_res = r.get('result')
        if meta.get('kind') == 'cut':
            res = _unwrap_dict(raw_res)
            raw_act = str(res.get('action') or res.get('decision') or '').strip().lower()
            if raw_act in ('reject', 'drop'):
                act = 'reject'
            elif raw_act in ('keep', 'accept', 'confirm'):
                act = 'keep'
            else:
                raise ContractViolationError(f'Stage 1 cut check frame {meta.get("frame")} returned invalid action/decision: {raw_act!r}')
            f = int(meta['frame'])
            if act == 'reject':
                rejected_frames.add(f)
            cut_decisions.append({
                'frame': f,
                'action': act,
                'reason': str(res.get('reason') or f'visual cut check {act}').strip(),
            })
        elif meta.get('kind') == 'shot_batch':
            for sh in _unwrap_list(raw_res, 'shots', 'items'):
                if not isinstance(sh, dict) or sh.get('index') is None:
                    continue
                si = int(sh['index'])
                cls = str(sh.get('class') or '').strip().lower()
                if cls == 'outro_packaging':
                    require(bool(str(sh.get('evidence') or '').strip()), '莲师心咒片尾缺少包装画面依据')
                    outro_indices.add(si)
                    cls = 'other'
                if cls not in ('audience', 'insert', 'lecturer', 'other'):
                    raise ContractViolationError(f'Stage 1 shot {si} returned invalid class: {cls!r}')
                ev = str(sh.get('evidence') or sh.get('reason') or cls).strip()
                shot_map[si] = {'index': si, 'class': cls, 'evidence': ev}
                if is_course and cls == 'insert' and sh.get('insert_kind') == 'tea_drinking':
                    require(bool(str(sh.get('evidence') or '').strip()), '喝茶中插缺少饮用动作依据')
                    shot_map[si]['insert_kind'] = 'tea_drinking'

    # Ensure every candidate shot index 0..n_cand_shots-1 is present
    missing_indices = [i for i in range(n_cand_shots) if i not in shot_map]
    require(not missing_indices, f'Stage 1 API batch missed shot classifications for indices: {missing_indices[:20]}')

    # Reconcile classes across merged shots when a cut was rejected (compile_scenes requires single class per merged shot)
    final_cuts = (confirmed_set | {d['frame'] for d in cut_decisions if d['action'] == 'keep'}) - rejected_frames
    final_pts = [0, *sorted(final_cuts), total_frames]
    cursor = 0
    for a, b in zip(final_pts, final_pts[1:]):
        mids = []
        while cursor < n_cand_shots and points[cursor] < b:
            mids.append(cursor)
            cursor += 1
        if len(mids) > 1:
            # Pick class of longest constituent shot inside the merged span
            dominant = max(mids, key=lambda idx: points[idx + 1] - points[idx])
            dom_cls = shot_map[dominant]['class']
            all_tea = all(shot_map[i].get('insert_kind') == 'tea_drinking' for i in mids)
            if not all_tea and any(shot_map[i].get('insert_kind') == 'tea_drinking' for i in mids):
                # A rejected cut can put the sip back inside a continuous lecture.
                if any(shot_map[i]['class'] == 'lecturer' for i in mids):
                    dom_cls = 'lecturer'
            if outro_indices.intersection(mids):
                # A rejected cut must not send a merged end-card shot to 03.
                dom_cls = 'lecturer' if any(shot_map[i]['class'] == 'lecturer' for i in mids) else 'other'
                all_tea = False
            for idx in mids:
                shot_map[idx]['class'] = dom_cls
                if not all_tea:
                    shot_map[idx].pop('insert_kind', None)

    obs_out = {
        'schema': 'scenes-obs-v2',
        'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_stage1'],
        'normalizer_version': NORMALIZER_VERSION,
        'scan_sha256': scan_hash,
        'media_files': [{'path': p, 'sha256': h} for p, h in sorted(all_media.items())],
        'result': {
            'cut_decisions': sorted(cut_decisions, key=lambda x: x['frame']),
            'shots': [shot_map[i] for i in range(n_cand_shots)],
        },
        'note': f'Generated by api_batch_runner.py stage1 ({len(cut_decisions)} cut checks, {n_cand_shots} shots)',
    }
    obs_p = perc_dir / 'scenes-obs.json'
    _write_json(obs_p, obs_out)
    return _summarize_batch(
        'stage1', recs, cfg, time.time() - t0, run_dir=run_dir,
        extra={
            'scenes_obs_path': str(obs_p),
            'cut_decisions': len(cut_decisions),
            'rejected_cuts': len(rejected_frames),
            'candidate_shots': n_cand_shots,
        },
    )


# ---------------------------------------------------------------------------
# Subcommand: stage2
# ---------------------------------------------------------------------------

def _collect_plan_cues(plan: dict, fps: float) -> list[tuple[int, int, str]]:
    """Collect deduplicated sorted (start_f, end_f, text) cues across plan.json windows."""
    seen: dict[tuple[int, int], str] = {}
    for w in plan.get('windows') or []:
        w_start = int((w.get('source_frames') or [0, 0])[0])
        for c in w.get('cues') or []:
            if not isinstance(c, dict):
                continue
            sf = c.get('source_frames')
            if isinstance(sf, list) and len(sf) == 2:
                a, b = int(sf[0]), int(sf[1])
            elif isinstance(c.get('rel_s'), list) and len(c['rel_s']) == 2:
                a = w_start + int(round(float(c['rel_s'][0]) * fps))
                b = w_start + int(round(float(c['rel_s'][1]) * fps))
            else:
                continue
            if b > a:
                seen[(a, b)] = str(c.get('text') or '')[:80]
    return sorted((a, b, txt) for (a, b), txt in seen.items())


def _nearby_cues_summary(all_cues: list[tuple[int, int, str]], lo: int, hi: int, fps: float) -> dict:
    """Summarize subtitles overlapping [lo, hi) plus nearest preceding/following cues."""
    in_win = [
        {'rel_s': [round((a - lo) / fps, 2), round((b - lo) / fps, 2)], 'text': txt}
        for a, b, txt in all_cues if b > lo and a < hi
    ][:8]
    prev_list = [(a, b, txt) for a, b, txt in all_cues if b <= lo]
    prev_c = prev_list[-1] if prev_list else None
    next_c = next(((a, b, txt) for a, b, txt in all_cues if a >= hi), None)
    out: dict = {'in_window': in_win}
    if prev_c:
        out['prev_cue'] = {'ended_before_window_s': round((lo - prev_c[1]) / fps, 2), 'text': prev_c[2]}
        if not in_win:
            # Include concise digest of the preceding subtitled block so off-screen consecutive
            # translation in a long uncaptioned gap can be matched against what the lecturer just taught.
            cutoff = prev_c[1] - int(round(180.0 * fps))
            block_txts = [txt for a, b, txt in prev_list[-24:] if b >= cutoff and txt.strip()]
            if block_txts:
                out['preceding_subtitles_digest'] = ' / '.join(block_txts)[-500:]
    if next_c:
        out['next_cue'] = {'starts_after_window_s': round((next_c[0] - hi) / fps, 2), 'text': next_c[2]}
    if not in_win and prev_c and next_c:
        out['uncaptioned_gap_total_s'] = round((next_c[0] - prev_c[1]) / fps, 2)
    return out


def _lang_codes(entry) -> list[str]:
    if isinstance(entry, str) and entry.strip():
        return [entry.strip()]
    if isinstance(entry, dict):
        code = str(entry.get('code') or '').strip()
        return [code] if code else []
    if isinstance(entry, list):
        out: list[str] = []
        for item in entry:
            out.extend(_lang_codes(item))
        return out
    return []


def _lang_code(entry, default: str) -> str:
    codes = [c for c in _lang_codes(entry) if c.lower() != 'none']
    if codes:
        return '/'.join(dict.fromkeys(codes))
    raw = _lang_codes(entry)
    return raw[0] if raw else default


def _resolve_course_languages(course: dict, run_dir: Path | None) -> tuple[str, str, str]:
    """Resolve (lecturer, interpreter, subtitle) codes from course.json (languages/source_languages) plus run/source-languages.json."""
    merged: dict = {}
    if isinstance(course.get('languages'), dict):
        merged.update(course['languages'])
    if isinstance(course.get('source_languages'), dict):
        merged.update(course['source_languages'])
    if run_dir is not None:
        sl_path = Path(run_dir) / 'source-languages.json'
        if sl_path.is_file():
            try:
                sl_doc = load(sl_path)
                sl_langs = sl_doc.get('languages') if isinstance(sl_doc, dict) else None
                if isinstance(sl_langs, dict):
                    for role, val in sl_langs.items():
                        if _lang_codes(val):
                            merged[role] = val
            except Exception:
                pass
    return (
        _lang_code(merged.get('lecturer'), 'unknown'),
        _lang_code(merged.get('interpreter'), 'none'),
        _lang_code(merged.get('subtitle'), 'zh'),
    )


from content_contract import resolve_content_route, require_stage_allowed, semantic_version_key


def _apply_content_task_guidance(tasks, document):
    route = resolve_content_route(document, required=False)
    if route is None:
        return
    from category_router import resolve_profile, prompt_guidance_for_profile
    guide = prompt_guidance_for_profile(resolve_profile({'content_route': route}))
    policy = f"Locked policy_digest={route['policy_digest']}; cut_scope={route['cut_scope']}; "
    if not route['allow_interpretation_cuts']:
        policy += 'No interpretation cuts are permitted. Report contradictory interpretation evidence in uncertainties for reclassification; never invent an interpretation deletion. '
    for task in tasks:
        task['prompt'] = guide + '\n' + policy + '\n' + task['prompt']


_MANTRA_OUTRO_GUIDANCE = (
    'For kind=outro_packaging, if the pictures and WAV confirm a post-production Guru Rinpoche mantra (莲师心咒) '
    'outro with a prerecorded soundtrack, use decision="chapter_card" and prerecorded_end_card=true. '
    'Cut only the verified packaging range beginning after the live content. Keep live recitation and teaching playback. '
    'Use packaging_caption_only=true only for packaging text. '
)


def cmd_stage2(args) -> dict:
    course_path = Path(args.course)
    run_dir = Path(args.run)
    course = load(course_path)
    cfg = _cfg_from_args(args)

    plan_p = run_dir / 'evidence' / 'perception' / 'plan.json'
    require(plan_p.is_file(), f'Missing {plan_p}; run boundary_adjudicator.py plan-perception first')
    plan = parse_perception_plan(load(plan_p))
    from content_contract import require_matching_route
    require_matching_route(course, plan)
    course_route = resolve_content_route(course, required=False)
    ver_key = f"{plan.get('baseline_fingerprint')}:{plan.get('scenes_sha256')}:stage2-v2"
    ver_key = semantic_version_key(load(args.course) if getattr(args, 'course', None) else plan, ver_key)
    lec_lang, int_lang, sub_lang = _resolve_course_languages(course, run_dir)

    # Deduplicate intro_task + packaging_tasks cleanly
    pkg_tasks: list[dict] = []
    seen_tids: set[str] = set()
    for pt in ([plan.get('intro_task')] if plan.get('intro_task') else []) + list(plan.get('packaging_tasks') or []):
        if not isinstance(pt, dict):
            continue
        tid = str(pt.get('task_id') or '')
        if tid and tid not in seen_tids:
            seen_tids.add(tid)
            pkg_tasks.append(pt)

    tasks = []
    for pt in pkg_tasks:
        tid = str(pt['task_id'])
        media: list[str] = []
        seen_media: set[str] = set()
        for raw_p in (pt.get('wav_path'), *(pt.get('strip_paths') or []), pt.get('strip_path')):
            if not raw_p:
                continue
            mp = Path(raw_p)
            if mp.is_file():
                sp_str = str(mp)
                if sp_str not in seen_media:
                    seen_media.add(sp_str)
                    media.append(sp_str)
        out_p = run_dir / 'evidence' / 'perception' / f'obs-{tid}.json'
        if tid == 'intro' or pt.get('kind') == 'opening_intro':
            prompt = (
                f'Listen to the opening WAV and inspect the frame-labeled PNG strip for opening frames {pt["source_frames"]}. '
                f'Course languages: lecturer={lec_lang}, interpreter={int_lang}, subtitle={sub_lang}. '
                f'Opening shots={json.dumps(pt.get("opening_shots") or [], ensure_ascii=False)}; '
                f'fade_candidates={json.dumps(pt.get("fade_candidates") or [], ensure_ascii=False)}; '
                f'opening_cues={json.dumps((pt.get("opening_cues") or [])[:4], ensure_ascii=False)}. '
                'CLEAR DEFINITION OF OPENING PACKAGING vs LIVE OPENING:\n'
                '- `packaged_intro` (MUST BE DELETED continuously from frame 0 to the first real live venue frame, leaving ZERO uncaptioned island): '
                'ANY post-production packaging before the live event begins — including brand/channel logos, opening animations, '
                'promotional montages of prior lectures/universities with music, course/lecture/university title cards & speaker bio cards '
                '(of ANY background color: black, dark red, blue, poster image, or static slide), date/venue/chapter intro cards, '
                'pure black/solid frames, and dark fade-in transitions into the live venue.\n'
                '- `live opening` (MUST BE RETAINED): actual live venue camera footage where the real event begins '
                '(host/emcee welcome, gift/khata/award ceremony, or lecturer entering/speaking).\n'
                'CRITICAL: Include ALL title cards/slides BEFORE the live venue fade-in inside `[0, first_retained_frame)` '
                'by setting `last_packaging_frame` to the last title-card frame right before `fade_start_frame`! '
                'CRITICAL FIELD DEFINITION: set `"host_or_gift_in_intro": true` ONLY if a live host/emcee or gift ceremony '
                'occurs INSIDE the proposed deleted range `[0, first_retained_frame)` (in which case you MUST NOT delete it — '
                'move `first_retained_frame` earlier or set `"packaging_observed": false`). '
                'If a live host/emcee starts AT OR AFTER `first_retained_frame` (meaning they are RETAINED!), '
                'set `"host_or_gift_in_intro": false` and `"retained_opening_role": "host"`. '
                'Note: if a `source_fade` immediately follows a title card, set `first_retained_frame = last_packaging_frame + 1` '
                '(the end of the title card, equal to `fade_start_frame`) and set `first_stable_bright_frame` to the end of the fade-in. '
                'AUDIO PRIORITY: first_required_audio_frame is the earliest live speech onset (including speech during fade-in). '
                'Report the real first_stable_bright_frame even when later than speech; the adjudicator clamps the trim to the earlier audio/caption start. '
                'Never authorize clipping a word to remove a fade. '
                '`retained_opening_role` MUST be strictly one of `"host"`, `"lecturer"`, or `"audience"` (use `"host"` if an MC/moderator/intro voice opens the session, never `"interpreter"`). '
                'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
                '{"audio_observed": true, "packaging_observed": false, '
                '"last_packaging_frame": null, "first_retained_frame": 0, '
                '"first_required_audio_frame": 0, "host_or_gift_in_intro": false, '
                '"frame_accurate_observed": true, "retained_opening_role": "lecturer", '
                '"source_fade_observed": false, "fade_start_frame": null, '
                '"first_stable_bright_frame": null, "stable_picture_verified": false, '
                '"summary": "concise audio summary", "picture_summary": "concise visual summary"}'
            )
        else:
            hint_summary = format_transition_hints_summary(pt)
            hint_block = f'{hint_summary}\n' if hint_summary else ''
            prompt = (
                f'Listen to the WAV and inspect all attached frame-labeled PNG strips for packaging candidate {tid} '
                f'(candidate_range={pt.get("candidate_range")}, window={pt["source_frames"]}, kind={pt.get("kind")}).\n'
                f'{hint_block}'
                'For kind=outro_packaging, explicitly review the entire uncaptioned tail: retain live speech, Tibetan chanting, laughter, applause and interaction. '
                'Post-production end cards (including hardcoded Chinese dedication/prayer text over music) are chapter_card only when no live content is removed; '
                'set packaging_caption_only=true for visible text over a non-live card. Never infer chanting from written words alone. '
                f'{_MANTRA_OUTRO_GUIDANCE}'
                'Determine if this candidate is a non-substantive `chapter_card` (title/section card with no lecturer speech), '
                'a `source_fade` (dark fade transition), or live content to `retain`. Return ONLY valid JSON with EXACT keys:\n'
                '- If `decision == "chapter_card"`: '
                '{"decision": "chapter_card", "audio_observed": true, "frame_accurate_observed": true, '
                '"cut_start_frame": 0, "cut_end_frame": 0, "packaging_caption_only": false, '
                '"prerecorded_end_card": false, "summary": "concise audio+visual evidence"}\n'
                '- If `decision == "source_fade"`: '
                '{"decision": "source_fade", "audio_observed": true, "frame_accurate_observed": true, '
                '"fade_start_frame": 0, "first_stable_bright_frame": 0, "stable_picture_verified": true, '
                '"summary": "concise audio+visual evidence"}\n'
                '- If `decision == "retain"`: '
                '{"decision": "retain", "audio_observed": true, "frame_accurate_observed": true, '
                '"summary": "concise audio+visual evidence"}'
            )
        pscope = pt['source_frames']
        is_intro = (tid == 'intro' or pt.get('kind') == 'opening_intro')
        tasks.append({
            'task_id': tid,
            'version_key': ver_key + (':mantra-outro' if pt.get('kind') == 'outro_packaging' else ''),
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_intro' if is_intro else 'obs_mid_packaging'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': media,
            'output_path': str(out_p),
            'prompt': prompt,
            'postprocess': _unwrap_dict,
            'validator': (
                (lambda r, sc=pscope: validate_intro_obs(r, scope=sc))
                if is_intro
                else (lambda r, sc=pscope: validate_mid_packaging_obs(r, scope=sc))
            ),
            'max_output_tokens': 1536,
        })

    fps_frac = parse_fps_fraction((course.get('source') or {}).get('rate') or plan['fps'])
    all_plan_cues = _collect_plan_cues(plan, float(fps_frac))
    for w in plan.get('windows') or []:
        wid = str(w['window_id'])
        media = list(window_media_hashes(w, context=f'stage2 window {wid}'))
        require(all(Path(p).is_file() for p in media), f'{wid}: missing planned Stage 2 media')
        audio_only = w.get('media_mode') == 'audio_only'
        regular_course = w.get('window_kind') == 'regular'
        out_p = run_dir / 'evidence' / 'perception' / f'obs-{wid}.json'
        w_start = int(w['source_frames'][0])
        w_end = int(w['source_frames'][1])
        cues_brief = [
            extract_plan_cue_brief(c, win_start_frame=w_start, fps=fps_frac)
            for c in (w.get('cues') or [])[:None if regular_course else 12]
        ]
        gap_note = ''
        if not cues_brief and all_plan_cues:
            ctx_cues = _nearby_cues_summary(all_plan_cues, w_start, w_end, float(fps_frac))
            gap_note = (
                f'Surrounding subtitles outside this uncaptioned window: {json.dumps(ctx_cues, ensure_ascii=False)}.\n'
                f'NOTE: This window has NO `{sub_lang}` subtitles (`[]`). Compare the `{int_lang}` audio against `preceding_subtitles_digest`: '
                f'if continuous `{int_lang}` speech is translating/summarizing the preceding `{lec_lang}` teaching while the camera shows '
                'either the listening lecturer OR a silent seated audience reaction shot (nobody visibly holding a microphone/asking a question), '
                'it is the off-screen consecutive `interpreter` (`speaker="interpreter"`, `content_type="repeat_interpretation"`, '
                '`repeat_interpretation=true`) — NOT `audience`.\n'
            )
        media_instruction = 'Inspect the matching PNG contact strip as well.\n'
        if regular_course:
            context = {key: w.get(key, []) for key in ('gaps', 'voice_hints', 'ctc_bursts', 'silence_valleys_rel_s')}
            visual_instruction = (
                'Stage 1 verified one lecturer shot. Stage 4 reviews the picture at reported transitions. '
                'Do not claim you saw the picture. ' if audio_only else media_instruction
            )
            media_instruction = (
                f'{visual_instruction}Listen to the entire WAV and account for the complete core interval. '
                'Keep ordinary speech contiguous, but give precise local times for laughter, applause, off-camera speech, '
                'captioned and uncaptioned recitation/mantra in segments and events. '
                'Report changes between joke and formal teaching in dialogue_transitions with time_s, mode_before, '
                'mode_after and concrete speech_evidence. '
                'Use the subtitle times and local cues as context for listening.\n'
                f'Local cues: {json.dumps(context, ensure_ascii=False)}\n'
            )
        if not audio_only and course_route and course_route['video_category'] == 'course':
            media_instruction += (
                '画面确认主讲端杯贴唇喝茶/喝水时，仅在对应停顿的 segment 加 "tags":["tea_drinking"]，'
                '保留原声画。仅持杯、讲到茶或听到杯响均不算。\n'
            )
        prompt = (
            f'Listen carefully to window `{wid}` ({w["duration_s"]}s WAV, source_frames={w["source_frames"]}, '
            f'core_rel_s={w["core_rel_s"]}).\n'
            f'{media_instruction}'
            f'Course languages: lecturer={lec_lang}, interpreter={int_lang}, subtitle={sub_lang}.\n'
            f'Subtitles in window (relative seconds): {json.dumps(cues_brief, ensure_ascii=False)}\n'
            f'{gap_note}'
            'Rules:\n'
            '- Recording origin takes priority: distinguish live recitation from prerecorded postproduction end-card soundtracks. '
            'For verified prerecorded card music/chanting use content_type="archival_playback", speaker="other"; '
            'do not label it live lecturer mantra merely because Tibetan is audible or printed. '
            'Retain instructional video playback and every genuine live recitation; report uncertain origin in uncertainties.\n'
            '- Segment EVERY audible speech/silence/event interval in relative seconds `[0, duration_s]`.\n'
            '- Mark `repeat_interpretation: true` for ANY uncaptioned consecutive interpreter translation/summary repeating what EITHER the lecturer OR an audience questioner just said (e.g., translating a Chinese audience question into English for the hall, or translating the lecturer into English).\n'
            '- NEVER mark original audience questions themselves, live Q&A facilitation/direct exchanges with the lecturer (e.g. "没有"/"好的"), host introductions, lecturer speech, laughter, applause, Tibetan sutra recitation, mantra chanting, or overlapping speech as `repeat_interpretation: true`.\n'
            '- Regular lecturer speech always has Chinese subtitles: mark any uncaptioned Tibetan quote/sutra recitation as `content_type="tibetan_recitation"` and any uncaptioned mantra/chanting (even inside a Tibetan-language lecture) as `content_type="mantra"`, and also emit it in `events`.\n'
            '- If interpreter overlaps with retained lecturer/audience speech, set `overlaps_with_retained: true`.\n'
            'Return ONLY JSON with EXACT keys:\n'
            '{"audio_observed": true, "boundary_clear": true, "subtitle_audio_consistent": true, '
            '"segments": [{"start_s": 0.0, "end_s": 5.0, "speaker": "lecturer|interpreter|host|audience|none|other", '
            '"language": "zh|bo|en|ja|none|other", "content_type": "speech|repeat_interpretation|silence|laughter|applause|interaction|archival_playback|tibetan_recitation|mantra", '
            '"repeat_interpretation": false, "overlaps_with_retained": false, "summary": "brief note"}], '
            '"events": [{"start_s": 0.0, "end_s": 1.0, "kind": "laughter|applause|interaction|archival_playback|tibetan_recitation|mantra", "speaker": "audience|lecturer|host", "summary": "brief note"}], '
            '"dialogue_transitions": [{"time_s": 3.3, "mode_before": "lecture", "mode_after": "joke", '
            '"speech_evidence": "specific audible words and tone", "visual_evidence": ""}], "uncertainties": []}\n'
            'Return empty arrays for events or transitions that did not occur. For paired WAV and PNG review, '
            'provide the observed visual context for each reported transition.'
        )
        task_rec = {
            'task_id': wid,
            'version_key': ver_key,
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_window'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': media,
            'output_path': str(out_p),
            'prompt': prompt,
            'postprocess': _unwrap_dict,
            'validator': validate_window_obs,
            'max_output_tokens': 5500 if regular_course else 2500,
        }
        if not cues_brief:
            task_rec['thinking_budget'] = 256
        tasks.append(task_rec)

    _apply_content_task_guidance(tasks, load(args.course) if getattr(args, 'course', None) else plan)
    if getattr(args, 'prepare_only', False):
        perc_dir = run_dir / 'evidence' / 'perception'
        entries = [
            {
                'task_id': str(t['task_id']),
                'obs_path': str(Path(t['output_path']).resolve()),
                'expected_media': _media_descriptors(t['media_paths']),
                'primary_keys': {},
            }
            for t in tasks
        ]
        return _write_expected_manifest(
            run_dir,
            'stage2',
            entries=entries,
            scan_globs=[] if plan.get('window_strategy') else [{
                'dir': str(perc_dir.resolve()),
                'glob': 'obs-*.json',
                'exclude_globs': ['obs-stage1-*.json'],
            }],
            round_idx=int(getattr(args, 'round', 0) or 0),
        )

    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=args.max_workers)
    return _summarize_batch(
        'stage2', recs, cfg, time.time() - t0, run_dir=run_dir,
        extra={'windows': len(plan.get('windows') or []), 'packaging_tasks': len(pkg_tasks)},
    )


# ---------------------------------------------------------------------------
# Subcommand: stage2-followups (deterministic frame-named outputs, ZERO overwrites!)
# ---------------------------------------------------------------------------

def _short_clip_sample_frames(sa: int, sb: int, total_frames: int) -> list[int]:
    span = max(1, sb - sa)
    return sorted({
        max(0, sa - 2),
        sa,
        min(total_frames - 1, sa + span // 2),
        min(total_frames - 1, max(sa, sb - 1)),
    })


def _ensure_short_clip_strip(
    video_path: str,
    dest: Path,
    sa: int,
    sb: int,
    fps: float,
    total_frames: int,
    *,
    predecoded_imgs: list | None = None,
) -> Path:
    if dest.is_file() and dest.stat().st_size > 1000:
        return dest
    sample_frames = _short_clip_sample_frames(sa, sb, total_frames)
    imgs = (
        list(predecoded_imgs)
        if predecoded_imgs is not None and len(predecoded_imgs) == len(sample_frames)
        else decode_exact_frame_rgb_batch(video_path, sample_frames, fps, width=240, height=135)
    )
    tiles = [(im, f'f:{f}') for f, im in zip(sample_frames, imgs)]
    _render_grid(tiles, dest, cols=len(tiles), header_text=f'Short clip [{sa},{sb})')
    return dest


def _extract_stitched_join_wav(
    video_path: str,
    dest: Path,
    left_s: float,
    left_dur_s: float,
    right_s: float,
    right_dur_s: float,
    *,
    source_wav: Path | None = None,
) -> Path:
    """Stitch [left_s, left_s+left_dur_s) directly into [right_s, right_s+right_dur_s) as 16kHz mono WAV."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 2000:
        return dest
    l0 = max(0.0, float(left_s))
    ld = max(0.2, float(left_dur_s))
    r0 = max(0.0, float(right_s))
    rd = max(0.2, float(right_dur_s))
    src_w = _discover_source_wav(dest, source_wav)
    if src_w is not None and _slice_from_source_wav(src_w, [(l0, ld), (r0, rd)], dest):
        return dest
    tmp = _atomic_tmp_path(dest, '.wav')
    try:
        ff = _ffmpeg_bin()
        subprocess.run(
            [
                ff, '-nostdin', '-v', 'error', '-y',
                '-ss', f'{l0:.3f}', '-t', f'{ld:.3f}', '-i', str(video_path),
                '-ss', f'{r0:.3f}', '-t', f'{rd:.3f}', '-i', str(video_path),
                '-filter_complex', '[0:a][1:a]concat=n=2:v=0:a=1[aout]',
                '-map', '[aout]',
                '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', str(tmp),
            ],
            check=True, timeout=60, env=_ffmpeg_run_env(ff),
        )
        _fsync_and_replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _local_join_sample_frames(cut_a: int, bf: int, total_frames: int) -> tuple[list[int], list[int]]:
    picks_l = [max(0, cut_a - 1 - k * 3) for k in range(5, -1, -1)]
    picks_r = [min(total_frames - 1, bf + k * 3) for k in range(6)]
    return picks_l, picks_r


def _ensure_local_join_strip(
    video_path: str,
    dest: Path,
    cut_a: int,
    bf: int,
    fps: float,
    total_frames: int,
    *,
    predecoded_imgs: list | None = None,
) -> Path:
    if dest.is_file() and dest.stat().st_size > 1000:
        return dest
    picks_l, picks_r = _local_join_sample_frames(cut_a, bf, total_frames)
    all_picks = picks_l + picks_r
    imgs = (
        list(predecoded_imgs)
        if predecoded_imgs is not None and len(predecoded_imgs) == len(all_picks)
        else decode_exact_frame_rgb_batch(video_path, all_picks, fps, width=240, height=135)
    )
    tiles = [(im, f'L:{f}') for f, im in zip(picks_l, imgs[:len(picks_l)])]
    tiles += [(im, f'R:{f}') for f, im in zip(picks_r, imgs[len(picks_l):])]
    _render_grid(tiles, dest, cols=6, header_text=f'Assembled local join: before {cut_a} -> after {bf}')
    return dest


_ORIG_ENSURE_SHORT_CLIP_STRIP = _ensure_short_clip_strip
_ORIG_ENSURE_LOCAL_JOIN_STRIP = _ensure_local_join_strip


def _is_synced_followup_pkg_entry(entry: dict) -> list[str] | None:
    try:
        expected = resolve_packaging_expected_media(entry, require_existing_for_fallback=True)
    except (ValueError, TypeError, OSError):
        return None
    wav_raw = entry.get('wav_path')
    wav_res = str(Path(str(wav_raw)).expanduser().resolve()) if (wav_raw and str(wav_raw).strip()) else None
    strip_entries = [m for m in expected if m['path'] != wav_res]
    if not strip_entries:
        return None
    out_paths: list[str] = []
    for m in strip_entries:
        p = Path(m['path'])
        if not p.is_file() or p.stat().st_size <= 0 or sha(p) != m['sha256']:
            return None
        out_paths.append(m['path'])
    return out_paths


def _resolve_packaging_followup_strips(
    item: dict,
    *,
    pdir: Path,
    wav_p: Path,
    video_path: str,
    fps: float,
    total_frames: int,
    baseline_fp: str,
) -> tuple[list[str], dict]:
    tid = str(item['task_id'])
    sa, sb = [int(x) for x in item['source_frames']]
    fup_plan_p = pdir / 'packaging-followup-plan.json'
    pdoc = load(fup_plan_p) if fup_plan_p.is_file() else {}
    existing_tasks = [dict(t) for t in (pdoc.get('tasks') or []) if isinstance(t, dict)]
    for entry in existing_tasks:
        if str(entry.get('task_id') or '') == tid:
            synced = _is_synced_followup_pkg_entry(entry)
            if synced is not None:
                return synced, entry

    item_strips: list[str] = []
    seen_item: set[str] = set()
    for raw_p in (*(item.get('strip_paths') or []), item.get('strip_path')):
        if not raw_p:
            continue
        mp = Path(raw_p)
        if mp.is_file() and mp.stat().st_size > 0:
            sp_str = str(mp)
            if sp_str not in seen_item:
                seen_item.add(sp_str)
                item_strips.append(sp_str)

    prior_reason = str(item.get('reason') or '').lower()
    needs_reprobe = (
        not item_strips
        or bool(item.get('reprobe'))
        or any(tok in prior_reason for tok in ('frame_accurate', 'gap', 'blind', 'blank', 'transition', 'dense'))
    )
    if not needs_reprobe:
        return item_strips, item

    reprobe = reprobe_packaging_followup(
        video_path, sa, sb, fps, total_frames, dest_png=pdir / f'{tid}-followup.png',
    )
    wav_resolved = wav_p.resolve() if wav_p.is_file() else wav_p
    plan_entry = {
        'task_id': tid,
        'kind': item.get('kind') or 'packaging_review',
        'packaging_kind': item.get('packaging_kind'),
        'candidate_range': item.get('candidate_range'),
        'source_frames': [sa, sb],
        'wav_path': str(wav_resolved),
        **({'wav_sha256': sha(wav_resolved)} if Path(wav_resolved).is_file() else {}),
        'strip_path': reprobe['strip_path'],
        'strip_sha256': reprobe['strip_sha256'],
        'strip_paths': reprobe['strip_paths'],
        'strip_sha256s': reprobe['strip_sha256s'],
        'sampled_frames': reprobe['sampled_frames'],
        'sampled_frame_chunks': reprobe['sampled_frame_chunks'],
        'transition_hints': reprobe['transition_hints'],
        'luma_samples': reprobe['luma_samples'],
    }
    updated_tasks = [t for t in existing_tasks if str(t.get('task_id') or '') != tid]
    updated_tasks.append(plan_entry)
    _write_json(fup_plan_p, {
        'schema': pdoc.get('schema') or 'packaging-followup-plan-v1',
        'baseline_fingerprint': pdoc.get('baseline_fingerprint') or baseline_fp,
        'tasks': updated_tasks,
    })
    return list(reprobe['strip_paths']), plan_entry


def cmd_stage2_followups(args) -> dict:
    course_path = Path(args.course)
    run_dir = Path(args.run)
    course = load(course_path)
    cfg = _cfg_from_args(args)
    fps = float(Fraction(course['source']['rate']))
    total_frames = int(course['source']['frames'])
    video_path = course['source']['path']

    ab_p = run_dir / 'evidence' / 'approved-boundaries.json'
    pend_p = run_dir / 'evidence' / 'pending-reviews.json'
    require(
        ab_p.is_file() or pend_p.is_file(),
        f'Missing both {ab_p} and {pend_p}; run boundary_adjudicator.py adjudicate first',
    )
    ab = load(ab_p) if ab_p.is_file() else {}
    pend_doc = load(pend_p) if pend_p.is_file() else {}
    round_idx = int(getattr(args, 'round', 0) or 0)
    ver_key = f"{ab.get('baseline_fingerprint') or pend_doc.get('baseline_fingerprint') or ''}:followup-v3:r{round_idx}"
    ver_key = semantic_version_key(course, ver_key)

    # Merge pending items from pending-reviews.json (written even when adjudicate blocks on observation_conflict!)
    # and approved-boundaries.json, deduplicating by (kind, source_frames/boundary_frame).
    pending: list[dict] = []
    seen_pkeys: set[tuple] = set()
    for src_list in (pend_doc.get('items') or [], ab.get('pending_reviews') or []):
        for it in src_list:
            if not isinstance(it, dict):
                continue
            pk = (it.get('kind'), it.get('task_id'), tuple(it.get('source_frames') or ()), it.get('boundary_frame'), it.get('source_frame'))
            if pk not in seen_pkeys:
                seen_pkeys.add(pk)
                pending.append(it)

    lec_lang, int_lang, sub_lang = _resolve_course_languages(course, run_dir)
    plan_p = run_dir / 'evidence' / 'perception' / 'plan.json'
    all_plan_cues = _collect_plan_cues(load(plan_p), fps) if plan_p.is_file() else []

    # Pre-materialize missing followup WAV slices in parallel and batch-decode all missing strip frames in one call!
    if pending:
        from concurrent.futures import ThreadPoolExecutor

        wav_jobs: list = []
        strip_jobs: list[tuple[str, Path, tuple, list[int]]] = []
        all_followup_frames: list[int] = []
        for item in pending:
            validate_pending_review_item(item, context='stage2-followups')
            kind = item.get('kind')
            if kind == 'packaging_review':
                tid = str(item['task_id'])
                sa, sb = [int(x) for x in item['source_frames']]
                pdir = run_dir / 'evidence' / 'perception'
                wav_p = Path(item['wav_path']) if item.get('wav_path') and Path(item['wav_path']).is_file() else (pdir / f'{tid}.wav')
                if not (wav_p.is_file() and wav_p.stat().st_size > 1000):
                    wav_jobs.append((_extract_wav_slice, (video_path, wav_p, sa / fps, (sb - sa) / fps)))
            elif kind == 'observation_conflict':
                sa, sb = [int(x) for x in item['source_frames']]
                lo = max(0, sa - int(round(6.0 * fps)))
                hi = min(total_frames, sb + int(round(6.0 * fps)))
                cdir = run_dir / 'evidence' / 'conflict-review'
                wav_p = cdir / 'media' / f'conflict-f{sa:06d}-{sb:06d}.wav'
                if not (wav_p.is_file() and wav_p.stat().st_size > 1000):
                    wav_jobs.append((_extract_wav_slice, (video_path, wav_p, lo / fps, (hi - lo) / fps)))
                sp = cdir / 'media' / f'conflict-f{sa:06d}-{sb:06d}.png'
                if not (sp.is_file() and sp.stat().st_size > 1000):
                    sfs = _short_clip_sample_frames(sa, sb, total_frames)
                    strip_jobs.append(('short', sp, (sa, sb), sfs))
                    all_followup_frames.extend(sfs)
            elif kind == 'onset_unresolved':
                bf = int(item['boundary_frame'])
                lo = max(0, bf - int(round(2.0 * fps)))
                hi = min(total_frames, bf + int(round(5.0 * fps)))
                wav_p = run_dir / 'evidence' / 'onset-review' / f'onset-f{bf:06d}.wav'
                if not (wav_p.is_file() and wav_p.stat().st_size > 1000):
                    wav_jobs.append((_extract_wav_slice, (video_path, wav_p, lo / fps, (hi - lo) / fps)))
            elif kind == 'interactive_chain_review':
                sa, sb = [int(x) for x in item['source_frames']]
                lo = max(0, sa - int(round(4.0 * fps)))
                hi = min(total_frames, sb + int(round(4.0 * fps)))
                wav_p = run_dir / 'evidence' / 'interaction-review' / f'inter-f{sa:06d}-{sb:06d}.wav'
                if not (wav_p.is_file() and wav_p.stat().st_size > 1000):
                    wav_jobs.append((_extract_wav_slice, (video_path, wav_p, lo / fps, (hi - lo) / fps)))
            elif kind == 'short_clip_review':
                sa, sb = [int(x) for x in item['source_frames']]
                lo = max(0, sa - int(round(2.5 * fps)))
                hi = min(total_frames, sb + int(round(2.5 * fps)))
                wav_p = run_dir / 'evidence' / 'short-review' / f'short-f{sa:06d}-{sb:06d}.wav'
                if not (wav_p.is_file() and wav_p.stat().st_size > 1000):
                    wav_jobs.append((_extract_wav_slice, (video_path, wav_p, lo / fps, (hi - lo) / fps)))
                if not (item.get('strip_path') and Path(item['strip_path']).is_file()):
                    sp = run_dir / 'evidence' / 'short-review' / f'short-f{sa:06d}-{sb:06d}.png'
                    if not (sp.is_file() and sp.stat().st_size > 1000):
                        sfs = _short_clip_sample_frames(sa, sb, total_frames)
                        strip_jobs.append(('short', sp, (sa, sb), sfs))
                        all_followup_frames.extend(sfs)
            elif kind == 'local_join_review':
                la, lb = [int(x) for x in item['source_frames']]
                ca = min(int(item['cut_range'][0]), la)
                bf = max(int(item['cut_range'][1]), lb, int(item['boundary_frame']))
                l0 = max(0, ca - int(round(3.0 * fps)))
                next_cues = [
                    {'source_frames': [a, b], 'text': txt}
                    for a, b, txt in all_plan_cues if b > bf
                ][:3]
                right_end_target = bf + int(round(6.0 * fps))
                if next_cues:
                    right_end_target = max(right_end_target, int(next_cues[0]['source_frames'][0]) + int(round(2.5 * fps)))
                r1 = min(total_frames, min(bf + int(round(12.0 * fps)), right_end_target))
                sdir = run_dir / 'evidence' / 'short-review'
                wav_p = sdir / 'media' / f'local-join-f{ca:06d}-{bf:06d}.wav'
                if not (wav_p.is_file() and wav_p.stat().st_size > 2000):
                    wav_jobs.append((_extract_stitched_join_wav, (video_path, wav_p, l0 / fps, (ca - l0) / fps, bf / fps, (r1 - bf) / fps)))
                sp = sdir / 'media' / f'local-join-f{ca:06d}-{bf:06d}.png'
                if not (sp.is_file() and sp.stat().st_size > 1000):
                    pl, pr_f = _local_join_sample_frames(ca, bf, total_frames)
                    sfs = pl + pr_f
                    strip_jobs.append(('join', sp, (ca, bf), sfs))
                    all_followup_frames.extend(sfs)
            elif kind == 'anchor_refinement':
                sf = int(item['source_frame'])
                lo = max(0, sf - int(round(3.0 * fps)))
                hi = min(total_frames, sf + int(round(3.0 * fps)))
                wav_p = run_dir / 'evidence' / 'anchors' / 'media' / f'anchor-refine-f{sf:06d}.wav'
                if not (wav_p.is_file() and wav_p.stat().st_size > 1000):
                    wav_jobs.append((_extract_wav_slice, (video_path, wav_p, lo / fps, (hi - lo) / fps)))

        if wav_jobs:
            with ThreadPoolExecutor(max_workers=min(8, len(wav_jobs))) as wpool:
                futs = [wpool.submit(fn, *fargs) for fn, fargs in wav_jobs]
                for fut in futs:
                    fut.result()

        if (
            strip_jobs
            and all_followup_frames
            and Path(video_path).is_file()
            and _ensure_short_clip_strip is _ORIG_ENSURE_SHORT_CLIP_STRIP
            and _ensure_local_join_strip is _ORIG_ENSURE_LOCAL_JOIN_STRIP
        ):
            dec_imgs = decode_exact_frame_rgb_batch(video_path, all_followup_frames, fps, width=240, height=135)
            cur = 0
            for jkind, sp, jargs, sfs in strip_jobs:
                n_s = len(sfs)
                sl_imgs = dec_imgs[cur:cur + n_s]
                cur += n_s
                if jkind == 'short':
                    _ensure_short_clip_strip(video_path, sp, jargs[0], jargs[1], fps, total_frames, predecoded_imgs=sl_imgs)
                else:
                    _ensure_local_join_strip(video_path, sp, jargs[0], jargs[1], fps, total_frames, predecoded_imgs=sl_imgs)

    tasks = []
    for item in pending:
        validate_pending_review_item(item, context='stage2-followups')
        kind = item.get('kind')
        if kind == 'packaging_review':
            tid = str(item['task_id'])
            sa, sb = [int(x) for x in item['source_frames']]
            pdir = run_dir / 'evidence' / 'perception'
            wav_p = Path(item['wav_path']) if item.get('wav_path') and Path(item['wav_path']).is_file() else (pdir / f'{tid}.wav')
            if not wav_p.is_file():
                _extract_wav_slice(video_path, wav_p, sa / fps, (sb - sa) / fps)
            strip_paths, pkg_meta = _resolve_packaging_followup_strips(
                item,
                pdir=pdir,
                wav_p=wav_p,
                video_path=video_path,
                fps=fps,
                total_frames=total_frames,
                baseline_fp=str(ab.get('baseline_fingerprint') or pend_doc.get('baseline_fingerprint') or ''),
            )
            media_paths: list[str] = []
            seen_media: set[str] = set()
            for mp_str in (str(wav_p), *strip_paths):
                if mp_str and mp_str not in seen_media:
                    seen_media.add(mp_str)
                    media_paths.append(mp_str)
            out_p = pdir / f'obs-{tid}.json'
            prior_reason = str(item.get('reason') or '')
            # Include prior_reason hash in version_key so invalid prior obs-{tid}.json is cleanly re-observed (Case 2b)
            retry_salt = hashlib.sha256(prior_reason.encode('utf-8')).hexdigest()[:8]
            hint_summary = format_transition_hints_summary(pkg_meta)
            hint_line = f'{hint_summary}\n' if hint_summary else ''
            prompt = (
                f'Listen to the WAV and inspect all attached frame-labeled PNG strips for mid-lecture packaging review `{tid}` '
                f'(candidate_range={item.get("candidate_range")}, window=[{sa}, {sb}), kind={item.get("packaging_kind")}).\n'
                f'Prior issue requiring re-observation: {prior_reason}\n'
                f'{hint_line}'
                'Determine truthfully from the audio and image whether this segment is `chapter_card`, `source_fade`, or `retain`.\n'
                'For an outro card, written dedication/mantra text alone is not live recitation. Retain actual speech/chanting/interaction. '
                'If chapter_card contains only post-production text, return packaging_caption_only=true. '
                f'{_MANTRA_OUTRO_GUIDANCE}'
                'Return ONLY valid JSON with EXACT keys:\n'
                '- If `decision == "chapter_card"`: '
                '{"decision": "chapter_card", "audio_observed": true, "frame_accurate_observed": true, '
                '"cut_start_frame": 0, "cut_end_frame": 0, "packaging_caption_only": false, '
                '"prerecorded_end_card": false, "summary": "concise audio+visual evidence"}\n'
                '- If `decision == "source_fade"`: '
                '{"decision": "source_fade", "audio_observed": true, "frame_accurate_observed": true, '
                '"fade_start_frame": 0, "first_stable_bright_frame": 0, "stable_picture_verified": true, '
                '"summary": "concise audio+visual evidence"}\n'
                '- If `decision == "retain"`: '
                '{"decision": "retain", "audio_observed": true, "frame_accurate_observed": true, '
                '"summary": "concise audio+visual evidence"}'
            )
            pscope = [sa, sb]
            tasks.append({
                'task_id': tid,
                'version_key': f'{ver_key}:pkg-retry-{retry_salt}' + (
                    ':mantra-outro' if item.get('packaging_kind') == 'outro_packaging' else ''
                ),
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_mid_packaging'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': media_paths,
                'output_path': str(out_p),
                'postprocess': _unwrap_dict,
                'validator': lambda r, sc=pscope: validate_mid_packaging_obs(r, scope=sc),
                'prompt': prompt,
                'max_output_tokens': 1536,
            })
        elif kind == 'observation_conflict':
            sa, sb = [int(x) for x in item['source_frames']]
            lo = max(0, sa - int(round(6.0 * fps)))
            hi = min(total_frames, sb + int(round(6.0 * fps)))
            cdir = run_dir / 'evidence' / 'conflict-review'
            wav_p = cdir / 'media' / f'conflict-f{sa:06d}-{sb:06d}.wav'
            _extract_wav_slice(video_path, wav_p, lo / fps, (hi - lo) / fps)
            strip_p = _ensure_short_clip_strip(
                video_path, cdir / 'media' / f'conflict-f{sa:06d}-{sb:06d}.png', sa, sb, fps, total_frames
            )
            out_p = cdir / f'obs-conflict-f{sa:06d}-{sb:06d}.json'
            rel_a = round((sa - lo) / fps, 2)
            rel_b = round((sb - lo) / fps, 2)
            sub_ctx = _nearby_cues_summary(all_plan_cues, lo, hi, fps) if all_plan_cues else {}
            sub_note = (
                f'Subtitles around [{lo}, {hi}): {json.dumps(sub_ctx, ensure_ascii=False)}.\n'
                f'NOTE: If there are NO subtitles inside this `{int_lang}` speech span while the camera stays on the '
                'listening lecturer (and no visible audience member asks a new question), carefully verify whether it is '
                'the off-screen interpreter continuing consecutive translation (`resolved_speaker="interpreter"`, '
                '`resolved_content_type="repeat_interpretation"`, `resolved_repeat_interpretation=true`) rather than an audience question.\n'
                if sub_ctx else ''
            )
            prompt = (
                f'Two overlapping Stage 2 windows disagreed on source frames [{sa}, {sb}) ({round((sb-sa)/fps, 2)}s at {fps}fps).\n'
                f'Course languages: lecturer={lec_lang}, interpreter={int_lang}.\n'
                f'{sub_note}'
                f'Disagreement details: {json.dumps({"reason": item.get("reason"), "windows": item.get("windows"), "claims": item.get("claims")}, ensure_ascii=False)}\n'
                f'Listen carefully to the wider context WAV covering source [{lo}, {hi}) ({round((hi-lo)/fps, 2)}s; the disputed span is at relative {rel_a}s .. {rel_b}s) '
                'and inspect the attached PNG strip of the disputed frames.\n'
                'Determine the TRUE speaker and content type during the disputed span:\n'
                '- NEVER classify original audience questions, original host speech, lecturer speech, Tibetan sutra/mantra recitation, applause, laughter, or direct untranslated live Q&A exchanges as `repeat_interpretation: true`.\n'
                '- Set `resolved_repeat_interpretation: true` for ANY uncaptioned consecutive interpreter translation/summary repeating what the lecturer, an audience questioner, OR a host just said (with no retained speech/applause/laughter overlapping).\n'
                '- If interpreter voice overlaps with retained speech/applause/laughter, set `overlaps_with_retained: true` and `resolved_repeat_interpretation: false`.\n'
                'Return ONLY valid JSON with EXACT keys (use JSON boolean true or false for booleans):\n'
                f'{{"audio_observed": true, "picture_observed": true, "source_frames": [{sa}, {sb}], '
                '"resolved_speaker": "lecturer|interpreter|host|audience|other|none", '
                '"resolved_language": "zh|bo|en|ja|none|other", '
                '"resolved_content_type": "speech|repeat_interpretation|applause|laughter|interaction|silence|overlap_interpretation|tibetan_recitation|mantra", '
                '"resolved_repeat_interpretation": false, '
                '"overlaps_with_retained": false, '
                '"reason": "concise acoustic+visual tie-breaker evidence"}}'
            )
            tasks.append({
                'task_id': f'conflict-f{sa:06d}-{sb:06d}',
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_conflict'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': [str(wav_p), str(strip_p)],
                'output_path': str(out_p),
                'postprocess': _unwrap_dict,
                'validator': validate_conflict_obs,
                'thinking_budget': 256,
                'prompt': prompt,
                'max_output_tokens': 1024,
            })
        elif kind == 'onset_unresolved':
            bf = int(item['boundary_frame'])
            cid = str(item.get('cut_id') or f'cut-f{bf:06d}')
            lo = max(0, bf - int(round(2.0 * fps)))
            hi = min(total_frames, bf + int(round(5.0 * fps)))
            wav_p = run_dir / 'evidence' / 'onset-review' / f'onset-f{bf:06d}.wav'
            _extract_wav_slice(video_path, wav_p, lo / fps, (hi - lo) / fps)
            out_p = run_dir / 'evidence' / 'onset-review' / f'obs-onset-f{bf:06d}.json'
            rel_b = round((bf - lo) / fps, 3)
            prompt = (
                f'Listen carefully to this local audio clip covering source frames [{lo}, {hi}) ({round((hi-lo)/fps, 2)}s at {fps}fps). '
                f'A deletion cut ends at source frame {bf} (relative time {rel_b}s in this WAV). '
                f'Cut ID: `{cid}`. DSP onset_edge hint: {json.dumps(item.get("onset_edge"), ensure_ascii=False)}; '
                f'DSP energy spans: {json.dumps(item.get("dsp_energy_spans"), ensure_ascii=False)}.\n'
                'Determine the exact first source frame >= boundary_frame where substantive retained speech begins '
                '(or if speech is already active at boundary_frame, set onset_frame=boundary_frame). '
                'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
                f'{{"audio_observed": true, "onset_verified": true, "cut_id": "{cid}", '
                f'"boundary_frame": {bf}, "onset_frame": {bf}, '
                f'"audible_speech_ranges": [[{bf}, {min(hi, bf + 50)}]], '
                '"reason": "concise acoustic evidence"}}'
            )
            tasks.append({
                'task_id': f'onset-f{bf:06d}',
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_onset'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': [str(wav_p)],
                'output_path': str(out_p),
                'postprocess': _unwrap_dict,
                'validator': validate_onset_obs,
                'prompt': prompt,
                'max_output_tokens': 1024,
            })
        elif kind == 'interactive_chain_review':
            sa, sb = [int(x) for x in item['source_frames']]
            lo = max(0, sa - int(round(4.0 * fps)))
            hi = min(total_frames, sb + int(round(4.0 * fps)))
            wav_p = run_dir / 'evidence' / 'interaction-review' / f'inter-f{sa:06d}-{sb:06d}.wav'
            _extract_wav_slice(video_path, wav_p, lo / fps, (hi - lo) / fps)
            out_p = run_dir / 'evidence' / 'interaction-review' / f'obs-inter-f{sa:06d}-{sb:06d}.json'
            prompt = (
                f'Listen carefully to this local audio clip covering source frames [{lo}, {hi}) ({round((hi-lo)/fps, 2)}s at {fps}fps). '
                f'Focus on candidate interpreter span [{sa}, {sb}) (relative {round((sa-lo)/fps, 2)}s..{round((sb-lo)/fps, 2)}s). '
                f'Signals: {json.dumps(item.get("signals"), ensure_ascii=False)}. Prior summary: {item.get("summary")}.\n'
                'Decide whether this span is genuine original Q&A / audience interaction (e.g. an audience member asking their OWN original question, '
                'host moderating, or a direct untranslated exchange between lecturer and interpreter/audience) that MUST be kept (`keep_interaction`), '
                f'OR consecutive translation/summary in `{int_lang}` repeating what EITHER the lecturer OR an audience questioner ALREADY spoke in `{lec_lang}` '
                '(translating a Chinese audience question into English for the hall, or translating the lecturer\'s reply into English, IS repeat interpretation and MUST be `delete_repeat`). '
                'Return ONLY JSON with EXACT keys:\n'
                f'{{"audio_observed": true, "source_frames": [{sa}, {sb}], '
                '"decision": "keep_interaction|delete_repeat", "reason": "concise evidence"}}'
            )
            tasks.append({
                'task_id': f'inter-f{sa:06d}-{sb:06d}',
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_interaction'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': [str(wav_p)],
                'output_path': str(out_p),
                'postprocess': _unwrap_dict,
                'validator': validate_interaction_obs,
                'thinking_budget': 256,
                'prompt': prompt,
                'max_output_tokens': 1024,
            })
        elif kind == 'short_clip_review':
            sa, sb = [int(x) for x in item['source_frames']]
            lo = max(0, sa - int(round(2.5 * fps)))
            hi = min(total_frames, sb + int(round(2.5 * fps)))
            wav_p = run_dir / 'evidence' / 'short-review' / f'short-f{sa:06d}-{sb:06d}.wav'
            _extract_wav_slice(video_path, wav_p, lo / fps, (hi - lo) / fps)
            strip_p = Path(item['strip_path']) if item.get('strip_path') and Path(item['strip_path']).is_file() else _ensure_short_clip_strip(
                video_path, run_dir / 'evidence' / 'short-review' / f'short-f{sa:06d}-{sb:06d}.png', sa, sb, fps, total_frames
            )
            out_p = run_dir / 'evidence' / 'short-review' / f'obs-short-f{sa:06d}-{sb:06d}.json'
            vc_allowed = '|'.join(sorted(VERIFIED_CONTENT_KINDS))
            rel_a = round((sa - lo) / fps, 3)
            rel_b = round((sb - lo) / fps, 3)
            prompt = (
                f'Listen to the WAV (source [{lo}, {hi})) and inspect the PNG strip for short retained clip [{sa}, {sb}) ({round((sb-sa)/fps, 2)}s). '
                f'TARGET CLIP TIME INSIDE THIS WAV: rel_s=[{rel_a}, {rel_b}] (judge ONLY the target range, using surrounding +/-2.5s strictly for context). '
                f'Course languages: lecturer={lec_lang}, interpreter={int_lang}.\n'
                f'Decide whether to `keep` (ONLY if it contains verified retained lecturer/host/audience content, NOT consecutive `{int_lang}` interpreter translation) '
                'or `delete` (empty dead-air sliver, flash fragment, or non-retained fragment with no meaningful retained speech or visual event; '
                'a <0.6s tail flash of a deleted interpreter/podium shot must be `delete` even if background audience laughter starts during its tail and continues on the next audience shot).\n'
                'If `decision == "delete"`, also report `measured_audio_end_frame` (last audible retained speech frame <= start), '
                '`lecturer_onset_frame` (next retained speech onset frame >= end), and `caption_tail_trim` (true only if trimming trailing silent subtitle tail).\n'
                'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
                f'{{"audio_observed": true, "picture_observed": true, "source_frames": [{sa}, {sb}], '
                f'"picture_path": "{strip_p.resolve()}", '
                f'"decision": "keep|delete", "verified_content": "{vc_allowed}|none", '
                '"audible_speech_ranges": [], '
                f'"measured_audio_end_frame": {sa}, "lecturer_onset_frame": {sb}, "caption_tail_trim": false, '
                '"meaningful_content_lost": false, "effective_event_lost": false, '
                '"no_effective_audio": false, "boundary_role": "empty|release|onset", '
                '"reason": "concise audio+visual evidence"}}'
            )
            tasks.append({
                'task_id': f'short-f{sa:06d}-{sb:06d}',
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_short_clip'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': [str(wav_p), str(strip_p)],
                'output_path': str(out_p),
                'postprocess': _unwrap_dict,
                'validator': validate_short_clip_obs,
                'thinking_budget': 256,
                'prompt': prompt,
                'max_output_tokens': 1024,
            })
        elif kind == 'local_join_review':
            la, lb = [int(x) for x in item['source_frames']]
            ca = min(int(item['cut_range'][0]), la)
            bf = max(int(item['cut_range'][1]), lb, int(item['boundary_frame']))
            ld_ranges = item.get('local_delete_ranges') or [[la, lb]]
            l0 = max(0, ca - int(round(3.0 * fps)))
            next_cues = [
                {'source_frames': [a, b], 'text': txt}
                for a, b, txt in all_plan_cues if b > bf
            ][:3]
            right_end_target = bf + int(round(6.0 * fps))
            if next_cues:
                right_end_target = max(right_end_target, int(next_cues[0]['source_frames'][0]) + int(round(2.5 * fps)))
            r1 = min(total_frames, min(bf + int(round(12.0 * fps)), right_end_target))
            sdir = run_dir / 'evidence' / 'short-review'
            wav_p = sdir / 'media' / f'local-join-f{ca:06d}-{bf:06d}.wav'
            _extract_stitched_join_wav(video_path, wav_p, l0 / fps, (ca - l0) / fps, bf / fps, (r1 - bf) / fps)
            strip_p = _ensure_local_join_strip(video_path, sdir / 'media' / f'local-join-f{ca:06d}-{bf:06d}.png', ca, bf, fps, total_frames)
            out_p = sdir / local_join_obs_filename(ca, bf)
            join_rel_s = round((ca - l0) / fps, 2)
            prompt = (
                f'Listen carefully to this assembled playback join WAV (join seam occurs at {join_rel_s}s) '
                f'and inspect the 12-frame PNG strip.\n'
                f'The merged deletion removes source frames [{ca}, {bf}) (incorporating local deletion(s) {ld_ranges}).\n'
                f'Audio before {join_rel_s}s is source [{l0}, {ca}); audio from {join_rel_s}s onward is source [{bf}, {r1}) at {fps}fps.\n'
                f'First subtitles after frame {bf}: {json.dumps(next_cues, ensure_ascii=False)}.\n'
                'Verify truthfully from what you hear and see:\n'
                '- `junction_verified`: true if the assembled seam plays cleanly with no clipped speech, no residual interpreter leak, and no picture flash.\n'
                '- `speech_release_intact`, `next_onset_intact`, `picture_continuity_checked`: true if each check passes.\n'
                '- `residual_interpretation`: false if ZERO consecutive interpreter voice remains at the seam.\n'
                f'- `lecturer_onset_frame`: exact source frame >= {bf} where the next retained speech/host utterance begins (e.g., if applause precedes the next spoken line at frame {next_cues[0]["source_frames"][0] if next_cues else bf}, report that spoken onset frame >= {bf}).\n'
                f'- `audible_speech_ranges`: list of [start_frame, end_frame] covering `lecturer_onset_frame` (must satisfy start <= lecturer_onset_frame < end).\n'
                'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
                f'{{"audio_observed": true, "junction_verified": true, "speech_release_intact": true, '
                '"next_onset_intact": true, "picture_continuity_checked": true, "residual_interpretation": false, '
                f'"lecturer_onset_frame": {next_cues[0]["source_frames"][0] if next_cues else bf}, '
                f'"audible_speech_ranges": [[{next_cues[0]["source_frames"][0] if next_cues else bf}, {min(total_frames, (next_cues[0]["source_frames"][1] if next_cues else bf + 50))}]], '
                '"issues": [], "reason": "concise audio+visual join verification evidence"}'
            )
            def _post_lj(res, a=ca, b=bf):
                d = _unwrap_dict(res)
                d['cut_range'] = [a, b]
                return d
            tasks.append({
                'task_id': f'local-join-f{ca:06d}-{bf:06d}',
                'version_key': f'{ver_key}:lj:{ca}:{bf}',
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_local_join'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': [str(wav_p), str(strip_p)],
                'output_path': str(out_p),
                'postprocess': _post_lj,
                'validator': lambda r, a=ca, b=bf: validate_local_join_obs(r, boundary_frame=b, cut_range=[a, b]),
                'prompt': prompt,
                'max_output_tokens': 1024,
            })
        elif kind == 'anchor_refinement':
            sf = int(item['source_frame'])
            lo = max(0, sf - int(round(3.0 * fps)))
            hi = min(total_frames, sf + int(round(3.0 * fps)))
            adir = run_dir / 'evidence' / 'anchors'
            wav_p = adir / 'media' / f'anchor-refine-f{sf:06d}.wav'
            _extract_wav_slice(video_path, wav_p, lo / fps, (hi - lo) / fps)
            out_p = adir / f'obs-anchor-refine-f{sf:06d}.json'
            rel_est = round((sf - lo) / fps, 2)
            nearby = _nearby_cues_summary(all_plan_cues, lo, hi, fps)
            cues_block = (
                'Nearby Chinese SRT cues (relative seconds in this window):\n'
                + json.dumps(nearby, ensure_ascii=False) + '\n'
                if (nearby.get('in_window') or nearby.get('prev') or nearby.get('next')) else ''
            )
            prompt = (
                f'Listen carefully to this local audio clip covering source frames [{lo}, {hi}) ({round((hi-lo)/fps, 2)}s at {fps}fps). '
                f'Speaker switches from `{item.get("from_speaker")}` to `{item.get("to_speaker")}` near source frame {sf} (relative {rel_est}s). '
                f'Ambiguity hint: {item.get("ambiguity_kind") or item.get("method")} — {item.get("reason") or ""}.\n'
                f'{cues_block}'
                'Editorial anchor precision rules (follow strictly):\n'
                '1. Lock `refined_source_frame` to the exact first audible speech syllable of the new speaker (never drift into applause tail or breathing).\n'
                '2. If the new speaker makes a brief throat-clear or short filler acknowledgment immediately followed (<1.5s) by the formal answer sentence, '
                'lock `refined_source_frame` to the start of the formal answer sentence.\n'
                '3. If this is merely an internal brief pause or tone shift within the SAME speaker turn (no speaker change, no >=1.5s applause/laughter), '
                'set `"skip_anchor": true`.\n'
                'Return ONLY valid JSON with EXACT keys:\n'
                f'{{"audio_observed": true, "est_source_frame": {sf}, "refined_source_frame": {sf}, '
                '"skip_anchor": false, "reason": "concise acoustic onset evidence"}'
            )
            w_rng = [lo, hi]
            tasks.append({
                'task_id': f'anchor-refine-f{sf:06d}',
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_anchor_refine'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': [str(wav_p)],
                'output_path': str(out_p),
                'postprocess': _unwrap_dict,
                'validator': lambda r, wr=w_rng: validate_anchor_refine_obs(r, window_frames=wr),
                'prompt': prompt,
                'max_output_tokens': 512,
            })
        else:
            raise ContractViolationError(f'Unhandled pending_reviews kind in stage2-followups: {kind!r}')

    # P0-9: if adjudicate re-emitted a pending item whose output_path already exists on disk,
    # the prior observation was rejected; salt version_key with its file hash so run_api_batch
    # never deadlocks on the cached rejected response.
    # In subscription_mode, version_key MUST stay deterministic across multi-batch record calls
    # (otherwise recording batch 1 mutates live version_key and deadlocks batch 2 with plan_stale_version_key).
    if not getattr(args, 'subscription_mode', False):
        for t in tasks:
            op = Path(t['output_path'])
            if op.is_file():
                try:
                    t['version_key'] = f"{t['version_key']}:retry-{sha(op)[:12]}"
                except OSError:
                    pass

    _apply_content_task_guidance(tasks, course)
    if getattr(args, 'prepare_only', False):
        ev = run_dir / 'evidence'
        round_idx = int(getattr(args, 'round', 0) or 0)
        entries = []
        for t in tasks:
            tid = str(t['task_id'])
            pk: dict = {}
            if tid.startswith('onset-f'):
                pk['boundary_frame'] = int(tid.removeprefix('onset-f'))
            elif tid.startswith(('inter-f', 'short-f', 'conflict-f')):
                parts = tid.split('-f', 1)[1].split('-')
                pk['source_frames'] = [int(parts[0]), int(parts[1])]
            elif tid.startswith('anchor-refine-f'):
                pk['est_source_frame'] = int(tid.removeprefix('anchor-refine-f'))
            entries.append({
                'task_id': tid,
                'obs_path': str(Path(t['output_path']).resolve()),
                'expected_media': _media_descriptors(t['media_paths']),
                'primary_keys': pk,
            })
        if round_idx > 0:
            exp_dir = Path(run_dir).expanduser().resolve() / 'evidence' / 'replay-expected'
            new_paths = {e['obs_path'] for e in entries}
            prior_by_path: dict[str, dict] = {}
            for prev_r in range(round_idx):
                prev_name = f'stage2-followups-r{prev_r:02d}.json' if prev_r else 'stage2-followups.json'
                prev_p = exp_dir / prev_name
                if prev_p.is_file():
                    for pe in (load(prev_p).get('entries') or []):
                        op = pe.get('obs_path')
                        if op and op not in new_paths and Path(op).is_file():
                            prior_by_path[op] = {
                                **pe,
                                'expected_media': _media_descriptors([m['path'] for m in (pe.get('expected_media') or [])]),
                            }
            entries = list(prior_by_path.values()) + entries
        scan_globs = [
            {'dir': str((ev / 'onset-review').resolve()), 'glob': 'obs-onset-*.json'},
            {'dir': str((ev / 'interaction-review').resolve()), 'glob': 'obs-inter-*.json'},
            {'dir': str((ev / 'short-review').resolve()), 'glob': 'obs-short-*.json'},
            {'dir': str((ev / 'short-review').resolve()), 'glob': 'obs-local-join-f*.json'},
            {'dir': str((ev / 'conflict-review').resolve()), 'glob': 'obs-conflict-*.json'},
            {'dir': str((ev / 'anchors').resolve()), 'glob': 'obs-anchor-refine-*.json'},
        ]
        return _write_expected_manifest(
            run_dir,
            'stage2-followups',
            entries=entries,
            scan_globs=scan_globs,
            round_idx=round_idx,
        )

    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=args.max_workers) if tasks else []
    return _summarize_batch(
        'stage2-followups', recs, cfg, time.time() - t0, run_dir=run_dir,
        extra={'pending_total': len(pending), 'handled': len(tasks)},
    )


# ---------------------------------------------------------------------------
# Subcommand: stage3 (WAV-window grouped residual listening!)
# ---------------------------------------------------------------------------

def cmd_stage3(args) -> dict:
    course_path = Path(args.course)
    run_dir = Path(args.run)
    course = load(course_path)
    route = resolve_content_route(course, required=False)
    if route:
        require_stage_allowed(route, 'stage3')
    cfg = _cfg_from_args(args)
    fps = float(Fraction(course['source']['rate']))
    total_frames = int(course['source']['frames'])
    video_path = course['source']['path']

    cand_p = run_dir / 'residual-candidates.json'
    require(cand_p.is_file(), f'Missing {cand_p}; run residual_candidates first')
    cindex = load(cand_p)
    cands = cindex.get('candidates') or []
    base = load(run_dir / '01.sdk.json')
    fp = base['fingerprint']
    cand_fp = cindex.get('candidate_fingerprint')
    edit_p = run_dir / 'edit.json'
    edit_doc = load(edit_p) if edit_p.is_file() else {}
    live_edit_sha = sha(edit_p) if edit_p.is_file() else None
    deleted_ranges = [
        [int(r[0]), int(r[1])]
        for r in (edit_doc.get('deleted') or [])
        if isinstance(r, list) and len(r) == 2 and int(r[1]) > int(r[0])
    ]
    ver_key = f'{fp}:{cand_fp}:{live_edit_sha}:stage3-v3'
    ver_key = semantic_version_key(course, ver_key)

    win_manifest_p = run_dir / 'residual-evidence-windows.json'
    wm = load(win_manifest_p) if win_manifest_p.is_file() else {}
    by_cid_chunks: dict[str, list[tuple[list[str], list[int] | None]]] = {}
    by_media_range: dict[tuple[str, ...], list[int]] = {}
    for row in wm.get('windows') or []:
        cids = [str(c) for c in (row.get('candidate_ids') or []) if str(c)]
        single_cid = str(row.get('candidate_id') or row.get('id') or '')
        if single_cid and single_cid not in cids:
            cids.append(single_cid)
        if not cids:
            continue
        ms = []
        aud = row.get('audio')
        if isinstance(aud, dict) and aud.get('path') and Path(aud['path']).is_file():
            ms.append(str(Path(aud['path']).resolve()))
        for k in ('wav_path', 'audio_path', 'strip_path'):
            if row.get(k) and Path(row[k]).is_file():
                p_res = str(Path(row[k]).resolve())
                if p_res not in ms:
                    ms.append(p_res)
        for m in row.get('media_files') or []:
            if isinstance(m, dict) and m.get('path') and Path(m['path']).is_file():
                p_res = str(Path(m['path']).resolve())
                if p_res not in ms:
                    ms.append(p_res)
        if ms:
            # Prefer actual padded wav_source_frames (written by recut_reconcile.py) over unpadded candidate source_frames
            sf = row.get('wav_source_frames') or row.get('source_frames')
            rng = [int(sf[0]), int(sf[1])] if (isinstance(sf, list) and len(sf) == 2 and int(sf[1]) > int(sf[0])) else None
            if rng is not None:
                by_media_range[tuple(ms)] = rng
            for cid in cids:
                by_cid_chunks.setdefault(cid, []).append((ms, rng))

    res_dir = run_dir / 'evidence' / 'residual'
    res_dir.mkdir(parents=True, exist_ok=True)
    # Archive stale obs-res-*.json from prior edits/rounds before generating a new round's residual manifest
    import shutil as _shutil
    stale_arch_dir = res_dir / 'archive' / f'stale-r{int(getattr(args, "round", 0) or 0):02d}'
    for old_op in sorted(p for p in res_dir.glob('obs-res-*.json') if not p.name.startswith('._')):
        try:
            old_doc = load(old_op)
            old_res = old_doc.get('result') if isinstance(old_doc.get('result'), dict) else old_doc
            old_edit_sha = old_res.get('edit_sha256') or old_doc.get('edit_sha256')
            old_cfp = old_res.get('candidate_fingerprint') or old_doc.get('candidate_fingerprint')
            is_stale = (
                (live_edit_sha and old_edit_sha and old_edit_sha != live_edit_sha)
                or (cand_fp and old_cfp and old_cfp != cand_fp)
            )
            if is_stale:
                stale_arch_dir.mkdir(parents=True, exist_ok=True)
                _shutil.move(str(old_op), str(stale_arch_dir / old_op.name))
        except Exception:
            pass
    wav_cache_dir = res_dir / 'wav-groups'

    groups: list[dict] = []
    ungrouped = []
    by_shared_key: dict[tuple[str, ...], list[dict]] = {}
    for c in cands:
        cid = str(c['id'])
        chunks = by_cid_chunks.get(cid)
        if chunks:
            ca, cb = int(c['source_frames'][0]), int(c['source_frames'][1])
            best_ms = chunks[0][0]
            if len(chunks) > 1:
                best_ov = -1
                for ms_cand, rng_cand in chunks:
                    if rng_cand is not None:
                        ov = max(0, min(cb, rng_cand[1]) - max(ca, rng_cand[0]))
                        if ov > best_ov:
                            best_ov = ov
                            best_ms = ms_cand
            by_shared_key.setdefault(tuple(best_ms), []).append(c)
        else:
            ungrouped.append(c)

    for mkey, clist in by_shared_key.items():
        grp: dict = {
            'media_paths': list(mkey),
            'candidates': clist,
            'group_id': f'shared-{hashlib.sha256("|".join(mkey).encode()).hexdigest()[:12]}',
        }
        if mkey in by_media_range:
            grp['window_range'] = by_media_range[mkey]
        groups.append(grp)

    ungrouped.sort(key=lambda x: x['source_frames'][0])
    cur_chunk: list[dict] = []
    chunk_lo = 0
    max_chunk_f = int(round(34.0 * fps))
    pad_f = int(round(2.5 * fps))
    for c in ungrouped:
        sa, sb = int(c['source_frames'][0]), int(c['source_frames'][1])
        if not cur_chunk:
            cur_chunk = [c]
            chunk_lo = sa
        elif (sb - chunk_lo) <= max_chunk_f and len(cur_chunk) < 8:
            cur_chunk.append(c)
        else:
            lo = max(0, chunk_lo - pad_f)
            hi = min(total_frames, int(cur_chunk[-1]['source_frames'][1]) + pad_f)
            wp = _extract_wav_slice(video_path, wav_cache_dir / f'res-grp-{lo:07d}-{hi:07d}.wav', lo / fps, (hi - lo) / fps)
            groups.append({'media_paths': [str(wp.resolve())], 'candidates': cur_chunk, 'window_range': [lo, hi], 'group_id': f'grp-{lo:07d}-{hi:07d}'})
            cur_chunk = [c]
            chunk_lo = sa
    if cur_chunk:
        lo = max(0, chunk_lo - pad_f)
        hi = min(total_frames, int(cur_chunk[-1]['source_frames'][1]) + pad_f)
        wp = _extract_wav_slice(video_path, wav_cache_dir / f'res-grp-{lo:07d}-{hi:07d}.wav', lo / fps, (hi - lo) / fps)
        groups.append({'media_paths': [str(wp.resolve())], 'candidates': cur_chunk, 'window_range': [lo, hi], 'group_id': f'grp-{lo:07d}-{hi:07d}'})

    lec_lang, int_lang, sub_lang = _resolve_course_languages(course, run_dir)
    plan_p = run_dir / 'evidence' / 'perception' / 'plan.json'
    all_plan_cues = _collect_plan_cues(load(plan_p), fps) if plan_p.is_file() else []

    tasks = []
    for g in groups:
        c_desc = []
        w_rng = g.get('window_range')
        wlo = w_rng[0] if w_rng else 0
        whi = w_rng[1] if w_rng else 0
        for c in g['candidates']:
            sa, sb = [int(x) for x in c['source_frames']]
            tf = [int(x) for x in c['timeline_frames']]
            entry = {'candidate_id': str(c['id']), 'source_frames': [sa, sb], 'timeline_frames': tf, 'reasons': c.get('reasons') or []}
            if w_rng:
                entry['rel_s'] = [round((sa - wlo) / fps, 2), round((sb - wlo) / fps, 2)]
            if all_plan_cues:
                ov_cues = [txt for ca, cb, txt in all_plan_cues if cb > sa and ca < sb][:3]
                if ov_cues:
                    entry['subtitles_overlapping'] = ov_cues
            c_desc.append(entry)
        deleted_note = ''
        if w_rng and whi > wlo:
            del_rel = [
                [round((max(wlo, da) - wlo) / fps, 2), round((min(whi, db) - wlo) / fps, 2)]
                for da, db in deleted_ranges if db > wlo and da < whi
            ]
            clip_dur_s = round((whi - wlo) / fps, 2)
            deleted_note = (
                f'Audio clip spans source_frames={w_rng} ({clip_dur_s}s at {fps}fps).\n'
                f'ALREADY DELETED context-only intervals in this clip (NOT present in timeline 02): {json.dumps(del_rel)}.\n'
                'CRITICAL: Audio heard inside `ALREADY DELETED` intervals has ALREADY been cut out of timeline 02. '
                'DO NOT flag a candidate because of interpreter speech heard ONLY in an already-deleted context interval! '
                'Evaluate strictly what is audible INSIDE each candidate\'s exact `rel_s` interval.\n'
            )
        prompt = (
            f'Independently listen to this audio clip (lecturer={lec_lang}, interpreter={int_lang}) '
            f'to check EVERY retained residual-interpretation candidate below:\n{json.dumps(c_desc, ensure_ascii=False)}\n'
            f'{deleted_note}'
            'For EACH candidate_id, decide strictly from what you actually hear inside its `rel_s` span:\n'
            '- `residual_interpretation`: true if uncaptioned consecutive interpreter translation/summary repeating what the lecturer, an audience questioner, OR a host just said genuinely remains INSIDE that candidate\'s `rel_s` span; '
            'false if that candidate span contains clean lecturer speech, original subtitled host/MC remarks or original audience questions (`subtitles_overlapping` present), Tibetan sutra/mantra recitation, silence, room tone, laughter, applause, or direct untranslated live Q&A.\n'
            '- `decision`: "keep" if clean (residual_interpretation=false and issues=[]), or "review" if real residual interpretation or defect is heard inside that candidate span.\n'
            'Return ONLY valid JSON (boolean fields must be JSON true or false):\n'
            '{"items": [{"candidate_id": "...", "audio_observed": true, "picture_observed": true, '
            '"residual_interpretation": false, "boundary_clear": true, "decision": "keep", '
            '"exception_type": null, "issues": [], "reason": "concise acoustic evidence"}]}'
        )
        def _val_stage3_group(res, cids=tuple(str(c['id']) for c in g['candidates'])):
            items = unwrap_json_list(res, 'items', 'candidates')
            seen_ids: set[str] = set()
            for it in items:
                validate_residual_item_from_api(it, context=f'stage3 group {g["group_id"]}')
                if isinstance(it, dict) and it.get('candidate_id') is not None:
                    seen_ids.add(str(it['candidate_id']))
            missing_ids = [cid for cid in cids if cid not in seen_ids]
            if missing_ids:
                raise ContractViolationError(
                    f'stage3 group {g["group_id"]} missing candidate_id(s): {missing_ids[:10]}'
                )
            return {'items': items}

        tasks.append({
            'task_id': g['group_id'],
            'version_key': ver_key,
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_residual'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': g['media_paths'],
            'output_path': str(res_dir / f'group-{g["group_id"]}.json'),
            'meta': {'candidates': g['candidates']},
            'validator': _val_stage3_group,
            'prompt': prompt,
            'max_output_tokens': max(1024, 320 * len(g['candidates'])),
        })

    _apply_content_task_guidance(tasks, load(args.course) if getattr(args, 'course', None) else plan)
    if getattr(args, 'prepare_only', False):
        entries = []
        for g in groups:
            g_media = _media_descriptors(g['media_paths'])
            for c in g['candidates']:
                cid = str(c['id'])
                obs_p = res_dir / f'obs-res-{_safe_slug(cid)}.json'
                entries.append({
                    'task_id': cid,
                    'group_id': g['group_id'],
                    'obs_path': str(obs_p.resolve()),
                    'expected_media': g_media,
                    'primary_keys': {
                        'candidate_id': cid,
                        'baseline_fingerprint': fp,
                        'candidate_fingerprint': cand_fp,
                        'edit_sha256': live_edit_sha,
                    },
                })
        return _write_expected_manifest(
            run_dir,
            'stage3',
            entries=entries,
            scan_globs=[{'dir': str(res_dir.resolve()), 'glob': 'obs-res-*.json'}],
            round_idx=int(getattr(args, 'round', 0) or 0),
        )

    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=args.max_workers) if tasks else []

    flagged = []
    written = 0
    for r in recs:
        media_files = r.get('media_files') or []
        c_list = (r.get('meta') or {}).get('candidates') or []
        raw_items = _unwrap_list(r.get('result'), 'items', 'candidates')
        by_id = {str(it.get('candidate_id') or ''): it for it in raw_items if isinstance(it, dict)}
        for c in c_list:
            cid = str(c['id'])
            it = by_id.get(cid)
            if it is None:
                flagged.append({'candidate_id': cid, 'reason': 'missing from grouped API response'})
                continue
            validate_residual_item_from_api(it, context=f'stage3 candidate {cid}')
            res_obj = {
                'candidate_id': cid,
                'audio_observed': it['audio_observed'],
                'picture_observed': it['picture_observed'],
                'residual_interpretation': it['residual_interpretation'],
                'boundary_clear': it['boundary_clear'],
                'decision': str(it['decision']).strip().lower(),
                'exception_type': it.get('exception_type'),
                'issues': list(it.get('issues') or []),
                'reason': str(it['reason']).strip(),
                'source_frames': [int(x) for x in c['source_frames']],
                'timeline_frames': [int(x) for x in c['timeline_frames']],
                'baseline_fingerprint': fp,
                'candidate_fingerprint': cand_fp,
                'edit_sha256': live_edit_sha,
            }
            obs_p = res_dir / f'obs-res-{_safe_slug(cid)}.json'
            _write_json(obs_p, {
                'schema': 'residual-obs-v2',
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_residual'],
                'normalizer_version': NORMALIZER_VERSION,
                'provider': r.get('provider'),
                'model': r.get('model'),
                'backend': r.get('backend') or 'api',
                'task_sha256': r.get('task_sha256'),
                'observed_at': r.get('observed_at'),
                'media_files': media_files,
                'result': res_obj,
            })
            written += 1
            if res_obj['residual_interpretation'] or res_obj['issues'] or res_obj['decision'] != 'keep':
                flagged.append({'candidate_id': cid, 'source_frames': res_obj['source_frames'], 'reason': res_obj['reason'], 'issues': res_obj['issues']})

    return _summarize_batch(
        'stage3', recs, cfg, time.time() - t0, run_dir=run_dir,
        extra={'candidates': len(cands), 'grouped_windows': len(groups), 'written': written, 'flagged': flagged},
    )


# ---------------------------------------------------------------------------
# Subcommand: stage3-recut (targeted re-observation + archive when Stage 3 flags real leaks)
# ---------------------------------------------------------------------------

def cmd_stage3_recut(args) -> dict:
    """Re-observe Stage 2 windows/conflicts covering Stage 3 flagged leaks and archive stale obs-res-*."""
    import shutil
    from recut_reconcile import MAX_RESIDUAL_RECUT_ROUNDS, RecutEscalationError, canonical_deleted_hash

    course_path = Path(args.course)
    run_dir = Path(args.run)
    course = load(course_path)
    route = resolve_content_route(course, required=False)
    if route:
        require_stage_allowed(route, 'stage3')
    cfg = _cfg_from_args(args)
    fps_frac = parse_fps_fraction(course['source']['rate'])
    fps = float(fps_frac)

    res_dir = run_dir / 'evidence' / 'residual'
    require(res_dir.is_dir(), f'Missing {res_dir}; run stage3 first')

    edit_p = run_dir / 'edit.json'
    live_edit_sha = sha(edit_p) if edit_p.is_file() else None
    cand_p = run_dir / 'residual-candidates.json'
    live_cand_fp = (load(cand_p).get('candidate_fingerprint') if cand_p.is_file() else None)

    flagged: list[dict] = []
    for op in sorted(p for p in res_dir.glob('obs-res-*.json') if not p.name.startswith('._')):
        doc = load(op)
        res = doc.get('result') if isinstance(doc.get('result'), dict) else doc
        obs_edit_sha = res.get('edit_sha256') or doc.get('edit_sha256')
        obs_cfp = res.get('candidate_fingerprint') or doc.get('candidate_fingerprint')
        # Ignore stale obs-res-* from an earlier edit/round so old flags cannot trigger fresh recuts
        if live_edit_sha and obs_edit_sha and obs_edit_sha != live_edit_sha:
            continue
        if live_cand_fp and obs_cfp and obs_cfp != live_cand_fp:
            continue
        if res.get('residual_interpretation') is True or res.get('decision') != 'keep' or (res.get('issues') or []):
            sf = res.get('source_frames')
            if isinstance(sf, list) and len(sf) == 2 and int(sf[1]) > int(sf[0]):
                flagged.append({
                    'candidate_id': str(res.get('candidate_id') or op.stem),
                    'source_frames': [int(sf[0]), int(sf[1])],
                    'reason': str(res.get('reason') or ''),
                    'issues': list(res.get('issues') or []),
                })

    if not flagged:
        return {'stage': 'stage3-recut', 'recut_needed': False, 'flagged_count': 0}

    deleted = (load(edit_p).get('deleted') or []) if edit_p.is_file() else []
    cur_del_hash = canonical_deleted_hash(deleted)

    hist_p = run_dir / 'evidence' / 'stage3-recut-history.json'
    hist = load(hist_p) if hist_p.is_file() else {'rounds': []}
    rounds = list(hist.get('rounds') or [])
    next_round = len(rounds) + 1
    earlier_hashes = {r.get('deleted_hash') for r in rounds}
    if next_round > MAX_RESIDUAL_RECUT_ROUNDS or cur_del_hash in earlier_hashes:
        esc_p = run_dir / 'evidence' / 'needs-escalation.json'
        reason_code = 'stage3_recut_oscillation_detected' if cur_del_hash in earlier_hashes else 'max_residual_recut_rounds_exceeded'
        _write_json(esc_p, {
            'schema': 'recut-escalation-v1',
            'reason': reason_code,
            'attempted_round': next_round,
            'max_rounds': MAX_RESIDUAL_RECUT_ROUNDS,
            'deleted_hash': cur_del_hash,
            'flagged': flagged,
            'rounds': rounds,
            'escalated_at': datetime.now(timezone.utc).isoformat(),
        })
        raise RecutEscalationError(
            f'Stage 3 recut halted ({reason_code}, round={next_round}, max={MAX_RESIDUAL_RECUT_ROUNDS}); see {esc_p}',
            esc_p,
        )

    plan_p = run_dir / 'evidence' / 'perception' / 'plan.json'
    require(plan_p.is_file(), f'Missing {plan_p}')
    plan = parse_perception_plan(load(plan_p))
    all_plan_cues = _collect_plan_cues(plan, fps)
    lec_lang, int_lang, sub_lang = _resolve_course_languages(course, run_dir)
    ver_key = f"{plan.get('baseline_fingerprint')}:{plan.get('scenes_sha256')}:stage3-recut-r{next_round}"
    ver_key = semantic_version_key(load(args.course) if getattr(args, 'course', None) else plan, ver_key)

    windows = list(plan.get('windows') or [])
    target_wids: dict[str, list[dict]] = {}
    for fl in flagged:
        fa, fb = fl['source_frames']
        for idx, w in enumerate(windows):
            wlo, whi = int(w['source_frames'][0]), int(w['source_frames'][1])
            if fb > wlo and fa < whi:
                target_wids.setdefault(str(w['window_id']), []).append(fl)
                # If flagged leak touches an uncaptioned window, also include adjacent uncaptioned windows
                for nb in (idx - 1, idx + 1):
                    if 0 <= nb < len(windows) and not (windows[nb].get('cues') or []):
                        target_wids.setdefault(str(windows[nb]['window_id']), []).append(fl)

    tasks = []
    for w_idx, w in enumerate(windows):
        wid = str(w['window_id'])
        if wid not in target_wids:
            continue
        wlo, whi = int(w['source_frames'][0]), int(w['source_frames'][1])
        media = [p for p in (w.get('wav_path'), w.get('strip_path')) if p and Path(p).is_file()]
        out_p = run_dir / 'evidence' / 'perception' / f'obs-{wid}.json'
        cues_brief = [extract_plan_cue_brief(c, win_start_frame=wlo, fps=fps_frac) for c in (w.get('cues') or [])[:12]]
        ctx_cues = _nearby_cues_summary(all_plan_cues, wlo, whi, fps) if all_plan_cues else {}
        adj_ctx = {}
        for side, nb_i in (('left_neighbor', w_idx - 1), ('right_neighbor', w_idx + 1)):
            if 0 <= nb_i < len(windows):
                nb_wid = str(windows[nb_i]['window_id'])
                nb_p = run_dir / 'evidence' / 'perception' / f'obs-{nb_wid}.json'
                if nb_p.is_file():
                    nb_res = load(nb_p)
                    nb_res = nb_res.get('result') if isinstance(nb_res.get('result'), dict) else nb_res
                    nb_segs = nb_res.get('segments') or []
                    picked = nb_segs[-2:] if side == 'left_neighbor' else nb_segs[:2]
                    adj_ctx[side] = {
                        'window_id': nb_wid,
                        'boundary_segments': [
                            {
                                'rel_s': [s.get('start_s'), s.get('end_s')],
                                'speaker': s.get('speaker'),
                                'repeat_interpretation': s.get('repeat_interpretation'),
                                'summary': str(s.get('summary') or '')[:90],
                            }
                            for s in picked if isinstance(s, dict)
                        ],
                    }
        rel_flags = []
        for fl in target_wids[wid]:
            ov_a = max(wlo, int(fl['source_frames'][0]))
            ov_b = min(whi, int(fl['source_frames'][1]))
            if ov_b > ov_a:
                rel_flags.append({
                    'candidate_id': fl['candidate_id'],
                    'rel_s': [round((ov_a - wlo) / fps, 2), round((ov_b - wlo) / fps, 2)],
                    'reason': fl['reason'],
                })
            else:
                rel_flags.append({
                    'candidate_id': fl['candidate_id'],
                    'adjacent_source_frames': fl['source_frames'],
                    'reason': fl['reason'],
                })
        prompt = (
            f'STAGE 3 RESIDUAL RE-OBSERVATION (round {next_round}) for window `{wid}` '
            f'({w["duration_s"]}s WAV, source_frames={w["source_frames"]}, core_rel_s={w["core_rel_s"]}).\n'
            f'Course languages: lecturer={lec_lang}, interpreter={int_lang}, subtitle={sub_lang}.\n'
            f'Stage 3 independent listening detected residual `{int_lang}` interpreter speech near: {json.dumps(rel_flags, ensure_ascii=False)}.\n'
            f'Adjacent window observations: {json.dumps(adj_ctx, ensure_ascii=False)}.\n'
            f'Subtitles in window: {json.dumps(cues_brief, ensure_ascii=False)}; surrounding context: {json.dumps(ctx_cues, ensure_ascii=False)}.\n'
            'Re-listen VERY CAREFULLY to the attached WAV & PNG and locate exact relative start_s/end_s of every speech/laughter/applause/interpreter/recitation segment:\n'
            f'- Compare the `{int_lang}` audio against `preceding_subtitles_digest` and `adjacent_windows`: if continuous `{int_lang}` speech '
            'in an uncaptioned gap translates what the lecturer, an audience questioner, OR a host just said (even when the camera cuts to a silent seated audience reaction shot with no audience member speaking into a mic), '
            'mark `speaker="interpreter"`, `content_type="repeat_interpretation"`, `repeat_interpretation=true`.\n'
            '- Preserve ALL protection rules across the entire 42s window: NEVER mark original audience questions, original host speech, lecturer speech, Tibetan sutra/mantra recitation (`tibetan_recitation`/`mantra` in both segments & events), applause, laughter, or overlapping speech (`overlaps_with_retained: true`) as `repeat_interpretation: true`.\n'
            '- Pinpoint the EXACT second where audience laughter/applause fades and consecutive interpreter speech begins/ends so no interpreter syllable leaks.\n'
            'Return ONLY JSON with EXACT keys:\n'
            '{"audio_observed": true, "boundary_clear": true, "subtitle_audio_consistent": true, '
            '"segments": [{"start_s": 0.0, "end_s": 5.0, "speaker": "lecturer|interpreter|host|audience|none|other", '
            '"language": "zh|bo|en|ja|none|other", "content_type": "speech|repeat_interpretation|silence|laughter|applause|interaction|archival_playback|tibetan_recitation|mantra", '
            '"repeat_interpretation": false, "overlaps_with_retained": false, "summary": "brief note"}], '
            '"events": [{"start_s": 0.0, "end_s": 1.0, "kind": "laughter|applause|interaction|archival_playback|tibetan_recitation|mantra", "speaker": "audience|lecturer|host", "summary": "brief note"}], '
            '"dialogue_transitions": [], "uncertainties": []}'
        )
        w_dur = float(w['duration_s'])
        tasks.append({
            'task_id': wid,
            'version_key': ver_key,
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_window'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': media,
            'output_path': str(out_p),
            'prompt': prompt,
            'postprocess': _unwrap_dict,
            'validator': validate_window_obs,
            'thinking_budget': 512,
            'max_output_tokens': 3072,
        })

    # Re-observe any conflicting tie-breaker file that overlaps a flagged residual span and previously said repeat=False
    cdir = run_dir / 'evidence' / 'conflict-review'
    reobserved_conflicts: list[str] = []
    if cdir.is_dir():
        for cp in sorted(p for p in cdir.glob('obs-conflict-*.json') if not p.name.startswith('._')):
            cdoc = load(cp)
            cres = cdoc.get('result') if isinstance(cdoc.get('result'), dict) else cdoc
            csf = cres.get('source_frames')
            if not (isinstance(csf, list) and len(csf) == 2 and cres.get('resolved_repeat_interpretation') is False):
                continue
            ca, cb = int(csf[0]), int(csf[1])
            hit_flags = [fl for fl in flagged if fl['source_frames'][1] > ca and fl['source_frames'][0] < cb]
            if not hit_flags:
                continue
            c_media = [str(Path(m['path']).resolve()) for m in (cdoc.get('media_files') or []) if isinstance(m, dict) and m.get('path') and Path(m['path']).is_file()]
            if not c_media:
                continue
            sub_ctx = _nearby_cues_summary(all_plan_cues, max(0, ca - int(round(6.0 * fps))), cb + int(round(6.0 * fps)), fps) if all_plan_cues else {}
            reobserved_conflicts.append(cp.name)
            tasks.append({
                'task_id': cp.stem.removeprefix('obs-'),
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_conflict'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': c_media,
                'output_path': str(cp),
                'postprocess': _unwrap_dict,
                'validator': validate_conflict_obs,
                'thinking_budget': 256,
                'prompt': (
                    f'STAGE 3 RESIDUAL RE-OBSERVATION (round {next_round}) for conflict span [{ca}, {cb}).\n'
                    f'Course languages: lecturer={lec_lang}, interpreter={int_lang}. Subtitles near span: {json.dumps(sub_ctx, ensure_ascii=False)}.\n'
                    f'Stage 3 independent listening detected residual `{int_lang}` interpreter speech here: {json.dumps(hit_flags, ensure_ascii=False)}.\n'
                    'Re-listen carefully to the attached WAV & PNG: if this uncaptioned span is the off-screen interpreter continuing consecutive translation, '
                    'set `resolved_speaker="interpreter"`, `resolved_content_type="repeat_interpretation"`, `resolved_repeat_interpretation=true`.\n'
                    'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
                    f'{{"audio_observed": true, "picture_observed": true, "source_frames": [{ca}, {cb}], '
                    '"resolved_speaker": "lecturer|interpreter|host|audience|other|none", '
                    '"resolved_language": "zh|bo|en|ja|none|other", '
                    '"resolved_content_type": "speech|repeat_interpretation|applause|laughter|interaction|silence|overlap_interpretation|tibetan_recitation|mantra", '
                    '"resolved_repeat_interpretation": false, '
                    '"overlaps_with_retained": false, '
                    '"reason": "concise acoustic+visual tie-breaker evidence"}}'
                ),
                'max_output_tokens': 1024,
            })

    # Re-observe any D6 interaction override file that overlaps a flagged residual span and previously kept the span
    video_path = str(course['source']['path'])
    total_frames = int(course['source']['frames'])
    idir = run_dir / 'evidence' / 'interaction-review'
    reobserved_interactions: list[str] = []
    if idir.is_dir():
        for ip in sorted(p for p in idir.glob('obs-inter-*.json') if not p.name.startswith('._')):
            idoc = load(ip)
            ires = idoc.get('result') if isinstance(idoc.get('result'), dict) else idoc
            isf = ires.get('source_frames')
            idec = str(ires.get('decision') or '').strip().lower()
            if not (
                isinstance(isf, list) and len(isf) == 2 and int(isf[1]) > int(isf[0])
                and idec not in ('delete_repeat', 'cut_repeat_interpretation', 'delete', 'cut')
            ):
                continue
            ia, ib = int(isf[0]), int(isf[1])
            hit_flags = [fl for fl in flagged if fl['source_frames'][1] > ia and fl['source_frames'][0] < ib]
            if not hit_flags:
                continue
            i_media = [
                str(Path(m['path']).resolve())
                for m in (idoc.get('media_files') or [])
                if isinstance(m, dict) and m.get('path') and Path(m['path']).is_file()
            ]
            if not i_media and Path(video_path).is_file():
                lo = max(0, ia - int(round(4.0 * fps)))
                hi = min(total_frames, ib + int(round(4.0 * fps)))
                wav_fb = idir / f'inter-f{ia:06d}-{ib:06d}.wav'
                _extract_wav_slice(video_path, wav_fb, lo / fps, (hi - lo) / fps)
                i_media = [str(wav_fb.resolve())]
            if not i_media:
                continue
            sub_ctx = _nearby_cues_summary(all_plan_cues, max(0, ia - int(round(6.0 * fps))), ib + int(round(6.0 * fps)), fps) if all_plan_cues else {}
            reobserved_interactions.append(ip.name)
            tasks.append({
                'task_id': ip.stem.removeprefix('obs-'),
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_interaction'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': i_media,
                'output_path': str(ip),
                'postprocess': _unwrap_dict,
                'validator': validate_interaction_obs,
                'thinking_budget': 256,
                'prompt': (
                    f'STAGE 3 RESIDUAL RE-OBSERVATION (round {next_round}) for interaction-review span [{ia}, {ib}).\n'
                    f'Course languages: lecturer={lec_lang}, interpreter={int_lang}, subtitle={sub_lang}.\n'
                    f'Prior Stage 2 override was `decision={idec!r}` (reason: {str(ires.get("reason") or "")[:180]}), which PROTECTED this span from deletion.\n'
                    f'Subtitles near span: {json.dumps(sub_ctx, ensure_ascii=False)}.\n'
                    f'Stage 3 independent listening on the rendered cut detected residual `{int_lang}` interpreter speech here: '
                    f'{json.dumps(hit_flags, ensure_ascii=False)}.\n'
                    f'Re-listen VERY CAREFULLY to the attached WAV: identify the ACTUAL spoken language and speaker during [{ia}, {ib}).\n'
                    f'- If this uncaptioned clip is the `{int_lang}` interpreter speaking consecutive translation/summary repeating what the lecturer, an audience questioner, OR a host already spoke '
                    '(even a short 1-2s fragment sandwiched between deleted interpreter spans, or while the camera cuts to a silent audience shot), '
                    'you MUST set `decision="delete_repeat"`.\n'
                    '- Only keep `decision="keep_interaction"` if there is genuine independent live Q&A / original audience question / original host moderation / direct untranslated exchange NOT repeating prior speech.\n'
                    'Return ONLY JSON with EXACT keys:\n'
                    f'{{"audio_observed": true, "source_frames": [{ia}, {ib}], '
                    '"decision": "keep_interaction|delete_repeat", "reason": "concise acoustic evidence"}}'
                ),
                'max_output_tokens': 1024,
            })

    # Re-observe any short-clip override file that overlaps a flagged residual span and previously kept the clip
    sdir = run_dir / 'evidence' / 'short-review'
    reobserved_shorts: list[str] = []
    if sdir.is_dir():
        vc_allowed = '|'.join(sorted(VERIFIED_CONTENT_KINDS))
        for sp in sorted(p for p in sdir.glob('obs-short-*.json') if not p.name.startswith('._')):
            sdoc = load(sp)
            sres = sdoc.get('result') if isinstance(sdoc.get('result'), dict) else sdoc
            ssf = sres.get('source_frames')
            sdec = str(sres.get('decision') or '').strip().lower()
            if not (isinstance(ssf, list) and len(ssf) == 2 and int(ssf[1]) > int(ssf[0]) and sdec == 'keep'):
                continue
            sa, sb = int(ssf[0]), int(ssf[1])
            hit_flags = [fl for fl in flagged if fl['source_frames'][1] > sa and fl['source_frames'][0] < sb]
            if not hit_flags:
                continue
            s_media = [
                str(Path(m['path']).resolve())
                for m in (sdoc.get('media_files') or [])
                if isinstance(m, dict) and m.get('path') and Path(m['path']).is_file()
            ]
            if not s_media:
                continue
            pic_path = str(sres.get('picture_path') or next((p for p in s_media if p.lower().endswith('.png')), ''))
            sub_ctx = _nearby_cues_summary(all_plan_cues, max(0, sa - int(round(6.0 * fps))), sb + int(round(6.0 * fps)), fps) if all_plan_cues else {}
            reobserved_shorts.append(sp.name)
            tasks.append({
                'task_id': sp.stem.removeprefix('obs-'),
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_short_clip'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': s_media,
                'output_path': str(sp),
                'postprocess': _unwrap_dict,
                'validator': validate_short_clip_obs,
                'thinking_budget': 256,
                'prompt': (
                    f'STAGE 3 RESIDUAL RE-OBSERVATION (round {next_round}) for short retained clip [{sa}, {sb}).\n'
                    f'Course languages: lecturer={lec_lang}, interpreter={int_lang}, subtitle={sub_lang}.\n'
                    f'Prior Stage 2 short-review override was `decision="keep"` (reason: {str(sres.get("reason") or "")[:180]}).\n'
                    f'Subtitles near span: {json.dumps(sub_ctx, ensure_ascii=False)}.\n'
                    f'Stage 3 independent listening detected residual `{int_lang}` interpreter speech here: '
                    f'{json.dumps(hit_flags, ensure_ascii=False)}.\n'
                    f'Re-listen to the WAV and inspect the PNG strip: consecutive `{int_lang}` interpreter speech is NOT retained `{lec_lang}` lecturer content.\n'
                    'If this short clip contains only residual interpreter speech or dead-air/flash fragment with no genuine retained lecturer/audience/host content, '
                    'set `decision="delete"`, `meaningful_content_lost=false`, `effective_event_lost=false`, `no_effective_audio=true` (or proper `boundary_role`).\n'
                    'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
                    f'{{"audio_observed": true, "picture_observed": true, "source_frames": [{sa}, {sb}], '
                    f'"picture_path": "{pic_path}", '
                    f'"decision": "keep|delete", "verified_content": "{vc_allowed}|none", '
                    '"audible_speech_ranges": [], '
                    '"meaningful_content_lost": false, "effective_event_lost": false, '
                    '"no_effective_audio": false, "boundary_role": "empty|release|onset", '
                    '"reason": "concise audio+visual evidence"}}'
                ),
                'max_output_tokens': 1024,
            })

    arch_dir = res_dir / 'archive' / f'round-{next_round:02d}'
    pre_obs_dir = arch_dir / 'pre-recut-obs'
    post_obs_dir = arch_dir / 'post-recut-obs'
    if getattr(args, 'dry_plan_only', False):
        archive_moves = []
        for pattern in ('obs-res-*.json', 'group-*.json'):
            for p in sorted(p for p in res_dir.glob(pattern) if not p.name.startswith('._')):
                archive_moves.append({'src': str(p.resolve()), 'dst': str((arch_dir / p.name).resolve())})
        jr_dir = run_dir / 'evidence' / 'join-review'
        if jr_dir.is_dir():
            for p in sorted(p for p in jr_dir.glob('dark-obs-*.json') if not p.name.startswith('._')):
                archive_moves.append({'src': str(p.resolve()), 'dst': str((arch_dir / p.name).resolve())})
        pre_obs_copies = []
        for t in tasks:
            op_existing = Path(t['output_path'])
            if op_existing.is_file():
                pre_obs_copies.append({'src': str(op_existing.resolve()), 'dst': str((pre_obs_dir / op_existing.name).resolve())})
        history_entry = {
            'round': next_round,
            'deleted_hash': cur_del_hash,
            'flagged_count': len(flagged),
            'reobserved_windows': sorted(target_wids.keys()),
            'reobserved_conflicts': reobserved_conflicts,
            'reobserved_interactions': reobserved_interactions,
            'reobserved_shorts': reobserved_shorts,
            'archived_files': len(archive_moves),
            'recorded_at': datetime.now(timezone.utc).isoformat(),
        }
        return {
            'stage': 'stage3-recut',
            'dry_plan_only': True,
            'recut_needed': True,
            'round': next_round,
            'tasks': tasks,
            'archive_moves': archive_moves,
            'pre_obs_copies': pre_obs_copies,
            'history_path': str(hist_p.resolve()),
            'history_entry': history_entry,
            'existing_rounds': rounds,
        }

    pre_obs_dir.mkdir(parents=True, exist_ok=True)
    for t in tasks:
        op_existing = Path(t['output_path'])
        if op_existing.is_file():
            shutil.copy2(str(op_existing), str(pre_obs_dir / op_existing.name))

    _apply_content_task_guidance(tasks, load(args.course) if getattr(args, 'course', None) else plan)
    if getattr(args, 'prepare_only', False):
        entries = []
        for t in tasks:
            tid = str(t['task_id'])
            pk: dict = {}
            if tid.startswith(('conflict-f', 'inter-f', 'short-f')):
                parts = tid.split('-f', 1)[1].split('-')
                pk['source_frames'] = [int(parts[0]), int(parts[1])]
            entries.append({
                'task_id': tid,
                'obs_path': str(Path(t['output_path']).resolve()),
                'expected_media': _media_descriptors(t['media_paths']),
                'primary_keys': pk,
            })
        manifest_info = _write_expected_manifest(
            run_dir,
            'stage3-recut',
            entries=entries,
            scan_globs=[],
            round_idx=next_round,
        )
        # Non-destructive --prepare-only: do NOT move/delete active obs-res-* or consume a round in
        # stage3-recut-history.json before new observations are actually produced; retrying --prepare-only
        # or running real stage3-recut on the same state remains 100% idempotent.
        pending_p = run_dir / 'evidence' / 'stage3-recut-pending.json'
        _write_json(pending_p, {
            'schema': 'stage3-recut-pending-v1',
            'status': 'prepared',
            'round': next_round,
            'deleted_hash': cur_del_hash,
            'edit_sha256': live_edit_sha,
            'candidate_fingerprint': live_cand_fp,
            'expected_manifest': manifest_info.get('expected_manifest'),
            'flagged_count': len(flagged),
            'reobserved_windows': sorted(target_wids.keys()),
            'reobserved_conflicts': reobserved_conflicts,
            'reobserved_interactions': reobserved_interactions,
            'reobserved_shorts': reobserved_shorts,
            'prepared_at': datetime.now(timezone.utc).isoformat(),
        })
        return {
            **manifest_info,
            'recut_needed': True,
            'status': 'prepared',
            'pending_manifest': str(pending_p),
            'flagged_count': len(flagged),
            'reobserved_windows': sorted(target_wids.keys()),
            'reobserved_conflicts': reobserved_conflicts,
            'reobserved_interactions': reobserved_interactions,
            'reobserved_shorts': reobserved_shorts,
            'archived_residual_files': 0,
        }

    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=args.max_workers) if tasks else []

    post_obs_dir.mkdir(parents=True, exist_ok=True)
    for t in tasks:
        op_new = Path(t['output_path'])
        if op_new.is_file():
            shutil.copy2(str(op_new), str(post_obs_dir / op_new.name))

    # Archive superseded round's obs-res-*.json, group-*.json & stale Stage 6 dark-obs-*.json (P1-2)
    arch_dir.mkdir(parents=True, exist_ok=True)
    archived = 0
    for pattern in ('obs-res-*.json', 'group-*.json'):
        for p in sorted(p for p in res_dir.glob(pattern) if not p.name.startswith('._')):
            shutil.move(str(p), str(arch_dir / p.name))
            archived += 1
    jr_dir = run_dir / 'evidence' / 'join-review'
    if jr_dir.is_dir():
        for p in sorted(p for p in jr_dir.glob('dark-obs-*.json') if not p.name.startswith('._')):
            shutil.move(str(p), str(arch_dir / p.name))
            archived += 1

    rounds.append({
        'round': next_round,
        'deleted_hash': cur_del_hash,
        'flagged_count': len(flagged),
        'reobserved_windows': sorted(target_wids.keys()),
        'reobserved_conflicts': reobserved_conflicts,
        'reobserved_interactions': reobserved_interactions,
        'reobserved_shorts': reobserved_shorts,
        'archived_files': archived,
        'recorded_at': datetime.now(timezone.utc).isoformat(),
    })
    _write_json(hist_p, {'schema': 'stage3-recut-history-v1', 'rounds': rounds})

    return _summarize_batch(
        'stage3-recut', recs, cfg, time.time() - t0, run_dir=run_dir,
        extra={
            'recut_needed': True,
            'round': next_round,
            'flagged_count': len(flagged),
            'reobserved_windows': sorted(target_wids.keys()),
            'reobserved_conflicts': reobserved_conflicts,
            'reobserved_interactions': reobserved_interactions,
            'reobserved_shorts': reobserved_shorts,
            'archived_residual_files': archived,
        },
    )


# ---------------------------------------------------------------------------
# Subcommand: stage4 (full output_frames coverage + ALLOWED_VISUAL_EVENT_KINDS + insert shots!)
# ---------------------------------------------------------------------------

def _normalize_visual_kind(raw: str) -> str | None:
    s = str(raw or '').strip().lower()
    if s in ALLOWED_VISUAL_EVENT_KINDS:
        return s
    if 'display' in s or 'slide' in s or 'book' in s or 'card' in s or 'writ' in s:
        return 'display'
    if 'gestur' in s or 'bow' in s or 'ritual' in s or 'hand' in s:
        return 'specific_gesture'
    if 'inter' in s or 'audience' in s or 'no_sub' in s:
        return 'no_subtitle_interaction'
    return None


def cmd_stage4(args) -> dict:
    run_dir = Path(args.run)
    cfg = _cfg_from_args(args)
    anc_dir = run_dir / 'evidence' / 'anchors'
    plan_p = anc_dir / 'visual-browse-plan.json'
    require(plan_p.is_file(), f'Missing {plan_p}; run stage4_visual_coverage.py browse first')
    plan = load(plan_p)
    if getattr(args, 'course', None):
        from content_contract import require_matching_route
        require_matching_route(load(args.course), plan)
    ver_key = f"{plan.get('baseline_fingerprint')}:{plan.get('edit_sha256')}:stage4-v3"
    ver_key = semantic_version_key(load(args.course) if getattr(args, 'course', None) else plan, ver_key)

    # Load 02-timeline Chinese SRT cues so Stage 4 visual browse sees spoken context alongside frames
    cues_02: list[tuple[int, int, str]] = []
    edited_srt_p = run_dir / 'edited.srt'
    sdk_02_p = run_dir / '02.sdk.json'
    if edited_srt_p.is_file() and sdk_02_p.is_file():
        try:
            from subtitles import parse as parse_srt
            sdk_02 = load(sdk_02_p)
            fps_02 = float(resolve_rate((sdk_02.get('settings') or {}).get('timelineFrameRate') or '25'))
            for c in parse_srt(edited_srt_p.read_bytes()).cues:
                c0 = int(round(c.start / 1000.0 * fps_02))
                c1 = int(round(c.end / 1000.0 * fps_02))
                txt = ' '.join(c.lines).strip()
                if txt:
                    cues_02.append((c0, c1, txt))
        except Exception:
            cues_02 = []

    def _postprocess_visual_events(r):
        out_evs = []
        for ev in unwrap_json_list(r, 'event_anchors', 'anchors', 'events'):
            if isinstance(ev, dict):
                ev2 = dict(ev)
                nk = _normalize_visual_kind(ev2.get('kind'))
                if nk is not None:
                    ev2['kind'] = nk
                out_evs.append(ev2)
            else:
                out_evs.append(ev)
        return {'event_anchors': out_evs, 'zero_anchor_reason': str((_unwrap_dict(r)).get('zero_anchor_reason') or '').strip()}

    tasks = []
    sheet_ranges_by_path: dict[str, list[int]] = {}
    event_cand_by_path: dict[str, str] = {}
    for sh in plan.get('sheets') or []:
        sid = str(sh['sheet_id'])
        sp = str(Path(sh['path']).resolve())
        out_rng = [int(sh['output_frames'][0]), int(sh['output_frames'][1])]
        sheet_ranges_by_path[sp] = out_rng
        out_p = anc_dir / f'obs-{sid}.json'
        sheet_cues = [
            f'  [{c0}..{c1}] {txt[:48]}'
            for c0, c1, txt in cues_02
            if c1 >= out_rng[0] and c0 <= out_rng[1]
        ][:12]
        cues_hint = (
            '02-timeline Chinese captions in this range:\n' + '\n'.join(sheet_cues) + '\n'
            if sheet_cues else ''
        )
        prompt = (
            f'Inspect this Layer-1 visual browse sheet `{sid}` covering 02 output frames {out_rng} '
            f'(sampled_output_frames={sh.get("sampled_output_frames")}).\n'
            f'{cues_hint}'
            'Report ONLY high-bar visual anchor events that genuinely require multilingual dubbing synchronization:\n'
            '- `display`: speaker/attendee intentionally holds up, presents, or points to a PHYSICAL OBJECT (book, offering robe, card, slide, PPT, blackboard, diagram, ritual object), OR a full/side-screen overlaid quote/title card (e.g., on-screen English/foreign quote overlay) tied to the spoken captions.\n'
            '- `specific_gesture`: a distinct, content-critical demonstrative/deictic/ritual gesture directly tied to the spoken words (e.g., spatially pointing left/right to contrast two concepts, mimicking a specific action described in the caption, ritual mudra/prostration) where dubbing timing must align with the visual action.\n'
            '- `no_subtitle_interaction`: an uncaptioned visual interaction/ceremony not already covered by speech.\n'
            'STRICT EXCLUSION (NEVER report ordinary hand gestures as `specific_gesture` or `display`): '
            'Do NOT report ordinary speaking hand gestures (counting on fingers, raising an index finger to emphasize a point / 竖起食指强调, pinching/measuring gestures / 手势比简短或数字, open-palm conversational gestures), '
            'nor continuously worn clothing/accessories (gloves/mittens, glasses, mala beads, watch, robes), '
            'nor routine talking posture, mic adjustments, or polite courtesy movements (e.g., 举手致意, 双手合十致谢, 微微点头, 微笑致意). Return ONLY JSON:\n'
            '{"event_anchors": [{"frame": int, "kind": "display|specific_gesture|no_subtitle_interaction", '
            '"name": "short Chinese label", "reason": "concise visual description"}], '
            '"zero_anchor_reason": "when empty, describe what was reviewed in this exact window and why no sync anchors are needed"}'
        )
        tasks.append({
            'task_id': sid,
            'version_key': ver_key,
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_anchors_visual'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': [sp],
            'output_path': str(out_p),
            'meta': {'kind': 'browse_sheet', 'output_frames': out_rng},
            'postprocess': _postprocess_visual_events,
            'validator': validate_anchors_visual_obs,
            'prompt': prompt,
            'max_output_tokens': 1024,
        })

    for row in plan.get('dialogue_reviews') or []:
        frame = int(row['frame'])
        tid = f'dialogue-{frame}'
        tasks.append({
            'task_id': tid,
            'version_key': ver_key,
            'schema_version': 'obs-dialogue-picture-v1',
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': [row['path']],
            'output_path': str(anc_dir / f'obs-{tid}.json'),
            'meta': {'kind': 'dialogue_picture', 'frame': frame},
            'postprocess': _unwrap_dict,
            'validator': validate_dialogue_picture_obs,
            'prompt': (f'Inspect the frames around 02 frame {frame}. Stage 2 separately heard this change: '
                       f'{row["speech_evidence"]}. Describe the actual visible context (even if the same speaker '
                       'continues with no visible change). Do not infer tone from these images. Return JSON with '
                       f'frame={frame}, picture_observed=true and a concrete visual_evidence string.'),
            'max_output_tokens': 512,
        })

    # Layer-2 dense event verification strips (event-verify-plan.json), shared identically by live & --prepare-only!
    ev_plan_p = anc_dir / 'event-verify-plan.json'
    if ev_plan_p.is_file():
        ev_doc = load(ev_plan_p)
        if ev_doc.get('baseline_fingerprint') and plan.get('baseline_fingerprint'):
            require(
                ev_doc.get('baseline_fingerprint') == plan.get('baseline_fingerprint')
                and ev_doc.get('edit_sha256') == plan.get('edit_sha256'),
                f'{ev_plan_p} version mismatch against {plan_p}',
            )
        raw_ev_cands = list(ev_doc.get('candidates') or [])
        if not raw_ev_cands:
            for idx_mf, mf in enumerate(ev_doc.get('media_files') or []):
                if isinstance(mf, dict) and mf.get('path'):
                    raw_ev_cands.append({
                        'event_candidate_id': str(mf.get('event_candidate_id') or f'vevt-{idx_mf:03d}'),
                        'path': mf['path'],
                        'verify_window': mf.get('verify_window') or mf.get('output_frames'),
                        'sampled_output_frames': mf.get('sampled_output_frames') or [],
                        'hints': mf.get('hints') or [],
                    })
        for idx_ev, cand in enumerate(raw_ev_cands):
            if not isinstance(cand, dict) or not cand.get('path'):
                continue
            vp_obj = Path(cand['path'])
            if not vp_obj.is_file():
                continue
            vp = str(vp_obj.resolve())
            cid = str(cand.get('event_candidate_id') or f'vevt-{idx_ev:03d}')
            event_cand_by_path[vp] = cid
            vw = cand.get('verify_window') or cand.get('output_frames')
            vw_list = (
                [int(vw[0]), int(vw[1])]
                if isinstance(vw, list) and len(vw) == 2 and all(isinstance(x, (int, float)) for x in vw)
                else None
            )
            ev_cues_hint = ''
            if vw_list and cues_02:
                pad_f = 100
                ev_cues = [
                    f'  [{c0}..{c1}] {txt[:48]}'
                    for c0, c1, txt in cues_02
                    if c1 >= vw_list[0] - pad_f and c0 <= vw_list[1] + pad_f
                ][:10]
                if ev_cues:
                    ev_cues_hint = '02-timeline Chinese captions around this window:\n' + '\n'.join(ev_cues) + '\n'
            ev_prompt = (
                f'Inspect this Layer-2 dense visual verification strip `{cid}` '
                f'(verify_window={vw_list}, sampled_output_frames={cand.get("sampled_output_frames")}, '
                f'hints={json.dumps(cand.get("hints") or [], ensure_ascii=False)}).\n'
                f'{ev_cues_hint}'
                'Confirm ONLY high-bar visual anchor events visible in the strip (`display` of a physical object/offering/book/PPT/blackboard/on-screen quote overlay, `specific_gesture` directly demonstrating or pointing to spoken content, or `no_subtitle_interaction`) '
                'that genuinely require dubbing synchronization with the spoken captions at their exact 02 `out:<frame>` coordinate.\n'
                'STRICT EXCLUSION (return `{"event_anchors": []}` for false alarms): '
                'Do NOT confirm ordinary speaking hand gestures (raising index finger / 竖起食指, counting/measuring gestures / 比数字/比简短, conversational hand waving), '
                'do NOT confirm continuously worn clothing/accessories (gloves/mittens, glasses, mala beads, robes), '
                'and do NOT confirm polite courtesy nods/bows/hand clasps.\n'
                'Return ONLY JSON:\n'
                '{"event_anchors": [{"frame": int, "kind": "display|specific_gesture|no_subtitle_interaction", '
                '"name": "short Chinese label", "reason": "concise frame-exact visual description"}]}'
            )
            tasks.append({
                'task_id': cid,
                'version_key': ver_key,
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_anchors_visual'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': [vp],
                'output_path': str(anc_dir / f'obs-{cid}.json'),
                'meta': {'kind': 'verify_event', 'event_candidate_id': cid, 'verify_window': vw_list},
                'postprocess': _postprocess_visual_events,
                'validator': validate_anchors_visual_obs,
                'thinking_budget': 256,
                'prompt': ev_prompt,
                'max_output_tokens': 1024,
            })

    # Also handle any `insert` auxiliary shots required by compile_anchors (obs-inserts.json)!
    insert_assets = []
    if (run_dir / 'scenes.json').is_file() and (run_dir / 'edit.json').is_file():
        scenes = load(run_dir / 'scenes.json')
        edit = load(run_dir / 'edit.json')
        aux = auxiliary_layout(auxiliary_scene_ranges(scenes, edit))
        insert_assets = [a for a in aux if a.get('kind') == 'insert']
    if insert_assets:
        # Pick representative media from scene-evidence.json (or browse sheets) for insert disposition review
        se_p = run_dir / 'scene-evidence.json'
        se_wins = load(se_p).get('windows') or [] if se_p.is_file() else []
        ins_media = []
        ins_meta = []
        tea_shots = {(s['start'], s['end']) for s in scenes['shots'] if s.get('insert_kind') == 'tea_drinking'}
        for asset in insert_assets:
            ia, ib = int(asset['source_frames'][0]), int(asset['source_frames'][1])
            row = next((r for r in se_wins if isinstance(r.get('source_frames'), list) and r['source_frames'][0] <= ia < r['source_frames'][1]), None)
            pics = _extract_window_picture_paths(row) if row else []
            meta = {'event_id': str(asset['event_id']), 'source_frames': [ia, ib]}
            is_tea = (ia, ib) in tea_shots
            if is_tea:
                require(pics, f'喝茶中插 {ia}–{ib} 缺本镜头画面，须补齐镜头证据')
                meta['insert_kind'] = 'tea_drinking'
            # Preserve the ordinary eight-image budget, including the actual sip
            # reference even when many slides precede it.
            if pics and (len(ins_media) < 8 or is_tea):
                ins_media.append(pics[-1])
                if tea_shots:
                    meta['image_order'] = len(ins_media)
            ins_meta.append(meta)
        if not ins_media and tasks:
            ins_media = [tasks[0]['media_paths'][0]]
        tea_rule = (
            'For tea_drinking shots verify the sip, keep the original picture and sound '
            '(mode="keep", components=["video","audio"]) and describe it in reason.\n'
            if tea_shots else ''
        )
        tasks.append({
            'task_id': 'stage4-inserts',
            'version_key': ver_key,
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_inserts'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': ins_media,
            'output_path': str(anc_dir / 'obs-inserts.json'),
            'meta': {'kind': 'inserts'},
            'postprocess': lambda r: {'insert_decisions': _unwrap_list(r, 'insert_decisions', 'decisions', 'items')},
            'validator': validate_inserts_obs,
            'prompt': (
                f'Review these insert shots for auxiliary track disposition: {json.dumps(ins_meta, ensure_ascii=False)}.\n'
                'For each `event_id`, decide `mode`: `keep` (retain on main timeline as-is), `replace`, or `insert`.\n'
                f'{tea_rule}'
                'Return ONLY JSON with EXACT keys:\n'
                '{"insert_decisions": [{"event_id": "...", "mode": "keep|replace|insert", "confirmed": true, '
                '"components": ["video", "audio"], "reason": "concise visual justification"}]}'
            ),
            'max_output_tokens': 1024,
        })

    _apply_content_task_guidance(tasks, load(args.course) if getattr(args, 'course', None) else plan)
    if getattr(args, 'prepare_only', False):
        vis_media = [
            t['media_paths'][0]
            for t in tasks
            if (t.get('meta') or {}).get('kind') in ('browse_sheet', 'verify_event')
        ]
        entries = [{
            'task_id': 'obs-anchors-visual',
            'obs_path': str((anc_dir / 'obs-anchors-visual.json').resolve()),
            'expected_media': _media_descriptors(vis_media),
            'primary_keys': {
                'baseline_fingerprint': plan.get('baseline_fingerprint'),
                'edit_sha256': plan.get('edit_sha256'),
            },
        }]
        scan_globs = [{'dir': str(anc_dir.resolve()), 'glob': 'obs-anchors-visual.json'}]
        for task in tasks:
            if task['meta'].get('kind') == 'dialogue_picture':
                entries.append({
                    'task_id': task['task_id'], 'obs_path': task['output_path'],
                    'expected_media': _media_descriptors(task['media_paths']),
                    'primary_keys': {'frame': task['meta']['frame']},
                })
        ins_tasks = [t for t in tasks if (t.get('meta') or {}).get('kind') == 'inserts']
        if ins_tasks:
            entries.append({
                'task_id': 'stage4-inserts',
                'obs_path': str(Path(ins_tasks[0]['output_path']).resolve()),
                'expected_media': _media_descriptors(ins_tasks[0]['media_paths']),
                'primary_keys': {'insert_event_ids': [str(a['event_id']) for a in insert_assets]},
            })
            scan_globs.append({'dir': str(anc_dir.resolve()), 'glob': 'obs-inserts.json'})
        return _write_expected_manifest(
            run_dir,
            'stage4',
            entries=entries,
            scan_globs=scan_globs,
            round_idx=int(getattr(args, 'round', 0) or 0),
        )

    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=args.max_workers) if tasks else []

    browse_anchors: list[dict] = []
    verified_anchors: list[dict] = []
    verified_windows_by_kind: list[tuple[str, int, int]] = []
    browse_media_by_path: dict[str, dict] = {}
    for r in recs:
        r_meta = r.get('meta') or {}
        r_kind = r_meta.get('kind')
        if r_kind not in ('browse_sheet', 'verify_event'):
            continue
        for mf in r.get('media_files') or []:
            p_res = str(Path(mf['path']).resolve())
            entry = {'path': p_res, 'sha256': mf['sha256']}
            if p_res in sheet_ranges_by_path:
                entry['output_frames'] = sheet_ranges_by_path[p_res]
            if p_res in event_cand_by_path:
                entry['event_candidate_id'] = event_cand_by_path[p_res]
            browse_media_by_path[p_res] = entry
        vw = r_meta.get('verify_window')
        if r_kind == 'verify_event' and isinstance(vw, list) and len(vw) == 2:
            # P1-3: Always record the verified window BEFORE parsing items so Layer-2 empty rejections
            # actually supersede Layer-1 browse false positives instead of letting them survive!
            vk = _normalize_visual_kind(r_meta.get('event_kind')) or '*'
            verified_windows_by_kind.append((vk, int(vw[0]), int(vw[1])))
        for ev in _unwrap_list(r.get('result'), 'event_anchors', 'anchors', 'events'):
            if not isinstance(ev, dict):
                continue
            raw_f = ev.get('frame') if ev.get('frame') is not None else ev.get('output_frame')
            norm_k = _normalize_visual_kind(ev.get('kind'))
            if raw_f is None or norm_k is None:
                continue
            reason = str(ev.get('reason') or ev.get('summary') or ev.get('evidence') or '').strip()
            name = str(ev.get('name') or reason[:18] or norm_k).strip()
            if not reason:
                continue
            item = {
                'frame': int(raw_f),
                'kind': norm_k,
                'name': name,
                'reason': reason,
            }
            if r_kind == 'verify_event':
                verified_anchors.append(item)
                if isinstance(vw, list) and len(vw) == 2:
                    verified_windows_by_kind.append((norm_k, int(vw[0]), int(vw[1])))
            else:
                browse_anchors.append(item)

    anchors_by_key: dict[tuple[int, str], dict] = {}
    for ba_item in browse_anchors:
        f_ba, k_ba = ba_item['frame'], ba_item['kind']
        if any(k_v in (k_ba, '*') and w_lo <= f_ba < w_hi for k_v, w_lo, w_hi in verified_windows_by_kind):
            continue
        anchors_by_key.setdefault((f_ba, k_ba), ba_item)
    for va_item in verified_anchors:
        anchors_by_key[(va_item['frame'], va_item['kind'])] = va_item
    anchors = sorted(anchors_by_key.values(), key=lambda x: (x['frame'], x['kind']))

    out_p = anc_dir / 'obs-anchors-visual.json'
    zero_windows = [{'output_frames': (r.get('meta') or {}).get('output_frames'),
                     'reason': (_unwrap_dict(r.get('result'))).get('zero_anchor_reason')}
                    for r in recs if (r.get('meta') or {}).get('kind') == 'browse_sheet']
    complete_zero = zero_windows and all(x['reason'] for x in zero_windows)
    vis_result = {'event_anchors': anchors,
                  **({'zero_anchor_reason': '；'.join(x['reason'] for x in zero_windows),
                      'zero_anchor_windows': zero_windows} if not anchors and complete_zero else {})}
    validate_anchors_visual_obs(vis_result, context='stage4 obs-anchors-visual')
    backends = {str(r.get('backend') or 'api') for r in recs}
    _write_json(out_p, {
        'schema': 'anchors-visual-obs-v2',
        'version_key': ver_key,
        **({'content_route': plan['content_route']} if plan.get('content_route') else {}),
        'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_anchors_visual'],
        'normalizer_version': NORMALIZER_VERSION,
        'provider': cfg['provider'],
        'model': cfg['model'],
        'backend': next(iter(backends)) if len(backends) == 1 else 'mixed',
        'observed_at': datetime.now(timezone.utc).isoformat(),
        'baseline_fingerprint': plan.get('baseline_fingerprint'),
        'edit_sha256': plan.get('edit_sha256'),
        'media_files': [browse_media_by_path[p] for p in sorted(browse_media_by_path)],
        'result': vis_result,
    })
    return _summarize_batch(
        'stage4', recs, cfg, time.time() - t0, run_dir=run_dir,
        extra={
            'sheets': len(plan.get('sheets') or []),
            'verify_candidates': len(event_cand_by_path),
            'insert_shots': len(insert_assets),
            'event_anchors': len(anchors),
            'output': str(out_p),
        },
    )


# ---------------------------------------------------------------------------
# Subcommand: stage6
# ---------------------------------------------------------------------------

def cmd_stage6(args) -> dict:
    run_dir = Path(args.run)
    cfg = _cfg_from_args(args)
    jr_dir = run_dir / 'evidence' / 'join-review'
    man_p = jr_dir / 'manifest.json'
    require(man_p.is_file(), f'Missing {man_p}; run joins_evidence.py first')
    man = load(man_p)
    course_arg = getattr(args, 'course', None)
    course = load(course_arg) if (course_arg and Path(course_arg).is_file()) else {}
    edit_sha = str(man.get('edit_sha256') or (sha(run_dir / 'edit.json') if (run_dir / 'edit.json').is_file() else ''))
    ver_key = f"{edit_sha}:stage6-v3"

    vc_allowed = '|'.join(sorted(VERIFIED_CONTENT_KINDS))
    tasks = []
    for it in man.get('items') or []:
        iid = str(it['item_id'])
        key = str(it['key'])
        media = [p for p in (it.get('wav_path'), it.get('strip_path')) if p and Path(p).is_file()]
        out_p = jr_dir / f'obs-{key}.json'
        is_opening_item = (iid == 'opening:0')
        if is_opening_item:
            extra_p0_note = (
                'P0 OPENING PURITY CHECK (MANDATORY): `00:00:00` MUST ALREADY BE REAL LIVE VENUE CAMERA FOOTAGE with ZERO '
                'logo, prior-lecture montage, course/university/speaker title card (ANY background color: black, dark red, blue, static text slide), '
                'or unremoved black fade-in! If ANY title card, logo, montage, or silent dark fade appears at or after `00:00:00`, '
                'you MUST set `"opening_packaging_absent": false`, `"picture_continuity_checked": false`, and include `"opening_packaging_leak"` in `"issues"`!\n'
                'Set `verified_content` to `"speech"` (or `"applause"`/`"laughter"`/`"ritual_action"` if applicable).'
            )
            extra_json_field = '"opening_packaging_absent": true, '
        elif it.get('flash_risk'):
            extra_p0_note = (
                f'P0 FLASH RISK (real adjacent camera shot durations: prev={it.get("prev_clip_seconds")}s, '
                f'next={it.get("next_clip_seconds")}s, truncated=({it.get("prev_shot_truncated")},{it.get("next_shot_truncated")})): '
                'A <0.5s truncated shot sliver flashing briefly at a cut join is an UNACCEPTABLE P0 jump-cut flash, '
                'EVEN IF background audience laughter/applause is audible during it! '
                'If the short touching shot is a truncated flash sliver without unique retained speech, you MUST set '
                '"picture_continuity_checked": false and include "cut_flash_sliver" in "issues"! '
                f'Classify `verified_content` accurately as one of `{vc_allowed}`.'
            )
            extra_json_field = ''
        else:
            extra_p0_note = (
                f'Adjacent camera shot durations: prev={it.get("prev_clip_seconds")}s, next={it.get("next_clip_seconds")}s, '
                f'same_shot_jump_cut={bool(it.get("same_shot_jump_cut"))}. '
                'Set `verified_content` to `"speech"` (or `"applause"`/`"laughter"`/`"ritual_action"` if applicable).'
            )
            extra_json_field = ''
        prompt = (
            f'Listen carefully to the stitched 02 playback WAV (join occurs at {it.get("join_audio_relative_s")}s) '
            f'and inspect the 12-frame boundary PNG strip for `{iid}` (output_range={it.get("output_range")}, '
            f'flash_risk={bool(it.get("flash_risk"))}).\n'
            f'Cues near join: {json.dumps((it.get("cues") or [])[:4], ensure_ascii=False)}\n'
            f'{extra_p0_note}\n'
            'Verify strictly from what you hear and see:\n'
            '- `speech_release_intact`: true if preceding phrase finishes cleanly without clipping a syllable/word.\n'
            '- `next_onset_intact`: true if following phrase starts cleanly without clipping the first syllable.\n'
            '- `picture_continuity_checked`: true ONLY if no unintended black flash, no <0.5s truncated-shot flash sliver, '
            'no unremoved opening title card/packaging, and no single-frame artifact '
            '(NOTE: a brief source-native camera exposure/crossfade ramp <=0.4s right at +0.00s while live retained speech '
            'is already speaking at +0.00s is a normal source camera transition and cannot be trimmed without clipping speech, '
            'so set `picture_continuity_checked: true` unless it is silent black packaging, a title card, or a truncated flash sliver).\n'
            '- `subtitle_audio_correspondence`: true if audio matches nearby subtitles cleanly.\n'
            '- `residual_interpretation`: false if ZERO interpreter residual voice leaks at the seam; true if any leak is heard.\n'
            '- `issues`: [] if completely clean; otherwise list exact defect strings.\n'
            'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
            f'{{"item_id": "{iid}", "audio_observed": true, {extra_json_field}"speech_release_intact": true, '
            '"next_onset_intact": true, "picture_continuity_checked": true, '
            '"subtitle_audio_correspondence": true, "residual_interpretation": false, '
            f'"verified_content": "{vc_allowed}", '
            '"issues": [], "reason": "concise audio+visual evidence"}}'
        )
        tasks.append({
            'task_id': key,
            'version_key': ver_key,
            'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_join_review'],
            'normalizer_version': NORMALIZER_VERSION,
            'media_paths': media,
            'output_path': str(out_p),
            'meta': {'item_id': iid, 'kind': 'join_review'},
            'postprocess': _unwrap_dict,
            'validator': validate_join_review_obs,
            'prompt': prompt,
            'max_output_tokens': 1024,
        })

    # Also verify any dark_entries reported by cleanup.json -> dark-obs-{di}.json
    cleanup_p = run_dir / 'cleanup.json'
    if cleanup_p.is_file():
        cleanup = load(cleanup_p)
        dark_entries = list(cleanup.get('dark_entries') or [])
        man_items = list(man.get('items') or [])
        edit_p = run_dir / 'edit.json'
        edit_sha = sha(edit_p) if edit_p.is_file() else str(man.get('edit_sha256') or '')
        course: dict = {}
        course_arg = getattr(args, 'course', None)
        if course_arg and Path(course_arg).is_file():
            course = load(Path(course_arg))
        elif (run_dir / 'state.json').is_file():
            cp = load(run_dir / 'state.json').get('course_path')
            if cp and Path(cp).is_file():
                course = load(Path(cp))
        for di, de in enumerate(dark_entries):
            dr = de.get('range') or [0, 0]
            da, db_f = int(dr[0]), int(dr[1])
            # Prefer an existing join-review strip+WAV covering this dark entry
            dedicated = (man.get('dark_entries') or {}).get(f'dark:{da}:{db_f}')
            matched = dedicated or next(
                (
                    it for it in man_items
                    if it.get('join_frame') == da
                    or (isinstance(it.get('output_range'), list) and len(it['output_range']) == 2
                        and int(it['output_range'][0]) <= da and db_f <= int(it['output_range'][1]))
                ),
                None,
            )
            d_media: list[str] = []
            if matched is not None:
                d_media = [p for p in (matched.get('wav_path'), matched.get('strip_path')) if p and Path(p).is_file()]
            if not d_media:
                # Fallback: extract a direct 6-frame strip from the source video via 02.sdk.json or course.json (P0-7)
                src_video = None
                snap_p = run_dir / '02.sdk.json'
                if snap_p.is_file():
                    srcs = load(snap_p).get('sources')
                    if isinstance(srcs, dict) and srcs:
                        src_video = Path(next(iter(srcs.keys())))
                    elif isinstance(srcs, list) and srcs:
                        first_src = srcs[0]
                        src_video = Path(first_src['path']) if isinstance(first_src, dict) else Path(str(first_src))
                if (src_video is None or not src_video.is_file()) and isinstance(course.get('source'), dict) and course['source'].get('path'):
                    src_video = Path(course['source']['path'])
                if src_video and src_video.is_file():
                    fb_src = int(de.get('first_bright_source_frame') or 0)
                    span_len = max(1, db_f - da)
                    sa_est = max(0, fb_src - span_len)
                    d_strip = jr_dir / f'dark-entry-f{da:06d}-{db_f:06d}.png'
                    fps_val = float(parse_fps_fraction(man.get('rate') or (course.get('source') or {}).get('rate') or man.get('fps') or 50))
                    _ensure_short_clip_strip(src_video, d_strip, sa_est, fb_src + int(round(0.5 * fps_val)), fps_val, fb_src + int(round(2.0 * fps_val)))
                    d_media = [str(d_strip)]
            require(d_media, f'Unable to locate or extract media for Stage 6 dark_entry {di} ({dr})')
            # P1-2: range-bound filename + embedded output_range & edit_sha256 prevent stale positional reuse across recuts
            d_out_p = jr_dir / f'dark-obs-f{da:06d}-{db_f:06d}.json'
            luma_preview = [round(float(x), 1) for x in (de.get('luma') or [])[:18]]
            wav_align_note = ''
            has_wav = any(Path(p).suffix.lower() == '.wav' for p in d_media)
            if matched is not None and has_wav:
                fps_val = float(parse_fps_fraction(man.get('rate') or (course.get('source') or {}).get('rate') or man.get('fps') or 50))
                out_range = matched.get('output_range')
                join_rel_s = (round((da - out_range[0]) / fps_val, 3) if out_range
                              else matched.get('join_audio_relative_s'))
            else:
                join_rel_s = None
            if join_rel_s is not None:
                m_cues = (matched.get('cues') or [])[:3]
                wav_align_note = (
                    f'CRITICAL TIME ALIGNMENT: in the attached stitched WAV, the dark entry '
                    f'begins at `{join_rel_s}s` (NOT 0.0s! Audio before {join_rel_s}s belongs to the preceding clip). '
                    f'Listen specifically starting right at `{join_rel_s}s` in the WAV; nearby retained subtitles: '
                    f'{json.dumps(m_cues, ensure_ascii=False)}.\n'
                )
            audio_field = 'true' if has_wav else 'false'
            d_prompt = (
                f'Inspect the attached PNG strip (and WAV if present) for 02 timeline dark_entry #{di} '
                f'(output_range={dr}, luma_curve={luma_preview}).\n'
                f'{wav_align_note}'
                'Determine TRUTHFULLY what causes the brief dark frames at the start of this retained clip:\n'
                '- `"normal_exposure_change"`: camera exposure/iris adjustment or source crossfade/dip transition during '
                'live retained speech/action (e.g. a speaker is ALREADY speaking right at the cut timestamp so trimming those frames would clip live speech).\n'
                '- `"natural_dark_scene"`: genuinely dim/dark lecture hall or stage lighting.\n'
                '- `"unremoved_fade_or_black"`: pure silent black packaging fade-in with NO live speech/action at the cut timestamp that should have been cut.\n'
                'Return ONLY valid JSON with EXACT keys (boolean fields must be JSON true or false):\n'
                f'{{"picture_observed": true, "audio_observed": {audio_field}, "confirmed": true, '
                '"classification": "normal_exposure_change", "reason": "concise visual+audio evidence"}'
            )
            def _post_dark(res, rng=(da, db_f), esha=edit_sha):
                d = _unwrap_dict(res)
                d['output_range'] = [rng[0], rng[1]]
                d['edit_sha256'] = esha
                return d
            tasks.append({
                'task_id': f'dark-obs-f{da:06d}-{db_f:06d}',
                'version_key': f'{ver_key}:dark-{da}-{db_f}',
                'schema_version': CONTRACT_SCHEMA_VERSIONS['obs_dark_entry'],
                'normalizer_version': NORMALIZER_VERSION,
                'media_paths': d_media,
                'output_path': str(d_out_p),
                'meta': {'item_id': f'dark-entry:{di}', 'kind': 'dark_entry', 'output_range': [da, db_f], 'edit_sha256': edit_sha},
                'postprocess': _post_dark,
                'validator': validate_dark_entry_obs,
                'prompt': d_prompt,
                'thinking_budget': 256,
                'max_output_tokens': 768,
            })

    if getattr(args, 'prepare_only', False):
        entries = []
        for t in tasks:
            meta = t.get('meta') or {}
            pk = {'item_id': meta['item_id']} if meta.get('kind') == 'join_review' and meta.get('item_id') else {}
            entries.append({
                'task_id': str(t['task_id']),
                'obs_path': str(Path(t['output_path']).resolve()),
                'expected_media': _media_descriptors(t['media_paths']),
                'primary_keys': pk,
            })
        scan_globs = [
            {'dir': str(jr_dir.resolve()), 'glob': 'obs-*.json'},
            {'dir': str(jr_dir.resolve()), 'glob': 'dark-obs-*.json'},
        ]
        return _write_expected_manifest(
            run_dir,
            'stage6',
            entries=entries,
            scan_globs=scan_globs,
            round_idx=int(getattr(args, 'round', 0) or 0),
        )

    t0 = time.time()
    recs = run_api_batch(tasks, cfg, max_workers=args.max_workers) if tasks else []
    failing = []
    for r in recs:
        res = _unwrap_dict(r.get('result'))
        meta = r.get('meta') or {}
        iid = meta.get('item_id')
        if meta.get('kind') == 'dark_entry':
            ok = (
                res.get('confirmed') is True
                and res.get('classification') in ('natural_dark_scene', 'normal_exposure_change')
            )
            if not ok:
                failing.append({'item_id': iid, 'key': r.get('task_id'), 'issues': [str(res.get('classification') or 'dark_entry_unverified')], 'reason': res.get('reason')})
            continue
        ok = (
            res.get('audio_observed') is True
            and res.get('speech_release_intact') is True
            and res.get('next_onset_intact') is True
            and res.get('picture_continuity_checked') is True
            and res.get('subtitle_audio_correspondence') is True
            and res.get('residual_interpretation') is False
            and not (res.get('issues') or [])
        )
        if not ok:
            failing.append({'item_id': iid, 'key': r.get('task_id'), 'issues': res.get('issues'), 'reason': res.get('reason')})
    return _summarize_batch(
        'stage6', recs, cfg, time.time() - t0, run_dir=run_dir,
        extra={'items': len(tasks), 'failing_count': len(failing), 'failing': failing},
    )


def cmd_stage3_shadow(args) -> dict:
    """Delegate read-only independent Stage 3 Shadow Mode to stage3_shadow.py."""
    from stage3_shadow import run_stage3_shadow
    tb = args.thinking_budget if args.thinking_budget is not None else 256
    return run_stage3_shadow(
        Path(args.course),
        Path(args.run),
        out_dir=Path(args.out_dir) if getattr(args, 'out_dir', None) else None,
        prepare_only=bool(getattr(args, 'prepare_only', False)),
        provider=getattr(args, 'provider', None),
        model=getattr(args, 'model', None),
        thinking_budget=tb,
        thinking_level=getattr(args, 'thinking_level', None),
        max_workers=int(getattr(args, 'max_workers', 12) or 12),
        golden_path=Path(args.golden) if getattr(args, 'golden', None) else None,
    )


def cmd_stage3_gate(args) -> dict:
    """Run Step 3 fail-closed independent Stage 3 gate & parent-versioned local proposal recut loop."""
    from stage3_gate import run_stage3_gate
    tb = args.thinking_budget if args.thinking_budget is not None else 256
    return run_stage3_gate(
        Path(args.course),
        Path(args.run),
        mode=str(getattr(args, 'mode', 'enforce') or 'enforce'),
        max_rounds=int(getattr(args, 'max_rounds', 2) or 2),
        provider=getattr(args, 'provider', None),
        model=getattr(args, 'model', None),
        thinking_budget=tb,
        thinking_level=getattr(args, 'thinking_level', None),
        max_workers=int(getattr(args, 'max_workers', 12) or 12),
        golden_path=Path(args.golden) if getattr(args, 'golden', None) else None,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--provider', default=None)
    p.add_argument('--model', default=None)
    p.add_argument('--thinking-budget', type=int, default=None, help='Override Gemini thinkingBudget (default 0)')
    p.add_argument('--thinking-level', default=None, help='Optional Gemini thinkingLevel (low/medium/high)')
    p.add_argument('--max-workers', type=int, default=24)

    sub = p.add_subparsers(dest='cmd', required=True)
    p_in = sub.add_parser('intake', help='Listen to probe-intake sample_*.wav files')
    p_in.add_argument('--probe-dir', type=Path, required=True)
    p_in.add_argument('--prepare-only', action='store_true', help='Zero-network replay manifest preparation')
    p_in.add_argument('--round', type=int, default=0)

    for name in ('stage1', 'stage2', 'stage2-followups', 'stage3', 'stage3-recut'):
        sp = sub.add_parser(name)
        sp.add_argument('--course', type=Path, required=True)
        sp.add_argument('--run', type=Path, required=True)
        sp.add_argument('--prepare-only', action='store_true', help='Zero-network replay manifest + local media preparation')
        sp.add_argument('--round', type=int, default=0, help='Optional replay round index for manifest naming')

    p_sh = sub.add_parser('stage3-shadow', help='Read-only independent Stage 3 shadow audit on full 02 un-subtitled gaps')
    p_sh.add_argument('--course', type=Path, required=True)
    p_sh.add_argument('--run', type=Path, required=True)
    p_sh.add_argument('--out-dir', type=Path, default=None, help='Override shadow output directory')
    p_sh.add_argument('--golden', type=Path, default=None, help='Optional golden-failure-samples-v1 JSON for recall/FP scoring')
    p_sh.add_argument('--prepare-only', action='store_true', help='Zero-network gap inventory + stitched 02 WAV preparation')

    p_gt = sub.add_parser('stage3-gate', help='Fail-closed independent Stage 3 gate with 5-factor local proposal recut loop')
    p_gt.add_argument('--course', type=Path, required=True)
    p_gt.add_argument('--run', type=Path, required=True)
    p_gt.add_argument('--mode', choices=('shadow', 'enforce'), default='enforce')
    p_gt.add_argument('--max-rounds', type=int, default=2)
    p_gt.add_argument('--golden', type=Path, default=None)

    for name in ('stage4', 'stage6'):
        sp = sub.add_parser(name)
        sp.add_argument('--course', type=Path, default=None)
        sp.add_argument('--run', type=Path, required=True)
        sp.add_argument('--prepare-only', action='store_true', help='Zero-network replay manifest + local media preparation')
        sp.add_argument('--round', type=int, default=0, help='Optional replay round index for manifest naming')

    args = p.parse_args()
    dispatch = {
        'intake': cmd_intake,
        'stage1': cmd_stage1,
        'stage2': cmd_stage2,
        'stage2-followups': cmd_stage2_followups,
        'stage3': cmd_stage3,
        'stage3-recut': cmd_stage3_recut,
        'stage3-shadow': cmd_stage3_shadow,
        'stage3-gate': cmd_stage3_gate,
        'stage4': cmd_stage4,
        'stage6': cmd_stage6,
    }
    if args.cmd not in ('intake', 'stage1'):
        from content_contract import require_production_route
        if getattr(args, 'course', None):
            require_production_route(args.course)
        elif args.cmd in ('stage4', 'stage6'):
            evidence = Path(args.run)/('evidence/anchors/visual-browse-plan.json' if args.cmd == 'stage4' else 'anchored.sdk.json')
            require_production_route(load(evidence))
        else:
            raise ValueError('Mutation stage requires --course and locked content_route')
    res = dispatch[args.cmd](args)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
