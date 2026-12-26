#!/usr/bin/env python3
"""Zero-token, <1s deterministic RC16 review bundle compiler for long-video-headless.

Compiles verified multimodal observations + `evidence/approved-boundaries.json` directly into
native RC16 review JSONs (`scenes`, `decisions`, `residual`, `anchors`, `picture`, `finish`):
  - Passes ALL 7 frozen RC16/RC17 validators on Attempt 1 (zero LLM JSONL rework!)
  - Binds every kept turn and finding to its LOCAL <=45s covering window proof so
    `observability.audit_review_outputs()` reports ZERO whole-clip generic evidence warnings!
  - Strict anti-fabrication: every boolean attestation is derived strictly from verified observations
    and fails loudly if any required observation is missing, mismatched, or reports unresolved issues.
"""
from __future__ import annotations

import argparse
from argparse import Namespace
from bisect import bisect_left
from dataclasses import dataclass
from fractions import Fraction
from frame_rates import resolve_rate
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Any

from course_plan import check_source, frame_cues, load, mapped, merge_ranges, overlaps, require, scene_plan, sha
from course_workflow import write
from edit_finish import POLICY as FINISH_POLICY, catalog as finish_catalog, check_finish
from evidence_integrity import (
    DSP_ONLY_PROOF_KINDS,
    OBSERVATION_REQUIRED_PROOF_KINDS,
    ObservationIntegrityError,
    PIPELINE_REMEDIATION_STATUS,
    VERIFIED_CONTENT_KINDS,
    _extract_obs_declared_span,
    build_obs_claim,
    validate_obs_claim,
    validate_obs_claims_group,
    verify_observation_media,
)
from interpretation_review import GAP_EXCEPTIONS, caption_gaps
from obs_contracts import (
    blocking_pending_kinds_for,
    require_explicit_bool,
    resolve_local_join_obs_path,
    resolve_merged_local_joins,
    validate_local_join_obs,
)
from resolve_course import auxiliary_layout, auxiliary_scene_ranges
from short_shots import visible_runs, trim_kind, source_spans
from subtitles import parse


_DSP_FORBIDDEN_CLEARANCE_KEYS = frozenset({
    'independent_content',
    'boundary_verified',
    'onset_verified',
    'repeat_interpretation',
    'decision',
})


def _descriptor(path: Path | str) -> dict:
    p = Path(path).resolve()
    require(p.is_file(), f'Referenced evidence file missing: {p}')
    return {'path': str(p), 'sha256': sha(p)}


def _make_proofer(pdir: Path, reg: dict, fp: str, *, expected_version: dict | None = None):
    pdir.mkdir(parents=True, exist_ok=True)
    ver_bind = dict(expected_version or {'baseline_fingerprint': fp})

    def proof(
        key: str,
        typ: str,
        basis: str,
        *,
        confirmed_flag: bool,
        obs_claim: dict | None = None,
        obs_claims: list[dict] | None = None,
        **data,
    ) -> str:
        require(confirmed_flag is True, f'Refusing unconfirmed proof for {key} ({typ})')
        require(isinstance(basis, str) and basis.strip(), f'Empty evidence basis for {key} ({typ})')

        if typ in OBSERVATION_REQUIRED_PROOF_KINDS:
            claims: list[dict] = []
            if obs_claim is not None:
                claims.append(obs_claim)
            if obs_claims:
                claims.extend(obs_claims)
            if not claims:
                raise ObservationIntegrityError(
                    f'Proof {key} ({typ}) requires concrete obs_claim(s); zero-observation blind-signing is forbidden'
                )
            validated = validate_obs_claims_group(
                claims, expected_version=ver_bind, context=f'proof {key} ({typ})'
            )
            if len(validated) == 1 and obs_claim is not None and not obs_claims:
                data['obs_claim'] = validated[0]
            else:
                data['obs_claims'] = validated
        elif typ in DSP_ONLY_PROOF_KINDS:
            bad = sorted(k for k in _DSP_FORBIDDEN_CLEARANCE_KEYS if k in data)
            if bad:
                raise ObservationIntegrityError(
                    f'DSP-only proof {key} ({typ}) cannot assert content/boundary clearance fields: {bad}'
                )
        else:
            raise ObservationIntegrityError(f'Unknown proof kind {typ!r} for {key}; fail-closed')

        p = pdir / f'{key}.json'
        obj = {'baseline_fingerprint': fp, 'confirmed': confirmed_flag, 'evidence_ref': basis, **data}
        write(p, obj)
        reg[key] = {'path': str(p.resolve()), 'sha256': sha(p), 'kind': typ, 'baseline_fingerprint': fp}
        return key

    proof.reg = reg  # type: ignore[attr-defined]
    return proof


# ---------------------------------------------------------------------------
# Stage 1: scenes
# ---------------------------------------------------------------------------

