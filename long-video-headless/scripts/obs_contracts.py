#!/usr/bin/env python3
"""Single source of truth for inter-script JSON contracts, pending-review state machine,
and thread-safe atomic JSON persistence across long-video-headless.

Design invariants:
- Pure Python stdlib only (zero new third-party dependencies).
- Strict zero-fabrication rule: normalizers/validators NEVER fill in missing boolean
  observation facts (such as audio_observed, subtitle_audio_consistent, no_effective_audio,
  picture_observed, boundary_clear, or stable_picture_verified).
- Exact rational frame rate preservation via Fraction for geometry calculations.
- Thread-safe atomic writes (same-dir tmp.<pid>.<tid> + flush + fsync + os.replace).
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import threading
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from evidence_integrity import VERIFIED_CONTENT_KINDS
from stage4_visual_coverage import ALLOWED_VISUAL_EVENT_KINDS


class ContractViolationError(ValueError):
    """Raised when a cross-script JSON artifact violates its schema or geometric invariants."""


NORMALIZER_VERSION = 'norm-v1'

CONTRACT_SCHEMA_VERSIONS: Mapping[str, str] = MappingProxyType({
    'obs_intake': '2.0',
    'obs_stage1': '2.0',
    'perception_plan': '2.0',
    'obs_intro': '2.1',
    'obs_mid_packaging': '2.1',
    'obs_window': '2.1',
    'obs_conflict': '2.0',
    'obs_onset': '2.0',
    'obs_interaction': '2.0',
    'obs_short_clip': '2.1',
    'obs_anchor_refine': '2.0',
    'obs_local_join': '1.0',
    'obs_residual': '2.1',
    'obs_anchors_visual': '2.1',
    'obs_inserts': '2.0',
    'obs_join_review': '2.0',
    'obs_dark_entry': '1.0',
})


@dataclass(frozen=True)
class PendingReviewSpec:
    kind: str
    blocks_stages: frozenset[str]
    evidence_subdir: str
    obs_pattern: str
    required_item_fields: tuple[str, ...]
    validator_name: str
    artifact_key: str


PENDING_REVIEW_REGISTRY: Mapping[str, PendingReviewSpec] = MappingProxyType({
    'observation_conflict': PendingReviewSpec(
        kind='observation_conflict',
        blocks_stages=frozenset({'stage2_decisions'}),
        evidence_subdir='conflict-review',
        obs_pattern='obs-conflict-*.json',
        required_item_fields=('source_frames', 'windows'),
        validator_name='validate_conflict_obs',
        artifact_key='obs_conflict',
    ),
    'packaging_review': PendingReviewSpec(
        kind='packaging_review',
        blocks_stages=frozenset({'stage2_decisions'}),
        evidence_subdir='perception',
        obs_pattern='obs-{task_id}.json',
        required_item_fields=('task_id', 'source_frames'),
        validator_name='validate_mid_packaging_obs',
        artifact_key='obs_mid_packaging',
    ),
    'interactive_chain_review': PendingReviewSpec(
        kind='interactive_chain_review',
        blocks_stages=frozenset({'stage2_decisions'}),
        evidence_subdir='interaction-review',
        obs_pattern='obs-inter-*.json',
        required_item_fields=('source_frames',),
        validator_name='validate_interaction_obs',
        artifact_key='obs_interaction',
    ),
    'onset_unresolved': PendingReviewSpec(
        kind='onset_unresolved',
        blocks_stages=frozenset({'stage2_decisions'}),
        evidence_subdir='onset-review',
        obs_pattern='obs-onset-*.json',
        required_item_fields=('boundary_frame',),
        validator_name='validate_onset_obs',
        artifact_key='obs_onset',
    ),
    'short_clip_review': PendingReviewSpec(
        kind='short_clip_review',
        blocks_stages=frozenset({'stage2_decisions'}),
        evidence_subdir='short-review',
        obs_pattern='obs-short-*.json',
        required_item_fields=('source_frames',),
        validator_name='validate_short_clip_obs',
        artifact_key='obs_short_clip',
    ),
    'local_join_review': PendingReviewSpec(
        kind='local_join_review',
        blocks_stages=frozenset({'stage2_decisions'}),
        evidence_subdir='short-review',
        obs_pattern='obs-local-join-f*.json',
        required_item_fields=('source_frames', 'cut_range', 'boundary_frame'),
        validator_name='validate_local_join_obs',
        artifact_key='obs_local_join',
    ),
    'anchor_refinement': PendingReviewSpec(
        kind='anchor_refinement',
        blocks_stages=frozenset({'stage4_anchors'}),
        evidence_subdir='anchors',
        obs_pattern='obs-anchor-refine-*.json',
        required_item_fields=('source_frame',),
        validator_name='validate_anchor_refine_obs',
        artifact_key='obs_anchor_refine',
    ),
})


def blocking_pending_kinds_for(stage: str) -> frozenset[str]:
    """Return the exact set of pending_reviews kinds that block a given pipeline stage."""
    return frozenset(k for k, spec in PENDING_REVIEW_REGISTRY.items() if stage in spec.blocks_stages)


def validate_pending_review_item(item: Any, *, context: str = 'pending_review') -> dict:
    """Validate one pending_reviews item against PENDING_REVIEW_REGISTRY (unknown kinds raise)."""
    if not isinstance(item, dict):
        raise ContractViolationError(f'{context}: pending item must be dict, got {type(item).__name__}')
    kind = str(item.get('kind') or '').strip()
    if kind not in PENDING_REVIEW_REGISTRY:
        raise ContractViolationError(
            f'{context}: unknown pending_reviews kind {kind!r}; '
            f'registered={sorted(PENDING_REVIEW_REGISTRY.keys())}'
        )
    spec = PENDING_REVIEW_REGISTRY[kind]
    for req_field in spec.required_item_fields:
        if req_field not in item or item[req_field] is None:
            raise ContractViolationError(
                f'{context}: pending item kind={kind!r} missing required field {req_field!r}'
            )
    return item


# ---------------------------------------------------------------------------
# Shared Thread-Safe Atomic JSON Writer & Structural Unwrappers
# ---------------------------------------------------------------------------

def atomic_write_json(path: Path, data: Any) -> None:
    """Thread-safe atomic JSON write: same-dir tmp.<pid>.<tid> + flush + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f'.{path.name}.tmp.{os.getpid()}.{threading.get_ident()}'
    payload = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    try:
        with tmp.open('w', encoding='utf-8') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def parse_fps_fraction(rate: str | int | float | Fraction) -> Fraction:
    """Parse an exact rational frame rate (e.g. '50/1', '30000/1001', 50, Fraction(50, 1))."""
    if isinstance(rate, Fraction):
        if rate <= 0:
            raise ContractViolationError(f'fps must be positive, got {rate}')
        return rate
    if isinstance(rate, int) and not isinstance(rate, bool):
        if rate <= 0:
            raise ContractViolationError(f'fps must be positive, got {rate}')
        return Fraction(rate, 1)
    if isinstance(rate, str):
        s = rate.strip()
        if not s:
            raise ContractViolationError('fps rate string is empty')
        f = Fraction(s)
        if f <= 0:
            raise ContractViolationError(f'fps must be positive, got {rate!r}')
        return f
    if isinstance(rate, float):
        if rate <= 0:
            raise ContractViolationError(f'fps must be positive, got {rate}')
        return Fraction(rate).limit_denominator(100000)
    raise ContractViolationError(f'Unsupported fps rate type: {type(rate).__name__}')


