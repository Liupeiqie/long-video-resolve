#!/usr/bin/env python3
"""Shared evidence-integrity primitives for long-video-headless (Phase 1 safety foundation).

Enforces:
- Unified `VERIFIED_CONTENT_KINDS` constant across W3 short-clip review and W7 finish flash gates.
- Unified `AcousticEdge` explicit `(frame, found, status)` contract (never silently returning
  fallback frame integers when onset/release detection fails).
- Strict `decode_exact_frame_rgb()` (never synthesizing `(20, 20, 20)` gray placeholder frames).
- Three-way live-disk SHA256 verification (`obs == manifest == live_disk_sha`) across Stage 1/2/3/4/6
  including `opening:0`.
- Specific conclusion binding (`obs_claim`) and overlapping-window conflict rejection (fail-closed).
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any

import numpy as np
from PIL import Image

from course_plan import sha

_CACHE_LOCK = threading.Lock()
_SHA_CACHE: dict[tuple[str, int, int], str] = {}
_JSON_CACHE: dict[tuple[str, int, int], object] = {}
_REPLAY_MANIFEST_CACHE: dict[tuple[str, tuple[tuple[str, int, int], ...]], tuple[dict[str, dict], list[tuple[str, str, tuple[str, ...]]]]] = {}
_MAX_CACHE_ENTRIES = 8192
_VALID_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')


def is_valid_sha256_hex(value: object) -> bool:
    """Return True iff `value` is a 64-character lowercase hex SHA256 digest."""
    return isinstance(value, str) and bool(_VALID_SHA256_RE.fullmatch(value))


def resolve_packaging_expected_media(
    task: Mapping[str, Any],
    *,
    require_existing_for_fallback: bool = True,
) -> list[dict[str, str]]:
    """Build ordered, deduplicated `[{'path', 'sha256'}, ...]` for a packaging/followup task.

    Validates explicit hashes strictly (`^[0-9a-f]{64}$`), rejects conflicting explicit hashes
    for the same resolved path, rejects unhashed legacy `strip_path` when `strip_sha256s` is active,
    retains non-empty legacy `strip_path`/`strip_sha256` alongside empty `strip_paths=[]`/`strip_sha256s=[]`,
    and falls back to live disk SHA256 only when the corresponding explicit hash field is absent.
    """
    tid = str(task.get('task_id') or '')
    out: list[dict[str, str]] = []
    explicit_hashes: dict[str, str] = {}

    def _bind_explicit(resolved_p: str, digest: str) -> None:
        prev = explicit_hashes.get(resolved_p)
        if prev is not None and prev != digest:
            raise ValueError(
                f'Conflicting explicit SHA256 for {resolved_p} in task {tid}: {prev} != {digest}'
            )
        explicit_hashes[resolved_p] = digest

    def _fallback_sha(resolved_p: str, *, label: str) -> str:
        mp = Path(resolved_p)
        if mp.is_file():
            return sha(mp)
        if require_existing_for_fallback:
            raise ValueError(f'Missing {label} file on disk for task {tid}: {resolved_p}')
        return ''

    wav_raw = task.get('wav_path')
    wav_resolved: str | None = None
    if wav_raw and str(wav_raw).strip():
        wav_resolved = str(Path(str(wav_raw)).expanduser().resolve())
        has_wav_sh = ('wav_sha256' in task and task.get('wav_sha256') is not None)
        if has_wav_sh:
            w_sh = task.get('wav_sha256')
            if not is_valid_sha256_hex(w_sh):
                raise ValueError(f'Invalid wav_sha256 for task {tid}: {w_sh!r}')
            _bind_explicit(wav_resolved, str(w_sh))
            wav_sha = str(w_sh)
        else:
            wav_sha = _fallback_sha(wav_resolved, label='wav_path')
        out.append({'path': wav_resolved, 'sha256': wav_sha})

    has_sp_list = ('strip_paths' in task and task.get('strip_paths') is not None)
    has_sh_list = ('strip_sha256s' in task and task.get('strip_sha256s') is not None)
    sp_resolved: list[str] = []
    if has_sp_list:
        sp_raw = task.get('strip_paths')
        if not isinstance(sp_raw, list):
            raise ValueError(f'strip_paths must be a list for task {tid}: {type(sp_raw).__name__}')
        for idx_s, raw_sp in enumerate(sp_raw):
            if not isinstance(raw_sp, str) or not raw_sp.strip():
                raise ValueError(f'strip_paths[{idx_s}] must be a non-empty string for task {tid}: {raw_sp!r}')
            sp_resolved.append(str(Path(raw_sp).expanduser().resolve()))

    if has_sh_list:
        sh_raw = task.get('strip_sha256s')
        if not isinstance(sh_raw, list) or (has_sp_list and len(sh_raw) != len(sp_resolved)) or (not has_sp_list and len(sh_raw) > 0):
            raise ValueError(
                f'strip_sha256s length mismatch for task {tid}: '
                f'{len(sh_raw) if isinstance(sh_raw, list) else type(sh_raw).__name__} != {len(sp_resolved)}'
            )
        for idx_s, ssha in enumerate(sh_raw):
            if not is_valid_sha256_hex(ssha):
                raise ValueError(f'Invalid strip_sha256s[{idx_s}] for task {tid}: {ssha!r}')
        for sp_p, ssha in zip(sp_resolved, sh_raw):
            _bind_explicit(sp_p, str(ssha))

    legacy_raw = task.get('strip_path')
    has_legacy_p = bool(isinstance(legacy_raw, str) and legacy_raw.strip())
    legacy_resolved = str(Path(legacy_raw).expanduser().resolve()) if has_legacy_p else ''
    has_legacy_sh = ('strip_sha256' in task and task.get('strip_sha256') is not None)
    if has_legacy_sh:
        leg_sh = task.get('strip_sha256')
        if not is_valid_sha256_hex(leg_sh):
            raise ValueError(f'Invalid strip_sha256 for task {tid}: {leg_sh!r}')
        if has_legacy_p:
            _bind_explicit(legacy_resolved, str(leg_sh))

    all_strip_paths: list[str] = []
    seen_strips: set[str] = set()
    for sp_p in sp_resolved:
        if sp_p not in seen_strips:
            seen_strips.add(sp_p)
            all_strip_paths.append(sp_p)
    sp_set = set(all_strip_paths)

    if has_legacy_p and legacy_resolved not in sp_set:
        if has_sh_list and not has_legacy_sh:
            raise ValueError(
                f'Legacy strip_path {legacy_resolved} lacks strip_sha256 while strip_sha256s is active in task {tid}'
            )
        all_strip_paths.append(legacy_resolved)

    for sp_p in all_strip_paths:
        if sp_p == wav_resolved:
            continue
        if sp_p in explicit_hashes:
            sp_sha = explicit_hashes[sp_p]
        else:
            sp_sha = _fallback_sha(sp_p, label='strip_path')
        out.append({'path': sp_p, 'sha256': sp_sha})

    return out


def cached_sha(path: Path | str) -> str:
    """In-process SHA256 cache keyed on (resolved_path, mtime_ns, size)."""
    p = Path(path).expanduser().resolve()
    st = p.stat()
    key = (str(p), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        hit = _SHA_CACHE.get(key)
    if hit is not None:
        return hit
    digest = sha(p)
    with _CACHE_LOCK:
        if len(_SHA_CACHE) >= _MAX_CACHE_ENTRIES:
            _SHA_CACHE.clear()
        _SHA_CACHE[key] = digest
    return digest


def _cached_json(path: Path | str):
    """In-process read-only JSON parse cache keyed on (resolved_path, mtime_ns, size)."""
    p = Path(path).expanduser().resolve()
    st = p.stat()
    key = (str(p), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        if key in _JSON_CACHE:
            return _JSON_CACHE[key]
    doc = json.loads(p.read_text(encoding='utf-8'))
    with _CACHE_LOCK:
        if len(_JSON_CACHE) >= _MAX_CACHE_ENTRIES:
            _JSON_CACHE.clear()
        _JSON_CACHE[key] = doc
    return doc


PIPELINE_REMEDIATION_STATUS = 'remediated_v3_1'

# Single source of truth shared by W3 (short-clip retention), W7 (Stage 6 flash gate), and tests.
VERIFIED_CONTENT_KINDS = frozenset({
    'speech',
    'laughter',
    'applause',
    'gesture',
    'display',
    'ritual_action',
    'event',
})

# Proof kinds that assert content, semantic, picture, boundary, onset, cut, or anchor conclusions
# and MUST bind a concrete verified observation claim (`obs_claim` / `obs_claims`).
OBSERVATION_REQUIRED_PROOF_KINDS = frozenset({
    'raw_audio_analysis',
    'continuous_picture_review',
    'semantic_review',
    'subtitle_audio_alignment',
    'role_match_review',
    'machine_audio_review',
    'subtitle_gap_review',
    'intro_boundary_review',
    'source_fade_review',
    'local_boundary_review',
    'short_picture_keep_review',
    'anchor_boundary_review',
    'dialogue_mode_review',
    'insert_disposition_review',
    'edit_finish_review',
    'natural_light_review',
})

# Pure DSP index proofs that do NOT assert content/semantic/picture clearance.
DSP_ONLY_PROOF_KINDS = frozenset({
    'same_course_voice_scores',
})

ALLOWED_CONCLUSION_KINDS = frozenset({
    'cut_decision',
    'segment_role',
    'cut_boundary',
    'onset_measurement',
    'short_clip_verdict',
    'packaging_verdict',
    'residual_verdict',
    'anchor_verdict',
    'insert_verdict',
    'dialogue_transition',
    'laughter_event',
    'join_verdict',
    'dark_entry_verdict',
    'postroll_measurement',
    'overhang_alignment',
    'gap_verdict',
})

ALLOWED_COORDINATE_AXES = frozenset({'01_source', '02_output'})


class FrameDecodeError(RuntimeError):
    """Raised when exact source frame decoding fails (placeholder gray images are forbidden)."""

    def __init__(self, video_path: str, src_frame: int, expected_bytes: int, actual_bytes: int, detail: str = ''):
        self.video_path = str(video_path)
        self.src_frame = int(src_frame)
        self.expected_bytes = int(expected_bytes)
        self.actual_bytes = int(actual_bytes)
        self.detail = detail
        msg = (
            f'Exact frame decode failed for frame={src_frame} of {video_path}: '
            f'got {actual_bytes}/{expected_bytes} bytes'
            + (f' ({detail})' if detail else '')
        )
        super().__init__(msg)


class ObservationIntegrityError(ValueError):
    """Raised on missing/tampered media hashes, unbound conclusions, or conflicting observations."""


@dataclass(frozen=True)
class AcousticEdge:
    """Explicit acoustic boundary detection result; never confuses `not_found` with a valid frame."""

    frame: int | None
    found: bool
    status: str  # 'found' | 'not_found' | 'weak_edge' | 'voiceprint_ambiguous'
    peak_db: float | None = None
    floor_db: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _norm_path(p: Path | str) -> str:
    return str(Path(p).expanduser().resolve())


def lookup_replay_expected_entry(run_dir: Path | str | None, obs_path: Path | str | None) -> dict | None:
    """Look up the latest regenerated replay-expected manifest entry for `obs_path` if `evidence/replay-expected` exists."""
    if not run_dir or not obs_path:
        return None
    exp_dir = Path(run_dir).expanduser().resolve() / 'evidence' / 'replay-expected'
    if not exp_dir.is_dir():
        return None
    import fnmatch
    target_norm = _norm_path(obs_path)
    target_p = Path(target_norm)
    mf_stats: list[tuple[int, str, int, Path]] = []
    for mf in exp_dir.glob('*.json'):
        try:
            st = mf.stat()
        except OSError:
            continue
        mf_stats.append((st.st_mtime_ns, mf.name, st.st_size, mf))
    mf_stats.sort(key=lambda item: (item[0], item[1]))
    dir_sig = (str(exp_dir), tuple((name, mtime_ns, size) for mtime_ns, name, size, _ in mf_stats))
    with _CACHE_LOCK:
        cached_idx = _REPLAY_MANIFEST_CACHE.get(dir_sig)
    if cached_idx is None:
        entries_by_obs: dict[str, dict] = {}
        scan_globs: list[tuple[str, str, tuple[str, ...]]] = []
        for _mtime_ns, _name, _size, mf in mf_stats:
            doc = _cached_json(mf)
            if not isinstance(doc, dict):
                continue
            for ent in doc.get('entries') or []:
                if isinstance(ent, dict) and ent.get('obs_path'):
                    entries_by_obs[_norm_path(ent['obs_path'])] = ent
            for sg in doc.get('scan_globs') or []:
                if not isinstance(sg, dict) or not sg.get('dir') or not sg.get('glob'):
                    continue
                excl = tuple(str(ex) for ex in (sg.get('exclude_globs') or []))
                scan_globs.append((_norm_path(sg['dir']), str(sg['glob']), excl))
        cached_idx = (entries_by_obs, scan_globs)
        with _CACHE_LOCK:
            if len(_REPLAY_MANIFEST_CACHE) >= 256:
                _REPLAY_MANIFEST_CACHE.clear()
            _REPLAY_MANIFEST_CACHE[dir_sig] = cached_idx
    entries_by_obs, scan_globs = cached_idx
    matched_entry = entries_by_obs.get(target_norm)
    if matched_entry is not None:
        return matched_entry
    target_parent = _norm_path(target_p.parent)
    target_name = target_p.name
    covered_by_scan = any(
        target_parent == sg_dir
        and fnmatch.fnmatch(target_name, sg_glob)
        and not any(fnmatch.fnmatch(target_name, ex) for ex in excl)
        for sg_dir, sg_glob, excl in scan_globs
    )
    if covered_by_scan:
        raise ObservationIntegrityError(
            f'Orphan observation {target_norm} is not present in regenerated replay-expected manifests under {exp_dir}'
        )
    return None


def verify_observation_media(
    obs_doc: dict,
    expected_media: list[dict] | dict[str, str] | None = None,
    *,
    context: str = '',
    require_all_expected: bool = True,
    strict_exact_set: bool = False,
    obs_path: Path | str | None = None,
    run_dir: Path | str | None = None,
) -> list[dict]:
    """Enforce mandatory non-empty `media_files` and honest two-way vs three-way SHA256 verification."""
    prefix = f'{context}: ' if context else ''
    if not isinstance(obs_doc, dict):
        raise ObservationIntegrityError(f'{prefix}observation document must be a JSON object')

    # A caller holding the current stage's native plan already has the
    # authoritative media binding. Replay indexes may describe an older round.
    if expected_media is None and obs_path is not None and run_dir is not None:
        replay_ent = lookup_replay_expected_entry(run_dir, obs_path)
        if replay_ent is not None:
            expected_media = replay_ent.get('expected_media') or []
            require_all_expected = True
            strict_exact_set = True

    raw_media = obs_doc.get('media_files')
    if not isinstance(raw_media, list) or not raw_media:
        raise ObservationIntegrityError(f'{prefix}missing or empty mandatory media_files in observation')

    obs_by_norm: dict[str, str] = {}
    obs_order: list[tuple[str, str]] = []
    for idx, entry in enumerate(raw_media):
        if not isinstance(entry, dict):
            raise ObservationIntegrityError(f'{prefix}media_files[{idx}] is not an object')
        p_raw = entry.get('path')
        h_raw = entry.get('sha256')
        if not isinstance(p_raw, str) or not p_raw.strip():
            raise ObservationIntegrityError(f'{prefix}media_files[{idx}] missing path')
        if not isinstance(h_raw, str) or not h_raw.strip():
            raise ObservationIntegrityError(f'{prefix}media_files[{idx}] missing sha256')
        np_str = _norm_path(p_raw)
        obs_by_norm[np_str] = h_raw.strip()
        obs_order.append((np_str, h_raw.strip()))

    expected_pairs: list[tuple[str, str]] = []
    if isinstance(expected_media, dict):
        for p_k, h_v in expected_media.items():
            expected_pairs.append((_norm_path(p_k), str(h_v or '').strip()))
    elif isinstance(expected_media, list):
        for entry in expected_media:
            if isinstance(entry, dict) and entry.get('path'):
                expected_pairs.append((_norm_path(entry['path']), str(entry.get('sha256') or '').strip()))

    if strict_exact_set and not expected_pairs:
        raise ObservationIntegrityError(f'{prefix}strict_exact_set requires a non-empty expected_media manifest')

    verified: list[dict] = []
    seen_paths: set[str] = set()

    if expected_pairs:
        for exp_path, manifest_sha in expected_pairs:
            if not manifest_sha:
                raise ObservationIntegrityError(f'{prefix}expected manifest sha256 empty for {exp_path}')
            if exp_path not in obs_by_norm:
                if require_all_expected:
                    raise ObservationIntegrityError(f'{prefix}observation media_files missing expected media {exp_path}')
                continue
            obs_sha = obs_by_norm[exp_path]
            if obs_sha != manifest_sha:
                raise ObservationIntegrityError(
                    f'{prefix}media SHA256 mismatch (obs vs manifest) for {exp_path}: '
                    f'obs={obs_sha[:12]} manifest={manifest_sha[:12]}'
                )
            fp = Path(exp_path)
            if not fp.is_file():
                raise ObservationIntegrityError(f'{prefix}referenced media file missing on disk: {exp_path}')
            disk_sha = cached_sha(fp)
            if disk_sha != manifest_sha or disk_sha != obs_sha:
                raise ObservationIntegrityError(
                    f'{prefix}live disk SHA256 mismatch for {exp_path}: '
                    f'disk={disk_sha[:12]} obs={obs_sha[:12]} manifest={manifest_sha[:12]}'
                )
            verified.append({'path': exp_path, 'sha256': disk_sha, 'verified_three_way': True})
            seen_paths.add(exp_path)

    # Verify remaining files declared in obs['media_files']: reject under strict_exact_set, otherwise mark verified_three_way=False!
    for np_str, obs_sha in obs_order:
        if np_str in seen_paths:
            continue
        if strict_exact_set:
            raise ObservationIntegrityError(
                f'{prefix}unexpected unmanifested media in observation (strict_exact_set=True): {np_str}'
            )
        fp = Path(np_str)
        if not fp.is_file():
            raise ObservationIntegrityError(f'{prefix}declared observation media missing on disk: {np_str}')
        disk_sha = cached_sha(fp)
        if disk_sha != obs_sha:
            raise ObservationIntegrityError(
                f'{prefix}live disk SHA256 mismatch for declared observation media {np_str}: '
                f'disk={disk_sha[:12]} obs={obs_sha[:12]}'
            )
        verified.append({'path': np_str, 'sha256': disk_sha, 'verified_three_way': False})
        seen_paths.add(np_str)

    if not verified:
        raise ObservationIntegrityError(f'{prefix}no media files verified')
    return verified


def build_obs_claim(
    *,
    conclusion_kind: str,
    subject_id: str,
    interval: list[int] | tuple[int, int],
    coordinate_axis: str,
    version_binding: dict,
    obs_path: Path | str,
    matched_record: dict,
) -> dict:
    """Build a structured, tamper-evident observation claim binding a proof to a specific conclusion."""
    if conclusion_kind not in ALLOWED_CONCLUSION_KINDS:
        raise ObservationIntegrityError(f'Unknown conclusion_kind: {conclusion_kind!r}')
    if not isinstance(subject_id, str) or not subject_id.strip():
        raise ObservationIntegrityError(f'Empty subject_id for conclusion_kind={conclusion_kind}')
    if not isinstance(interval, (list, tuple)) or len(interval) != 2:
        raise ObservationIntegrityError(f'Invalid interval {interval!r} for {subject_id}')
    a, b = interval[0], interval[1]
    if type(a) is not int or type(b) is not int or a < 0 or b < a:
        raise ObservationIntegrityError(f'Invalid integer interval [{a!r}, {b!r}] for {subject_id}')
    if coordinate_axis not in ALLOWED_COORDINATE_AXES:
        raise ObservationIntegrityError(f'Invalid coordinate_axis {coordinate_axis!r} for {subject_id}')
    if not isinstance(version_binding, dict) or not any(str(v or '').strip() for v in version_binding.values()):
        raise ObservationIntegrityError(f'Empty version_binding for {subject_id}')
    if not isinstance(matched_record, dict) or not matched_record:
        raise ObservationIntegrityError(f'Empty matched_record for {subject_id} ({conclusion_kind})')
    p = Path(obs_path).expanduser().resolve()
    if not p.is_file():
        raise ObservationIntegrityError(f'Observation file missing for {subject_id}: {p}')
    return {
        'conclusion_kind': conclusion_kind,
        'subject_id': subject_id.strip(),
        'interval': [a, b],
        'coordinate_axis': coordinate_axis,
        'version_binding': {str(k): v for k, v in version_binding.items() if v is not None},
        'obs_path': str(p),
        'obs_sha256': cached_sha(p),
        'matched_record': matched_record,
    }


def _extract_obs_declared_span(obs_doc: dict, axis: str) -> tuple[int, int] | None:
    res = obs_doc.get('result') if isinstance(obs_doc.get('result'), dict) else obs_doc
    if not isinstance(res, dict):
        return None
    if axis == '01_source':
        for src_obj in (res, obs_doc):
            for key in ('window_frames', 'source_frames', 'scope', 'cut_range'):
                val = src_obj.get(key)
                if isinstance(val, list) and len(val) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in val):
                    return (int(val[0]), int(val[1]))
        for mf in (obs_doc.get('media_files') or []):
            mp_s = str(mf.get('path') or '') if isinstance(mf, dict) else ''
            m_win = re.search(r'w\d+_(\d+)_(\d+)\.(?:wav|png)$', mp_s)
            if m_win:
                return (int(m_win.group(1)), int(m_win.group(2)))
    elif axis in ('02_output', '02_timeline'):
        for src_obj in (res, obs_doc):
            for key in ('timeline_frames', 'output_range'):
                val = src_obj.get(key)
                if isinstance(val, list) and len(val) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in val):
                    return (int(val[0]), int(val[1]))
    return None


def validate_obs_claim(
    claim: dict,
    *,
    expected_axis: str | None = None,
    expected_version: dict | None = None,
    context: str = '',
    require_full_coverage: bool = True,
) -> dict:
    """Validate a single structured `obs_claim` including live disk SHA256 of the observation JSON."""
    prefix = f'{context}: ' if context else ''
    if not isinstance(claim, dict):
        raise ObservationIntegrityError(f'{prefix}obs_claim must be a dict')
    ck = claim.get('conclusion_kind')
    if ck not in ALLOWED_CONCLUSION_KINDS:
        raise ObservationIntegrityError(f'{prefix}invalid obs_claim.conclusion_kind: {ck!r}')
    sid = claim.get('subject_id')
    if not isinstance(sid, str) or not sid.strip():
        raise ObservationIntegrityError(f'{prefix}obs_claim missing subject_id')
    iv = claim.get('interval')
    if not isinstance(iv, list) or len(iv) != 2 or type(iv[0]) is not int or type(iv[1]) is not int or iv[0] < 0 or iv[1] < iv[0]:
        raise ObservationIntegrityError(f'{prefix}invalid obs_claim.interval: {iv!r}')
    axis = claim.get('coordinate_axis')
    if axis not in ALLOWED_COORDINATE_AXES:
        raise ObservationIntegrityError(f'{prefix}invalid obs_claim.coordinate_axis: {axis!r}')
    if expected_axis and axis != expected_axis:
        raise ObservationIntegrityError(f'{prefix}obs_claim coordinate_axis {axis!r} != expected {expected_axis!r}')
    vb = claim.get('version_binding')
    if not isinstance(vb, dict) or not vb:
        raise ObservationIntegrityError(f'{prefix}obs_claim missing version_binding')
    if expected_version:
        for k, v in expected_version.items():
            if v is not None and vb.get(k) != v:
                raise ObservationIntegrityError(
                    f'{prefix}obs_claim version_binding[{k!r}] mismatch: {vb.get(k)!r} != {v!r}'
                )
    mr = claim.get('matched_record')
    if not isinstance(mr, dict) or not mr:
        raise ObservationIntegrityError(f'{prefix}obs_claim missing concrete matched_record')
    op = claim.get('obs_path')
    oh = claim.get('obs_sha256')
    if not isinstance(op, str) or not op.strip() or not isinstance(oh, str) or not oh.strip():
        raise ObservationIntegrityError(f'{prefix}obs_claim missing obs_path/obs_sha256')
    p = Path(op).expanduser().resolve()
    if not p.is_file():
        raise ObservationIntegrityError(f'{prefix}obs_claim obs_path missing on disk: {p}')
    live_h = cached_sha(p)
    if live_h != oh:
        raise ObservationIntegrityError(
            f'{prefix}obs_claim obs_sha256 mismatch on disk for {p}: disk={live_h[:12]} claim={oh[:12]}'
        )
    # Substantive verification: read the referenced observation JSON and reject contradictions
    # or blatant interval/candidate mismatches ("real file proving a conclusion not in that file").
    try:
        obs_doc = _cached_json(p)
    except Exception as exc:
        raise ObservationIntegrityError(f'{prefix}obs_claim unreadable JSON {p}: {exc}') from exc
    if isinstance(obs_doc, dict):
        res = obs_doc.get('result') if isinstance(obs_doc.get('result'), dict) else obs_doc
        if isinstance(res, dict):
            # 1. Explicit audio/residual contradiction guards
            if claim['conclusion_kind'] in ('cut_decision', 'boundary_onset', 'residual_verdict', 'local_delete', 'local_keep'):
                if res.get('audio_observed') is False:
                    raise ObservationIntegrityError(
                        f'{prefix}obs_claim cites {p.name} with audio_observed=false for {claim["conclusion_kind"]}'
                    )
            if claim['conclusion_kind'] == 'residual_verdict':
                if res.get('boundary_clear') is False:
                    raise ObservationIntegrityError(
                        f'{prefix}obs_claim cites {p.name} with boundary_clear=false for residual_verdict'
                    )
                res_cid = res.get('candidate_id') or obs_doc.get('candidate_id')
                mr_cid = mr.get('candidate_id')
                if res_cid and mr_cid and str(res_cid) != str(mr_cid):
                    raise ObservationIntegrityError(
                        f'{prefix}obs_claim candidate_id mismatch: claim={mr_cid!r} != {p.name} ({res_cid!r})'
                    )
                if mr.get('decision') == 'keep' and (res.get('residual_interpretation') is True or res.get('decision') not in (None, 'keep')):
                    raise ObservationIntegrityError(
                        f'{prefix}obs_claim claims clean keep but {p.name} flagged residual={res.get("residual_interpretation")!r} decision={res.get("decision")!r}'
                    )
            # 2. Interval coverage check when observation explicitly declares a frame span
            obs_span = _extract_obs_declared_span(obs_doc, axis)
            if obs_span is not None and obs_span[1] > obs_span[0]:
                # Allow 150-frame (~3s @ 50fps) boundary-snapping / join-padding tolerance.
                tol = 150
                overlaps_iv = (obs_span[1] + tol >= iv[0]) and (obs_span[0] - tol <= iv[1])
                covers_full = (obs_span[0] - tol <= iv[0]) and (obs_span[1] + tol >= iv[1])
                if not overlaps_iv or (require_full_coverage and not covers_full):
                    raise ObservationIntegrityError(
                        f'{prefix}obs_claim interval {iv} ({axis}) outside observation {p.name} span {list(obs_span)}'
                    )
    return claim


def validate_obs_claims_group(
    claims: list[dict],
    *,
    expected_version: dict | None = None,
    expected_axis: str | None = None,
    context: str = '',
) -> list[dict]:
    """Validate one or more obs_claims; for multi-window claims, require every observation to overlap
    and their union to cover the claimed interval."""
    single = len(claims) == 1
    validated = [
        validate_obs_claim(
            c,
            expected_version=expected_version,
            expected_axis=expected_axis,
            context=context,
            require_full_coverage=single,
        )
        for c in claims
    ]
    if len(validated) > 1:
        tol = 150
        by_iv: dict[tuple[str, int, int], list[tuple[int, int]]] = {}
        for c in validated:
            axis = str(c['coordinate_axis'])
            iv = c['interval']
            obs_doc = _cached_json(Path(c['obs_path']))
            sp = _extract_obs_declared_span(obs_doc, axis) if isinstance(obs_doc, dict) else None
            if sp is not None and sp[1] > sp[0]:
                by_iv.setdefault((axis, int(iv[0]), int(iv[1])), []).append(sp)
        for (axis, iv_a, iv_b), spans in by_iv.items():
            spans_sorted = sorted(spans)
            merged: list[list[int]] = []
            for sa, sb in spans_sorted:
                if merged and sa <= merged[-1][1] + tol:
                    merged[-1][1] = max(merged[-1][1], sb)
                else:
                    merged.append([sa, sb])
            covered = any(ma - tol <= iv_a and mb + tol >= iv_b for ma, mb in merged)
            if not covered:
                prefix = f'{context}: ' if context else ''
                raise ObservationIntegrityError(
                    f'{prefix}multi-window obs_claims union {merged} ({axis}) does not cover claimed interval [{iv_a}, {iv_b}]'
                )
    return validated


def detect_segment_conflicts(
    raw_segments: list[dict],
    *,
    fps: float,
    min_overlap_s: float = 0.25,
) -> list[dict]:
    """Detect substantive disagreements across overlapping observation windows (never union over conflicts)."""
    min_ov = max(5, int(round(min_overlap_s * fps)))
    conflicts: list[dict] = []
    seen_keys: set[tuple] = set()
    n = len(raw_segments)
    for i in range(n):
        s1 = raw_segments[i]
        a1 = int(s1.get('raw_start', s1['start']))
        b1 = int(s1.get('raw_end', s1['end']))
        w1 = s1.get('window_id')
        for j in range(i + 1, n):
            s2 = raw_segments[j]
            w2 = s2.get('window_id')
            if w1 == w2:
                continue
            a2 = int(s2.get('raw_start', s2['start']))
            b2 = int(s2.get('raw_end', s2['end']))
            ov_a, ov_b = max(a1, a2), min(b1, b2)
            if ov_b - ov_a < min_ov:
                continue
            # Conflict when two overlapping windows disagree on repeat_interpretation or interpreter vs substantive role.
            rep1 = bool(s1.get('repeat_interpretation'))
            rep2 = bool(s2.get('repeat_interpretation'))
            ov1 = bool(s1.get('overlaps_with_retained'))
            ov2 = bool(s2.get('overlaps_with_retained'))
            spk1 = str(s1.get('speaker') or '')
            spk2 = str(s2.get('speaker') or '')
            ct1 = str(s1.get('content_type') or '')
            ct2 = str(s2.get('content_type') or '')
            # Ignore pure silence/other padding vs speech boundary jitter
            if ct1 in ('silence', 'silence_gap') or ct2 in ('silence', 'silence_gap'):
                continue
            is_conflict = False
            reason = ''
            if rep1 != rep2:
                is_conflict = True
                reason = f'repeat_interpretation disagreement ({w1}={rep1} vs {w2}={rep2})'
            elif ov1 != ov2:
                is_conflict = True
                reason = f'overlaps_with_retained disagreement ({w1}={ov1} vs {w2}={ov2})'
            elif ('interpreter' in (spk1, spk2)) and spk1 != spk2 and ('none' not in (spk1, spk2)) and ('other' not in (spk1, spk2)):
                is_conflict = True
                reason = f'speaker role disagreement ({w1}={spk1} vs {w2}={spk2})'
            if is_conflict:
                key = (ov_a, ov_b, tuple(sorted((str(w1), str(w2)))))
                if key not in seen_keys:
                    seen_keys.add(key)
                    conflicts.append({
                        'kind': 'observation_conflict',
                        'source_frames': [ov_a, ov_b],
                        'windows': [w1, w2],
                        'reason': reason,
                        'claims': [
                            {'window_id': w1, 'speaker': spk1, 'content_type': ct1, 'repeat_interpretation': rep1, 'obs_path': s1.get('obs_path')},
                            {'window_id': w2, 'speaker': spk2, 'content_type': ct2, 'repeat_interpretation': rep2, 'obs_path': s2.get('obs_path')},
                        ],
                    })
    return conflicts


def decode_exact_frame_rgb(
    video_path: Path | str,
    src_frame: int,
    fps: float,
    width: int = 240,
    height: int = 135,
    *,
    force_hw: bool | None = None,
    timeout: int = 45,
) -> Image.Image:
    """Decode one exact source frame to RGB PIL Image; NEVER returns a placeholder gray frame."""
    if src_frame < 0:
        raise FrameDecodeError(str(video_path), src_frame, width * height * 3, 0, 'negative frame index')
    vp = Path(video_path)
    if not vp.is_file():
        raise FrameDecodeError(str(video_path), src_frame, width * height * 3, 0, 'video file does not exist')
    # Midpoint seek (frame - 0.5) / fps lands cleanly on src_frame on indexed CFR MP4/MOV
    # for both start_pts == 0 and non-zero start_pts.
    ts = max(0.0, (src_frame - 0.5) / fps)
    expected = width * height * 3
    vf = (
        f'scale={width}:{height}:force_original_aspect_ratio=decrease,'
        f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,format=rgb24'
    )
    use_hw = (
        force_hw
        if force_hw is not None
        else (sys.platform == 'darwin' and os.environ.get('LV_DISABLE_HW_DECODE') != '1' and src_frame >= 500)
    )

    ffbin = _ffmpeg_bin()
    run_env = _ffmpeg_run_env(ffbin)
    last_err = ''
    if use_hw:
        try:
            proc = subprocess.run(
                [
                    ffbin, '-v', 'error', '-nostdin', '-filter_threads', '1', '-threads', '1', '-hwaccel', 'videotoolbox',
                    '-ss', f'{ts:.6f}', '-i', str(vp),
                    '-an', '-sn', '-frames:v', '1', '-vf', vf, '-f', 'rawvideo', '-',
                ],
                capture_output=True, check=True, timeout=timeout, env=run_env,
            )
            if len(proc.stdout) >= expected:
                return Image.frombytes('RGB', (width, height), proc.stdout[:expected])
            last_err = f'videotoolbox returned {len(proc.stdout)}/{expected} bytes'
        except (subprocess.SubprocessError, OSError) as exc:
            last_err = f'videotoolbox error: {exc}'
            if force_hw is True:
                raise FrameDecodeError(str(vp), src_frame, expected, 0, last_err) from exc

    # Single-thread CPU decode (either primary or fallback after hardware decode failure)
    try:
        proc = subprocess.run(
            [
                ffbin, '-v', 'error', '-nostdin', '-filter_threads', '1', '-threads', '1',
                '-ss', f'{ts:.6f}', '-i', str(vp),
                '-an', '-sn', '-frames:v', '1', '-vf', vf, '-f', 'rawvideo', '-',
            ],
            capture_output=True, check=True, timeout=timeout, env=run_env,
        )
        raw = proc.stdout
    except (subprocess.SubprocessError, OSError) as exc:
        stderr_tail = ''
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            stderr_tail = exc.stderr.decode(errors='replace').strip()[-200:]
        detail = f'{last_err}; cpu error: {stderr_tail or exc}' if last_err else f'cpu error: {stderr_tail or exc}'
        raise FrameDecodeError(str(vp), src_frame, expected, 0, detail) from exc

    if len(raw) < expected:
        detail = f'{last_err}; cpu short read' if last_err else 'cpu short read'
        raise FrameDecodeError(str(vp), src_frame, expected, len(raw), detail)
    return Image.frombytes('RGB', (width, height), raw[:expected])


def _ffmpeg_bin() -> str:
    env_bin = os.environ.get('LV_FFMPEG_BIN', '').strip()
    if env_bin:
        return env_bin
    try:
        from ffmpeg_env import ffmpeg_bin
        return ffmpeg_bin()
    except ImportError:
        return 'ffmpeg'


def _ffmpeg_run_env(bin_path: str | Path | None = None) -> dict[str, str] | None:
    try:
        from ffmpeg_env import ffmpeg_subprocess_env
        return ffmpeg_subprocess_env(bin_path=bin_path)
    except ImportError:
        return None


def _should_use_hw_decode(src_frame: int, force_hw: bool | None) -> bool:
    if sys.platform != 'darwin':
        return False
    if force_hw is not None:
        return bool(force_hw)
    return os.environ.get('LV_DISABLE_HW_DECODE') != '1' and src_frame >= 500


def _decode_chunk_to_bytes(
    vp: Path,
    chunk_frames: list[int],
    fps: float,
    width: int,
    height: int,
    *,
    use_hw: bool,
    force_hw: bool | None,
    timeout: int,
) -> dict[int, bytes]:
    """Decode a deduplicated sorted chunk of source frames using identical per-input seek & filter chain."""
    from tempfile import TemporaryDirectory

    expected = width * height * 3
    if len(chunk_frames) == 1:
        f0 = chunk_frames[0]
        im = decode_exact_frame_rgb(vp, f0, fps, width=width, height=height, force_hw=force_hw, timeout=timeout)
        raw0 = im.tobytes()
        if len(raw0) < expected:
            raise FrameDecodeError(str(vp), f0, expected, len(raw0), 'short single-frame read')
        return {f0: raw0[:expected]}

    vf = (
        f'scale={width}:{height}:force_original_aspect_ratio=decrease,'
        f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,format=rgb24'
    )

    ffbin = _ffmpeg_bin()

    def _run_multi(hw_mode: bool) -> tuple[dict[int, bytes], list[tuple[int, int, str]]]:
        decoded: dict[int, bytes] = {}
        failures: list[tuple[int, int, str]] = []
        with TemporaryDirectory() as td:
            td_p = Path(td)
            cmd = [ffbin, '-v', 'error', '-nostdin', '-filter_threads', '1', '-y']
            out_paths: list[tuple[int, Path]] = []
            for idx, f in enumerate(chunk_frames):
                ts = max(0.0, (f - 0.5) / fps)
                if hw_mode:
                    cmd += ['-threads', '1', '-hwaccel', 'videotoolbox', '-ss', f'{ts:.6f}', '-i', str(vp)]
                else:
                    cmd += ['-threads', '1', '-ss', f'{ts:.6f}', '-i', str(vp)]
                out_paths.append((f, td_p / f'f_{idx:03d}.rgb'))
            for idx, (_f, op) in enumerate(out_paths):
                cmd += ['-map', f'{idx}:v:0', '-an', '-sn', '-frames:v', '1', '-vf', vf, '-f', 'rawvideo', str(op)]
            proc = subprocess.run(cmd, capture_output=True, check=True, timeout=timeout, env=_ffmpeg_run_env(ffbin))
            _ = proc
            for f, op in out_paths:
                raw = op.read_bytes() if op.is_file() else b''
                if len(raw) >= expected:
                    decoded[f] = raw[:expected]
                else:
                    mode_lbl = 'videotoolbox' if hw_mode else 'cpu'
                    failures.append((f, len(raw), f'{mode_lbl} short read ({len(raw)}/{expected} bytes)'))
        return decoded, failures

    last_err = ''
    remaining = list(chunk_frames)
    result: dict[int, bytes] = {}

    if use_hw:
        try:
            hw_dec, hw_fails = _run_multi(True)
            result.update(hw_dec)
            if not hw_fails:
                return result
            _f_bad, _got_bad, msg_bad = hw_fails[0]
            last_err = msg_bad
            remaining = [f for f, _, _ in hw_fails]
        except (subprocess.SubprocessError, OSError) as exc:
            last_err = f'videotoolbox error: {exc}'
            if force_hw is True:
                raise FrameDecodeError(str(vp), remaining[0], expected, 0, last_err) from exc

    # CPU decode (primary when use_hw is False, or exact fallback for remaining frames after HW failure)
    if remaining:
        try:
            if len(remaining) == 1:
                f0 = remaining[0]
                im0 = decode_exact_frame_rgb(vp, f0, fps, width=width, height=height, force_hw=False, timeout=timeout)
                result[f0] = im0.tobytes()[:expected]
            else:
                # Re-bind chunk_frames locally via helper for remaining CPU frames
                with TemporaryDirectory() as td:
                    td_p = Path(td)
                    cmd = [ffbin, '-v', 'error', '-nostdin', '-filter_threads', '1', '-y']
                    out_paths = []
                    for idx, f in enumerate(remaining):
                        ts = max(0.0, (f - 0.5) / fps)
                        cmd += ['-threads', '1', '-ss', f'{ts:.6f}', '-i', str(vp)]
                        out_paths.append((f, td_p / f'cpu_{idx:03d}.rgb'))
                    for idx, (_f, op) in enumerate(out_paths):
                        cmd += ['-map', f'{idx}:v:0', '-an', '-sn', '-frames:v', '1', '-vf', vf, '-f', 'rawvideo', str(op)]
                    subprocess.run(cmd, capture_output=True, check=True, timeout=timeout, env=_ffmpeg_run_env(ffbin))
                    for f, op in out_paths:
                        raw = op.read_bytes() if op.is_file() else b''
                        if len(raw) < expected:
                            detail = f'{last_err}; cpu short read' if last_err else 'cpu short read'
                            raise FrameDecodeError(str(vp), f, expected, len(raw), detail)
                        result[f] = raw[:expected]
        except FrameDecodeError:
            raise
        except (subprocess.SubprocessError, OSError) as exc:
            stderr_tail = ''
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
                stderr_tail = exc.stderr.decode(errors='replace').strip()[-200:]
            detail = f'{last_err}; cpu error: {stderr_tail or exc}' if last_err else f'cpu error: {stderr_tail or exc}'
            raise FrameDecodeError(str(vp), remaining[0], expected, 0, detail) from exc

    return result


_RESOLUTION_CACHE = {}


def _probe_video_resolution(vp: Path) -> tuple[int, int] | None:
    try:
        st = vp.stat()
        key = (str(vp.resolve()), st.st_size, st.st_mtime_ns)
        if key not in _RESOLUTION_CACHE:
            from ffmpeg_env import ffprobe_bin
            fpbin = ffprobe_bin()
            proc = subprocess.run([fpbin, '-v', 'error', '-select_streams', 'v:0',
                                   '-show_entries', 'stream=width,height', '-of', 'json', str(vp)],
                                  capture_output=True, check=True, timeout=15, env=_ffmpeg_run_env(fpbin))
            stream = json.loads(proc.stdout)['streams'][0]
            value = (int(stream['width']), int(stream['height']))
            if min(value) <= 0:
                return None
            _RESOLUTION_CACHE[key] = value
        return _RESOLUTION_CACHE[key]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        return None


def _positive_batch_setting(explicit, env, default):
    value = explicit if explicit is not None else os.environ.get(env, '').strip() or default
    if isinstance(value, bool) or not re.fullmatch(r'[0-9]+', str(value)) or int(value) <= 0:
        raise ValueError(f'{env} must be a positive integer: {value!r}')
    return int(value)


def decode_exact_frame_rgb_batch(
    video_path: str | Path,
    src_frames: list[int] | tuple[int, ...],
    fps: float,
    width: int = 240,
    height: int = 135,
    *,
    force_hw: bool | None = None,
    timeout: int = 90,
    chunk_size: int | None = None,
    max_workers: int | None = None,
) -> list[Image.Image]:
    """Batch-decode exact source frames to RGB PIL Images with 100% byte parity vs decode_exact_frame_rgb.

    Guarantees (F12):
    1. Returns images in exact request order (1:1 with src_frames), supporting duplicates & out-of-order frames.
    2. Identical PTS, first/last frame, negative frame, missing file, and out-of-bounds error semantics.
    3. Identical 500-frame VideoToolbox threshold, LV_DISABLE_HW_DECODE, force_hw, and CPU fallback rules.
    4. Fail-closed on timeout, short read, or missing output frame (never returns fewer frames or placeholders).
    5. Byte-for-byte identical RGB pixels vs single-frame decode_exact_frame_rgb.
    """
    from concurrent.futures import ThreadPoolExecutor

    req_frames: list[int] = []
    expected = width * height * 3
    for raw_f in src_frames:
        if isinstance(raw_f, bool) or not isinstance(raw_f, (int, np.integer)):
            raise FrameDecodeError(str(video_path), -1, expected, 0, f'invalid frame index {raw_f!r}')
        f = int(raw_f)
        if f < 0:
            raise FrameDecodeError(str(video_path), f, expected, 0, 'negative frame index')
        req_frames.append(f)

    if not req_frames:
        return []

    vp = Path(video_path)
    if not vp.is_file():
        raise FrameDecodeError(str(video_path), req_frames[0], expected, 0, 'video file does not exist')

    unique_sorted = sorted(set(req_frames))
    resolution = _probe_video_resolution(vp) if chunk_size is None else None
    high = resolution is not None and (resolution[0] >= 2560 or resolution[1] >= 1440)
    eff_chunk = _positive_batch_setting(chunk_size, 'LV_FRAME_BATCH_CHUNK_SIZE', 3 if high else 4)
    max_workers = _positive_batch_setting(max_workers, 'LV_FRAME_BATCH_MAX_WORKERS', 2)
    cpu_frames = [f for f in unique_sorted if not _should_use_hw_decode(f, force_hw)]
    hw_frames = [f for f in unique_sorted if _should_use_hw_decode(f, force_hw)]

    work_chunks: list[tuple[bool, list[int]]] = []
    for i in range(0, len(cpu_frames), eff_chunk):
        work_chunks.append((False, cpu_frames[i:i + eff_chunk]))
    for i in range(0, len(hw_frames), eff_chunk):
        work_chunks.append((True, hw_frames[i:i + eff_chunk]))

    decoded_by_frame: dict[int, bytes] = {}
    if len(work_chunks) == 1:
        use_hw, ch = work_chunks[0]
        decoded_by_frame.update(
            _decode_chunk_to_bytes(vp, ch, fps, width, height, use_hw=use_hw, force_hw=force_hw, timeout=timeout)
        )
    else:
        workers = max(1, min(int(max_workers), len(work_chunks)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    _decode_chunk_to_bytes,
                    vp, ch, fps, width, height,
                    use_hw=use_hw, force_hw=force_hw, timeout=timeout,
                )
                for use_hw, ch in work_chunks
            ]
            for fut in futs:
                decoded_by_frame.update(fut.result())

    out_images: list[Image.Image] = []
    for f in req_frames:
        raw = decoded_by_frame.get(f)
        if raw is None or len(raw) != expected:
            raise FrameDecodeError(str(vp), f, expected, 0 if raw is None else len(raw), 'missing decoded frame in batch')
        out_images.append(Image.frombytes('RGB', (width, height), raw))
    return out_images


def measured_energy_spans(
    db: np.ndarray,
    lo: int,
    hi: int,
    *,
    thresh_db: float = -38.0,
    min_run: int = 2,
) -> list[list[int]]:
    """Return contiguous frames inside [lo, hi) with RMS > thresh_db.

    NOTE: Pure DSP acoustic energy measurement only — proves energy, NOT speech semantics.
    """
    a = max(0, int(lo))
    b = min(len(db), int(hi))
    if b <= a:
        return []
    spans: list[list[int]] = []
    cur_start: int | None = None
    for f in range(a, b):
        if float(db[f]) > thresh_db:
            if cur_start is None:
                cur_start = f
        else:
            if cur_start is not None:
                if f - cur_start >= min_run:
                    spans.append([cur_start, f])
                cur_start = None
    if cur_start is not None and b - cur_start >= min_run:
        spans.append([cur_start, b])
    return spans


def find_first_voiced_edge(
    db: np.ndarray,
    pos: int,
    hi_bound: int,
    *,
    thresh_db: float = -38.0,
    min_run: int = 3,
    weak_margin_db: float = 4.0,
) -> AcousticEdge:
    """Scan forward in [pos, hi_bound) for sustained energy > thresh_db with explicit found/not_found."""
    lo = max(0, int(pos))
    hi = min(len(db), int(hi_bound))
    if hi <= lo:
        return AcousticEdge(frame=None, found=False, status='not_found', peak_db=None)
    seg_peak = float(np.max(db[lo:hi]))
    run = 0
    for f in range(lo, hi):
        if float(db[f]) > thresh_db:
            run += 1
            if run >= min_run:
                onset = f - min_run + 1
                win_hi = min(hi, onset + max(min_run, 10))
                local_peak = float(np.max(db[onset:win_hi]))
                status = 'weak_edge' if local_peak < (thresh_db + weak_margin_db) else 'found'
                return AcousticEdge(frame=onset, found=True, status=status, peak_db=round(local_peak, 2))
        else:
            run = 0
    return AcousticEdge(frame=None, found=False, status='not_found', peak_db=round(seg_peak, 2))


def find_last_voiced_edge(
    db: np.ndarray,
    pos: int,
    lo_bound: int,
    *,
    thresh_db: float = -38.0,
) -> AcousticEdge:
    """Scan backward from pos down to lo_bound for last energy frame > thresh_db with explicit found/not_found."""
    lo = max(0, int(lo_bound))
    hi = min(len(db) - 1, int(pos))
    if hi < lo or len(db) == 0:
        return AcousticEdge(frame=None, found=False, status='not_found', peak_db=None)
    seg_peak = float(np.max(db[lo:hi + 1]))
    for f in range(hi, lo - 1, -1):
        if float(db[f]) > thresh_db:
            return AcousticEdge(frame=f + 1, found=True, status='found', peak_db=round(float(db[f]), 2))
    return AcousticEdge(frame=None, found=False, status='not_found', peak_db=round(seg_peak, 2))


def walk_back_onset_edge(
    db: np.ndarray,
    anchor_frame: int | None,
    lo_bound: int,
    fps: float,
    *,
    floor_db: float | None = None,
    max_back_s: float = 0.12,
    rise_above_floor_db: float = 4.0,
) -> AcousticEdge:
    """Walk back up to max_back_s from a found energy anchor to catch soft consonant onset above noise floor."""
    if anchor_frame is None or len(db) == 0:
        return AcousticEdge(frame=None, found=False, status='not_found', peak_db=None, floor_db=floor_db)
    f = int(anchor_frame)
    lo = max(0, int(lo_bound))
    if f < lo or f >= len(db):
        return AcousticEdge(frame=None, found=False, status='not_found', peak_db=None, floor_db=floor_db)
    if floor_db is None:
        ref_lo = max(0, lo)
        ref_hi = min(len(db), max(ref_lo + 1, f))
        floor_db = float(np.percentile(db[ref_lo:ref_hi], 15)) if ref_hi > ref_lo else -52.0
    max_back = max(2, int(round(max_back_s * fps)))
    cur = f
    while cur > lo and (f - cur) < max_back and float(db[cur - 1]) > (floor_db + rise_above_floor_db):
        cur -= 1
    win_hi = min(len(db), f + max(3, int(round(0.2 * fps))))
    peak_db = float(np.max(db[cur:win_hi])) if win_hi > cur else float(db[cur])
    status = 'weak_edge' if peak_db < (floor_db + 8.0) else 'found'
    return AcousticEdge(
        frame=cur,
        found=True,
        status=status,
        peak_db=round(peak_db, 2),
        floor_db=round(float(floor_db), 2),
    )


def _check_primary_keys(obs_doc: dict, primary_keys: dict, context: str) -> None:
    """Verify observation business primary keys match the regenerated expected manifest entry."""
    if not primary_keys:
        return
    res = obs_doc.get('result') if isinstance(obs_doc.get('result'), dict) else obs_doc
    for k, expected_val in primary_keys.items():
        if expected_val is None:
            continue
        if k == 'cut_frames':
            got = sorted(int(r['frame']) for r in (res.get('cut_decisions') or []) if isinstance(r, dict) and r.get('frame') is not None)
            exp = sorted(int(x) for x in expected_val)
            if got != exp:
                raise ObservationIntegrityError(f'{context}: cut_frames mismatch: got={got}, expected={exp}')
        elif k == 'shot_indices':
            got = sorted(int(r['index']) for r in (res.get('shots') or []) if isinstance(r, dict) and r.get('index') is not None)
            exp = sorted(int(x) for x in expected_val)
            if got != exp:
                raise ObservationIntegrityError(f'{context}: shot_indices mismatch: got={got[:10]}..({len(got)}), expected={len(exp)}')
        elif k == 'insert_event_ids':
            got = sorted(str(r.get('event_id') or '') for r in (res.get('insert_decisions') or []) if isinstance(r, dict))
            exp = sorted(str(x) for x in expected_val)
            if got != exp:
                raise ObservationIntegrityError(f'{context}: insert_event_ids mismatch: got={got}, expected={exp}')
        else:
            actual_val = res.get(k) if k in res else obs_doc.get(k)
            if actual_val != expected_val:
                raise ObservationIntegrityError(
                    f'{context}: primary key {k!r} mismatch: obs={actual_val!r}, expected={expected_val!r}'
                )


def verify_stage_observations_against_expected(
    expected_manifest_path: Path | str,
    *,
    audit_log_path: Path | str | None = None,
) -> dict:
    """Enforce 1:1 observation set coverage, primary-key match, and strict exact-set three-way media SHA256."""
    import fnmatch
    import json
    from tempfile import NamedTemporaryFile

    man_p = Path(expected_manifest_path).expanduser().resolve()
    if not man_p.is_file():
        raise ObservationIntegrityError(f'Missing regenerated expected observation manifest: {man_p}')
    man = json.loads(man_p.read_text(encoding='utf-8'))
    if man.get('schema') != 'replay-expected-obs-v1':
        raise ObservationIntegrityError(f'Invalid expected manifest schema in {man_p}: {man.get("schema")!r}')

    stage = str(man.get('stage') or '')
    round_idx = int(man.get('round') or 0)
    entries = man.get('entries') or []
    expected_by_path: dict[str, dict] = {}
    for ent in entries:
        op = _norm_path(ent['obs_path'])
        expected_by_path[op] = ent

    # 1. Check for orphan/extra observations in declared scan_globs
    for sg in man.get('scan_globs') or []:
        sg_dir = Path(sg['dir']).expanduser().resolve()
        if not sg_dir.is_dir():
            continue
        excl = sg.get('exclude_globs') or []
        for found_p in sorted(sg_dir.glob(str(sg['glob']))):
            if found_p.name.startswith('._') or any(fnmatch.fnmatch(found_p.name, ex) for ex in excl):
                continue
            fnorm = _norm_path(found_p)
            if fnorm not in expected_by_path:
                raise ObservationIntegrityError(
                    f'stage={stage} round={round_idx}: orphan observation file on disk not in regenerated manifest: {fnorm}'
                )

    # 2. Verify every expected observation file exists, matches primary keys, and passes strict 3-way exact-set check
    verified_records = []
    total_media_checked = 0
    for obs_norm, ent in sorted(expected_by_path.items()):
        obs_p = Path(obs_norm)
        if not obs_p.is_file():
            raise ObservationIntegrityError(
                f'stage={stage} round={round_idx}: missing required observation file {obs_norm}'
            )
        obs_doc = json.loads(obs_p.read_text(encoding='utf-8'))
        ctx_label = f'stage={stage} round={round_idx} obs={obs_p.name}'
        _check_primary_keys(obs_doc, ent.get('primary_keys') or {}, ctx_label)
        exp_media = ent.get('expected_media') or []
        v_media = verify_observation_media(
            obs_doc,
            exp_media,
            context=ctx_label,
            require_all_expected=True,
            strict_exact_set=True,
        )
        if len(v_media) != len(exp_media) or not all(m.get('verified_three_way') is True for m in v_media):
            raise ObservationIntegrityError(
                f'{ctx_label}: degraded or incomplete three-way media verification'
            )
        total_media_checked += len(v_media)
        verified_records.append({
            'obs_path': obs_norm,
            'obs_sha256': sha(obs_p),
            'media_count': len(v_media),
            'all_three_way': True,
        })

    audit_entry = {
        'schema': 'replay-three-way-stage-audit-v1',
        'stage': stage,
        'round': round_idx,
        'producer': man.get('producer', 'unknown'),
        'expected_manifest_path': str(man_p),
        'expected_manifest_sha256': sha(man_p),
        'observations_verified': len(verified_records),
        'media_files_verified_three_way': total_media_checked,
        'two_way_degraded_count': 0,
        'records': verified_records,
    }

    if audit_log_path is not None:
        ap = Path(audit_log_path).expanduser().resolve()
        ap.parent.mkdir(parents=True, exist_ok=True)
        existing = json.loads(ap.read_text(encoding='utf-8')) if ap.is_file() else {'schema': 'replay-three-way-audit-v1', 'stages': []}
        existing['stages'].append(audit_entry)
        with NamedTemporaryFile('w', dir=ap.parent, suffix='.tmp', encoding='utf-8', delete=False) as tf:
            tmp_p = Path(tf.name)
            json.dump(existing, tf, ensure_ascii=False, indent=2)
            tf.write('\n')
        from course_plan import safe_replace as _safe_replace
        _safe_replace(tmp_p, ap)

    return audit_entry


def build_expected_from_native_followup_plans(run_dir: Path | str, *, round_idx: int = 0) -> Path:
    """Convert boundary_adjudicator.py native *-plan.json files into a replay-expected manifest (non-API producer)."""
    import json

    rdir = Path(run_dir).expanduser().resolve()
    ev = rdir / 'evidence'
    specs = [
        (ev / 'onset-review' / 'onset-plan.json', ev / 'onset-review', 'obs-onset-*.json',
         lambda t: ev / 'onset-review' / f"obs-{t['task_id']}.json",
         lambda t: {'boundary_frame': int(t['boundary_frame'])}),
        (ev / 'interaction-review' / 'interaction-plan.json', ev / 'interaction-review', 'obs-inter-*.json',
         lambda t: ev / 'interaction-review' / f"obs-{t['task_id']}.json",
         lambda t: {'source_frames': list(t['source_frames'])}),
        (ev / 'short-review' / 'short-plan.json', ev / 'short-review', 'obs-short-*.json',
         lambda t: ev / 'short-review' / f"obs-{t['task_id']}.json",
         lambda t: {'source_frames': list(t['source_frames'])}),
        (ev / 'short-review' / 'local-join-plan.json', ev / 'short-review', 'obs-local-join-f*.json',
         lambda t: (
             ev / 'short-review' / f"obs-local-join-f{int(t['cut_range'][0]):06d}-{int(t['cut_range'][1]):06d}.json"
             if isinstance(t.get('cut_range'), list) and len(t['cut_range']) == 2 and int(t['cut_range'][1]) == int(t['boundary_frame'])
             else ev / 'short-review' / f"obs-local-join-f{int(t['boundary_frame']):06d}.json"
         ),
         lambda t: {}),
        (ev / 'conflict-review' / 'conflict-plan.json', ev / 'conflict-review', 'obs-conflict-*.json',
         lambda t: ev / 'conflict-review' / f"obs-{t['task_id']}.json",
         lambda t: {'source_frames': list(t['source_frames'])}),
        (ev / 'anchors' / 'anchor-refine-plan.json', ev / 'anchors', 'obs-anchor-refine-*.json',
         lambda t: ev / 'anchors' / f"obs-{t['task_id']}.json",
         lambda t: {'est_source_frame': int(t['source_frame'])}),
        (ev / 'perception' / 'packaging-followup-plan.json', ev / 'perception', '',
         lambda t: ev / 'perception' / f"obs-{t['task_id']}.json",
         lambda t: {}),
    ]
    entries = []
    scan_globs = []
    for plan_p, obs_dir, gpat, path_fn, pk_fn in specs:
        if gpat:
            scan_globs.append({'dir': str(obs_dir.resolve()), 'glob': gpat})
        if not plan_p.is_file():
            continue
        pdoc = json.loads(plan_p.read_text(encoding='utf-8'))
        for t in pdoc.get('tasks') or []:
            media = resolve_packaging_expected_media(t, require_existing_for_fallback=False)
            entries.append({
                'task_id': str(t.get('task_id') or ''),
                'obs_path': str(path_fn(t).resolve()),
                'expected_media': media,
                'primary_keys': pk_fn(t),
            })

    out_dir = ev / 'replay-expected'
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f'stage2-followups-native-r{round_idx:02d}.json' if round_idx else 'stage2-followups-native.json'
    out_p = out_dir / fname
    out_p.write_text(json.dumps({
        'schema': 'replay-expected-obs-v1',
        'stage': 'stage2-followups',
        'round': round_idx,
        'producer': 'native_followup_plan',
        'scan_globs': scan_globs,
        'entries': entries,
    }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return out_p


def _cli_main() -> None:
    import argparse
    import json

    p = argparse.ArgumentParser(description='Evidence integrity & replay 3-way manifest verifier')
    sub = p.add_subparsers(dest='cmd', required=True)

    vp = sub.add_parser('verify-expected')
    vp.add_argument('--manifest', type=Path, required=True)
    vp.add_argument('--audit', type=Path, default=None)

    np_cmd = sub.add_parser('build-native-expected')
    np_cmd.add_argument('--run', type=Path, required=True)
    np_cmd.add_argument('--round', type=int, default=0)

    args = p.parse_args()
    if args.cmd == 'verify-expected':
        res = verify_stage_observations_against_expected(args.manifest, audit_log_path=args.audit)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == 'build-native-expected':
        out_p = build_expected_from_native_followup_plans(args.run, round_idx=args.round)
        print(json.dumps({'expected_manifest': str(out_p)}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    _cli_main()