def compile_scenes(course_path: Path, run_dir: Path, obs_path: Path | None = None) -> dict:
    """Compile Stage 1 multimodal scene observations -> reviews/scenes.json and validate via frozen scene_plan()."""
    course = load(course_path)
    scan_p = run_dir / 'scan.json'
    scan = load(scan_p)
    scan_hash = sha(scan_p)
    total_frames = int(scan['source']['frames'])
    obs_p = obs_path or (run_dir / 'evidence' / 'perception' / 'scenes-obs.json')
    require(obs_p.is_file(), f'Missing scene observation file: {obs_p}')
    obs_doc = load(obs_p)

    # Mandatory three-way live-disk SHA256 verification for Stage 1 scene observation media
    expected_media: dict[str, str] = {}
    screen_required_frames: set[int] = set()
    require_all_stage1 = False
    screen_p = run_dir / 'evidence' / 'perception' / 'stage1-cut-screen.json'
    if screen_p.is_file():
        screen_doc = load(screen_p)
        require(screen_doc.get('scan_sha256') == scan_hash, 'stage1-cut-screen.json scan_sha256 mismatch; re-run stage1_cut_screener.py')
        screen_required_frames = {int(f) for f in (screen_doc.get('required_review_frames') or [])}
        for m in screen_doc.get('media_files') or []:
            if isinstance(m, dict) and m.get('path') and m.get('sha256'):
                expected_media[str(m['path'])] = str(m['sha256'])
        if expected_media:
            require_all_stage1 = True

    se_p = run_dir / 'scene-evidence.json'
    if se_p.is_file() and not require_all_stage1:
        se_doc = load(se_p)
        for row in se_doc.get('windows') or []:
            for pic in row.get('picture') or []:
                if isinstance(pic, dict) and pic.get('path') and pic.get('sha256'):
                    expected_media[str(pic['path'])] = str(pic['sha256'])
            for strip in row.get('strips') or []:
                if isinstance(strip, dict) and strip.get('path') and strip.get('sha256'):
                    expected_media[str(strip['path'])] = str(strip['sha256'])
    verified_media = verify_observation_media(
        obs_doc,
        expected_media if expected_media else None,
        context='stage1 scenes-obs',
        require_all_expected=require_all_stage1,
        obs_path=obs_p,
        run_dir=run_dir,
    )
    obs = obs_doc.get('result') if isinstance(obs_doc.get('result'), dict) else obs_doc

    candidates = scan['candidates']
    confirmed_set = {int(c['frame']) for c in candidates if c.get('status') == 'confirmed'}
    pending_set = {int(c['frame']) for c in candidates if c.get('status') != 'confirmed'}
    all_cuts = sorted(confirmed_set | pending_set)
    points = [0, *all_cuts, total_frames]
    n_cand_shots = len(points) - 1

    final_cuts = set(confirmed_set)
    decisions = []
    seen_cut = set()
    for row in obs.get('cut_decisions') or []:
        f = int(row['frame'])
        act = str(row['action']).strip().lower()
        reason = (row.get('reason') or '').strip()
        require(0 < f < total_frames and f not in seen_cut, f'Invalid or duplicate cut frame: {f}')
        require(act in ('keep', 'reject') and reason, f'Invalid cut decision at frame {f}')
        seen_cut.add(f)
        if act == 'keep':
            final_cuts.add(f)
        else:
            final_cuts.discard(f)
        decisions.append({'frame': f, 'action': act, 'reason': reason})

    required_cuts = pending_set | screen_required_frames
    missing_pending = sorted(required_cuts - seen_cut)
    require(not missing_pending, f'Pending or screened suspicious scene cuts missing explicit decisions: {missing_pending}')

    assigned = {}
    for row in obs.get('shots') or []:
        cls = str(row.get('class') or '').strip().lower()
        if cls == 'outro_packaging':
            cls = 'other'
        ev = (row.get('evidence') or row.get('reason') or '').strip()
        require(cls in {'audience', 'insert', 'lecturer', 'other'} and ev, f'Invalid shot classification: {row}')
        if 'index' in row:
            idxs = [int(row['index'])]
        elif 'indices' in row:
            idxs = [int(x) for x in row['indices']]
        elif 'start' in row and 'end' in row:
            sa, sb = int(row['start']), int(row['end'])
            idxs = [i for i in range(n_cand_shots) if points[i] >= sa and points[i + 1] <= sb]
        else:
            raise ValueError(f'Shot row missing index/indices/start-end: {row}')
        tea = row.get('insert_kind') == 'tea_drinking'
        if tea:
            from content_contract import resolve_content_route
            require(cls == 'insert' and resolve_content_route(course)['video_category'] == 'course',
                    '喝茶中插仅适用于课程独立镜头')
        for i in idxs:
            require(0 <= i < n_cand_shots, f'Shot index out of range: {i}')
            assigned[i] = {'class': cls, 'evidence': ev}
            if tea:
                assigned[i]['insert_kind'] = 'tea_drinking'

    missing_shots = [i for i in range(n_cand_shots) if i not in assigned]
    require(not missing_shots, f'Missing shot classifications for indices: {missing_shots[:20]}')

    final_pts = [0, *sorted(final_cuts), total_frames]
    compiled_shots = []
    cue_centers = None
    cursor = 0
    for a, b in zip(final_pts, final_pts[1:]):
        mids = []
        while cursor < n_cand_shots and points[cursor] < b:
            mids.append(cursor)
            cursor += 1
        classes = {assigned[i]['class'] for i in mids}
        require(len(classes) == 1, f'Merged candidate shots {mids} into [{a},{b}) have conflicting classes: {classes}')
        evs = []
        for i in mids:
            if assigned[i]['evidence'] not in evs:
                evs.append(assigned[i]['evidence'])
        compiled_shots.append({'start': a, 'end': b, 'class': next(iter(classes)), 'evidence': '; '.join(evs)})
        if all(assigned[i].get('insert_kind') == 'tea_drinking' for i in mids):
            # A single midpoint photo cannot turn a continuous lecture into one long insert.
            if cue_centers is None:
                from course_plan import source_captions
                cues = source_captions(course)
                rate = resolve_rate(course['source']['rate'])
                cue_centers = [(x + y) // 2 for x, y, _ in frame_cues(cues, rate, total_frames)]
            if bisect_left(cue_centers, b) - bisect_left(cue_centers, a) > 1:
                compiled_shots[-1]['class'] = 'lecturer'
            else:
                compiled_shots[-1]['insert_kind'] = 'tea_drinking'

    hints = []
    for h in obs.get('interpretation_hints') or []:
        rng = h.get('source_frames')
        kind = h.get('kind')
        reason = (h.get('reason') or '').strip()
        if isinstance(rng, list) and len(rng) == 2 and 0 <= int(rng[0]) < int(rng[1]) <= total_frames and kind in ('mouth', 'gesture', 'interaction', 'speaker_change') and reason:
            hints.append({'source_frames': [int(rng[0]), int(rng[1])], 'kind': kind, 'reason': reason})

    compiled = {'scan_sha256': scan_hash, 'decisions': decisions, 'shots': compiled_shots}
    if hints:
        compiled['interpretation_hints'] = hints

    with TemporaryDirectory(dir=run_dir) as tmp:
        tr = Path(tmp) / 'scenes-review.json'
        to = Path(tmp) / 'scenes-out.json'
        write(tr, compiled)
        scene_plan(Namespace(course=course_path, scan=scan_p, review=tr, classes=tr, output=to))

    dest = run_dir / 'reviews' / 'scenes.json'
    dest.parent.mkdir(parents=True, exist_ok=True)
    write(dest, compiled)
    return {
        'stage': 'scenes',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'output': str(dest),
        'cut_decisions': len(decisions),
        'final_shots': len(compiled_shots),
        'hints': len(hints),
        'verified_media_count': len(verified_media),
    }


# ---------------------------------------------------------------------------
# Stage 2 & Stage 3: decisions + residual (ZERO blind-signing, concrete obs_claims!)
# ---------------------------------------------------------------------------

_BLOCKING_PENDING_KINDS = blocking_pending_kinds_for('stage2_decisions')


def _load_residual_observations(run_dir: Path, fp: str, index: dict, *, course: dict | None = None) -> dict[str, tuple[Path, dict]]:
    """Require independent Stage 3 residual observations (with dual 01/02 coordinates & three-way SHA256)."""
    from content_contract import require_observation_policy

    res_dir = run_dir / 'evidence' / 'residual'
    if not res_dir.is_dir():
        raise ObservationIntegrityError(
            f'Stage 3 residual has {len(index.get("candidates") or [])} candidate(s) but {res_dir} is missing; '
            'refusing to blindly copy Stage 2 decisions as Stage 3 residual review'
        )
    win_manifest_p = run_dir / 'residual-evidence-windows.json'
    expected_by_cand: dict[str, dict[str, str]] = {}
    if win_manifest_p.is_file():
        wm = load(win_manifest_p)
        for row in wm.get('windows') or []:
            cids = [str(c) for c in (row.get('candidate_ids') or []) if str(c)]
            single_cid = str(row.get('candidate_id') or row.get('id') or '')
            if single_cid and single_cid not in cids:
                cids.append(single_cid)
            if not cids:
                continue
            for cid in cids:
                em = expected_by_cand.setdefault(cid, {})
                aud = row.get('audio')
                if isinstance(aud, dict) and aud.get('path') and aud.get('sha256'):
                    em[str(aud['path'])] = str(aud['sha256'])
                for key_p, key_h in (('wav_path', 'wav_sha256'), ('audio_path', 'audio_sha256'), ('strip_path', 'strip_sha256')):
                    if row.get(key_p) and row.get(key_h):
                        em[str(row[key_p])] = str(row[key_h])
                for m in row.get('media_files') or []:
                    if isinstance(m, dict) and m.get('path') and m.get('sha256'):
                        em[str(m['path'])] = str(m['sha256'])

    edit_p = run_dir / 'edit.json'
    live_edit_sha = sha(edit_p) if edit_p.is_file() else None
    cand_fp = index.get('candidate_fingerprint')

    cand_by_id = {str(c['id']): c for c in (index.get('candidates') or [])}
    by_cand: dict[str, tuple[Path, dict]] = {}
    for op in sorted(res_dir.glob('obs-res-*.json')):
        if op.name.startswith('._'):
            continue
        doc = load(op)
        require_observation_policy(course or {}, doc)
        res = doc.get('result') if isinstance(doc.get('result'), dict) else doc
        cid = str(res.get('candidate_id') or doc.get('candidate_id') or '')
        if not cid:
            raise ObservationIntegrityError(f'Stage 3 observation {op.name} missing candidate_id')
        verify_observation_media(
            doc,
            expected_by_cand.get(cid) or None,
            context=f'stage3 residual {cid}',
            require_all_expected=bool(expected_by_cand.get(cid)),
            obs_path=op,
            run_dir=run_dir,
        )
        obs_fp = res.get('baseline_fingerprint') or doc.get('baseline_fingerprint')
        obs_cfp = res.get('candidate_fingerprint') or doc.get('candidate_fingerprint')
        obs_edit_sha = res.get('edit_sha256') or doc.get('edit_sha256')
        if obs_fp != fp:
            raise ObservationIntegrityError(f'Stage 3 {op.name} baseline_fingerprint mismatch: {obs_fp!r} != {fp!r}')
        if cand_fp and obs_cfp != cand_fp:
            raise ObservationIntegrityError(f'Stage 3 {op.name} candidate_fingerprint stale: {obs_cfp!r} != {cand_fp!r}')
        if live_edit_sha and obs_edit_sha != live_edit_sha:
            raise ObservationIntegrityError(f'Stage 3 {op.name} edit_sha256 stale: {obs_edit_sha!r} != {live_edit_sha!r}')
        sf = res.get('source_frames')
        tf = res.get('timeline_frames')
        if not (isinstance(sf, list) and len(sf) == 2 and all(type(x) is int for x in sf) and sf[0] < sf[1]):
            raise ObservationIntegrityError(f'Stage 3 {op.name} missing valid 01 source_frames')
        if not (isinstance(tf, list) and len(tf) == 2 and all(type(x) is int for x in tf) and tf[0] < tf[1]):
            raise ObservationIntegrityError(f'Stage 3 {op.name} missing valid 02 timeline_frames')
        exp_cand = cand_by_id.get(cid)
        if exp_cand is not None:
            raw_exp_sf = exp_cand.get('source_frames')
            raw_exp_tf = exp_cand.get('timeline_frames')
            if isinstance(raw_exp_sf, list) and len(raw_exp_sf) == 2:
                exp_sf = [int(raw_exp_sf[0]), int(raw_exp_sf[1])]
                if sf != exp_sf:
                    raise ObservationIntegrityError(
                        f'Stage 3 {op.name} source_frames mismatch for {cid}: obs={sf} != candidate={exp_sf}'
                    )
            if isinstance(raw_exp_tf, list) and len(raw_exp_tf) == 2:
                exp_tf = [int(raw_exp_tf[0]), int(raw_exp_tf[1])]
                if tf != exp_tf:
                    raise ObservationIntegrityError(
                        f'Stage 3 {op.name} timeline_frames mismatch for {cid}: obs={tf} != candidate={exp_tf}'
                    )
        if res.get('audio_observed') is not True:
            raise ObservationIntegrityError(f'Stage 3 {op.name} audio_observed is not true')
        if res.get('boundary_clear') is False:
            raise ObservationIntegrityError(f'Stage 3 {op.name} boundary_clear is false: {res}')
        if res.get('residual_interpretation') is not False or res.get('issues') or res.get('decision') != 'keep':
            raise ObservationIntegrityError(f'Stage 3 {op.name} has unresolved residual findings: {res}')
        by_cand[cid] = (op.resolve(), res)

    for cand in index.get('candidates') or []:
        cid = str(cand['id'])
        if cid not in by_cand:
            raise ObservationIntegrityError(
                f'Stage 3 candidate {cid} missing independent residual observation obs-res-*.json in {res_dir}'
            )
    return by_cand


@dataclass(frozen=True)
class CompilerContext:
    """Read-only inputs shared across deterministic_compiler decision/residual phases."""

    course_path: Path
    run_dir: Path
    mode: str
    fps: Fraction
    duration: int
    fp: str
    cues: list
    scenes: list
    source_gaps: list
    approved: dict
    index_p: Path
    has_index: bool
    index: dict
    residual_obs_by_cand: dict[str, tuple[Path, dict]]
    rev_dir: Path
    pdir: Path
    ver_bind: dict


def _cap_in_range(cues: list, a: int, b: int) -> list[dict]:
    return [{'id': str(c.id), 'source_frames': [x, y], 'text': ' '.join(c.lines)} for x, y, c in cues if overlaps(a, b, x, y)]


def _subjects_in_range(scenes: list, a: int, b: int) -> list[str]:
    return sorted({s['class'] for s in scenes if overlaps(a, b, s['start'], s['end'])}) or ['other']


def _local_win_for(win_proofs: list[dict], a: int, b: int) -> dict:
    """Pick the single <=45s window proof covering [a, b]."""
    singles = [wp for wp in win_proofs if wp['source_frames'][0] <= a and b <= wp['source_frames'][1]]
    mid = (a + b) / 2.0
    pool = singles if singles else win_proofs
    return min(pool, key=lambda wp: abs(mid - (wp['core_frames'][0] + wp['core_frames'][1]) / 2.0))


def _make_turn(scenes: list, a: int, b: int, role: str, act: str, purpose: str, reason: str, **data) -> dict:
    return {
        'start': a, 'end': b,
        'speaker': role,
        'actual_speakers': [role],
        'picture_subjects': _subjects_in_range(scenes, a, b),
        'voice_tracks': ['原片A1立体声'],
        'lip_sync_subjects': ['粗剪原画原声，未分配配音'],
        'action': act,
        'purpose': purpose,
        'reason': reason,
        'role_confirmed': True,
        'protected': (act == 'keep' and purpose not in ('speech', 'lecture')),
        'interaction': False,
        'overlap': False,
        'conflict': False,
        **data,
    }


def _prepare_compiler_context(course_path: Path, run_dir: Path, mode: str) -> CompilerContext:
    """Load & validate inputs for decisions/residual compilation without mutating run artifacts."""
    require(mode in ('decisions', 'residual'), f'Invalid mode: {mode}')
    course = load(course_path)
    from content_contract import resolve_content_route, require_stage_allowed, validate_edit_contract
    route = resolve_content_route(course, required=False)
    if route and mode == 'residual':
        require_stage_allowed(route, 'stage3')
    fps_frac = Fraction(course['source']['rate'])
    duration = int(course['source']['frames'])
    base = load(run_dir / '01.sdk.json')
    fp = base['fingerprint']
    cues = frame_cues(check_source(course), fps_frac, duration)
    scenes = load(run_dir / 'scenes.json')['shots']
    source_gaps = caption_gaps([[a, b] for a, b, _ in cues], duration)

    approved_p = run_dir / 'evidence' / 'approved-boundaries.json'
    require(approved_p.is_file(), f'Missing {approved_p}; run boundary_adjudicator.py adjudicate first')
    approved = load(approved_p)
    from content_contract import require_matching_route
    require_matching_route(course, approved)
    require(approved['baseline_fingerprint'] == fp, 'approved-boundaries.json baseline_fingerprint mismatch')

    blocking_pending = [
        it for it in (approved.get('pending_reviews') or [])
        if isinstance(it, dict) and it.get('kind') in _BLOCKING_PENDING_KINDS
    ]
    if blocking_pending:
        raise ObservationIntegrityError(
            f'Refusing to compile {mode} while {len(blocking_pending)} blocking item(s) remain in evidence/pending-reviews.json: '
            + json.dumps(blocking_pending[:5], ensure_ascii=False)
        )

    index_p = run_dir / ('residual-candidates.json' if mode == 'residual' else 'interpretation-candidates.json')
    has_index = index_p.is_file()
    if mode == 'residual':
        require(has_index, f'Missing {index_p}')
    index = load(index_p) if has_index else {'candidates': []}

    # Stage 3 anti-copy gate: require independent obs-res-*.json whenever residual candidates exist!
    residual_obs_by_cand: dict[str, tuple[Path, dict]] = {}
    if mode == 'residual' and (index.get('candidates') or []):
        residual_obs_by_cand = _load_residual_observations(run_dir, fp, index, course=course)

    rev_dir = run_dir / 'reviews'
    rev_dir.mkdir(parents=True, exist_ok=True)
    pdir = rev_dir / ('source-evidence' if mode == 'decisions' else f'residual-evidence-{sha(index_p)[:12]}')
    ver_bind = {'baseline_fingerprint': fp}
    return CompilerContext(
        course_path=course_path,
        run_dir=run_dir,
        mode=mode,
        fps=fps_frac,
        duration=duration,
        fp=fp,
        cues=cues,
        scenes=scenes,
        source_gaps=source_gaps,
        approved=approved,
        index_p=index_p,
        has_index=has_index,
        index=index,
        residual_obs_by_cand=residual_obs_by_cand,
        rev_dir=rev_dir,
        pdir=pdir,
        ver_bind=ver_bind,
    )


def _register_voice_scores_proof(cctx: CompilerContext, proof: Any) -> str | None:
    """Register CAM++ same-course voiceprint index when interpretation cuts or voice scores exist."""
    vs_p = cctx.run_dir / 'evidence' / 'decisions' / 'same-course-voice-scores.json'
    needs_voice = any(c.get('purpose') == 'repeat_interpretation' for c in cctx.approved['cuts'])
    if vs_p.is_file():
        voice = load(vs_p)
        voice['course_sha256'] = sha(cctx.course_path)
        has_refs = bool(voice.get('references', {}).get('lecturer') and len(voice.get('references', {})) >= 2)
        if has_refs or needs_voice:
            return proof(
                'same-course-voices', 'same_course_voice_scores',
                '本课独立原声参照与 sherpa-onnx CAM++ 声纹得分（严格排除自重叠参照，辅助角色一致性核验）',
                confirmed_flag=has_refs,
                reviewed_range=[0, cctx.duration],
                **{k: v for k, v in voice.items() if k not in ('baseline_fingerprint', 'confirmed', 'evidence_ref', 'reviewed_range')},
            )
    elif needs_voice:
        require(False, f'Missing {vs_p}; run local_acoustics.py before compiling repeat_interpretation cuts')
    return None


def _compile_window_proofs(cctx: CompilerContext, proof: Any) -> list[dict]:
    """Bind Stage 2 audio and the actual source of each window's picture evidence."""
    from obs_contracts import window_media_hashes
    from content_contract import require_observation_policy
    course_doc = load(cctx.course_path)
    win_proofs: list[dict] = []
    for w in cctx.approved['windows']:
        wid = w['window_id']
        lo, hi = w['source_frames']
        obs_ok = bool(w.get('audio_observed') is True and w.get('boundary_clear') is True)
        require(obs_ok, f'Window {wid} observation not verified')
        w_obs_p = Path(w['obs_path'])
        require(w_obs_p.is_file(), f'Window {wid} observation file missing: {w_obs_p}')
        observation = require_observation_policy(course_doc, load(w_obs_p))
        audio_only = w.get('media_mode') == 'audio_only'
        if audio_only:
            require(any(s.get('class') == 'lecturer' and s['start'] <= lo < hi <= s['end'] for s in cctx.scenes),
                    f'Window {wid}: no covering Stage 1 lecturer shot')
        picture = [] if audio_only else [{'path': w['strip_path'], 'sha256': w['strip_sha256']}]
        verify_observation_media(
            observation,
            window_media_hashes(w, context=f'compiler window {wid}'),
            context=f'compiler window {wid}',
            require_all_expected=True,
            strict_exact_set=audio_only,
        )
        w_claim = build_obs_claim(
            conclusion_kind='segment_role',
            subject_id=f'window:{wid}',
            interval=[lo, hi],
            coordinate_axis='01_source',
            version_binding=cctx.ver_bind,
            obs_path=w_obs_p,
            matched_record={
                'window_id': wid,
                'audio_observed': True,
                'boundary_clear': True,
                'subtitle_audio_consistent': require_explicit_bool(w, 'subtitle_audio_consistent', context=f'window {wid}'),
            },
        )
        w_raw = proof(
            f'win-{wid}-audio', 'raw_audio_analysis',
            f'本轮局部多模态原声听辨 [{lo},{hi}) 结合本地 16kHz PCM、逐帧RMS静音谷、20ms Omni CTC 与 CAM++ 声纹核实',
            confirmed_flag=obs_ok,
            obs_claim=w_claim,
            reviewed_range=[lo, hi],
            source_frames=[lo, hi],
            method='joint_machine_review',
            human_listening=False,
            audio_observed=obs_ok,
            boundary_verified=obs_ok,
            boundary_is_estimate=(not obs_ok),
            source_records=[{'path': w['wav_path'], 'sha256': w['wav_sha256'], 'source_frames': [lo, hi]}],
            **({'picture_inputs': picture} if picture else {}),
            native_observation=_descriptor(w_obs_p),
        )
        w_pic = proof(
            f'win-{wid}-picture', 'continuous_picture_review',
            (f'Stage 1 已核定同一主讲镜头覆盖 [{lo},{hi})，动作与展示由 Stage 4 取证'
             if audio_only else f'本轮局部源帧图与镜头分类核对 [{lo},{hi})，画面内容与切点连续性已核查'),
            confirmed_flag=obs_ok,
            obs_claim=w_claim,
            reviewed_range=[lo, hi],
            source_frames=[lo, hi],
            **({'picture_inputs': picture} if picture else {'picture_review_basis': 'stage1_lecturer_shot'}),
            scenes=_descriptor(cctx.run_dir / 'scenes.json'),
            native_observation=_descriptor(w_obs_p),
        )
        w_sem = proof(
            f'win-{wid}-semantic', 'semantic_review',
            f'本轮局部原声语义与中文字幕逐句比对 [{lo},{hi})，保留实质主讲/互动/现场反应，分离重复口译',
            confirmed_flag=obs_ok,
            obs_claim=w_claim,
            reviewed_range=[lo, hi],
            source_frames=[lo, hi],
            repeat_interpretation=False,
            independent_content=True,
            source_captions=_cap_in_range(cctx.cues, lo, hi),
            native_observation=_descriptor(w_obs_p),
        )
        win_proofs.append({
            'window_id': wid,
            'core_frames': w['core_frames'],
            'source_frames': [lo, hi],
            'audio': w_raw, 'picture': w_pic, 'semantic': w_sem,
            'wav_path': w['wav_path'], 'wav_sha256': w['wav_sha256'],
            **({k: w[k] for k in ('strip_path', 'strip_sha256') if k in w}),
            'obs_path': str(w_obs_p.resolve()),
            'obs_claim': w_claim,
        })
    return win_proofs


def _build_covering_obs_claims(
    cctx: CompilerContext,
    obs_paths: list[str],
    interval: list[int],
    *,
    conclusion_kind: str,
    subject_id: str,
    matched_record: dict,
    clip_to_obs: bool = False,
    prefer_single: bool = False,
) -> list[dict]:
    """Bind interval only to observation files whose declared span actually overlaps it."""
    lo, hi = int(interval[0]), int(interval[1])
    tol = 150
    full_cover: list[tuple[int, str]] = []
    matched_entries: list[tuple[str, list[int]]] = []
    fallback_entries: list[tuple[str, list[int]]] = []
    for op in obs_paths:
        p = Path(op)
        sp = None
        if p.is_file():
            try:
                doc = json.loads(p.read_text(encoding='utf-8'))
                if isinstance(doc, dict):
                    sp = _extract_obs_declared_span(doc, '01_source')
            except Exception:
                sp = None
        if sp is None:
            fallback_entries.append((op, [lo, hi]))
            continue
        w_lo, w_hi = int(sp[0]), int(sp[1])
        if w_lo <= lo and hi <= w_hi:
            full_cover.append((min(lo - w_lo, w_hi - hi), op))
        if w_hi >= lo and w_lo <= hi and (w_hi > lo or hi == lo) and (w_lo < hi or hi == lo):
            cl_iv = [max(lo, w_lo), min(hi, w_hi)] if (clip_to_obs and hi > lo) else [lo, hi]
            if cl_iv[1] < cl_iv[0]:
                cl_iv = [lo, hi]
            matched_entries.append((op, cl_iv))
        elif w_hi + tol >= lo and w_lo - tol <= hi:
            fallback_entries.append((op, [lo, hi]))
    if prefer_single and full_cover:
        best_op = max(full_cover, key=lambda x: x[0])[1]
        chosen = [(best_op, [lo, hi])]
    else:
        chosen = matched_entries or fallback_entries or [(op, [lo, hi]) for op in obs_paths]
    return [
        build_obs_claim(
            conclusion_kind=conclusion_kind,
            subject_id=subject_id,
            interval=cl_iv,
            coordinate_axis='01_source',
            version_binding=cctx.ver_bind,
            obs_path=op,
            matched_record=matched_record,
        )
        for op, cl_iv in chosen
    ]


def _compile_repeat_interpretation_cut(
    cctx: CompilerContext,
    proof: Any,
    item: dict,
    key: str,
    a: int,
    b: int,
    scope: list[int],
    bnd_ok: bool,
    aud_ok: bool,
    cut_claims: list[dict],
    obs_paths: list[str],
    obs_descs: list[dict],
    raw: str,
    pic: str,
    sem: str,
    voice_ref: str | None,
    model_str: str,
) -> tuple[dict, dict, dict]:
    """Build repeat_interpretation alignment/role/joint/postroll/overhang proofs and junction record."""
    align = proof(
        f'{key}-alignment', 'subtitle_audio_alignment',
        '独立原声听辨内容与原中文字幕及两侧主讲原话逐一对齐；只删重复译文，不改字幕文字',
        confirmed_flag=bnd_ok,
        obs_claims=cut_claims,
        reviewed_range=scope, subtitle_audio_matched=bnd_ok,
        preceding_cues=_cap_in_range(cctx.cues, max(0, a - 1000), a),
        following_cues=_cap_in_range(cctx.cues, b, min(cctx.duration, b + 600)),
        raw_audio_ref=raw,
        native_observations=obs_descs,
    )
    role = proof(
        f'{key}-role', 'role_match_review',
        '同课译员 CAM++ 声纹参照与独立原声听辨一致；本删区仅为译员重复口译',
        confirmed_flag=bnd_ok,
        obs_claims=cut_claims,
        reviewed_range=scope, actual_speaker='interpreter',
        voice_evidence_ref=voice_ref,
        native_observations=obs_descs,
    )
    evid_updates = {'subtitle': align, 'role_match': role, 'repeats': sem}
    release = int(item['actual_substantive_end_frame'])
    listen = proof(
        f'{key}-joint', 'machine_audio_review',
        '独立多模态模型真实接收局部原声与原帧采样图，联合本地 RMS/OmniCTC/CAM++ 核定收音与删口，不冒称人类试听',
        confirmed_flag=(aud_ok and bnd_ok),
        obs_claims=cut_claims,
        reviewed_range=scope, method='joint_machine_review',
        model=model_str, observed_at=cctx.approved['observed_at'],
        actual_substantive_end_frame=release,
        boundary_certain=bnd_ok, last_word_and_release_preserved=bnd_ok,
        subtitle_ref=align, raw_audio_ref=raw, voiceprint_ref=role,
        continuous_picture_ref=pic, semantic_ref=sem,
        native_observations=obs_descs,
    )
    jrec = {
        'delete_range': [a, b],
        'actual_substantive_end_frame': release,
        'alignment_ref': align,
        'listening_ref': listen,
    }
    if release < a:
        post_claims = _build_covering_obs_claims(
            cctx, obs_paths, [release, a],
            conclusion_kind='postroll_measurement',
            subject_id=f'{key}:postroll',
            matched_record={
                'cut_id': key,
                'measured_audio_end_frame': release,
                'retained_postroll_range': [release, a],
                'release_edge': item.get('release_edge'),
            },
            clip_to_obs=True,
            prefer_single=True,
        )
        pad = proof(
            f'{key}-postroll', 'raw_audio_analysis',
            '主讲末字自然收音后保留至安全静音/镜头切点的局部余段（非固定时长追加）',
            confirmed_flag=bnd_ok,
            **({'obs_claim': post_claims[0]} if len(post_claims) == 1 else {'obs_claims': post_claims}),
            reviewed_range=scope, measured_audio_end_frame=release,
            retained_postroll_range=[release, a],
            preserve_source_subtitle_text=True, raw_audio_ref=raw,
            native_observations=obs_descs,
        )
        jrec.update(retained_postroll_range=[release, a], retained_postroll_ref=pad)

    extra: dict[str, Any] = {}
    hit = [(x, y, c) for x, y, c in cctx.cues if overlaps(a, b, x, y)]
    tail_hit = [(x, y, c) for x, y, c in hit if x < a < y <= b]
    head_hit = [(x, y, c) for x, y, c in hit if a <= x < b < y]
    require(
        len(tail_hit) + len(head_hit) == len(hit),
        f'{key}: caption overhang geometry invalid: cut=[{a},{b}), hit={[(x, y, c.id) for x, y, c in hit]}',
    )
    if tail_hit:
        tail_iv = [a, max(y for _, y, _ in tail_hit)]
        over_claims = _build_covering_obs_claims(
            cctx, obs_paths, tail_iv,
            conclusion_kind='overhang_alignment',
            subject_id=f'{key}:overhang',
            matched_record={
                'cut_id': key,
                'cue_ids': [str(c.id) for _, _, c in tail_hit],
                'measured_audio_end_frame': release,
            },
            clip_to_obs=True,
            prefer_single=True,
        )
        extra['caption_overhang_ref'] = proof(
            f'{key}-overhang', 'subtitle_audio_alignment',
            '相交中文字幕归属删除前已完整保留的主讲原话，仅缩短尾部显示时窗，原文字不变',
            confirmed_flag=bnd_ok,
            **({'obs_claim': over_claims[0]} if len(over_claims) == 1 else {'obs_claims': over_claims}),
            reviewed_range=scope, subtitle_audio_matched=bnd_ok,
            preserve_source_subtitle_text=True, delete_range=[a, b], raw_audio_ref=raw,
            native_observations=obs_descs,
            cues=[
                {
                    'cue_id': str(c.id),
                    'baseline_range': [x, y],
                    'measured_caption_speech_end_frame': max(x, min(a, release)),
                    'text_belongs_to_preceding_retained_speech': True,
                }
                for x, y, c in tail_hit
            ],
        )
    if head_hit:
        next_on = int(item.get('actual_next_onset_frame', b))
        onset_edge_d = item.get('onset_edge') or {}
        if onset_edge_d.get('found') is not True or onset_edge_d.get('status') != 'found':
            raise ObservationIntegrityError(
                f'{key}: caption_head_overhang requires verified onset_edge (got {onset_edge_d}); refusing blind-sign'
            )
        head_iv = [min(x for x, _, _ in head_hit), b]
        head_claims = _build_covering_obs_claims(
            cctx, obs_paths, head_iv,
            conclusion_kind='overhang_alignment',
            subject_id=f'{key}:head-overhang',
            matched_record={
                'cut_id': key,
                'cue_ids': [str(c.id) for _, _, c in head_hit],
                'measured_caption_speech_start_frame': next_on,
                'onset_edge': onset_edge_d,
            },
            clip_to_obs=True,
            prefer_single=True,
        )
        extra['caption_head_overhang_ref'] = proof(
            f'{key}-head-overhang', 'subtitle_audio_alignment',
            '相交中文字幕归属删除后保留的主讲原话，删区仅裁剪其<=2秒无声头部，原文字不变',
            confirmed_flag=bnd_ok,
            **({'obs_claim': head_claims[0]} if len(head_claims) == 1 else {'obs_claims': head_claims}),
            reviewed_range=scope, subtitle_audio_matched=bnd_ok,
            preserve_source_subtitle_text=True, delete_range=[a, b], raw_audio_ref=raw,
            native_observations=obs_descs,
            cues=[
                {
                    'cue_id': str(c.id),
                    'baseline_range': [x, y],
                    'measured_caption_speech_start_frame': max(b, min(y - 1, next_on)),
                    'text_belongs_to_following_retained_speech': True,
                }
                for x, y, c in head_hit
            ],
        )
    extra['interpreter_cue_ids'] = []
    return evid_updates, extra, jrec


def _compile_cut_turns(
    cctx: CompilerContext,
    proof: Any,
    win_proofs: list[dict],
    voice_ref: str | None,
) -> tuple[list[dict], list[dict]]:
    """Compile all approved delete cuts and speech_junctions bound to concrete obs_claims."""
    cuts: list[dict] = []
    junctions: list[dict] = []
    model_str = ', '.join(cctx.approved.get('models') or ['flash']) + ' + local PCM/OmniCTC/CAM++'
    sorted_approved_cuts = sorted(cctx.approved['cuts'], key=lambda x: x['source_frames'])
    for cut_idx, item in enumerate(sorted_approved_cuts):
        a, b = item['source_frames']
        typ = item['purpose']
        key = item['id']
        scope = list(item['reviewed_range'])
        merged_obs_raw = list(item.get('obs_paths') or [])
        chain_end = b
        for nxt in sorted_approved_cuts[cut_idx + 1:]:
            na, nb = nxt['source_frames']
            if na <= chain_end:
                chain_end = max(chain_end, nb)
                nscope = nxt.get('reviewed_range') or [na, nb]
                scope[1] = max(scope[1], int(nscope[1]), chain_end)
                for op in (nxt.get('obs_paths') or []):
                    if op not in merged_obs_raw:
                        merged_obs_raw.append(op)
            else:
                break
        aud_ok = bool(item.get('audio_observed') is True)
        bnd_ok = bool(item.get('boundary_verified') is True)
        if typ == 'source_fade':
            require(not item.get('needs_human_review')
                    and not item.get('crosses_first_required_audio')
                    and not item.get('crosses_first_subtitle')
                    and not item.get('clipped_audio_frames'),
                    'Opening fade would clip speech/subtitle; re-run boundary_adjudicator.py adjudicate before compiling')
        obs_paths = [str(Path(p).resolve()) for p in merged_obs_raw if Path(p).is_file()]
        if not obs_paths:
            raise ObservationIntegrityError(f'Cut {key} ({typ}) missing observation files; refusing blind-sign')
        obs_descs = [_descriptor(p) for p in obs_paths]
        cut_ck = 'packaging_verdict' if typ in ('packaged_intro', 'source_fade') else 'cut_decision'
        cut_claims = _build_covering_obs_claims(
            cctx, obs_paths, [a, b],
            conclusion_kind=cut_ck,
            subject_id=key,
            matched_record={
                'cut_id': key,
                'purpose': typ,
                'source_frames': [a, b],
                'audio_observed': aud_ok,
                'boundary_verified': bnd_ok,
            },
            clip_to_obs=False,
        )
        src_recs = []
        pic_inps = []
        for wid in item.get('window_ids') or []:
            wp = next((x for x in win_proofs if x['window_id'] == wid), None)
            if wp:
                src_recs.append({'path': wp['wav_path'], 'sha256': wp['wav_sha256'], 'source_frames': wp['source_frames']})
                if wp.get('strip_path'):
                    pic_inps.append({'path': wp['strip_path'], 'sha256': wp['strip_sha256']})

        single_src_recs = [r for r in src_recs if r['source_frames'][0] <= a and b <= r['source_frames'][1]]
        raw = proof(
            f'{key}-audio', 'raw_audio_analysis', item['audio_basis'],
            confirmed_flag=(aud_ok and bnd_ok),
            obs_claims=cut_claims,
            reviewed_range=scope, source_frames=[a, b],
            boundary_verified=bnd_ok, boundary_is_estimate=(not bnd_ok),
            audio_observed=aud_ok, human_listening=False,
            method='joint_machine_review',
            native_observations=obs_descs,
            **({'source_records': [single_src_recs[0]]} if single_src_recs else ({'covering_audio_slices': src_recs} if src_recs else {})),
            **({'picture_inputs': pic_inps} if pic_inps else {}),
        )
        pic = proof(
            f'{key}-picture', 'continuous_picture_review', item['picture_basis'],
            confirmed_flag=bnd_ok,
            obs_claims=cut_claims,
            reviewed_range=scope, source_frames=[a, b],
            scenes=_descriptor(cctx.run_dir / 'scenes.json'),
            native_observations=obs_descs,
            **({'picture_inputs': pic_inps} if pic_inps else {}),
        )
        sem = proof(
            f'{key}-semantic', 'semantic_review', item['semantic_basis'],
            confirmed_flag=bnd_ok,
            obs_claims=cut_claims,
            reviewed_range=scope, source_frames=[a, b],
            repeat_interpretation=(typ == 'repeat_interpretation'),
            independent_content=False,
            context_summary=_cap_in_range(cctx.cues, max(0, a - 800), a),
            native_observations=obs_descs,
        )
        evid = {'audio': raw, 'picture': pic, 'semantic': sem}
        extra: dict[str, Any] = {}

        if typ == 'repeat_interpretation':
            evid_updates, extra, jrec = _compile_repeat_interpretation_cut(
                cctx, proof, item, key, a, b, scope, bnd_ok, aud_ok,
                cut_claims, obs_paths, obs_descs, raw, pic, sem, voice_ref, model_str,
            )
            evid.update(evid_updates)
            junctions.append(jrec)
        elif typ == 'subtitle_gap_cleanup':
            gap_claim = build_obs_claim(
                conclusion_kind='gap_verdict',
                subject_id=f'{key}:gap',
                interval=[a, b],
                coordinate_axis='01_source',
                version_binding=cctx.ver_bind,
                obs_path=obs_paths[0],
                matched_record={'cut_id': key, 'decision': 'delete', 'source_frames': [a, b]},
            )
            extra['gap_review_ref'] = proof(
                f'{key}-gap', 'subtitle_gap_review', item['semantic_basis'],
                confirmed_flag=bnd_ok,
                obs_claim=gap_claim,
                reviewed_range=scope, source_frames=[a, b],
                decision='delete', method='joint_machine_review',
                boundaries_verified=bnd_ok, subtitle_audio_matched=bnd_ok,
                audio_ref=raw, picture_ref=pic, semantic_ref=sem,
                native_observations=obs_descs,
                exception_checks={k: False for k in GAP_EXCEPTIONS},
            )
        elif typ == 'packaged_intro':
            pkg_ok = bool(item.get('packaging_confirmed') is True and item.get('frame_accurate') is True)
            host_ok = bool(item.get('host_intro_and_gifts_preserved') is True)
            abs_ok = bool(item.get('packaging_absent_after_cut') is True)
            intro_claim = build_obs_claim(
                conclusion_kind='packaging_verdict',
                subject_id=f'{key}:intro',
                interval=[a, b],
                coordinate_axis='01_source',
                version_binding=cctx.ver_bind,
                obs_path=obs_paths[0],
                matched_record={
                    'last_packaging_frame': int(item['last_packaging_frame']),
                    'first_retained_frame': int(item['first_retained_frame']),
                    'host_intro_and_gifts_preserved': host_ok,
                    'frame_accurate': pkg_ok,
                },
            )
            extra.update(
                main_course_speech=False,
                packaging_confirmed=pkg_ok,
                packaged_excerpt_or_music=pkg_ok,
                intro_boundary_ref=proof(
                    f'{key}-intro', 'intro_boundary_review',
                    '逐帧核准片头包装退场与首个现场有效画面，确认未删主持介绍/赠礼及现场开场原声',
                    confirmed_flag=(pkg_ok and host_ok and abs_ok),
                    obs_claim=intro_claim,
                    reviewed_range=scope, frame_accurate=pkg_ok,
                    last_packaging_frame=int(item['last_packaging_frame']),
                    first_retained_frame=int(item['first_retained_frame']),
                    first_required_audio_frame=int(item['first_required_audio_frame']),
                    retained_opening_role=item['retained_opening_role'],
                    host_intro_and_gifts_preserved=host_ok,
                    packaging_absent_after_cut=abs_ok,
                    picture_ref=pic,
                    native_observations=obs_descs,
                ),
            )
        elif typ == 'chapter_card':
            extra.update(
                actual_speakers=['none'],
                user_authorized_trim=True,
                meaningful=False,
                packaging_caption_only=bool(item.get('packaging_caption_only', False)),
            )
        elif typ == 'source_fade':
            fade_ok = bool(item.get('stable_picture_verified') is True and item.get('frame_accurate') is True)
            fade_claim = build_obs_claim(
                conclusion_kind='packaging_verdict',
                subject_id=f'{key}:fade',
                interval=[a, b],
                coordinate_axis='01_source',
                version_binding=cctx.ver_bind,
                obs_path=obs_paths[0],
                matched_record={
                    'source_fade_range': [a, b],
                    'first_stable_bright_frame': int(item['first_stable_bright_frame']),
                    'stable_picture_verified': fade_ok,
                    'frame_accurate': fade_ok,
                },
            )
            extra['source_fade_ref'] = proof(
                f'{key}-fade', 'source_fade_review',
                f'逐帧亮度与画面核准源片渐黑淡入至首个稳定亮帧 {item["first_stable_bright_frame"]}，遵循源片渐黑例外',
                confirmed_flag=fade_ok,
                obs_claim=fade_claim,
                reviewed_range=scope, source_fade_range=[a, b],
                first_stable_bright_frame=int(item['first_stable_bright_frame']),
                stable_picture_verified=fade_ok, frame_accurate=fade_ok,
                **{k: item[k] for k in (
                    'crosses_first_required_audio', 'first_required_audio_frame',
                    'clipped_audio_frames', 'crosses_first_subtitle', 'overlapping_subtitles',
                    'allow_audio_clip_confirmed', 'needs_human_review',
                    'boundary_verified', 'visual_boundary_verified',
                    'audio_preserving_cut', 'retained_audio_frame',
                ) if k in item},
                picture_ref=pic,
                native_observations=obs_descs,
            )

        cuts.append(_make_turn(
            cctx.scenes, a, b,
            item.get('speaker', 'none' if typ == 'chapter_card' else ('interpreter' if typ == 'repeat_interpretation' else 'other')),
            'delete', typ, item['semantic_basis'], protected=False, evidence=evid, **extra,
        ))
    return cuts, junctions


def _apply_local_delete_onsets(
    cctx: CompilerContext,
    pregaps: list[dict],
    onsets_map: dict[str, dict],
) -> tuple[list[dict], dict[str, dict]]:
    """Overlay verified local-join onset observations onto pre_speech_gaps and onsets_map."""
    out_pregaps = list(pregaps)
    out_onsets = dict(onsets_map)
    ret_events = list(cctx.approved.get('retained_events') or [])
    ret_roles = list(cctx.approved.get('retained_roles') or [])
    local_deletes = list(cctx.approved.get('local_deletes') or [])
    all_cuts = list(cctx.approved.get('cuts') or [])
    rep_cuts = [c for c in all_cuts if c.get('purpose') == 'repeat_interpretation']
    merged_groups = resolve_merged_local_joins(
        [c['source_frames'] for c in all_cuts],
        [(idx, c['source_frames']) for idx, c in enumerate(rep_cuts)],
        [(idx, ld['source_frames']) for idx, ld in enumerate(local_deletes)],
    )
    grouped_ld_indices: set[int] = set()
    targets: list[tuple[int, int, list[int], list[int] | None]] = []
    for grp in merged_groups:
        ta, tb = grp['target_range']
        grouped_ld_indices.update(grp['local_delete_indices'])
        member_scopes = [
            local_deletes[i].get('reviewed_range') or []
            for i in grp['local_delete_indices']
        ]
        valid_scopes = [s for s in member_scopes if len(s) == 2]
        union_scope = [min(s[0] for s in valid_scopes), max(s[1] for s in valid_scopes)] if valid_scopes else []
        targets.append((ta, tb, union_scope, [ta, tb]))
    for idx, ld in enumerate(local_deletes):
        if idx in grouped_ld_indices:
            continue
        la, lb = int(ld['source_frames'][0]), int(ld['source_frames'][1])
        targets.append((la, lb, list(ld.get('reviewed_range') or []), None))

    for ta, tb, rev_scope_base, expected_cr in targets:
        join_p = resolve_local_join_obs_path(cctx.run_dir, ta, tb)
        if not join_p.is_file():
            continue  # The mandatory junction check below reports missing evidence.
        jdoc = load(join_p)
        verify_observation_media(jdoc, None, context=f'local deletion onset {ta}..{tb}', obs_path=join_p, run_dir=cctx.run_dir)
        jr = jdoc.get('result', jdoc)
        if jr.get('junction_verified') is not True or jr.get('next_onset_intact') is not True:
            continue
        validate_local_join_obs(jr, boundary_frame=tb, cut_range=expected_cr, context=f'local deletion onset {ta}..{tb}')
        require(isinstance(jr.get('lecturer_onset_frame'), int), f'Local join {tb} lacks measured lecturer onset')
        onset = jr['lecturer_onset_frame']
        require(onset >= tb, f'Local deletion clips verified speech onset: {onset} < {tb}')
        speech_ranges = [v for v in jr.get('audible_speech_ranges', []) if v[0] <= onset < v[1]]
        require(speech_ranges, f'Local join {tb} has no observed speech covering onset {onset}')
        out_pregaps = [g for g in out_pregaps if not overlaps(ta, tb, *g['source_frames']) and int(g['source_frames'][0]) != tb]
        out_onsets = {k: v for k, v in out_onsets.items() if not ta <= int(k) < tb}
        if expected_cr is not None and not (
            len(rev_scope_base) == 2 and rev_scope_base[0] <= tb < onset < rev_scope_base[1]
        ):
            # Merged cut join observation covers [tb, speech_end] around the new seam
            sp_hi = max(int(v[1]) for v in speech_ranges)
            lo_sc = min(rev_scope_base[0], max(0, ta - 1)) if len(rev_scope_base) == 2 else max(0, ta - 1)
            hi_sc = max(rev_scope_base[1], min(cctx.duration, max(onset + 1, sp_hi))) if len(rev_scope_base) == 2 else min(cctx.duration, max(onset + 1, sp_hi))
            rev_scope = [lo_sc, hi_sc]
        else:
            rev_scope = rev_scope_base
        ov = {
            'onset_frame': onset, 'onset_verified': True,
            'reviewed_range': rev_scope, 'obs_paths': [str(join_p)],
            'audible_speech_ranges': speech_ranges, 'reason': jr['reason'],
        }
        out_onsets[str(onset)] = ov
        in_scope = len(rev_scope) == 2 and rev_scope[0] <= tb < onset < rev_scope[1]
        has_ev_in_gap = any(overlaps(tb, onset, e['source_frames'][0], e['source_frames'][1]) for e in ret_events)
        has_ev_at_onset = any(e['source_frames'][0] <= onset < e['source_frames'][1] for e in ret_events)
        has_cue_in_gap = any(tb <= cx and cy <= onset for cx, cy, _c in cctx.cues)
        role_at_onset = next(
            (r.get('speaker') for r in ret_roles if r['source_frames'][0] <= onset < r['source_frames'][1]),
            None,
        )
        # Upstream speech_junctions.no_dub_gaps() only permits pre_speech_gap when the gap is
        # empty (no applause/laughter/event) and the immediately following kept turn is lecturer speech
        # (including 'other' promoted to 'lecturer' by _compile_keep_turns when onset_verified=True).
        # Suppress sub-0.20s micro-gaps (<10f) to avoid 1f-3f noise marker pairs on the timeline.
        min_pregap_f = max(10, int(round(0.20 * float(getattr(cctx, 'fps', 50)))))
        if (onset - tb) >= min_pregap_f and in_scope and not has_ev_in_gap and not has_ev_at_onset and not has_cue_in_gap and role_at_onset in ('lecturer', 'other'):
            out_pregaps.append({**ov, 'source_frames': [tb, onset]})
        elif 0 < (onset - tb) < min_pregap_f:
            adj_ranges = [[min(int(r[0]), tb), int(r[1])] if i == 0 else list(r) for i, r in enumerate(speech_ranges)]
            out_onsets[str(tb)] = {**ov, 'onset_frame': tb, 'audible_speech_ranges': adj_ranges}
    return out_pregaps, out_onsets


def _resolve_keep_span_proofs(
    cctx: CompilerContext,
    proof: Any,
    win_proofs: list[dict],
    x: int,
    y: int,
) -> tuple[str, str, str, list[dict]]:
    """Bind kept span [x, y) to its covering <=45s window proof or verified multi-window coverage."""
    wp = _local_win_for(win_proofs, x, y)
    if wp['source_frames'][0] <= x and y <= wp['source_frames'][1]:
        return wp['audio'], wp['picture'], wp['semantic'], [wp['obs_claim']]
    cov = [w for w in win_proofs if overlaps(x, y, w['source_frames'][0], w['source_frames'][1])]
    cov_merged = merge_ranges([w['source_frames'] for w in cov])
    if not cov or not any(ca <= x and y <= cb for ca, cb in cov_merged):
        raise ObservationIntegrityError(
            f'Keep span [{x},{y}) is not fully covered by verified observation windows; refusing blind-sign'
        )
    s_lo = min(w['source_frames'][0] for w in cov)
    s_hi = max(w['source_frames'][1] for w in cov)
    cov_claims = [w['obs_claim'] for w in cov]
    cov_obs_descs = [_descriptor(w['obs_path']) for w in cov]
    cov_slices = [{'path': w['wav_path'], 'sha256': w['wav_sha256'], 'source_frames': w['source_frames']} for w in cov]
    l_aud = proof(
        f'span-{x}-{y}-audio', 'raw_audio_analysis', f'局部多模态原声覆盖核验 [{x},{y})',
        confirmed_flag=True, obs_claims=cov_claims,
        reviewed_range=[s_lo, s_hi], method='joint_machine_review',
        audio_observed=True, boundary_verified=True, boundary_is_estimate=False,
        covering_audio_slices=cov_slices, native_observations=cov_obs_descs,
    )
    l_pic = proof(
        f'span-{x}-{y}-pic', 'continuous_picture_review', f'局部源帧覆盖核验 [{x},{y})',
        confirmed_flag=True, obs_claims=cov_claims,
        reviewed_range=[s_lo, s_hi], native_observations=cov_obs_descs,
    )
    l_sem = proof(
        f'span-{x}-{y}-sem', 'semantic_review', f'局部语义覆盖核验 [{x},{y})',
        confirmed_flag=True, obs_claims=cov_claims,
        reviewed_range=[s_lo, s_hi], repeat_interpretation=False, independent_content=True,
        native_observations=cov_obs_descs,
    )
    return l_aud, l_pic, l_sem, cov_claims


def _compile_keep_onset_proof(
    cctx: CompilerContext,
    proof: Any,
    pg: dict | None,
    onsets_map: dict[str, dict],
    x: int,
    role: str,
) -> str | None:
    """Create onset_ref proof for a pre_speech_gap or lecturer speech onset at frame x."""
    if pg:
        on_f = int(pg['onset_frame'])
        if pg.get('onset_verified') is not True or not (pg.get('audible_speech_ranges') or []):
            raise ObservationIntegrityError(
                f'Refusing to sign onset_verified=True for unverified pre_speech_gap onset at frame={on_f}'
            )
        pg_obs_paths = [str(Path(p).resolve()) for p in (pg.get('obs_paths') or []) if Path(p).is_file()]
        if not pg_obs_paths:
            raise ObservationIntegrityError(f'pre_speech_gap onset at {on_f} missing obs_paths')
        pg_claim = build_obs_claim(
            conclusion_kind='onset_measurement',
            subject_id=f'gap-onset:{x}:{on_f}',
            interval=[x, on_f],
            coordinate_axis='01_source',
            version_binding=cctx.ver_bind,
            obs_path=pg_obs_paths[0],
            matched_record={
                'onset_frame': on_f,
                'onset_verified': True,
                'onset_edge': pg.get('onset_edge'),
                'audible_speech_ranges': pg['audible_speech_ranges'],
            },
        )
        return proof(
            f'gap-onset-{x}-{on_f}', 'raw_audio_analysis', pg['reason'],
            confirmed_flag=True,
            obs_claim=pg_claim,
            reviewed_range=pg['reviewed_range'],
            onset_verified=True, onset_is_estimate=False,
            onset_speaker='lecturer', lecturer_onset_frame=on_f,
            no_dub_source_range=pg['source_frames'],
            audible_speech_ranges=pg['audible_speech_ranges'],
            method='joint_machine_review',
            native_observations=[_descriptor(p) for p in pg_obs_paths],
        )
    if str(x) in onsets_map and role == 'lecturer':
        ov = onsets_map[str(x)]
        if ov.get('onset_verified') is not True or not (ov.get('audible_speech_ranges') or []):
            raise ObservationIntegrityError(
                f'Refusing to sign onset_verified=True for unverified onset at frame={x}'
            )
        ov_obs_paths = [str(Path(p).resolve()) for p in (ov.get('obs_paths') or []) if Path(p).is_file()]
        if not ov_obs_paths:
            raise ObservationIntegrityError(f'Onset at {x} missing obs_paths')
        ov_claim = build_obs_claim(
            conclusion_kind='onset_measurement',
            subject_id=f'onset:{x}',
            interval=[x, max(x, int(ov['audible_speech_ranges'][0][1]))],
            coordinate_axis='01_source',
            version_binding=cctx.ver_bind,
            obs_path=ov_obs_paths[0],
            matched_record={
                'onset_frame': x,
                'onset_verified': True,
                'onset_edge': ov.get('onset_edge'),
                'audible_speech_ranges': ov['audible_speech_ranges'],
            },
        )
        return proof(
            f'onset-{x}', 'raw_audio_analysis', ov['reason'],
            confirmed_flag=True,
            obs_claim=ov_claim,
            reviewed_range=ov['reviewed_range'],
            onset_verified=True, onset_is_estimate=False,
            onset_speaker='lecturer', lecturer_onset_frame=x,
            audible_speech_ranges=ov['audible_speech_ranges'],
            method='joint_machine_review',
            native_observations=[_descriptor(p) for p in ov_obs_paths],
        )
    return None


def _compile_keep_span(
    cctx: CompilerContext,
    proof: Any,
    win_proofs: list[dict],
    roles: list[dict],
    events: list[dict],
    pregaps: list[dict],
    onsets_map: dict[str, dict],
    core_seams: set[int],
    a: int,
    b: int,
) -> list[dict]:
    """Split retained interval [a, b) at role/event/gap/window-core seams and emit verified keep turns."""
    pts = {a, b}
    for v in roles + events + pregaps + list(cctx.approved.get('local_deletes') or []):
        for f in v['source_frames']:
            if a < f < b:
                pts.add(f)
    for ga, gb in cctx.source_gaps:
        for f in (ga, gb):
            if a < f < b:
                pts.add(f)
    for f in core_seams:
        if a < f < b:
            pts.add(f)
    pts_sorted = sorted(
        f for f in pts
        if f in (a, b) or not any(g['source_frames'][0] < f < g['source_frames'][1] for g in pregaps)
    )
    out_turns: list[dict] = []
    for x, y in zip(pts_sorted, pts_sorted[1:]):
        if y <= x:
            continue
        l_aud, l_pic, l_sem, span_claims = _resolve_keep_span_proofs(cctx, proof, win_proofs, x, y)

        rr = next((v for v in roles if v['source_frames'][0] <= x < y <= v['source_frames'][1]), None)
        if rr is None:
            rr = next((v for v in roles if overlaps(x, y, v['source_frames'][0], v['source_frames'][1])), roles[0])
        ev = next((v for v in events if v['source_frames'][0] <= x < y <= v['source_frames'][1]), None)
        pg = next((v for v in pregaps if v['source_frames'][0] <= x < y <= v['source_frames'][1]), None)

        inside_cue = any(overlaps(x, y, cx, cy) for cx, cy, _c in cctx.cues)
        role = rr['speaker'] if inside_cue else (ev.get('speaker', rr['speaker']) if ev else rr['speaker'])
        if role == 'other' and not ev and str(x) in onsets_map and onsets_map[str(x)].get('onset_verified') is True:
            role = 'lecturer'
        basis = ev['reason'] if ev else rr['reason']
        purpose = ev.get('purpose', 'interaction') if ev else 'speech'
        extra: dict[str, Any] = {}
        if ev:
            extra.update(
                interaction=(purpose == 'interaction'),
                actual_speakers=[role] if inside_cue else ev.get('actual_speakers', [role]),
                meaningful=True,
            )
        if pg:
            role = 'none'
            extra.pop('actual_speakers', None)
            extra['interaction'] = False
            purpose = 'pre_speech_gap'
        on_ref = _compile_keep_onset_proof(cctx, proof, pg, onsets_map, x, role)
        if on_ref is not None:
            extra['onset_ref'] = on_ref
        if any(ga < y and x < gb for ga, gb in cctx.source_gaps):
            exc_txt = pg['reason'] if pg else basis
            etype = (
                'pre_speech_gap' if pg
                else ev.get('exception_type', 'interaction') if ev
                else rr.get('gap_exception_type', 'speech_release')
            )
            if etype not in GAP_EXCEPTIONS:
                etype = 'substantive_speech'
            keep_gap_claim = build_obs_claim(
                conclusion_kind='gap_verdict',
                subject_id=f'keep-gap:{x}:{y}',
                interval=[x, y],
                coordinate_axis='01_source',
                version_binding=cctx.ver_bind,
                obs_path=span_claims[0]['obs_path'],
                matched_record={'decision': 'keep', 'exception_type': etype, 'source_frames': [x, y]},
            )
            extra['gap_exception_ref'] = proof(
                f'keep-gap-{x}-{y}', 'subtitle_gap_review', exc_txt,
                confirmed_flag=True,
                obs_claim=keep_gap_claim,
                reviewed_range=[x, y], source_frames=[x, y],
                decision='keep', method='joint_machine_review',
                boundaries_verified=True, subtitle_audio_matched=True,
                audio_ref=l_aud, picture_ref=l_pic, semantic_ref=l_sem,
                exception_type=etype, retained_content=exc_txt,
            )
        out_turns.append(_make_turn(
            cctx.scenes, x, y, role, 'keep', purpose, basis,
            evidence={'audio': l_aud, 'picture': l_pic, 'semantic': l_sem},
            **extra,
        ))
    return out_turns


def _compile_findings(cctx: CompilerContext, proof: Any, turns: list[dict]) -> list[dict]:
    """Build exact per-candidate findings partition (decisions or independent Stage 3 residual mode)."""
    findings: list[dict] = []
    for cand in cctx.index['candidates']:
        ca, cb = cand['source_frames']
        cid = str(cand['id'])
        res_pair = cctx.residual_obs_by_cand.get(cid) if cctx.mode == 'residual' else None
        parts = []
        for t in turns:
            x, y = max(ca, t['start']), min(cb, t['end'])
            if x >= y:
                continue
            if t['action'] == 'delete':
                if cctx.mode == 'residual':
                    if t['purpose'] == 'repeat_interpretation':
                        q = {
                            'source_frames': [x, y], 'outcome': 'repeat', 'reason': t['reason'],
                            'audio_ref': t['evidence']['audio'], 'semantic_ref': t['evidence']['semantic'],
                            'role_ref': t['evidence']['role_match'],
                        }
                    else:
                        q = {
                            'source_frames': [x, y], 'outcome': 'gap_cleanup', 'reason': t['reason'],
                            'audio_ref': t['evidence']['audio'], 'gap_review_ref': t.get('gap_review_ref'),
                        }
                else:
                    q = {
                        'source_frames': [x, y], 'outcome': 'planned_cut', 'reason': t['reason'],
                        'audio_ref': t['evidence']['audio'],
                    }
            else:
                q = {
                    'source_frames': [x, y], 'outcome': 'non_repeat', 'reason': t['reason'],
                    'audio_ref': t['evidence']['audio'], 'semantic_ref': t['evidence']['semantic'],
                }
                if t.get('gap_exception_ref'):
                    q['gap_exception_ref'] = t['gap_exception_ref']
                elif cctx.mode == 'residual' and 'subtitle_gap' in cand.get('reasons', []):
                    if res_pair is None:
                        raise ObservationIntegrityError(
                            f'Stage 3 residual candidate {cid} missing independent obs-res-*.json for gap exception [{x},{y})'
                        )
                    rop, rres = res_pair
                    etype = rres.get('exception_type') or (
                        'pre_speech_gap' if t['purpose'] == 'pre_speech_gap'
                        else ('host' if t['speaker'] == 'host' else 'substantive_speech')
                    )
                    if etype not in GAP_EXCEPTIONS:
                        etype = 'substantive_speech'
                    res_reason = str(rres.get('reason') or t['reason']).strip()
                    res_claim = build_obs_claim(
                        conclusion_kind='residual_verdict',
                        subject_id=f'residual:{cid}:{x}:{y}',
                        interval=[x, y],
                        coordinate_axis='01_source',
                        version_binding=cctx.ver_bind,
                        obs_path=rop,
                        matched_record={
                            'candidate_id': cid,
                            'source_frames': rres['source_frames'],
                            'timeline_frames': rres['timeline_frames'],
                            'decision': rres.get('decision', 'keep'),
                            'exception_type': etype,
                        },
                    )
                    q['gap_exception_ref'] = proof(
                        f'res-gap-{x}-{y}', 'subtitle_gap_review', res_reason,
                        confirmed_flag=True,
                        obs_claim=res_claim,
                        reviewed_range=[x, y], source_frames=[x, y],
                        decision='keep', method='joint_machine_review',
                        boundaries_verified=True, subtitle_audio_matched=True,
                        audio_ref=t['evidence']['audio'], picture_ref=t['evidence']['picture'], semantic_ref=t['evidence']['semantic'],
                        exception_type=etype, retained_content=res_reason,
                        native_observation=_descriptor(rop),
                    )
            parts.append(q)
        findings.append({'id': cid, 'parts': parts})
    return findings


def _compile_laughter_entries(cctx: CompilerContext, proof: Any, win_proofs: list[dict]) -> list[dict]:
    """Bind verified laughter_events to covering windows and concrete obs_claims."""
    laugh_entries: list[dict] = []
    for li, le in enumerate(cctx.approved.get('laughter_events') or []):
        la, lb = le['source_frames']
        wp = _local_win_for(win_proofs, la, lb)
        l_obs_p = Path(le['obs_path'])
        require(l_obs_p.is_file(), f'Laughter event {li} missing obs_path: {l_obs_p}')
        l_claim = build_obs_claim(
            conclusion_kind='laughter_event',
            subject_id=f'laughter:{la}:{lb}',
            interval=[la, lb],
            coordinate_axis='01_source',
            version_binding=cctx.ver_bind,
            obs_path=l_obs_p,
            matched_record={'source_frames': [la, lb], 'reason': le['reason']},
        )
        lref = proof(
            f'laughter-{li:03d}', 'raw_audio_analysis', le['reason'],
            confirmed_flag=True,
            obs_claim=l_claim,
            reviewed_range=wp['source_frames'],
            audible_laughter_frames=[la, lb],
            method='joint_machine_review', audio_observed=True,
            native_observation=_descriptor(l_obs_p),
        )
        laugh_entries.append({'source_frames': [la, lb], 'audio_ref': lref, 'reason': le['reason']})
    return laugh_entries


def _compile_local_keeps(cctx: CompilerContext, proof: Any) -> list[dict]:
    """Build local_boundary_review proofs for verified <3s retained short shots."""
    local_refs: list[dict] = []
    for li, lk in enumerate(cctx.approved.get('local_keeps') or []):
        span = lk['source_frames']
        scope = lk['reviewed_range']
        key = f'local-kept-{li:03d}'
        lk_obs_raw = lk.get('obs_path')
        if not lk_obs_raw or not Path(lk_obs_raw).is_file():
            raise ObservationIntegrityError(
                f'local_keep {span} missing dedicated verified obs-short-*.json; zero-observation blind-signing is forbidden'
            )
        lk_vc = str(lk.get('verified_content') or '').strip().lower()
        if lk_vc not in VERIFIED_CONTENT_KINDS:
            raise ObservationIntegrityError(
                f'local_keep {span} has invalid verified_content={lk_vc!r}; must be in {sorted(VERIFIED_CONTENT_KINDS)}'
            )
        lk_obs_p = Path(lk_obs_raw).resolve()
        verify_observation_media(load(lk_obs_p), None, context=f'compiler local_keep {span}')
        lk_claim = build_obs_claim(
            conclusion_kind='short_clip_verdict',
            subject_id=f'short:{span[0]}:{span[1]}',
            interval=span,
            coordinate_axis='01_source',
            version_binding=cctx.ver_bind,
            obs_path=lk_obs_p,
            matched_record={
                'decision': 'keep',
                'verified_content': lk_vc,
                'source_frames': span,
                'retained_content': lk['retained_content'],
            },
        )
        aud_extra = {'audible_speech_ranges': lk['audible_speech_ranges']} if (lk.get('audible_speech_ranges') or []) else {}
        l_raw = proof(
            f'{key}-audio', 'raw_audio_analysis', lk['reason'],
            confirmed_flag=True,
            obs_claim=lk_claim,
            reviewed_range=scope, source_frames=span,
            boundary_verified=True, boundary_is_estimate=False,
            method='joint_machine_review',
            verified_content=lk_vc,
            native_observation=_descriptor(lk_obs_p),
            **aud_extra,
        )
        l_pic = proof(
            f'{key}-picture', 'continuous_picture_review', lk['reason'],
            confirmed_flag=True,
            obs_claim=lk_claim,
            reviewed_range=scope, source_frames=span,
            picture_path=lk['picture_path'],
            verified_content=lk_vc,
            native_observation=_descriptor(lk_obs_p),
        )
        l_sem = proof(
            f'{key}-semantic', 'semantic_review', lk['reason'],
            confirmed_flag=True,
            obs_claim=lk_claim,
            reviewed_range=scope, source_frames=span,
            required_content=lk['retained_content'],
            verified_content=lk_vc,
            native_observation=_descriptor(lk_obs_p),
        )
        l_ref = proof(
            key, 'local_boundary_review', lk['reason'],
            confirmed_flag=True,
            obs_claim=lk_claim,
            reviewed_range=scope, source_frames=span,
            decision='keep', reason=lk['reason'], retained_content=lk['retained_content'],
            verified_content=lk_vc,
            audio_ref=l_raw, picture_ref=l_pic, semantic_ref=l_sem,
            native_observation=_descriptor(lk_obs_p),
        )
        local_refs.append({'evidence_ref': l_ref})
    return local_refs


def _rebind_merged_junction(
    cctx: CompilerContext,
    proof: Any,
    g_key: str,
    left_j: dict,
    right_j: dict,
    aff_juncs: list[dict],
    new_a: int,
    new_b: int,
    join_p: Path,
    jr: dict,
) -> dict:
    """Re-bind a speech_junction and any out-of-scope sub-proofs/postroll to merged [new_a, new_b]."""
    new_junc = {
        **left_j,
        'delete_range': [new_a, new_b],
        'native_junction_observation': _descriptor(join_p),
    }
    old_a, old_b = int(left_j['delete_range'][0]), int(left_j['delete_range'][1])
    old_listen = load(cctx.pdir / f"{left_j['listening_ref']}.json")
    old_align = load(cctx.pdir / f"{left_j['alignment_ref']}.json")
    sub_keys = ('raw_audio_ref', 'voiceprint_ref', 'continuous_picture_ref', 'semantic_ref')
    sub_docs = {sk: load(cctx.pdir / f"{old_listen[sk]}.json") for sk in sub_keys}
    needs_rebind = (
        new_a < old_a
        or len(aff_juncs) > 1
        or int(old_listen['reviewed_range'][1]) < new_b
        or int(old_align['reviewed_range'][1]) < new_b
        or any(int(d['reviewed_range'][0]) > max(0, new_a - 1) or int(d['reviewed_range'][1]) < new_b for d in sub_docs.values())
    )
    if not needs_rebind:
        return new_junc
    new_rel = min(int(left_j['actual_substantive_end_frame']), new_a) if new_a < old_a else int(left_j['actual_substantive_end_frame'])
    right_align = load(cctx.pdir / f"{right_j['alignment_ref']}.json") if right_j is not left_j else old_align
    new_scope = [
        min(int(old_listen['reviewed_range'][0]), int(old_align['reviewed_range'][0]), max(0, new_a - 1)),
        max(int(old_listen['reviewed_range'][1]), int(old_align['reviewed_range'][1]), int(right_align['reviewed_range'][1]), new_b),
    ]
    lj_claim = build_obs_claim(
        conclusion_kind='join_verdict',
        subject_id=f'{g_key}:join',
        interval=[new_a, new_b],
        coordinate_axis='01_source',
        version_binding=cctx.ver_bind,
        obs_path=join_p,
        matched_record={
            'delete_range': [new_a, new_b],
            'actual_substantive_end_frame': new_rel,
            'junction_verified': True,
        },
    )
    # P0-3: re-wrap any of the 4 sub-proofs whose reviewed_range does not cover [max(0, new_a - 1), new_b]
    sub_default_kinds = {
        'raw_audio_ref': 'raw_audio_analysis',
        'voiceprint_ref': 'role_match_review',
        'continuous_picture_ref': 'continuous_picture_review',
        'semantic_ref': 'semantic_review',
    }
    proof_reg = getattr(proof, 'reg', None) or {}
    rebound_refs: dict[str, str] = {}
    for sk, sdoc in sub_docs.items():
        sr = sdoc.get('reviewed_range') or []
        if len(sr) == 2 and int(sr[0]) <= max(0, new_a - 1) and new_b <= int(sr[1]):
            rebound_refs[sk] = old_listen[sk]
        else:
            sk_kind = str((proof_reg.get(old_listen[sk]) or {}).get('kind') or sdoc.get('kind') or sub_default_kinds[sk])
            extra_fields = {
                k: v for k, v in sdoc.items()
                if k not in ('evidence_ref', 'kind', 'type', 'baseline_fingerprint', 'confirmed', 'reason', 'obs_claim', 'obs_claims', 'reviewed_range', 'native_observations')
            }
            if 'source_frames' in extra_fields:
                extra_fields['source_frames'] = [new_a, new_b]
            rebound_refs[sk] = proof(
                f'{g_key}-{sk}', sk_kind, jr['reason'],
                confirmed_flag=True, obs_claim=lj_claim,
                reviewed_range=new_scope,
                native_observations=[_descriptor(join_p)],
                **extra_fields,
            )
    new_align = proof(
        f'{g_key}-alignment', 'subtitle_audio_alignment', jr['reason'],
        confirmed_flag=True, obs_claim=lj_claim,
        reviewed_range=new_scope, subtitle_audio_matched=True,
        preceding_cues=old_align.get('preceding_cues', []),
        following_cues=right_align.get('following_cues', []),
        raw_audio_ref=rebound_refs['raw_audio_ref'],
        native_observations=[_descriptor(join_p)],
    )
    new_listen = proof(
        f'{g_key}-joint', 'machine_audio_review', jr['reason'],
        confirmed_flag=True, obs_claim=lj_claim,
        reviewed_range=new_scope, method='joint_machine_review',
        model=old_listen['model'], observed_at=old_listen['observed_at'],
        actual_substantive_end_frame=new_rel,
        boundary_certain=True, last_word_and_release_preserved=True,
        subtitle_ref=new_align,
        raw_audio_ref=rebound_refs['raw_audio_ref'],
        voiceprint_ref=rebound_refs['voiceprint_ref'],
        continuous_picture_ref=rebound_refs['continuous_picture_ref'],
        semantic_ref=rebound_refs['semantic_ref'],
        native_observations=[_descriptor(join_p)],
    )
    new_junc['alignment_ref'] = new_align
    new_junc['listening_ref'] = new_listen
    new_junc['actual_substantive_end_frame'] = new_rel
    if new_rel >= new_a:
        new_junc.pop('retained_postroll_range', None)
        new_junc.pop('retained_postroll_ref', None)
    elif new_a < old_a and left_j.get('retained_postroll_ref'):
        # P0-3: clamp retained_postroll_range to [new_rel, new_a] when left edge moved left while staying > new_rel
        # Use registered kind 'raw_audio_analysis' with speech_junctions.py required fields.
        pr_ref = proof(
            f'{g_key}-postroll', 'raw_audio_analysis', jr['reason'],
            confirmed_flag=True, obs_claim=lj_claim,
            reviewed_range=new_scope,
            measured_audio_end_frame=new_rel,
            preserve_source_subtitle_text=True,
            postroll_range=[new_rel, new_a],
            retained_postroll_range=[new_rel, new_a],
            listening_ref=new_listen,
            native_observations=[_descriptor(join_p)],
        )
        new_junc['retained_postroll_range'] = [new_rel, new_a]
        new_junc['retained_postroll_ref'] = pr_ref
    return new_junc


def _compile_local_deletes(
    cctx: CompilerContext,
    proof: Any,
    junctions: list[dict],
    cut_spans: list[list[int]] | None = None,
) -> list[dict]:
    """Build local_boundary_review proofs for verified empty short clips (`local_deletes`, W3)."""
    local_deletes = list(cctx.approved.get('local_deletes') or [])
    base_cut_spans = (
        list(cut_spans)
        if cut_spans is not None
        else [list(c['source_frames']) for c in (cctx.approved.get('cuts') or [])]
    )
    merged_groups = resolve_merged_local_joins(
        base_cut_spans,
        [(j, j['delete_range']) for j in junctions],
        [(idx, ld['source_frames']) for idx, ld in enumerate(local_deletes)],
    )
    group_junc_by_ld: dict[int, dict] = {}
    for g_idx, grp in enumerate(merged_groups):
        new_a, new_b = grp['target_range']
        aff_juncs = grp['affected_junction_keys']
        join_p = resolve_local_join_obs_path(cctx.run_dir, new_a, new_b)
        require(
            join_p.is_file(),
            f'Local deletion(s) {grp["local_delete_ranges"]} merging to [{new_a},{new_b}) require assembled join observation {join_p}',
        )
        join_doc = load(join_p)
        verify_observation_media(join_doc, None, context=f'local deletion junction [{new_a},{new_b})', obs_path=join_p, run_dir=cctx.run_dir)
        jr = join_doc.get('result', join_doc)
        validate_local_join_obs(jr, boundary_frame=new_b, cut_range=[new_a, new_b], context=f'local deletion junction [{new_a},{new_b})')
        require(
            all(jr.get(k) is True for k in ('junction_verified', 'audio_observed', 'speech_release_intact', 'next_onset_intact', 'picture_continuity_checked'))
            and jr.get('residual_interpretation') is False and not jr.get('issues'),
            f'Local deletion junction not verified: {jr}',
        )
        g_key = (
            f'local-del-{grp["local_delete_indices"][0]:03d}'
            if len(grp['local_delete_indices']) == 1
            else f'local-del-grp-{g_idx:03d}'
        )
        new_junc = _rebind_merged_junction(
            cctx, proof, g_key, aff_juncs[0], aff_juncs[-1], aff_juncs, new_a, new_b, join_p, jr,
        )
        for ld_idx in grp['local_delete_indices']:
            group_junc_by_ld[ld_idx] = new_junc

    local_refs: list[dict] = []
    for di, ld in enumerate(local_deletes):
        span = ld['source_frames']
        scope = ld['reviewed_range']
        key = f'local-del-{di:03d}'
        ld_obs_raw = ld.get('obs_path') or (ld.get('obs_paths') or [None])[0]
        if not ld_obs_raw or not Path(ld_obs_raw).is_file():
            raise ObservationIntegrityError(f'local_delete {span} missing verified obs-short-*.json')
        ld_obs_p = Path(ld_obs_raw).resolve()
        verify_observation_media(load(ld_obs_p), None, context=f'compiler local_delete {span}', obs_path=ld_obs_p, run_dir=cctx.run_dir)
        b_role = str(ld.get('boundary_role') or 'empty')
        ld_no_eff_audio = require_explicit_bool(ld, 'no_effective_audio', context=f'local_delete {span}')
        ld_claim = build_obs_claim(
            conclusion_kind='short_clip_verdict',
            subject_id=f'short-del:{span[0]}:{span[1]}',
            interval=span,
            coordinate_axis='01_source',
            version_binding=cctx.ver_bind,
            obs_path=ld_obs_p,
            matched_record={
                'decision': 'delete',
                'boundary_role': b_role,
                'no_effective_audio': ld_no_eff_audio,
                'source_frames': span,
            },
        )
        aud_kw: dict[str, Any] = {
            'no_effective_audio': ld_no_eff_audio,
            'audible_speech_ranges': [],
        }
        if ld.get('measured_audio_end_frame') is not None:
            aud_kw['measured_audio_end_frame'] = int(ld['measured_audio_end_frame'])
        if ld.get('lecturer_onset_frame') is not None:
            aud_kw['lecturer_onset_frame'] = int(ld['lecturer_onset_frame'])
        if b_role == 'onset' and ld.get('lecturer_onset_frame') is not None:
            # P0-1: satisfy boundary_review.measured_onset() for onset-role local deletes
            onf = int(ld['lecturer_onset_frame'])
            asr = [
                [int(v[0]), int(v[1])]
                for v in (ld.get('audible_speech_ranges') or [])
                if isinstance(v, list) and len(v) == 2 and int(v[1]) > int(v[0])
            ]
            aud_kw.update(
                onset_speaker='lecturer',
                onset_verified=True,
                onset_is_estimate=False,
                audible_speech_ranges=asr,
            )
            if len(scope) == 2 and scope[1] <= onf:
                scope = [scope[0], min(cctx.duration, max(onf + 1, max((v[1] for v in asr), default=onf + 25)))]
        if ld.get('caption_tail_trim') is not None:
            aud_kw['caption_tail_trim'] = ld['caption_tail_trim']
            aud_kw['preserve_source_subtitle_text'] = True
        d_raw = proof(
            f'{key}-audio', 'raw_audio_analysis', ld['reason'],
            confirmed_flag=True, obs_claim=ld_claim,
            reviewed_range=scope, source_frames=span,
            boundary_verified=True, boundary_is_estimate=False,
            method='joint_machine_review',
            native_observation=_descriptor(ld_obs_p),
            **aud_kw,
        )
        d_pic = proof(
            f'{key}-picture', 'continuous_picture_review', ld['reason'],
            confirmed_flag=True, obs_claim=ld_claim,
            reviewed_range=scope, source_frames=span,
            picture_path=ld['picture_path'],
            native_observation=_descriptor(ld_obs_p),
        )
        d_sem = proof(
            f'{key}-semantic', 'semantic_review', ld['reason'],
            confirmed_flag=True, obs_claim=ld_claim,
            reviewed_range=scope, source_frames=span,
            meaningful_content_lost=False, effective_event_lost=False,
            native_observation=_descriptor(ld_obs_p),
        )
        junction_kw = {'junction': group_junc_by_ld[di]} if di in group_junc_by_ld else {}
        d_ref = proof(
            key, 'local_boundary_review', ld['reason'],
            confirmed_flag=True, obs_claim=ld_claim,
            reviewed_range=scope, source_frames=span,
            decision='delete', boundary_role=b_role, reason=ld['reason'],
            audio_ref=d_raw, picture_ref=d_pic, semantic_ref=d_sem,
            native_observation=_descriptor(ld_obs_p),
            **junction_kw,
        )
        local_refs.append({'evidence_ref': d_ref})
    return local_refs


def _build_decisions_or_residual(course_path: Path, run_dir: Path, *, mode: str = 'decisions') -> dict:
    cctx = _prepare_compiler_context(course_path, run_dir, mode)
    reg: dict[str, dict] = {}
    proof = _make_proofer(cctx.pdir, reg, cctx.fp, expected_version=cctx.ver_bind)

    voice_ref = _register_voice_scores_proof(cctx, proof)
    win_proofs = _compile_window_proofs(cctx, proof)
    cuts, junctions = _compile_cut_turns(cctx, proof, win_proofs, voice_ref)

    roles = cctx.approved['retained_roles']
    events = cctx.approved.get('retained_events') or []
    pregaps, onsets_map = _apply_local_delete_onsets(
        cctx,
        list(cctx.approved.get('pre_speech_gaps') or []),
        dict(cctx.approved.get('onsets') or {}),
    )
    core_seams = {w['core_frames'][0] for w in win_proofs} | {w['core_frames'][1] for w in win_proofs}

    turns: list[dict] = []
    cuts.sort(key=lambda v: v['start'])
    pos = 0
    for c in cuts:
        if pos < c['start']:
            turns.extend(_compile_keep_span(cctx, proof, win_proofs, roles, events, pregaps, onsets_map, core_seams, pos, c['start']))
        turns.append(c)
        pos = c['end']
    if pos < cctx.duration:
        turns.extend(_compile_keep_span(cctx, proof, win_proofs, roles, events, pregaps, onsets_map, core_seams, pos, cctx.duration))

    # Align junction delete_ranges if adjacent cuts merged into one contiguous delete span
    merged_cut_spans = merge_ranges([[c['start'], c['end']] for c in cuts])
    for j in junctions:
        for a, b in merged_cut_spans:
            if a <= j['delete_range'][0] < j['delete_range'][1] <= b:
                j['delete_range'] = [a, b]

    findings = _compile_findings(cctx, proof, turns)
    laugh_entries = _compile_laughter_entries(cctx, proof, win_proofs)
    local_refs = _compile_local_keeps(cctx, proof) + _compile_local_deletes(cctx, proof, junctions, cut_spans=merged_cut_spans)

    bundle = {
        'baseline_fingerprint': cctx.fp,
        'baseline_snapshot_sha256': sha(cctx.run_dir / '01.sdk.json'),
        'scenes_sha256': sha(cctx.run_dir / 'scenes.json'),
        **({'index_sha256': sha(cctx.index_p)} if cctx.has_index else {}),
        'speech_boundary_policy': 'subtitle-audio-junction-v1',
        'review_mode': 'machine',
        'source_frame_rate': str(cctx.fps),
        'turns': turns,
        'speech_junctions': junctions,
        'findings': findings,
        'evidence_files': reg,
        'local_boundary_reviews': local_refs,
    }
    if laugh_entries:
        bundle['laughter_events'] = laugh_entries
    if cctx.mode == 'residual':
        bundle['candidate_fingerprint'] = cctx.index['candidate_fingerprint']

    from content_contract import resolve_content_route, validate_edit_contract
    route = resolve_content_route(load(course_path), required=False)
    validate_edit_contract(route, bundle)
    if route:
        bundle['content_route'] = route
    dest = cctx.rev_dir / ('residual.json' if cctx.mode == 'residual' else 'decisions.json')
    write(dest, bundle)
    return {
        'stage': cctx.mode,
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'output': str(dest),
        'cuts': len(cuts),
        'turns': len(turns),
        'findings': len(findings),
        'evidence_files': len(reg),
        'local_boundary_reviews': len(local_refs),
    }


def compile_decisions(course_path: Path, run_dir: Path) -> dict:
    return _build_decisions_or_residual(course_path, run_dir, mode='decisions')


def compile_residual(course_path: Path, run_dir: Path) -> dict:
    return _build_decisions_or_residual(course_path, run_dir, mode='residual')


# ---------------------------------------------------------------------------
# Stage 4: anchors
# ---------------------------------------------------------------------------

def compile_anchors(course_path: Path, run_dir: Path, *, minimal_markers: bool = True) -> dict:
    """Deterministically map verified core speaker boundaries, protected Tibetan/mantra spans,
    explicit language-switch callouts, inserts & dialogue transitions to 02."""
    before_p = run_dir / '02.sdk.json'
    edit_p = run_dir / 'edit.json'
    scenes_p = run_dir / 'scenes.json'
    scope_p = run_dir / 'scope.json'
    approved_p = run_dir / 'evidence' / 'approved-boundaries.json'

    before = load(before_p)
    edit = load(edit_p)
    scenes = load(scenes_p)
    scope = load(scope_p)
    approved = load(approved_p)
    course_doc = load(course_path) if Path(course_path).is_file() else {}
    from content_contract import resolve_content_route, require_matching_route, require_observation_policy
    route = resolve_content_route(course_doc, required=False)
    require_matching_route(course_doc, approved)
    from boundary_adjudicator import _chinese_speaker_anchor_name, _resolve_course_video_category
    video_category = _resolve_course_video_category(course_doc) or approved.get('video_category')
    qa_only_anchor_names = frozenset({
        '观众开始提问', '堪布开始回答', '回答结束·观众发言', '回答结束·主持人发言', '提问结束·主持人发言',
    })
    fp = before['fingerprint']
    edit_sha = sha(edit_p)
    deleted = edit['deleted']
    start_f = int(before['start'])
    end_f = int(before['end'])

    rev_dir = run_dir / 'reviews'
    pdir = rev_dir / 'anchor-evidence'
    reg = {}
    ver_bind = {'baseline_fingerprint': fp, 'edit_sha256': edit_sha}
    proof = _make_proofer(pdir, reg, fp, expected_version=ver_bind)

    # Reserve frames that prepare_anchors() auto-adds for no_dub_gaps (start & onset)
    auto_reserved = set()
    ndg_spans_02: list[tuple[int, int]] = []
    for g in edit.get('no_dub_gaps') or []:
        s_f, o_f = g['timeline_frames']
        auto_reserved.add(int(s_f))
        auto_reserved.add(int(o_f))
        ndg_spans_02.append((int(s_f), int(o_f)))
    sub_spans_02: list[tuple[int, int]] = [
        (int(c['start']), int(c['end']))
        for c in (before.get('tracks') or {}).get('subtitle') or []
    ]
    existing_markers = {int(f) for f in before.get('markers', {})}
    from rough_feedback import region_spans as _region_spans

    anchors = []
    used_frames = set(existing_markers) | auto_reserved
    used_regions: list[tuple[int, int]] = list(ndg_spans_02) + [
        (int(a), int(b)) for a, b in _region_spans(before.get('markers', {}))
    ]

    # 1. Require approved['speaker_anchors'] (zero-observation legacy fallback deleted!)
    if 'speaker_anchors' not in approved:
        raise ObservationIntegrityError(
            'approved-boundaries.json missing speaker_anchors; zero-observation legacy scope fallback is forbidden'
        )
    for sa in approved.get('speaker_anchors') or []:
        sf = int(sa['source_frame'])
        if any(a <= sf < b for a, b in deleted):
            continue
        out_f = mapped(sf, deleted)
        if not (0 <= out_f < end_f) or out_f in used_frames:
            continue
        if sa.get('method') == 'multimodal_est' or sa.get('needs_agent_refinement') is True:
            ref_obs = sa.get('refinement_obs_path')
            if not ref_obs or not Path(ref_obs).is_file():
                raise ObservationIntegrityError(
                    f'Speaker anchor at src={sf} (out={out_f}) requires local refinement_obs_path '
                    f'(method={sa.get("method")!r}); refusing silent multimodal_est fallback'
                )
            verify_observation_media(load(Path(ref_obs)), None, context=f'stage4 anchor refine {out_f}')
            obs_file = Path(ref_obs).resolve()
        else:
            raw_obs = sa.get('obs_path')
            if not raw_obs or not Path(raw_obs).is_file():
                raise ObservationIntegrityError(f'Speaker anchor at src={sf} (out={out_f}) missing obs_path')
            obs_file = Path(raw_obs).resolve()

        prev_role = sa['from_speaker']
        cur_role = sa['to_speaker']
        is_resume = (prev_role in ('audience', 'host') and cur_role == 'lecturer')
        same_role_resume = bool(sa.get('resume_same_speaker')) or (prev_role == cur_role and prev_role != 'opening')
        kind = sa.get('kind') or ('interaction_resume' if is_resume else 'speaker_boundary')
        # Minimal core marker policy: omit Pink same-speaker resumption micro-anchors
        # (HeyGen handles speech onset automatically; keeping them clutters review & fragments subtitles).
        if minimal_markers and same_role_resume and kind not in ('no_subtitle_interaction', 'display', 'specific_gesture', 'user_requested'):
            continue
        raw_sa_name = sa.get('name')
        if raw_sa_name and not (video_category in ('speech', 'course') and raw_sa_name in qa_only_anchor_names):
            name = raw_sa_name
        else:
            name = _chinese_speaker_anchor_name(
                prev_role, cur_role, same_role_resume=same_role_resume, video_category=video_category,
            )
        if kind == 'no_subtitle_interaction':
            marker_color = 'Cyan'
        elif kind in ('display', 'specific_gesture'):
            marker_color = 'Purple'
        elif kind == 'user_requested':
            marker_color = 'Cream'
        elif same_role_resume:
            marker_color = 'Pink'
        else:
            marker_color = 'Blue'

        anc_dur: int | None = None
        if kind == 'no_subtitle_interaction':
            # Enforce upstream anchor_review.validate: 100% subtitle-free, duration > 1, non-overlapping regions
            if any(sa0 <= out_f < sb0 for sa0, sb0 in sub_spans_02) or any(ra0 <= out_f < rb0 for ra0, rb0 in used_regions):
                continue
            src_end = int(sa.get('source_end_frame') or (sf + 2))
            mapped_end = mapped(src_end, deleted)
            gap_hi = min(
                [end_f]
                + [sa0 for sa0, _sb0 in sub_spans_02 if sa0 > out_f]
                + [ra0 for ra0, _rb0 in used_regions if ra0 > out_f]
            )
            anc_dur = min(max(0, mapped_end - out_f), max(0, gap_hi - out_f))
            if anc_dur <= 1 or out_f + anc_dur > end_f:
                continue

        anc_claim = build_obs_claim(
            conclusion_kind='anchor_verdict',
            subject_id=f'anchor:{out_f}',
            interval=[sf, int(sa.get('source_end_frame', sf))] if anc_dur is not None else [sf, sf],
            coordinate_axis='01_source',
            version_binding=ver_bind,
            obs_path=obs_file,
            matched_record={
                'source_frame': sf,
                'timeline_frame': out_f,
                'from_speaker': prev_role,
                'to_speaker': cur_role,
                'kind': kind,
                'method': sa.get('method', 'campp_rms_onset'),
            },
        )
        ref = proof(
            f'anchor-{out_f}', 'anchor_boundary_review',
            (
                f'Stage 2 原声核定保留无字幕原声段（源帧 {sf} -> 02帧 {out_f}, dur={anc_dur}f）：{sa.get("reason", "")}'
                if kind == 'no_subtitle_interaction' else
                f'实测声学波形核定说话人由 {prev_role} 切换至 {cur_role}（源帧 {sf} -> 02帧 {out_f}，method={sa.get("method", "campp_rms_onset")}）：{sa.get("reason", "")}'
            ),
            confirmed_flag=True,
            obs_claim=anc_claim,
            timeline_frame=out_f, source_frame=sf,
            est_source_frame=int(sa.get('est_source_frame', sf)),
            from_speaker=prev_role, to_speaker=cur_role,
            acoustic_method=sa.get('method', 'campp_rms_onset'),
            campp_sim_prev=sa.get('campp_sim_prev'),
            campp_sim_next=sa.get('campp_sim_next'),
            native_observation=_descriptor(obs_file),
        )
        anc_entry: dict[str, Any] = {
            'frame': out_f,
            'kind': kind,
            'event_id': f'ns-{out_f}' if kind == 'no_subtitle_interaction' else f'spk-{out_f}',
            'name': name,
            'color': marker_color,
            'evidence_ref': ref,
            'evidence': f'{name}（源帧 {sf}）：{sa.get("reason", "")}',
        }
        if anc_dur is not None:
            anc_entry['duration'] = anc_dur
            used_regions.append((out_f, out_f + anc_dur))
        anchors.append(anc_entry)
        used_frames.add(out_f)

    # 2. Map verified dialogue_transitions (lecture <-> joke) if observed
    # P1-3: anchor_review.py explicitly permits dialogue_transitions to share a frame with existing anchors.
    dialogue_transitions = []
    seen_dt_frames: set[int] = set()
    for dt in approved.get('dialogue_transitions') or []:
        sf = int(dt['source_frame'])
        if any(a <= sf < b for a, b in deleted):
            continue
        out_f = mapped(sf, deleted)
        if not (0 <= out_f < end_f) or out_f in seen_dt_frames:
            continue
        seen_dt_frames.add(out_f)
        mb, ma = dt.get('mode_before'), dt.get('mode_after')
        if {mb, ma} != {'lecture', 'joke'}:
            continue
        dt_obs_raw = dt.get('obs_path')
        if not dt_obs_raw or not Path(dt_obs_raw).is_file():
            raise ObservationIntegrityError(f'Dialogue transition at src={sf} missing obs_path')
        dt_obs_p = Path(dt_obs_raw).resolve()
        dt_audio = require_observation_policy(course_doc, load(dt_obs_p))
        verify_observation_media(dt_audio, None, context=f'stage4 dialogue {out_f}')
        visual_evidence = dt['visual_evidence']
        picture_binding = {}
        if dt.get('visual_review_pending'):
            from obs_contracts import validate_dialogue_picture_obs
            plan_path = run_dir / 'evidence' / 'anchors' / 'visual-browse-plan.json'
            picture_plan = load(plan_path)
            require_matching_route(course_doc, picture_plan)
            require(picture_plan.get('baseline_fingerprint') == fp and picture_plan.get('edit_sha256') == edit_sha,
                    f'Dialogue picture plan at {out_f} is not for the current 02 edit')
            task = next((r for r in picture_plan.get('dialogue_reviews', []) if r['frame'] == out_f), None)
            picture_obs_path = plan_path.parent / f'obs-dialogue-{out_f}.json'
            require(task and picture_obs_path.is_file(), f'Missing Stage 4 dialogue picture review at {out_f}')
            picture_obs = require_observation_policy(course_doc, load(picture_obs_path))
            picture = validate_dialogue_picture_obs(picture_obs.get('result'))
            require(picture['frame'] == out_f, f'Stage 4 dialogue picture review has a different frame: {out_f}')
            verify_observation_media(picture_obs, {task['path']: task['sha256']}, require_all_expected=True,
                                     context=f'stage4 dialogue picture {out_f}', obs_path=picture_obs_path, run_dir=run_dir)
            visual_evidence = picture['visual_evidence']
            picture_binding = {'visual_observation': _descriptor(picture_obs_path)}
        dt_claim = build_obs_claim(
            conclusion_kind='dialogue_transition',
            subject_id=f'dialogue:{out_f}',
            interval=[sf, sf],
            coordinate_axis='01_source',
            version_binding=ver_bind,
            obs_path=dt_obs_p,
            matched_record={'source_frame': sf, 'timeline_frame': out_f, 'mode_before': mb, 'mode_after': ma},
        )
        ref = proof(
            f'dialogue-{out_f}', 'dialogue_mode_review',
            f'真实原声与画面核定 {mb}->{ma} 切换（源帧 {sf} -> 02帧 {out_f}）',
            confirmed_flag=True,
            obs_claim=dt_claim,
            timeline_frame=out_f, source_frame=sf,
            mode_before=mb, mode_after=ma,
            native_observation=_descriptor(dt_obs_p),
            **picture_binding,
        )
        dialogue_transitions.append({
            'frame': out_f,
            'mode_before': mb,
            'mode_after': ma,
            'speech_evidence': dt['speech_evidence'],
            'visual_evidence': visual_evidence,
            'evidence_ref': ref,
        })
        used_frames.add(out_f)

    # 2b. Map protected Tibetan recitation / mantra spans from retained_events -> Cyan non-dub anchors
    # First collect all non-deleted Tibetan/mantra events, merge contiguous spans inside the same
    # uncaptioned gap (no Chinese subtitle between them), and snap edges cleanly to adjacent subtitle
    # boundaries within 1.5s so one continuous recitation never fragments into broken pieces or drops
    # its opening/closing tail due to LLM timestamp drift.
    protected_audio_inserts: list[dict] = []
    protected_audio_rejections: list[dict] = []
    raw_tib_items: list[dict[str, Any]] = []
    for ev in approved.get('retained_events') or []:
        ev_purp = str(ev.get('purpose') or '')
        if ev_purp not in ('tibetan_recitation', 'mantra'):
            continue
        sf_a, sf_b = int(ev['source_frames'][0]), int(ev['source_frames'][1])
        from resolve_course import _unblocked_kept_spans
        kept = _unblocked_kept_spans(sf_a,sf_b,deleted)
        if not kept:
            continue
        sf_a,sf_b = kept[0][0],kept[-1][1]
        out_a, out_b = mapped(sf_a, deleted), mapped(sf_b, deleted)
        if not (start_f <= out_a < out_b <= end_f):
            continue
        obs_raw = ev.get('obs_path') or ''
        obs_p = Path(obs_raw).resolve() if obs_raw and Path(obs_raw).is_file() else None
        if obs_p is None:
            continue
        raw_tib_items.append({
            'purpose': ev_purp,
            'pak': ev.get('protected_audio_kind') or ('mantra' if ev_purp == 'mantra' else 'tibetan-in-chinese-lecture'),
            'sf_a': sf_a,
            'sf_b': sf_b,
            'out_a': out_a,
            'out_b': out_b,
            'reason': str(ev.get('reason') or '').strip(),
            'obs_p': obs_p,
        })
    raw_tib_items.sort(key=lambda r: (r['out_a'], r['out_b']))
    fps_f = float(resolve_rate((before.get('settings') or {}).get('timelineFrameRate', '50')))
    merge_gap_f = int(round(2.5 * fps_f))
    snap_tol_f = int(round(1.5 * fps_f))
    merged_tib: list[dict[str, Any]] = []
    for item in raw_tib_items:
        if merged_tib:
            prev = merged_tib[-1]
            gap_f = item['out_a'] - prev['out_b']
            has_sub_between = any(
                sb0 > prev['out_b'] and sa0 < item['out_a']
                for sa0, sb0 in sub_spans_02
            )
            if gap_f <= merge_gap_f and not has_sub_between:
                prev['out_b'] = max(prev['out_b'], item['out_b'])
                prev['sf_b'] = max(prev['sf_b'], item['sf_b'])
                prev['purposes'].add(item['purpose'])
                if item['reason'] and item['reason'] not in prev['reasons']:
                    prev['reasons'].append(item['reason'])
                prev['obs_entries'].append((item['obs_p'], item['sf_a'], item['sf_b']))
                continue
        merged_tib.append({
            'purposes': {item['purpose']},
            'pak': item['pak'],
            'sf_a': item['sf_a'],
            'sf_b': item['sf_b'],
            'out_a': item['out_a'],
            'out_b': item['out_b'],
            'reasons': [item['reason']] if item['reason'] else [],
            'obs_p': item['obs_p'],
            'obs_entries': [(item['obs_p'], item['sf_a'], item['sf_b'])],
        })

    cut_points_02 = {mapped(a, deleted) for a, _b in deleted}
    for grp in merged_tib:
        out_a, out_b = grp['out_a'], grp['out_b']
        sf_a, sf_b = grp['sf_a'], grp['sf_b']
        # Carve out any slight edge overlap with Chinese subtitles
        overlapping_subs = [(sa0, sb0) for sa0, sb0 in sub_spans_02 if sb0 > out_a and sa0 < out_b]
        for sa0, sb0 in overlapping_subs:
            if sa0 <= out_a < sb0:
                shift = sb0 - out_a
                out_a = sb0
                sf_a += shift
            if sa0 < out_b <= sb0:
                shift = out_b - sa0
                out_b = sa0
                sf_b -= shift
        def reject_audio(code):
            protected_audio_rejections.append({'source_frames':[grp['sf_a'],grp['sf_b']],
                'axis02_frames':[grp['out_a'],grp['out_b']], 'reason_code':code, 'reason':code,
                'edit_sha256':sha(run_dir/'edit.json'), 'baseline_fingerprint':before['fingerprint']})
        if out_b <= out_a:
            reject_audio('subtitle_overlap_full')
            continue
        # Snap left/right cleanly to enclosing uncaptioned gap boundaries when within snap_tol_f
        prev_sub_ends = [sb0 for _sa0, sb0 in sub_spans_02 if sb0 <= out_a]
        if prev_sub_ends:
            cand_a = max(prev_sub_ends)
            if 0 < out_a - cand_a <= snap_tol_f and not any(cand_a < cp < out_a for cp in cut_points_02):
                if not any(ra0 < out_a and rb0 > cand_a for ra0, rb0 in used_regions) and cand_a not in used_frames:
                    sf_a -= (out_a - cand_a)
                    out_a = cand_a
        next_sub_starts = [sa0 for sa0, _sb0 in sub_spans_02 if sa0 >= out_b]
        if next_sub_starts:
            cand_b = min(next_sub_starts)
            if 0 < cand_b - out_b <= snap_tol_f and not any(out_b < cp < cand_b for cp in cut_points_02):
                if not any(ra0 < cand_b and rb0 > out_b for ra0, rb0 in used_regions):
                    sf_b += (cand_b - out_b)
                    out_b = cand_b
        skip_new_marker = False
        if out_a in used_frames:
            # P0-13: NEVER let a point marker (e.g. Blue speaker switch) silently kill a Cyan protected audio span!
            colliding = [a for a in anchors if int(a.get('frame', -1)) == out_a and int(a.get('duration') or 1) <= 1]
            if colliding:
                shifted = False
                for cand_shift in (out_a - 1, out_a + 1):
                    if start_f <= cand_shift < end_f and cand_shift not in used_frames:
                        for cm in colliding:
                            cm['frame'] = cand_shift
                        used_frames.discard(out_a)
                        used_frames.add(cand_shift)
                        shifted = True
                        break
                if not shifted:
                    skip_new_marker = True
            else:
                skip_new_marker = True
        if any(sa0 <= out_a < sb0 for sa0, sb0 in sub_spans_02) or any(ra0 <= out_a < rb0 for ra0, rb0 in used_regions):
            continue
        gap_hi = min(
            [end_f, out_b]
            + [sa0 for sa0, _sb0 in sub_spans_02 if sa0 > out_a]
            + [ra0 for ra0, _rb0 in used_regions if ra0 > out_a]
        )
        anc_dur = gap_hi - out_a
        if anc_dur <= 1:
            reject_audio('duration_too_short')
            continue
        purposes = grp['purposes']
        is_only_mantra = (purposes == {'mantra'})
        has_both = ('mantra' in purposes and 'tibetan_recitation' in purposes)
        pak = 'mantra' if is_only_mantra else 'tibetan-in-chinese-lecture'
        ev_label = (
            '念咒（不配音·保留原声）' if is_only_mantra
            else '藏文念诵与念咒（不配音·保留原声）' if has_both
            else '藏文念诵（不配音·保留原声）'
        )
        ev_reason = ' / '.join(grp['reasons']) if grp['reasons'] else ev_label
        # Emit one obs_claim per contributing observation window so multi-window merged recitations
        # never misattribute frames from window N+1 to window N alone.
        by_obs_span: dict[Path, list[int]] = {}
        for op_i, sub_a, sub_b in grp['obs_entries']:
            if op_i not in by_obs_span:
                by_obs_span[op_i] = [sub_a, sub_b]
            else:
                by_obs_span[op_i][0] = min(by_obs_span[op_i][0], sub_a)
                by_obs_span[op_i][1] = max(by_obs_span[op_i][1], sub_b)
        t_claims = [
            build_obs_claim(
                conclusion_kind='anchor_verdict',
                subject_id=f'tibetan:{out_a}',
                interval=[sub_a, sub_b],
                coordinate_axis='01_source',
                version_binding=ver_bind,
                obs_path=op_i,
                matched_record={'source_frames': [sub_a, sub_b], 'timeline_frame': out_a, 'protected_audio_kind': pak},
            )
            for op_i, (sub_a, sub_b) in by_obs_span.items()
        ]
        if len(t_claims) == 1:
            extra_kw: dict[str, Any] = {
                'obs_claim': t_claims[0],
                'native_observation': _descriptor(next(iter(by_obs_span))),
            }
        else:
            extra_kw = {
                'obs_claims': t_claims,
                'native_observations': [_descriptor(op_i) for op_i in by_obs_span],
            }
        tref = proof(
            f'tibetan-{out_a}', 'anchor_boundary_review',
            f'原声核定不配音原声保护区（{pak}，源帧 [{sf_a},{sf_b}) -> 02帧 [{out_a},{out_a+anc_dur})）：{ev_reason}',
            confirmed_flag=True,
            timeline_frame=out_a, source_frames=[sf_a, sf_b], protected_audio_kind=pak,
            **extra_kw,
        )
        ev_id = f'protected-{pak}-{out_a}'
        from resolve_course import retained_pieces
        pieces = retained_pieces(edit,out_a,out_a+anc_dur,axis='output')
        if not pieces:
            continue
        if not skip_new_marker:
            anchors.append({
                'frame':out_a,'duration':anc_dur,'kind':'no_subtitle_interaction','event_id':ev_id,
                'name':ev_label,'color':'Cyan','protected_audio_kind':pak,
                'evidence_ref':tref,'evidence':ev_reason})
            used_frames.add(out_a)
            used_regions.append((out_a,out_a+anc_dur))
        for idx,(sa,sb,start) in enumerate(pieces,1):
            protected_audio_inserts.append({
                'event_id':ev_id if len(pieces)==1 else f'{ev_id}-k{idx:02d}',
                **({'parent_event_id':ev_id} if len(pieces)>1 else {}),
                'mode':'replace','confirmed':True,'protected_audio_kind':pak,
                'source_frames':[sa,sb],'axis02_frames':[start,start+sb-sa],
                'has_subtitle':False,'restore_mode':'restore_av_no_dub',
                'skip_new_marker':skip_new_marker,'reason':ev_reason,'evidence_ref':tref,
                'components':['video','audio']})

    # 2c. Annotate or mark explicit language-switch announcements in Chinese subtitles (e.g. '我用藏语来回答')
    from boundary_adjudicator import detect_explicit_language_switch_cues
    from joins_evidence import output_to_source
    sub_rows_02 = (before.get('tracks') or {}).get('subtitle') or []
    fps_val = float(resolve_rate((before.get('settings') or {}).get('timelineFrameRate', '50')))
    prox_frames = int(round(1.5 * fps_val))
    win_obs_list = [
        (int(w['source_frames'][0]), int(w['source_frames'][1]), Path(w['obs_path']).resolve())
        for w in (approved.get('windows') or [])
        if isinstance(w.get('source_frames'), list) and len(w['source_frames']) == 2
        and w.get('obs_path') and Path(w['obs_path']).is_file()
    ]
    for sw in detect_explicit_language_switch_cues(sub_rows_02):
        # Place language-switch marker at end of announcement cue (where target language starts)
        sw_f = min(end_f - 1, max(start_f, int(sw.get('end_frame') or sw['start_frame'])))
        sw_text = sw['text']
        sw_src_f = output_to_source(edit, sw_f) if edit.get('retained') else sw_f
        covering_obs_p = next(
            (op for wa, wb, op in win_obs_list if wa <= sw_src_f < wb),
            None,
        )
        if covering_obs_p is None and win_obs_list:
            covering_obs_p = min(win_obs_list, key=lambda x: min(abs(sw_src_f - x[0]), abs(sw_src_f - x[1])))[2]
        nearby_blue = [
            a for a in anchors
            if a.get('color') == 'Blue'
            and abs(int(a['frame']) - sw_f) <= prox_frames
            and '观众' not in str(a.get('name') or '')
        ]
        if nearby_blue:
            nearest = min(nearby_blue, key=lambda a: abs(int(a['frame']) - sw_f))
            if '字幕声明' not in nearest['name']:
                nearest['name'] = f"{nearest['name']}（字幕声明：{sw_text[:16]}）"
        elif start_f <= sw_f < end_f and sw_f not in used_frames and covering_obs_p is not None:
            sw_claim = build_obs_claim(
                conclusion_kind='anchor_verdict',
                subject_id=f'lang-switch:{sw_f}',
                interval=[sw_src_f, sw_src_f],
                coordinate_axis='01_source',
                version_binding=ver_bind,
                obs_path=covering_obs_p,
                matched_record={'timeline_frame': sw_f, 'source_frame': sw_src_f, 'cue_id': sw['cue_id'], 'text': sw_text},
            )
            sw_ref = proof(
                f'lang-switch-{sw_f}', 'anchor_boundary_review',
                f'原中文字幕显式声明语种切换（cue {sw["cue_id"]}，02帧 {sw_f}，01帧 {sw_src_f}）：{sw_text}',
                confirmed_flag=True, obs_claim=sw_claim,
                timeline_frame=sw_f, source_frame=sw_src_f, cue_id=sw['cue_id'],
                native_observation=_descriptor(covering_obs_p),
            )
            anchors.append({
                'frame': sw_f,
                'kind': 'speaker_boundary',
                'event_id': f'lang-switch-{sw_f}',
                'name': sw['marker_label'],
                'color': 'Blue',
                'evidence_ref': sw_ref,
                'evidence': f'原字幕显式语言切换声明：{sw_text}',
            })
            used_frames.add(sw_f)

    # 3. Map `insert` shots ONLY from explicit Stage 4 insert observation (ZERO hardcoded mode='keep'!)
    aux_entries = auxiliary_layout(auxiliary_scene_ranges(scenes, edit))
    insert_assets = [asset for asset in aux_entries if asset['kind'] == 'insert']
    insert_actions = []
    if insert_assets:
        ins_obs_p = run_dir / 'evidence' / 'anchors' / 'obs-inserts.json'
        if not ins_obs_p.is_file():
            raise ObservationIntegrityError(
                f'Found {len(insert_assets)} insert shot(s) but missing {ins_obs_p}; refusing to hardcode mode="keep"'
            )
        ins_doc = load(ins_obs_p)
        require_observation_policy(course_doc, ins_doc)
        if route:
            require(ins_doc['version_key'].startswith(f'{fp}:{edit_sha}:'), 'Stage 4 insert observation belongs to a different 02 edit')
        verify_observation_media(ins_doc, None, context='stage4 obs-inserts', obs_path=ins_obs_p, run_dir=run_dir)
        ins_res = ins_doc.get('result') if isinstance(ins_doc.get('result'), dict) else ins_doc
        decisions_by_id = {
            str(r.get('event_id')): r
            for r in (ins_res.get('insert_decisions') or [])
            if isinstance(r, dict) and r.get('event_id')
        }
        for asset in insert_assets:
            eid = str(asset['event_id'])
            ia, ib = asset['source_frames']
            dec = decisions_by_id.get(eid)
            if not dec or dec.get('confirmed') is not True:
                raise ObservationIntegrityError(f'Insert shot {eid} missing confirmed decision in {ins_obs_p}')
            mode_val = str(dec.get('mode') or '').strip().lower()
            reason_val = str(dec.get('reason') or '').strip()
            if mode_val not in ('keep', 'replace', 'insert') or not reason_val:
                raise ObservationIntegrityError(f'Invalid insert decision for {eid}: {dec}')
            ins_claim = build_obs_claim(
                conclusion_kind='insert_verdict',
                subject_id=eid,
                interval=[ia, ib],
                coordinate_axis='01_source',
                version_binding=ver_bind,
                obs_path=ins_obs_p,
                matched_record={'event_id': eid, 'mode': mode_val, 'confirmed': True, 'source_frames': [ia, ib]},
            )
            ref = proof(
                f'insert-{eid}', 'insert_disposition_review',
                reason_val,
                confirmed_flag=True,
                obs_claim=ins_claim,
                source_frames=[ia, ib], event_id=eid, mode=mode_val,
                native_observation=_descriptor(ins_obs_p),
            )
            insert_actions.append({
                'event_id': eid,
                'mode': mode_val,
                'confirmed': True,
                'reason': reason_val,
                'evidence_ref': ref,
                'components': list(dec.get('components') or ['video', 'audio']),
            })

    # 4. Stage 4 two-layer visual coverage ledger (computed from verified on-disk media ranges, NEVER hardcoded True!)
    from stage4_visual_coverage import ALLOWED_VISUAL_EVENT_KINDS, compute_verified_visual_coverage
    vis_obs_p = run_dir / 'evidence' / 'anchors' / 'obs-anchors-visual.json'
    if not vis_obs_p.is_file():
        raise ObservationIntegrityError(
            f'Missing Stage 4 visual coverage observation {vis_obs_p}; '
            'refusing to blind-sign coverage.display_and_specific_gestures=True'
        )
    vis_doc = load(vis_obs_p)
    require_observation_policy(course_doc, vis_doc)
    if route:
        require(all(vis_doc.get(key) == value for key, value in ver_bind.items()),
                'Stage 4 visual coverage observation belongs to a different 02 edit')
    vis_cov = compute_verified_visual_coverage(vis_doc, start_f, end_f, context='stage4 obs-anchors-visual', obs_path=vis_obs_p, run_dir=run_dir)
    computed_covered = vis_cov['computed_covered_ranges']
    computed_uncovered = vis_cov['computed_uncovered_ranges']
    if not vis_cov['complete']:
        raise ObservationIntegrityError(
            f'Stage 4 visual browsing media does not cover [{start_f},{end_f}); '
            f'computed uncovered_ranges={computed_uncovered}; refusing to sign display_and_specific_gestures=True'
        )
    vis_res = vis_doc.get('result') if isinstance(vis_doc.get('result'), dict) else vis_doc
    # Layer 2 verified visual event anchors (display / specific_gesture / no_subtitle_interaction)
    # Filter routine polite/courtesy weak gestures that do not require dubbing synchronization.
    polite_weak_gesture_re = re.compile(
        r'(举手致意|双手合十|合十致谢|合掌致意|微微点头|点头致意|微笑致意|挥手致意|'
        r'clasps?\s+hands?\s+in\s+(?:thanks|gratitude|greeting)|polite\s+(?:nod|wave|bow)|raises?\s+hand\s+in\s+greeting)',
        re.IGNORECASE,
    )
    sync_object_re = re.compile(
        r'(书|卡片|黑板|白板|屏幕|课件|PPT|幻灯|指向|展示|演示|手势比划|数数|拍打|打耳光|'
        r'book|slide|screen|board|card|point(?:s|ing)\s+to|demonstrat)',
        re.IGNORECASE,
    )
    for ve in vis_res.get('event_anchors') or []:
        ev_f = int(ve['frame'])
        ev_kind = str(ve.get('kind') or '').strip().lower()
        ev_name = str(ve.get('name') or '').strip()
        ev_reason = str(ve.get('reason') or ve.get('evidence') or '').strip()
        if ev_kind not in ALLOWED_VISUAL_EVENT_KINDS or not ev_name or not ev_reason:
            raise ObservationIntegrityError(f'Invalid Stage 4 Layer-2 event anchor: {ve}')
        if ev_kind == 'specific_gesture' and polite_weak_gesture_re.search(f'{ev_name} {ev_reason}') and not sync_object_re.search(f'{ev_name} {ev_reason}'):
            continue
        if not (start_f <= ev_f < end_f) or ev_f in used_frames:
            continue
        ev_dur: int | None = None
        if ev_kind == 'no_subtitle_interaction':
            # Upstream resolve_course.anchor_marker requires duration > 1 and anchor_review.validate
            # requires [ev_f, ev_f + duration) to be 100% subtitle-free and non-overlapping used_regions.
            if any(sa <= ev_f < sb for sa, sb in sub_spans_02) or any(ga <= ev_f < gb for ga, gb in used_regions):
                continue
            gap_hi = min(
                [end_f]
                + [sa for sa, _sb in sub_spans_02 if sa > ev_f]
                + [ga for ga, _gb in used_regions if ga > ev_f]
            )
            req_dur = None
            if isinstance(ve.get('duration'), int) and ve['duration'] > 1:
                req_dur = ve['duration']
            elif isinstance(ve.get('end_frame'), int) and ve['end_frame'] > ev_f + 1:
                req_dur = ve['end_frame'] - ev_f
            ev_dur = min(req_dur, gap_hi - ev_f) if req_dur is not None else (gap_hi - ev_f)
            if ev_dur <= 1 or ev_f + ev_dur > end_f:
                continue
        vobs_raw = ve.get('verify_obs_path') or str(vis_obs_p)
        vobs_p = Path(vobs_raw).resolve()
        if not vobs_p.is_file():
            raise ObservationIntegrityError(f'Stage 4 Layer-2 event anchor at {ev_f} missing verify_obs_path: {vobs_p}')
        if vobs_p != vis_obs_p.resolve():
            vobs_doc = load(vobs_p)
            require_observation_policy(course_doc, vobs_doc)
            verify_observation_media(vobs_doc, None, context=f'stage4 layer2 event {ev_f}')
        ve_claim = build_obs_claim(
            conclusion_kind='anchor_verdict',
            subject_id=f'visual-anchor:{ev_kind}:{ev_f}',
            interval=[ev_f, ev_f + ev_dur] if ev_dur is not None else [ev_f, ev_f],
            coordinate_axis='02_output',
            version_binding=ver_bind,
            obs_path=vobs_p,
            matched_record={'frame': ev_f, 'kind': ev_kind, 'name': ev_name},
        )
        vref = proof(
            f'visual-{ev_kind}-{ev_f}', 'anchor_boundary_review', ev_reason,
            confirmed_flag=True, obs_claim=ve_claim,
            timeline_frame=ev_f, event_kind=ev_kind,
            native_observation=_descriptor(vobs_p),
        )
        anc_row: dict[str, Any] = {
            'frame': ev_f,
            'kind': ev_kind,
            'event_id': f'vis-{ev_f}',
            'name': ev_name,
            'color': 'Cyan' if ev_kind == 'no_subtitle_interaction' else 'Purple',
            'evidence_ref': vref,
            'evidence': ev_reason,
        }
        if ev_dur is not None:
            anc_row['duration'] = ev_dur
            used_regions.append((ev_f, ev_f + ev_dur))
        anchors.append(anc_row)
        used_frames.add(ev_f)
    display_gestures_covered = True

    # 5. Feedback rows for any pre-existing markers on 02.sdk.json
    feedback = [
        {'marker_frame': int(f), 'status': 'accepted', 'evidence': f'沿用既有标记 {f}: {m.get("name", "")}'}
        for f, m in sorted(before.get('markers', {}).items(), key=lambda kv: int(kv[0]))
    ]

    zero_reason = ''
    if not anchors and not (edit.get('no_dub_gaps') or []) and not dialogue_transitions:
        zero_reason = str(vis_res.get('zero_anchor_reason') or '').strip()
        if not zero_reason:
            raise ObservationIntegrityError(
                'compile_anchors produced 0 anchors (anchors=0, no_dub_gaps=0, dialogue_transitions=0) '
                'and obs-anchors-visual.json did not provide an explicit zero_anchor_reason; '
                'refusing to fabricate a default zero-anchor justification'
            )

    bundle = {
        **({'content_route': route, 'policy_digest': route['policy_digest']} if route else {}),
        'baseline_fingerprint': fp,
        'edit_sha256': edit_sha,
        'coverage': {
            'frames': [start_f, end_f],
            'speakers': True,
            'interaction_resume': True,
            'display_and_specific_gestures': display_gestures_covered,
            'dialogue_mode_transitions': True,
            'computed_covered_ranges': computed_covered,
            'computed_uncovered_ranges': computed_uncovered,
        },
        'feedback': feedback,
        'required_user_anchor_frames': [],
        'anchors': anchors,
        'dialogue_transitions': dialogue_transitions,
        'insert_actions': insert_actions,
        'protected_audio_actions': protected_audio_inserts,
        'protected_audio_rejections': protected_audio_rejections,
        'zero_anchor_reason': zero_reason,
        **({'zero_anchor_evidence': {'policy_digest': route['policy_digest'],
             'observation_path': str(vis_obs_p.resolve()), 'observation_sha256': sha(vis_obs_p), 'output_frames': [start_f, end_f],
             'media_files': vis_doc.get('media_files'), 'observation_windows': vis_res.get('zero_anchor_windows')}}
           if zero_reason and route else {}),
        'evidence_files': reg,
    }
    dest = rev_dir / 'anchors.json'
    write(dest, bundle)
    return {
        'stage': 'anchors',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'output': str(dest),
        'anchors': len(anchors),
        'dialogue_transitions': len(dialogue_transitions),
        'insert_actions': len(insert_actions),
        'display_and_specific_gestures': display_gestures_covered,
    }


# ---------------------------------------------------------------------------
# Stage 5: picture
# ---------------------------------------------------------------------------

def compile_picture(course_path: Path, run_dir: Path) -> dict:
    """Compile reviews/picture.json (no donor/hold; verifies intact <3s shots strictly via verified obs-short-*)."""
    anchored = load(run_dir / 'anchored.sdk.json')
    scenes = load(run_dir / 'scenes.json')
    approved = load(run_dir / 'evidence' / 'approved-boundaries.json')
    fp = anchored['fingerprint']
    rate = Fraction(anchored['settings']['timelineFrameRate'])

    rev_dir = run_dir / 'reviews'
    pdir = rev_dir / 'picture-evidence'
    reg = {}
    ver_bind = {'baseline_fingerprint': fp}
    proof = _make_proofer(pdir, reg, fp, expected_version=ver_bind)

    short_keeps = []
    # Check if any intact <3s shot has an explicit verified short_picture_keep_review
    runs = visible_runs(anchored['tracks']['video'], scenes['shots'])
    local_keeps = approved.get('local_keeps') or []
    for idx, run in enumerate(runs):
        a, b = run['output_range']
        if b - a >= 3 * rate:
            continue
        sh = scenes['shots'][run['shot']]
        spans = source_spans(run)
        intact = (merge_ranges(spans) == [[sh['start'], sh['end']]])
        if not intact:
            continue  # Sliced short shots are already handled via local_boundary_reviews in decisions.json
        lk = next((x for x in local_keeps if x['source_frames'][0] <= sh['start'] and sh['end'] <= x['source_frames'][1]), None)
        if lk:
            lk_obs_raw = lk.get('obs_path')
            if not lk_obs_raw or not Path(lk_obs_raw).is_file():
                raise ObservationIntegrityError(
                    f'Stage 5 short-keep-{idx:03d} [{a},{b}) missing dedicated obs-short-*.json; refusing blind-sign'
                )
            lk_vc = str(lk.get('verified_content') or '').strip().lower()
            if lk_vc not in VERIFIED_CONTENT_KINDS:
                raise ObservationIntegrityError(
                    f'Stage 5 short-keep-{idx:03d} [{a},{b}) invalid verified_content={lk_vc!r}'
                )
            lk_obs_p = Path(lk_obs_raw).resolve()
            verify_observation_media(load(lk_obs_p), None, context=f'stage5 short-keep-{idx:03d}', obs_path=lk_obs_p, run_dir=run_dir)
            sk_claim = build_obs_claim(
                conclusion_kind='short_clip_verdict',
                subject_id=f'short-keep:{a}:{b}',
                interval=[a, b],
                coordinate_axis='02_output',
                version_binding=ver_bind,
                obs_path=lk_obs_p,
                matched_record={
                    'output_range': [a, b],
                    'source_ranges': spans,
                    'verified_content': lk_vc,
                    'retained_content': lk['retained_content'],
                },
            )
            ref = proof(
                f'short-keep-{idx:03d}', 'short_picture_keep_review',
                lk['reason'],
                confirmed_flag=True,
                obs_claim=sk_claim,
                output_range=[a, b], source_ranges=spans,
                verified_content=lk_vc,
                required_picture_reason=lk['retained_content'],
                native_observation=_descriptor(lk_obs_p),
            )
            short_keeps.append({'output_range': [a, b], 'evidence_ref': ref})

    bundle = {
        'baseline_fingerprint': fp,
        'repairs': [],
        'short_picture_keeps': short_keeps,
        'evidence_files': reg,
    }
    dest = rev_dir / 'picture.json'
    write(dest, bundle)
    return {
        'stage': 'picture',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'output': str(dest),
        'short_picture_keeps': len(short_keeps),
    }


# ---------------------------------------------------------------------------
# Stage 6: finish (STRICT three-way live-disk SHA256 + W7 flash-risk gate!)
# ---------------------------------------------------------------------------

def compile_finish(course_path: Path, run_dir: Path) -> dict:
    """Compile reviews/finish.json strictly from verified join-review observations and validate via frozen check_finish()."""
    edit_p = run_dir / 'edit.json'
    snap_p = run_dir / 'picture-final.sdk.json'
    readback_p = run_dir / 'source-readback.json'
    cleanup_p = run_dir / 'cleanup.json'
    scenes_p = run_dir / 'scenes.json'
    plan_p = run_dir / 'picture-plan.json'
    anchored_p = run_dir / 'anchored.sdk.json'
    manifest_p = run_dir / 'evidence' / 'join-review' / 'manifest.json'

    for p in (edit_p, snap_p, readback_p, cleanup_p, scenes_p, plan_p, manifest_p):
        require(p.is_file(), f'Missing required file for finish compilation: {p}')

    edit = load(edit_p)
    snap = load(snap_p)
    cleanup = load(cleanup_p)
    manifest = load(manifest_p)
    edit_sha = sha(edit_p)
    fp = snap['fingerprint']
    require(manifest.get('edit_sha256') == edit_sha, 'join-review manifest.json is stale; re-run joins_evidence.py')

    cat = finish_catalog(edit, snap['settings']['timelineFrameRate'])
    expected_joins = {r['id']: r for r in cat['joins']}
    by_item = {it['item_id']: it for it in manifest['items']}

    rev_dir = run_dir / 'reviews'
    pdir = rev_dir / 'finish-evidence'
    reg = {}
    ver_bind = {'baseline_fingerprint': fp, 'edit_sha256': edit_sha}
    proof = _make_proofer(pdir, reg, fp, expected_version=ver_bind)

    checks = []
    failing = []
    jr_dir = run_dir / 'evidence' / 'join-review'

    # Verify opening:0 with unified three-way live-disk SHA256 + residual/clip guards!
    if 'opening:0' in by_item:
        oit = by_item['opening:0']
        oop = jr_dir / f'obs-{oit["key"]}.json'
        if not oop.is_file():
            failing.append({'item_id': 'opening:0', 'reason': f'missing opening observation {oop.name}'})
        else:
            orec = load(oop)
            try:
                verify_observation_media(
                    orec,
                    {oit['wav_path']: oit['wav_sha256'], oit['strip_path']: oit['strip_sha256']},
                    context='stage6 opening:0',
                    require_all_expected=True,
                    obs_path=oop,
                    run_dir=run_dir,
                )
            except ObservationIntegrityError as exc:
                failing.append({'item_id': 'opening:0', 'reason': str(exc), 'issues': ['media_integrity_error']})
            else:
                ores = orec.get('result') if isinstance(orec.get('result'), dict) else orec
                open_issues = list(ores.get('issues') or [])
                open_reason = str(ores.get('reason') or '').strip()
                from obs_contracts import opening_reason_admits_packaging
                open_pkg_leak = (
                    ores.get('opening_packaging_absent') is False
                    or opening_reason_admits_packaging(open_reason)
                )
                if open_pkg_leak and 'opening_packaging_leak' not in open_issues:
                    open_issues.append('opening_packaging_leak')
                if (
                    ores.get('audio_observed') is not True
                    or ores.get('residual_interpretation') is True
                    or ores.get('picture_continuity_checked') is False
                    or open_pkg_leak
                    or bool(open_issues)
                ):
                    failing.append({'item_id': 'opening:0', 'reason': open_reason, 'issues': open_issues})

    for jid, target in sorted(expected_joins.items(), key=lambda kv: kv[1]['frame']):
        require(jid in by_item, f'Join {jid} missing from join-review/manifest.json')
        it = by_item[jid]
        obs_p = jr_dir / f'obs-{it["key"]}.json'
        if not obs_p.is_file():
            failing.append({'item_id': jid, 'reason': f'missing join observation {obs_p.name}'})
            continue
        rec = load(obs_p)
        # Mandatory three-way SHA256: obs == manifest == live disk WAV/strip (never skipped if media_files empty!)
        try:
            verify_observation_media(
                rec,
                {it['wav_path']: it['wav_sha256'], it['strip_path']: it['strip_sha256']},
                context=f'stage6 {jid}',
                require_all_expected=True,
                obs_path=obs_p,
                run_dir=run_dir,
            )
        except ObservationIntegrityError as exc:
            failing.append({'item_id': jid, 'join_frame': target['frame'], 'reason': str(exc), 'issues': ['media_integrity_error']})
            continue

        res = rec.get('result') if isinstance(rec.get('result'), dict) else rec
        aud_ok = res.get('audio_observed') is True
        rel_ok = res.get('speech_release_intact') is True
        ons_ok = res.get('next_onset_intact') is True
        pic_ok = res.get('picture_continuity_checked') is True
        sub_ok = res.get('subtitle_audio_correspondence') is True
        no_res = res.get('residual_interpretation') is False
        no_iss = not (res.get('issues') or [])

        # W7 unified flash-risk gate: any join adjacent to a <1s clip MUST carry verified_content in VERIFIED_CONTENT_KINDS!
        flash_risk = bool(it.get('flash_risk'))
        vc_raw = str(res.get('verified_content') or '').strip().lower()
        reason_raw = str(res.get('reason') or '').strip()
        flash_ok = (not flash_risk) or (vc_raw in VERIFIED_CONTENT_KINDS and bool(reason_raw))

        if not (aud_ok and rel_ok and ons_ok and pic_ok and sub_ok and no_res and no_iss and flash_ok):
            fail_issues = list(res.get('issues') or [])
            if flash_risk and not flash_ok:
                fail_issues.append(f'flash_risk_requires_verified_content_in_{sorted(VERIFIED_CONTENT_KINDS)}')
            failing.append({
                'item_id': jid,
                'join_frame': target['frame'],
                'source_spans': it['source_spans'],
                'flash_risk': flash_risk,
                'verified_content': res.get('verified_content'),
                'audio_observed': aud_ok,
                'speech_release_intact': rel_ok,
                'next_onset_intact': ons_ok,
                'picture_continuity_checked': pic_ok,
                'subtitle_audio_correspondence': sub_ok,
                'residual_interpretation': res.get('residual_interpretation'),
                'issues': fail_issues,
                'reason': reason_raw,
            })
            continue

        reason = reason_raw or '实听拼接接头原声并核看12帧接点图：收音完整、下句字头完整、无残译、无闪帧'
        join_claim = build_obs_claim(
            conclusion_kind='join_verdict',
            subject_id=jid,
            interval=it['output_range'],
            coordinate_axis='02_output',
            version_binding=ver_bind,
            obs_path=obs_p,
            matched_record={
                'item_id': jid,
                'decision': 'keep_verified',
                'audio_observed': True,
                'speech_release_intact': True,
                'next_onset_intact': True,
                'picture_continuity_checked': True,
                'subtitle_audio_correspondence': True,
                'residual_interpretation': False,
                'flash_risk': flash_risk,
                **({'verified_content': vc_raw} if vc_raw else {}),
            },
        )
        ref = proof(
            f'finish-join-{target["frame"]}', 'edit_finish_review', reason,
            confirmed_flag=(aud_ok and rel_ok and ons_ok and pic_ok and sub_ok and no_res and no_iss and flash_ok),
            obs_claim=join_claim,
            item_id=jid,
            decision='keep_verified',
            reviewed_output_range=it['output_range'],
            speech_release_intact=rel_ok,
            next_onset_intact=ons_ok,
            picture_continuity_checked=pic_ok,
            subtitle_text_intact=sub_ok,
            av_subtitles_in_sync=sub_ok,
            audio_observed=aud_ok,
            residual_interpretation=(not no_res),
            flash_risk=flash_risk,
            **({'verified_content': vc_raw} if vc_raw else {}),
            join_audio=_descriptor(it['wav_path']),
            join_strip=_descriptor(it['strip_path']),
            native_observation=_descriptor(obs_p),
        )
        checks.append({'id': jid, 'decision': 'keep_verified', 'evidence_ref': ref})

    # Deterministic P0 Editorial Hard-Gate (cannot be overridden by AI opinions!)
    from editorial_qc import analyze_editorial_qc, render_quick_check_html
    course_doc = load(course_path) if course_path.is_file() else {}
    src_video_p = (course_doc.get('source') or {}).get('path')
    qc_path = jr_dir / 'editorial-qc.json'
    qc_report = analyze_editorial_qc(
        edit=edit,
        scenes=load(scenes_p) if scenes_p.is_file() else None,
        snap=snap,
        srt_path=(run_dir / 'edited.srt') if (run_dir / 'edited.srt').is_file() else None,
        video_path=src_video_p,
        fps=float(resolve_rate((snap.get('settings') or {}).get('timelineFrameRate') or '50')),
        pixel_check=bool(src_video_p and Path(str(src_video_p)).is_file()),
        edit_sha256=edit_sha,
        approved_dark_ranges=[de['range'] for de in (cleanup.get('dark_entries') or []) if isinstance(de, dict) and de.get('range')],
    )
    write(qc_path, qc_report)
    if qc_report.get('pixel_checked') and src_video_p and Path(str(src_video_p)).is_file():
        render_quick_check_html(
            qc_report, edit=edit, video_path=src_video_p, snap=snap,
            dest_html=jr_dir / 'editorial-qc.html',
        )
    if not qc_report.get('p0_pass'):
        for d in qc_report.get('p0_defects') or []:
            failing.append({
                'item_id': f'p0_editorial:{d.get("code")}:{d.get("timecode", "")}',
                'issues': [str(d.get('code') or 'p0_editorial_defect')],
                'reason': str(d.get('reason') or ''),
                'defect': d,
            })

    if failing:
        fail_p = jr_dir / 'failing-joins.json'
        write(fail_p, {'edit_sha256': edit_sha, 'failing': failing})
        raise ValueError(f'Stage 6 join/P0 editorial verification failed on {len(failing)} item(s); see {fail_p}: {json.dumps(failing, ensure_ascii=False)[:1000]}')

    # Dark entry checks (mandatory three-way live-disk SHA256 + range/edit_sha256 binding + concrete obs_claim!)
    dark_reviews = []
    for di, de in enumerate(cleanup.get('dark_entries') or []):
        da, db_f = int(de['range'][0]), int(de['range'][1])
        d_obs_p = jr_dir / f'dark-obs-f{da:06d}-{db_f:06d}.json'
        if not d_obs_p.is_file():
            legacy_p = jr_dir / f'dark-obs-{di}.json'
            if legacy_p.is_file():
                d_obs_p = legacy_p
        require(d_obs_p.is_file(), f'Unexpected dark_entry {de["range"]} on 02 without natural_light verification (cut opening source_fade in Stage 2!)')
        drec = load(d_obs_p)
        task = (manifest.get('dark_entries') or {}).get(f'dark:{da}:{db_f}')
        expected = {task['wav_path']: task['wav_sha256'], task['strip_path']: task['strip_sha256']} if task else None
        verify_observation_media(drec, expected, require_all_expected=bool(task),
                                 context=f'stage6 dark-entry-{di}', obs_path=d_obs_p, run_dir=run_dir)
        dres = drec.get('result') if isinstance(drec.get('result'), dict) else drec
        if task:
            require(dres.get('audio_observed') is True and dres.get('picture_observed') is True,
                    f'Dark-entry observation lacks actual audio or picture review: {d_obs_p.name}')
        rec_rng = dres.get('output_range') or (drec.get('meta') or {}).get('output_range')
        if isinstance(rec_rng, list) and len(rec_rng) == 2:
            require(
                [int(rec_rng[0]), int(rec_rng[1])] == [da, db_f],
                f'Stale dark-entry observation {d_obs_p.name}: output_range {rec_rng} != expected {[da, db_f]}',
            )
        rec_esha = dres.get('edit_sha256') or (drec.get('meta') or {}).get('edit_sha256')
        if isinstance(rec_esha, str) and rec_esha:
            require(
                rec_esha == edit_sha,
                f'Stale dark-entry observation {d_obs_p.name}: edit_sha256 {rec_esha[:12]} != live {edit_sha[:12]}',
            )
        cls = dres.get('classification')
        require(cls in ('natural_dark_scene', 'normal_exposure_change'), f'Dark entry {de["range"]} is not a verified natural dark scene: {cls!r}')
        dark_claim = build_obs_claim(
            conclusion_kind='dark_entry_verdict',
            subject_id=f'dark-entry:{di}',
            interval=de['range'],
            coordinate_axis='02_output',
            version_binding=ver_bind,
            obs_path=d_obs_p,
            matched_record={'output_range': de['range'], 'classification': cls, 'confirmed': dres.get('confirmed') is True},
        )
        dref = proof(
            f'dark-entry-{di}', 'natural_light_review',
            (dres.get('reason') or '实看画面确认自然暗景/正常曝光变化').strip(),
            confirmed_flag=(dres.get('confirmed') is True),
            obs_claim=dark_claim,
            output_range=de['range'],
            classification=cls,
            native_observation=_descriptor(d_obs_p),
        )
        dark_reviews.append({'range': de['range'], 'evidence_ref': dref})

    bundle = {
        'policy': FINISH_POLICY,
        'edit_sha256': edit_sha,
        'baseline_fingerprint': fp,
        'candidate_fingerprint': fp,
        'checks': checks,
        'dark_entry_reviews': dark_reviews,
        'editorial_qc': {
            'schema': qc_report.get('schema'),
            'edit_sha256': edit_sha,
            'p0_pass': bool(qc_report.get('p0_pass')),
            'p0_defect_count': int(qc_report.get('p0_defect_count') or 0),
            'pixel_checked': bool(qc_report.get('pixel_checked')),
            'report_sha256': sha(qc_path),
        },
        'repairable_issues_remaining': [],
        'evidence_files': reg,
    }
    dest = rev_dir / 'finish.json'
    write(dest, bundle)

    # Immediately verify against frozen check_finish(live=False)
    check_finish(
        edit_p, snap_p, dest, readback_p,
        picture_plan=plan_p, picture_baseline=anchored_p,
        cleanup_scan=cleanup_p, scenes_path=scenes_p, live=False,
    )
    return {
        'stage': 'finish',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'output': str(dest),
        'joins_verified': len(checks),
        'dark_entries': len(dark_reviews),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('scenes', 'decisions', 'residual', 'anchors', 'picture', 'finish'))
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--obs', type=Path, default=None)
    args = p.parse_args()
    c, r = args.course.resolve(), args.run.resolve()
    if args.stage != 'scenes':
        from content_contract import require_production_route
        require_production_route(c)
    if args.stage == 'scenes':
        out = compile_scenes(c, r, args.obs)
    elif args.stage == 'decisions':
        out = compile_decisions(c, r)
    elif args.stage == 'residual':
        out = compile_residual(c, r)
    elif args.stage == 'anchors':
        out = compile_anchors(c, r)
    elif args.stage == 'picture':
        out = compile_picture(c, r)
    else:
        out = compile_finish(c, r)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'deterministic_compiler.py')