def unwrap_json_object(res: Any) -> dict:
    """Unwrap structural list wrappers (e.g., Gemini returning [dict]) WITHOUT fabricating any fields."""
    if isinstance(res, dict):
        return res
    if isinstance(res, list):
        if len(res) == 1 and isinstance(res[0], dict):
            return res[0]
        if res and all(isinstance(x, dict) for x in res):
            return {'items': res}
    raise ContractViolationError(f'Expected JSON object (or single-element list of object), got {type(res).__name__}')


def unwrap_json_list(res: Any, *candidate_keys: str) -> list:
    """Extract a list from a JSON response (direct list or wrapped under candidate_keys)."""
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for k in candidate_keys:
            v = res.get(k)
            if isinstance(v, list):
                return v
    raise ContractViolationError(
        f'Expected JSON list (or dict containing one of {candidate_keys}), got {type(res).__name__}'
    )


# ---------------------------------------------------------------------------
# Strict Primitive Validators (ZERO default-True fabrication!)
# ---------------------------------------------------------------------------

def require_explicit_bool(d: Mapping[str, Any], key: str, *, context: str) -> bool:
    if key not in d or not isinstance(d[key], bool):
        raise ContractViolationError(
            f'{context}: field {key!r} must be an explicit boolean (got {d.get(key)!r}); '
            'defaulting missing observation booleans is forbidden'
        )
    return d[key]


def require_true_bool(d: Mapping[str, Any], key: str, *, context: str) -> bool:
    val = require_explicit_bool(d, key, context=context)
    if val is not True:
        raise ContractViolationError(f'{context}: field {key!r} must be True (got False)')
    return True


def require_int(d: Mapping[str, Any], key: str, *, context: str) -> int:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise ContractViolationError(f'{context}: field {key!r} must be int (got {v!r})')
    return v


def require_number(d: Mapping[str, Any], key: str, *, context: str) -> float:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ContractViolationError(f'{context}: field {key!r} must be number (got {v!r})')
    return float(v)


def require_nonempty_str(d: Mapping[str, Any], key: str, *, context: str) -> str:
    v = d.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ContractViolationError(f'{context}: field {key!r} must be a non-empty string (got {v!r})')
    return v.strip()


def require_frame_pair(d: Mapping[str, Any], key: str, *, context: str, allow_equal: bool = False) -> list[int]:
    v = d.get(key)
    if not isinstance(v, list) or len(v) != 2:
        raise ContractViolationError(f'{context}: field {key!r} must be [start_frame, end_frame], got {v!r}')
    a, b = v[0], v[1]
    if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, int) or not isinstance(b, int):
        raise ContractViolationError(f'{context}: field {key!r} entries must be ints, got {v!r}')
    if a < 0 or (b < a if allow_equal else b <= a):
        raise ContractViolationError(f'{context}: invalid frame interval {key!r}={v!r}')
    return [a, b]


# ---------------------------------------------------------------------------
# Artifact 1: Intake Manifest & Intake Observations
# ---------------------------------------------------------------------------

def parse_intake_manifest(doc: Any, *, context: str = 'intake-manifest') -> dict:
    if not isinstance(doc, dict):
        raise ContractViolationError(f'{context}: expected dict')
    samples = doc.get('samples')
    if not isinstance(samples, list):
        raise ContractViolationError(f'{context}: missing samples list')
    for i, s in enumerate(samples):
        if not isinstance(s, dict) or not isinstance(s.get('wav_path'), str):
            raise ContractViolationError(f'{context}: samples[{i}] missing wav_path')
    return doc


def validate_intake_obs(res: Any, *, context: str = 'obs_intake') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    if not isinstance(d.get('speakers'), list) or not d['speakers']:
        raise ContractViolationError(f'{context}: speakers must be a nonempty list')
    roles = []
    for i, speaker in enumerate(d['speakers']):
        if not isinstance(speaker, dict) or speaker.get('role') not in ('lecturer', 'host', 'audience', 'interpreter'):
            raise ContractViolationError(f'{context}: speakers[{i}] needs a valid role')
        require_nonempty_str(speaker, 'language', context=f'{context}.speakers[{i}]')
        roles.append(speaker['role'])
    if d.get('has_interpretation') is not ('interpreter' in roles):
        raise ContractViolationError(f'{context}: has_interpretation contradicts speaker roles')
    require_explicit_bool(d, 'has_interpretation', context=context)
    require_nonempty_str(d, 'summary', context=context)
    return d


# ---------------------------------------------------------------------------
# Artifact 2: Scene Evidence & Stage 1 Observations
# ---------------------------------------------------------------------------

def extract_window_picture_paths(row: Mapping[str, Any]) -> list[str]:
    """Uniformly extract ordered picture paths from scene-evidence.json windows[].picture."""
    pic = row.get('picture')
    paths: list[str] = []
    if isinstance(pic, list):
        for item in pic:
            if isinstance(item, str) and item:
                paths.append(item)
            elif isinstance(item, dict):
                for k in ('path', 'strip_path', 'image_path', 'file'):
                    v = item.get(k)
                    if isinstance(v, str) and v:
                        paths.append(v)
                        break
    elif isinstance(pic, dict):
        for k in ('contact_sheet', 'strip_path', 'path'):
            v = pic.get(k)
            if isinstance(v, str) and v:
                paths.append(v)
        for v in pic.get('frames') or []:
            if isinstance(v, str) and v:
                paths.append(v)
            elif isinstance(v, dict) and isinstance(v.get('path'), str):
                paths.append(v['path'])
    elif isinstance(pic, str) and pic:
        paths.append(pic)
    return list(dict.fromkeys(paths))


def parse_scene_evidence(doc: Any, *, context: str = 'scene-evidence') -> dict:
    if not isinstance(doc, dict):
        raise ContractViolationError(f'{context}: expected dict')
    wins = doc.get('windows')
    if not isinstance(wins, list):
        raise ContractViolationError(f'{context}: missing windows list')
    for i, w in enumerate(wins):
        if not isinstance(w, dict):
            raise ContractViolationError(f'{context}: windows[{i}] must be dict')
        require_frame_pair(w, 'source_frames', context=f'{context}.windows[{i}]')
    return doc


def validate_stage1_cut_obs(res: Any, *, context: str = 'obs_stage1_cut') -> dict:
    d = unwrap_json_object(res)
    act = str(d.get('action') or d.get('decision') or '').strip().lower()
    if act not in ('keep', 'reject', 'accept', 'confirm', 'drop'):
        raise ContractViolationError(f'{context}: invalid cut action/decision {act!r}')
    require_nonempty_str(d, 'reason', context=context)
    return d


def validate_stage1_shot_batch_obs(res: Any, *, context: str = 'obs_stage1_shots') -> dict:
    shots = unwrap_json_list(res, 'shots', 'items')
    if not shots:
        raise ContractViolationError(f'{context}: shots list is empty')
    for i, sh in enumerate(shots):
        if not isinstance(sh, dict):
            raise ContractViolationError(f'{context}: shots[{i}] must be dict')
        if sh.get('index') is None:
            raise ContractViolationError(f'{context}: shots[{i}] missing index')
        if 'class' not in sh or not isinstance(sh['class'], str) or not sh['class'].strip():
            raise ContractViolationError(f'{context}: shots[{i}] missing class')
    return {'shots': shots}


# ---------------------------------------------------------------------------
# Artifact 3: Perception Plan (evidence/perception/plan.json)
# ---------------------------------------------------------------------------

def window_media_hashes(window: Mapping[str, Any], *, context: str) -> dict[str, str]:
    """Read the planned media contract, including legacy paired Stage 2 evidence."""
    mode = window.get('media_mode', 'audio_visual')
    wav = require_nonempty_str(window, 'wav_path', context=context)
    wav_sha = require_nonempty_str(window, 'wav_sha256', context=context)
    if mode == 'audio_only':
        if window.get('strip_path') or window.get('strip_sha256') or window.get('sampled_frames'):
            raise ContractViolationError(f'{context}: audio-only window contains picture evidence')
        return {wav: wav_sha}
    if mode != 'audio_visual':
        raise ContractViolationError(f'{context}: unknown media mode {mode!r}')
    strip = require_nonempty_str(window, 'strip_path', context=context)
    return {wav: wav_sha, strip: require_nonempty_str(window, 'strip_sha256', context=context)}


def parse_perception_plan(doc: Any, *, context: str = 'perception-plan') -> dict:
    if not isinstance(doc, dict):
        raise ContractViolationError(f'{context}: expected dict')
    require_nonempty_str(doc, 'baseline_fingerprint', context=context)
    if doc.get('fps') is None:
        raise ContractViolationError(f'{context}: missing fps')
    fps = parse_fps_fraction(doc.get('rate', doc['fps']))
    require_int(doc, 'total_frames', context=context)
    wins = doc.get('windows')
    if not isinstance(wins, list) or not wins:
        raise ContractViolationError(f'{context}: windows must be a non-empty list')
    adaptive = doc.get('window_strategy') == 'standard-course-v1'
    if adaptive:
        from content_contract import resolve_content_route
        route = resolve_content_route(doc)
        if route['video_subprofile'] != 'course.standard' or route['interpretation'] != 'absent':
            raise ContractViolationError(f'{context}: adaptive windows require a direct standard course')
    cursor = 0
    ids = set()
    for i, w in enumerate(wins):
        wc = f'{context}.windows[{i}]'
        if not isinstance(w, dict):
            raise ContractViolationError(f'{wc}: must be dict')
        wid = require_nonempty_str(w, 'window_id', context=wc)
        a, b = require_frame_pair(w, 'source_frames', context=wc)
        c, d = require_frame_pair(w, 'core_frames', context=wc)
        window_media_hashes(w, context=wc)
        if w.get('media_mode') == 'audio_only' and not adaptive:
            raise ContractViolationError(f'{wc}: audio-only window needs the standard course strategy')
        if adaptive:
            kind = w.get('window_kind')
            if kind not in ('regular', 'focused') or kind == 'focused' and w.get('media_mode') != 'audio_visual':
                raise ContractViolationError(f'{wc}: invalid media and window kind for the standard course strategy')
            limit = 180 if kind == 'regular' else 42
            if wid in ids or not 0 <= a <= c == cursor < d <= b <= doc['total_frames'] or b - a > limit * fps:
                raise ContractViolationError(f'{wc}: invalid, out-of-order or oversized review window')
            ids.add(wid)
            cursor = d
    if adaptive and cursor != doc['total_frames']:
        raise ContractViolationError(f'{context}: incomplete adaptive window coverage')
    for j, pt in enumerate(doc.get('packaging_tasks') or []):
        pc = f'{context}.packaging_tasks[{j}]'
        if not isinstance(pt, dict):
            raise ContractViolationError(f'{pc}: must be dict')
        require_nonempty_str(pt, 'task_id', context=pc)
        require_frame_pair(pt, 'source_frames', context=pc)
    return doc


def extract_plan_cue_brief(cue: Mapping[str, Any], *, win_start_frame: int, fps: Fraction) -> dict:
    """Safely normalize a cue from plan.json windows[].cues[] without assuming nonexistent 'start'/'end' keys."""
    rel_s = cue.get('rel_s')
    fps_f = float(fps)
    if not (isinstance(rel_s, list) and len(rel_s) == 2):
        sf = cue.get('source_frames')
        if isinstance(sf, list) and len(sf) == 2:
            rel_s = [round((int(sf[0]) - win_start_frame) / fps_f, 2), round((int(sf[1]) - win_start_frame) / fps_f, 2)]
        elif cue.get('start') is not None and cue.get('end') is not None:
            rel_s = [round((int(cue['start']) - win_start_frame) / fps_f, 2), round((int(cue['end']) - win_start_frame) / fps_f, 2)]
        else:
            raise ContractViolationError(f'plan cue missing rel_s and source_frames: {cue!r}')
    return {
        'id': cue.get('id'),
        'rel_s': rel_s,
        'source_frames': cue.get('source_frames'),
        'text': str(cue.get('text') or '')[:40],
    }


# ---------------------------------------------------------------------------
# Artifact 4: Opening Intro Observation (obs-intro.json)
# ---------------------------------------------------------------------------

def validate_intro_obs(res: Any, *, scope: list[int] | None = None, context: str = 'obs_intro') -> dict:
    d = unwrap_json_object(res)
    aud_ok = require_explicit_bool(d, 'audio_observed', context=context)
    pkg = require_explicit_bool(d, 'packaging_observed', context=context)
    frame_ok = require_explicit_bool(d, 'frame_accurate_observed', context=context)
    host_in_cut = require_explicit_bool(d, 'host_or_gift_in_intro', context=context)
    fade = require_explicit_bool(d, 'source_fade_observed', context=context)
    frf = require_int(d, 'first_retained_frame', context=context)
    fraf = require_int(d, 'first_required_audio_frame', context=context)
    if scope is not None:
        s0, s1 = int(scope[0]), int(scope[1])
        if not (s0 <= frf <= s1) or not (s0 <= fraf <= s1):
            raise ContractViolationError(
                f'{context}: first_retained_frame={frf} or first_required_audio_frame={fraf} outside scope {scope}'
            )
    if pkg:
        if not (aud_ok and frame_ok):
            raise ContractViolationError(
                f'{context}: packaging_observed=True requires audio_observed=True and frame_accurate_observed=True'
            )
        if host_in_cut:
            raise ContractViolationError(
                f'{context}: packaging_observed=True cannot be paired with host_or_gift_in_intro=True '
                '(host_or_gift_in_intro is ONLY true if a live host/gift occurs INSIDE the proposed deleted range '
                '[0, first_retained_frame); if the live host starts AT OR AFTER first_retained_frame and is RETAINED, '
                'set host_or_gift_in_intro=False; if a host/gift starts at frame 0, set packaging_observed=False)'
            )
        lpf = require_int(d, 'last_packaging_frame', context=context)
        eff_frf = frf
        if fade and d.get('fade_start_frame') is not None:
            fsf = require_int(d, 'fade_start_frame', context=context)
            if lpf < fsf < eff_frf:
                eff_frf = fsf
        if not (0 <= lpf < eff_frf):
            raise ContractViolationError(
                f'{context}: last_packaging_frame ({lpf}) must satisfy 0 <= last_packaging_frame < first_retained_frame ({eff_frf})'
            )
        if fraf < eff_frf:
            raise ContractViolationError(
                f'{context}: first_required_audio_frame ({fraf}) must be >= effective first_retained_frame ({eff_frf})'
            )
        if scope is not None and fraf >= int(scope[1]):
            raise ContractViolationError(
                f'{context}: first_required_audio_frame ({fraf}) must be < scope[1] ({scope[1]})'
            )
        role = str(d.get('retained_opening_role') or '').strip().lower()
        if role not in ('host', 'lecturer', 'audience'):
            raise ContractViolationError(
                f"{context}: retained_opening_role ({role!r}) must be one of ['audience', 'host', 'lecturer']"
            )
    if fade:
        fa = require_int(d, 'fade_start_frame', context=context)
        fb = require_int(d, 'first_stable_bright_frame', context=context)
        stable_ok = require_explicit_bool(d, 'stable_picture_verified', context=context)
        if not (aud_ok and frame_ok and stable_ok):
            raise ContractViolationError(
                f'{context}: source_fade_observed=True requires audio_observed=True, '
                'frame_accurate_observed=True, and stable_picture_verified=True'
            )
        if fa >= fb:
            raise ContractViolationError(f'{context}: fade_start_frame ({fa}) must be < first_stable_bright_frame ({fb})')
        if scope is not None and not (int(scope[0]) <= fa < fb < int(scope[1])):
            raise ContractViolationError(f'{context}: source_fade [{fa},{fb}) outside scope {scope}')
    return d


# ---------------------------------------------------------------------------
# Artifact 5: Mid-Lecture Packaging Observation (obs-{task_id}.json) -- Bug #1!
# ---------------------------------------------------------------------------

ALLOWED_MID_PACKAGING_DECISIONS = frozenset({'chapter_card', 'source_fade', 'retain', 'keep'})


def validate_mid_packaging_obs(res: Any, *, scope: list[int] | None = None, context: str = 'obs_mid_packaging') -> dict:
    d = unwrap_json_object(res)
    dec = str(d.get('decision') or '').strip().lower()
    if dec not in ALLOWED_MID_PACKAGING_DECISIONS:
        raise ContractViolationError(
            f'{context}: invalid decision {dec!r}; expected one of {sorted(ALLOWED_MID_PACKAGING_DECISIONS)}'
        )
    aud_ok = require_explicit_bool(d, 'audio_observed', context=context)
    frame_ok = require_explicit_bool(d, 'frame_accurate_observed', context=context)
    if dec == 'chapter_card':
        if not (aud_ok and frame_ok):
            raise ContractViolationError(f'{context}: chapter_card requires audio_observed=True and frame_accurate_observed=True')
        if d.get('cut_start_frame') is not None or d.get('cut_end_frame') is not None:
            ca = require_int(d, 'cut_start_frame', context=context)
            cb = require_int(d, 'cut_end_frame', context=context)
        elif isinstance(d.get('delete_range'), list) and len(d['delete_range']) == 2:
            ca, cb = require_frame_pair(d, 'delete_range', context=context)
        else:
            raise ContractViolationError(
                f'{context}: chapter_card requires explicit cut_start_frame/cut_end_frame (or delete_range)'
            )
        if ca >= cb:
            raise ContractViolationError(f'{context}: chapter_card cut_start_frame ({ca}) >= cut_end_frame ({cb})')
        if scope is not None and not (int(scope[0]) <= ca < cb <= int(scope[1])):
            raise ContractViolationError(f'{context}: chapter_card [{ca},{cb}) outside scope {scope}')
    elif dec == 'source_fade':
        if not (aud_ok and frame_ok):
            raise ContractViolationError(f'{context}: source_fade requires audio_observed=True and frame_accurate_observed=True')
        fa = require_int(d, 'fade_start_frame', context=context)
        fb = require_int(d, 'first_stable_bright_frame', context=context)
        require_true_bool(d, 'stable_picture_verified', context=context)
        if fa >= fb:
            raise ContractViolationError(f'{context}: source_fade fade_start_frame ({fa}) >= first_stable_bright_frame ({fb})')
        if scope is not None and not (int(scope[0]) <= fa < fb < int(scope[1])):
            raise ContractViolationError(f'{context}: source_fade [{fa},{fb}) outside scope {scope}')
    return d


# ---------------------------------------------------------------------------
# Artifact 6: Window Perception Observation (obs-w*.json) -- P1-6!
# ---------------------------------------------------------------------------

def validate_window_obs(res: Any, *, context: str = 'obs_window') -> dict:
    d = unwrap_json_object(res)
    require_explicit_bool(d, 'audio_observed', context=context)
    require_explicit_bool(d, 'boundary_clear', context=context)
    require_explicit_bool(d, 'subtitle_audio_consistent', context=context)
    segs = d.get('segments')
    if not isinstance(segs, list):
        raise ContractViolationError(f'{context}: segments must be a list')
    for i, s in enumerate(segs):
        sc = f'{context}.segments[{i}]'
        if not isinstance(s, dict):
            raise ContractViolationError(f'{sc}: must be dict')
        sa = require_number(s, 'start_s', context=sc)
        sb = require_number(s, 'end_s', context=sc)
        if sb < sa:
            raise ContractViolationError(f'{sc}: end_s ({sb}) < start_s ({sa})')
        require_nonempty_str(s, 'speaker', context=sc)
        require_explicit_bool(s, 'repeat_interpretation', context=sc)
    if 'events' in d and not isinstance(d['events'], list):
        raise ContractViolationError(f'{context}: events must be a list')
    return d


# ---------------------------------------------------------------------------
# Artifact 7: Conflict Resolution Observation (obs-conflict-*.json)
# ---------------------------------------------------------------------------

def validate_conflict_obs(res: Any, *, context: str = 'obs_conflict') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    require_frame_pair(d, 'source_frames', context=context)
    require_nonempty_str(d, 'resolved_speaker', context=context)
    require_nonempty_str(d, 'resolved_content_type', context=context)
    require_explicit_bool(d, 'resolved_repeat_interpretation', context=context)
    require_explicit_bool(d, 'overlaps_with_retained', context=context)
    require_nonempty_str(d, 'reason', context=context)
    return d


# ---------------------------------------------------------------------------
# Artifact 8: Local Onset Observation (obs-onset-*.json)
# ---------------------------------------------------------------------------

def validate_onset_obs(res: Any, *, context: str = 'obs_onset') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    require_int(d, 'boundary_frame', context=context)
    ov = require_explicit_bool(d, 'onset_verified', context=context)
    if ov:
        require_int(d, 'onset_frame', context=context)
    asr = d.get('audible_speech_ranges')
    if not isinstance(asr, list):
        raise ContractViolationError(f'{context}: audible_speech_ranges must be a list')
    require_nonempty_str(d, 'reason', context=context)
    return d


# ---------------------------------------------------------------------------
# Artifact 9: Interaction Chain Observation (obs-inter-*.json)
# ---------------------------------------------------------------------------

INTERACTION_KEEP_DECISIONS = frozenset({
    'retain_interaction', 'keep_interaction', 'retain_all', 'retain', 'keep',
})
INTERACTION_DELETE_DECISIONS = frozenset({
    'cut_repeat_interpretation', 'delete_repeat', 'delete', 'cut',
})
ALLOWED_INTERACTION_DECISIONS = INTERACTION_KEEP_DECISIONS | INTERACTION_DELETE_DECISIONS


def validate_interaction_obs(res: Any, *, context: str = 'obs_interaction') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    require_frame_pair(d, 'source_frames', context=context)
    dec = str(d.get('decision') or '').strip().lower()
    if dec not in ALLOWED_INTERACTION_DECISIONS:
        raise ContractViolationError(
            f'{context}: invalid decision {dec!r}; expected one of {sorted(ALLOWED_INTERACTION_DECISIONS)}'
        )
    # Canonicalize aliases to the exact enum values consumed by boundary_adjudicator._phase3
    d['decision'] = 'keep_interaction' if dec in INTERACTION_KEEP_DECISIONS else 'delete_repeat'
    require_nonempty_str(d, 'reason', context=context)
    return d


# ---------------------------------------------------------------------------
# Artifact 10: Short-Clip Observation (obs-short-*.json) -- P1-6!
# ---------------------------------------------------------------------------

def validate_short_clip_obs(res: Any, *, context: str = 'obs_short_clip') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    require_true_bool(d, 'picture_observed', context=context)
    require_frame_pair(d, 'source_frames', context=context)
    dec = str(d.get('decision') or '').strip().lower()
    if dec not in ('keep', 'delete'):
        raise ContractViolationError(f'{context}: decision must be "keep" or "delete", got {dec!r}')
    require_nonempty_str(d, 'reason', context=context)
    if dec == 'keep':
        vc = str(d.get('verified_content') or '').strip()
        if vc not in VERIFIED_CONTENT_KINDS:
            raise ContractViolationError(
                f'{context}: keep decision requires verified_content in {sorted(VERIFIED_CONTENT_KINDS)}, got {vc!r}'
            )
    else:
        require_explicit_bool(d, 'meaningful_content_lost', context=context)
        require_explicit_bool(d, 'effective_event_lost', context=context)
        require_explicit_bool(d, 'no_effective_audio', context=context)
    return d


# ---------------------------------------------------------------------------
# Artifact 11: Anchor Refinement Observation (obs-anchor-refine-*.json)
# ---------------------------------------------------------------------------

def validate_anchor_refine_obs(res: Any, *, window_frames: list[int] | None = None, context: str = 'obs_anchor_refine') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    require_int(d, 'est_source_frame', context=context)
    if d.get('skip_anchor') is True and d.get('refined_source_frame') is None:
        require_nonempty_str(d, 'reason', context=context)
        return d
    rf = require_int(d, 'refined_source_frame', context=context)
    if window_frames is not None:
        lo, hi = int(window_frames[0]), int(window_frames[1])
        if not (lo <= rf < hi):
            raise ContractViolationError(f'{context}: refined_source_frame ({rf}) outside window_frames [{lo}, {hi})')
    require_nonempty_str(d, 'reason', context=context)
    return d


# ---------------------------------------------------------------------------
# Artifact 12: Stage 3 Residual Observation (obs-res-*.json) -- P1-6!
# ---------------------------------------------------------------------------

def validate_residual_obs(res: Any, *, context: str = 'obs_residual') -> dict:
    d = unwrap_json_object(res)
    require_nonempty_str(d, 'candidate_id', context=context)
    require_true_bool(d, 'audio_observed', context=context)
    require_explicit_bool(d, 'picture_observed', context=context)
    require_explicit_bool(d, 'boundary_clear', context=context)
    require_explicit_bool(d, 'residual_interpretation', context=context)
    dec = str(d.get('decision') or '').strip().lower()
    if dec not in ('keep', 'review', 'recut'):
        raise ContractViolationError(f'{context}: invalid decision {dec!r}')
    require_frame_pair(d, 'source_frames', context=context)
    require_frame_pair(d, 'timeline_frames', context=context)
    require_nonempty_str(d, 'baseline_fingerprint', context=context)
    require_nonempty_str(d, 'candidate_fingerprint', context=context)
    require_nonempty_str(d, 'reason', context=context)
    return d


def validate_residual_item_from_api(item: Any, *, context: str = 'obs_residual_api_item') -> dict:
    """Validate one per-candidate item returned by Gemini in Stage 3 BEFORE building obs-res-*.json."""
    if not isinstance(item, dict):
        raise ContractViolationError(f'{context}: item must be dict')
    require_nonempty_str(item, 'candidate_id', context=context)
    require_explicit_bool(item, 'audio_observed', context=context)
    require_explicit_bool(item, 'picture_observed', context=context)
    require_explicit_bool(item, 'boundary_clear', context=context)
    require_explicit_bool(item, 'residual_interpretation', context=context)
    dec = str(item.get('decision') or '').strip().lower()
    if dec not in ('keep', 'review'):
        raise ContractViolationError(f'{context}: decision must be "keep" or "review", got {dec!r}')
    if 'issues' in item and not isinstance(item['issues'], list):
        raise ContractViolationError(f'{context}: issues must be a list')
    require_nonempty_str(item, 'reason', context=context)
    return item


# ---------------------------------------------------------------------------
# Artifact 13: Stage 4 Visual Anchors & Inserts (obs-anchors-visual.json, obs-inserts.json)
# ---------------------------------------------------------------------------

def validate_anchors_visual_obs(res: Any, *, context: str = 'obs_anchors_visual') -> dict:
    d = unwrap_json_object(res)
    evs = d.get('event_anchors')
    if evs is None and isinstance(d.get('hits'), list):
        evs = d['hits']
    if not isinstance(evs, list):
        raise ContractViolationError(f'{context}: event_anchors must be a list')
    for i, ev in enumerate(evs):
        ec = f'{context}.event_anchors[{i}]'
        if not isinstance(ev, dict):
            raise ContractViolationError(f'{ec}: must be dict')
        if ev.get('frame') is None and ev.get('output_frame') is None:
            raise ContractViolationError(f'{ec}: missing frame/output_frame')
        k = str(ev.get('kind') or '').strip().lower()
        if k not in ALLOWED_VISUAL_EVENT_KINDS:
            raise ContractViolationError(f'{ec}: invalid kind {k!r}; allowed={sorted(ALLOWED_VISUAL_EVENT_KINDS)}')
        require_nonempty_str(ev, 'reason', context=ec)
    return d


def validate_inserts_obs(res: Any, *, context: str = 'obs_inserts') -> dict:
    d = unwrap_json_object(res)
    decs = d.get('insert_decisions')
    if not isinstance(decs, list):
        raise ContractViolationError(f'{context}: insert_decisions must be a list')
    for i, it in enumerate(decs):
        ic = f'{context}.insert_decisions[{i}]'
        if not isinstance(it, dict):
            raise ContractViolationError(f'{ic}: must be dict')
        require_nonempty_str(it, 'event_id', context=ic)
        mode = str(it.get('mode') or '').strip().lower()
        if mode not in ('keep', 'replace', 'insert'):
            raise ContractViolationError(f'{ic}: invalid mode {mode!r}')
        require_explicit_bool(it, 'confirmed', context=ic)
        require_nonempty_str(it, 'reason', context=ic)
    return d


def validate_dialogue_picture_obs(res: Any, *, context: str = 'obs_dialogue_picture') -> dict:
    d = unwrap_json_object(res)
    require_int(d, 'frame', context=context)
    require_true_bool(d, 'picture_observed', context=context)
    require_nonempty_str(d, 'visual_evidence', context=context)
    return d


# ---------------------------------------------------------------------------
# Artifact 14: Stage 6 Join Review Observation (evidence/join-review/obs-*.json)
# ---------------------------------------------------------------------------

_OPENING_PACKAGING_ADMISSION_RE = re.compile(
    r'(?:intro\s+title\s+(?:card|slide)|title\s+(?:card|slide)\s+(?:smoothly|fades?|transitions?|appears?|remains?)|'
    r'片头标题卡|标题卡(?:淡出|切入|残留|过渡)|片头包装残留)',
    re.IGNORECASE,
)
_OPENING_PACKAGING_NEGATION_RE = re.compile(
    r'(?:no\s+(?:intro\s+)?title\s+(?:card|slide)|without\s+(?:any\s+)?title\s+(?:card|slide)|'
    r'zero\s+(?:intro\s+)?title\s+(?:card|slide)|无(?:片头)?标题卡|没有(?:片头)?标题卡)',
    re.IGNORECASE,
)


def opening_reason_admits_packaging(reason: str) -> bool:
    """Detect self-contradictory opening:0 reasons admitting an unremoved title card/packaging."""
    txt = str(reason or '').strip()
    if not txt or _OPENING_PACKAGING_NEGATION_RE.search(txt):
        return False
    return bool(_OPENING_PACKAGING_ADMISSION_RE.search(txt))


def validate_join_review_obs(res: Any, *, context: str = 'obs_join_review') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    require_explicit_bool(d, 'speech_release_intact', context=context)
    require_explicit_bool(d, 'next_onset_intact', context=context)
    require_explicit_bool(d, 'picture_continuity_checked', context=context)
    require_explicit_bool(d, 'subtitle_audio_correspondence', context=context)
    require_explicit_bool(d, 'residual_interpretation', context=context)
    if 'opening_packaging_absent' in d and d['opening_packaging_absent'] is not None:
        require_explicit_bool(d, 'opening_packaging_absent', context=context)
    vc = str(d.get('verified_content') or '').strip()
    if vc not in VERIFIED_CONTENT_KINDS:
        raise ContractViolationError(
            f'{context}: verified_content {vc!r} not in {sorted(VERIFIED_CONTENT_KINDS)}'
        )
    if 'issues' in d and not isinstance(d['issues'], list):
        raise ContractViolationError(f'{context}: issues must be a list')
    reason_s = require_nonempty_str(d, 'reason', context=context)
    issues_list = list(d.get('issues') or [])
    if str(d.get('item_id') or '').strip() == 'opening:0':
        if d.get('opening_packaging_absent') is False and not issues_list:
            raise ContractViolationError(
                f'{context}: opening_packaging_absent=False requires non-empty issues list'
            )
        if not issues_list and opening_reason_admits_packaging(reason_s):
            raise ContractViolationError(
                f'{context}: contradictory opening:0 observation — reason admits unremoved title card/packaging '
                f'while reporting empty issues: {reason_s!r}'
            )
    return d


def validate_local_join_obs(
    res: Any,
    *,
    boundary_frame: int | None = None,
    cut_range: list[int] | tuple[int, int] | None = None,
    context: str = 'obs_local_join',
) -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'audio_observed', context=context)
    jv = require_explicit_bool(d, 'junction_verified', context=context)
    require_explicit_bool(d, 'speech_release_intact', context=context)
    noi = require_explicit_bool(d, 'next_onset_intact', context=context)
    require_explicit_bool(d, 'picture_continuity_checked', context=context)
    require_explicit_bool(d, 'residual_interpretation', context=context)
    if 'issues' in d and not isinstance(d['issues'], list):
        raise ContractViolationError(f'{context}: issues must be a list')
    require_nonempty_str(d, 'reason', context=context)
    obs_cr = d.get('cut_range')
    if cut_range is not None and isinstance(obs_cr, list) and len(obs_cr) == 2:
        exp_cr = [int(cut_range[0]), int(cut_range[1])]
        got_cr = [int(obs_cr[0]), int(obs_cr[1])]
        if got_cr != exp_cr:
            raise ContractViolationError(
                f'{context}: stale local-join observation cut_range {got_cr} != expected {exp_cr}'
            )
    if jv and noi:
        onset = require_int(d, 'lecturer_onset_frame', context=context)
        if boundary_frame is not None and onset < boundary_frame:
            raise ContractViolationError(
                f'{context}: lecturer_onset_frame ({onset}) precedes extended cut boundary {boundary_frame}'
            )
        ranges = d.get('audible_speech_ranges')
        if not isinstance(ranges, list) or not any(
            isinstance(v, list) and len(v) == 2
            and isinstance(v[0], int) and isinstance(v[1], int)
            and v[0] <= onset < v[1]
            for v in ranges
        ):
            raise ContractViolationError(
                f'{context}: audible_speech_ranges must contain an interval covering lecturer_onset_frame={onset}'
            )
    return d


def local_join_obs_filename(new_a: int, new_b: int) -> str:
    """Canonical range-bound filename for a verified merged local-join observation."""
    return f'obs-local-join-f{int(new_a):06d}-{int(new_b):06d}.json'


def resolve_local_join_obs_path(run_dir: Path | str, new_a: int, new_b: int) -> Path:
    """Return the exact [new_a, new_b] local-join obs path, falling back to legacy f{new_b} only when non-conflicting."""
    sdir = Path(run_dir) / 'evidence' / 'short-review'
    canonical = sdir / local_join_obs_filename(new_a, new_b)
    if canonical.is_file():
        return canonical
    legacy = sdir / f'obs-local-join-f{int(new_b):06d}.json'
    if legacy.is_file():
        try:
            doc = json.loads(legacy.read_text(encoding='utf-8'))
            res = doc.get('result') if isinstance(doc, dict) and isinstance(doc.get('result'), dict) else doc
            obs_cr = (doc.get('cut_range') if isinstance(doc, dict) else None) or (
                res.get('cut_range') if isinstance(res, dict) else None
            )
            if isinstance(obs_cr, list) and len(obs_cr) == 2:
                if [int(obs_cr[0]), int(obs_cr[1])] == [int(new_a), int(new_b)]:
                    return legacy
                return canonical  # Legacy file explicitly belongs to a different left boundary!
            # Also reject legacy file if its recorded left_frames proves a different left edge
            lf = doc.get('left_frames') if isinstance(doc, dict) else None
            if isinstance(lf, list) and len(lf) == 2 and int(lf[1]) != int(new_a):
                return canonical
            return legacy
        except Exception:
            return canonical
    return canonical


def resolve_merged_local_joins(
    all_delete_spans: Sequence[Sequence[int]],
    speech_junction_entries: Sequence[tuple[Any, Sequence[int]]],
    local_delete_entries: Sequence[tuple[int, Sequence[int]]],
) -> list[dict[str, Any]]:
    """Single source of truth mirroring boundary_review.apply_reviews() merged-delete junction logic.

    Merges ALL delete spans (ordinary cuts + speech-junction cuts + all local_deletes) via
    course_plan.merge_ranges, then identifies every merged delete interval [new_a, new_b] that:
      1. contains at least one local_delete, AND
      2. overlaps at least one existing speech_junction whose delete_range != [new_a, new_b].

    Handles single-hop left/right extensions, multi-hop chained extensions (A+B+C),
    dual-sided extensions (A+C+B), bridge merges across two or more speech junctions (C1+A+C2),
    and indirect bridges through non-repeat cuts (A + fade + C).
    """
    from course_plan import merge_ranges, overlaps

    raw_spans: list[list[int]] = []
    for sp in all_delete_spans:
        if len(sp) == 2 and int(sp[1]) > int(sp[0]):
            raw_spans.append([int(sp[0]), int(sp[1])])
    norm_juncs: list[tuple[Any, list[int]]] = []
    for key, sp in speech_junction_entries:
        if len(sp) == 2 and int(sp[1]) > int(sp[0]):
            rng = [int(sp[0]), int(sp[1])]
            norm_juncs.append((key, rng))
            raw_spans.append(rng)
    norm_lds: list[tuple[int, list[int]]] = []
    for idx, sp in local_delete_entries:
        if len(sp) == 2 and int(sp[1]) > int(sp[0]):
            rng = [int(sp[0]), int(sp[1])]
            norm_lds.append((int(idx), rng))
            raw_spans.append(rng)
    if not norm_lds or not norm_juncs:
        return []

    merged = merge_ranges(raw_spans)
    groups: list[dict[str, Any]] = []
    for target in merged:
        ta, tb = int(target[0]), int(target[1])
        member_lds = [(i, r) for i, r in norm_lds if overlaps(ta, tb, r[0], r[1])]
        if not member_lds:
            continue
        affected_juncs = sorted(
            [(k, r) for k, r in norm_juncs if overlaps(ta, tb, r[0], r[1])],
            key=lambda x: (x[1][0], x[1][1]),
        )
        if not affected_juncs:
            continue
        if not any(r != [ta, tb] for _, r in affected_juncs):
            continue
        groups.append({
            'target_range': [ta, tb],
            'affected_junction_keys': [k for k, _ in affected_juncs],
            'affected_junction_ranges': [r for _, r in affected_juncs],
            'local_delete_indices': [i for i, _ in member_lds],
            'local_delete_ranges': [r for _, r in member_lds],
        })
    return groups


ALLOWED_DARK_ENTRY_CLASSIFICATIONS = frozenset({
    'natural_dark_scene',
    'normal_exposure_change',
    'unremoved_fade_or_black',
})


def validate_dark_entry_obs(res: Any, *, context: str = 'obs_dark_entry') -> dict:
    d = unwrap_json_object(res)
    require_true_bool(d, 'picture_observed', context=context)
    require_explicit_bool(d, 'audio_observed', context=context)
    require_explicit_bool(d, 'confirmed', context=context)
    cls = str(d.get('classification') or '').strip().lower()
    if cls not in ALLOWED_DARK_ENTRY_CLASSIFICATIONS:
        raise ContractViolationError(
            f'{context}: classification {cls!r} not in {sorted(ALLOWED_DARK_ENTRY_CLASSIFICATIONS)}'
        )
    require_nonempty_str(d, 'reason', context=context)
    return d


# ---------------------------------------------------------------------------
# Dispatch helper by artifact_key or validator_name
# ---------------------------------------------------------------------------

VALIDATORS_BY_NAME: Mapping[str, Callable[..., dict]] = MappingProxyType({
    'validate_intake_obs': validate_intake_obs,
    'validate_stage1_cut_obs': validate_stage1_cut_obs,
    'validate_stage1_shot_batch_obs': validate_stage1_shot_batch_obs,
    'validate_intro_obs': validate_intro_obs,
    'validate_mid_packaging_obs': validate_mid_packaging_obs,
    'validate_window_obs': validate_window_obs,
    'validate_conflict_obs': validate_conflict_obs,
    'validate_onset_obs': validate_onset_obs,
    'validate_interaction_obs': validate_interaction_obs,
    'validate_short_clip_obs': validate_short_clip_obs,
    'validate_local_join_obs': validate_local_join_obs,
    'validate_anchor_refine_obs': validate_anchor_refine_obs,
    'validate_residual_obs': validate_residual_obs,
    'validate_anchors_visual_obs': validate_anchors_visual_obs,
    'validate_inserts_obs': validate_inserts_obs,
    'validate_join_review_obs': validate_join_review_obs,
    'validate_dark_entry_obs': validate_dark_entry_obs,
})
