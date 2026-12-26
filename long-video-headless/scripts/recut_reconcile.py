#!/usr/bin/env python3
"""Stage 3 residual recut full-chain reconciler with crash recovery, idempotency, and anti-loop stop (W6).

Explicit rebuild chain (never relies on a bare `--resume` after editing approved-boundaries.json):
  1. commit_boundary            -> commit approved-boundaries.json rev N (+ boundary_sha256 + recut_history)
  2. compile_decisions          -> recompile reviews/decisions.json bound to rev N
  3. rebuild_02                 -> rebuild edit.json / edited.srt / scope.json / 02-unanchored.otio / 02.sdk.json
  4. regenerate_residual_inputs -> rebuild residual-candidates.json + 01/02 dual-axis residual-evidence-windows.json
  5. compile_residual           -> re-verify independent obs-res-*.json (rejecting stale edit_sha256/candidate_fp) -> reviews/residual.json
  6. rebuild_anchors            -> rebuild reviews/anchors.json / 02.otio / anchored.sdk.json
  7. rebuild_downstream         -> rebuild readback / picture / cleanup / joins_evidence / finish / resolve_03

Stop conditions:
  - `max_residual_recut_rounds = 2` (default)
  - Oscillation detection on canonical `deleted_ranges` SHA256 history (A -> B -> A)
  -> writes `evidence/needs-escalation.json` and raises `RecutEscalationError`.
"""
from __future__ import annotations

from argparse import Namespace
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import time

from course_plan import load, mapped, merge_ranges, require, sha
from evidence_integrity import PIPELINE_REMEDIATION_STATUS


MAX_RESIDUAL_RECUT_ROUNDS = 2
REBUILD_CHAIN_STEPS = (
    'commit_boundary',
    'compile_decisions',
    'rebuild_02',
    'regenerate_residual_inputs',
    'compile_residual',
    'rebuild_anchors',
    'rebuild_downstream',
)


class RecutEscalationError(RuntimeError):
    """Raised when recut rounds exceed max_residual_recut_rounds or oscillate across deleted_ranges."""

    def __init__(self, message: str, escalation_path: Path):
        self.escalation_path = Path(escalation_path)
        super().__init__(message)


def _atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def canonical_deleted_hash(deleted_ranges: list[list[int]]) -> str:
    norm = merge_ranges([[int(a), int(b)] for a, b in deleted_ranges if int(b) > int(a)])
    raw = json.dumps(norm, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _boundary_content_sha(approved: dict) -> str:
    core = {
        k: v for k, v in approved.items()
        if k not in ('boundary_sha256', 'revision', 'recut_history', 'observed_at')
    }
    raw = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def commit_boundary_revision(
    run_dir: Path,
    new_approved: dict,
    *,
    reason: str = '',
    max_rounds: int = MAX_RESIDUAL_RECUT_ROUNDS,
) -> dict:
    """Commit a new approved-boundaries.json revision with round cap and oscillation stop."""
    app_p = run_dir / 'evidence' / 'approved-boundaries.json'
    old = load(app_p) if app_p.is_file() else {}
    history = list(old.get('recut_history') or [])
    if not history and old:
        old_del = [
            *[c['source_frames'] for c in (old.get('cuts') or []) if isinstance(c, dict) and c.get('source_frames')],
            *[ld['source_frames'] for ld in (old.get('local_deletes') or []) if isinstance(ld, dict) and ld.get('source_frames')],
        ]
        history.append({
            'revision': int(old.get('revision', 0)),
            'deleted_hash': canonical_deleted_hash(old_del),
            'boundary_sha256': old.get('boundary_sha256') or _boundary_content_sha(old),
            'reason': 'initial_stage2',
            'recorded_at': old.get('observed_at') or datetime.now(timezone.utc).isoformat(),
        })

    new_del = [
        *[c['source_frames'] for c in (new_approved.get('cuts') or []) if isinstance(c, dict) and c.get('source_frames')],
        *[ld['source_frames'] for ld in (new_approved.get('local_deletes') or []) if isinstance(ld, dict) and ld.get('source_frames')],
    ]
    new_del_hash = canonical_deleted_hash(new_del)
    new_bnd_sha = _boundary_content_sha(new_approved)

    # Idempotent commit: identical boundaries & content -> keep current revision without incrementing round
    if history and history[-1]['deleted_hash'] == new_del_hash and history[-1].get('boundary_sha256') == new_bnd_sha:
        return {
            'revision': history[-1]['revision'],
            'deleted_hash': new_del_hash,
            'boundary_sha256': new_bnd_sha,
            'changed': False,
            'recut_history': history,
        }

    current_rev = int(history[-1]['revision']) if history else 0
    next_rev = current_rev + 1

    # Oscillation stop: reverting to any earlier revision's deleted_ranges hash
    earlier_hashes = {h['deleted_hash'] for h in history[:-1]}
    if new_del_hash in earlier_hashes:
        esc_p = run_dir / 'evidence' / 'needs-escalation.json'
        _atomic_json(esc_p, {
            'schema': 'recut-escalation-v1',
            'remediation_status': PIPELINE_REMEDIATION_STATUS,
            'reason': 'recut_oscillation_detected',
            'attempted_revision': next_rev,
            'attempted_deleted_hash': new_del_hash,
            'recut_history': history,
            'detail': reason,
            'escalated_at': datetime.now(timezone.utc).isoformat(),
        })
        raise RecutEscalationError(
            f'Residual recut oscillation detected (deleted_hash={new_del_hash[:12]} repeats an earlier round); see {esc_p}',
            esc_p,
        )

    # Hard round cap stop
    if next_rev > max_rounds:
        esc_p = run_dir / 'evidence' / 'needs-escalation.json'
        _atomic_json(esc_p, {
            'schema': 'recut-escalation-v1',
            'remediation_status': PIPELINE_REMEDIATION_STATUS,
            'reason': 'max_residual_recut_rounds_exceeded',
            'max_rounds': max_rounds,
            'attempted_revision': next_rev,
            'attempted_deleted_hash': new_del_hash,
            'recut_history': history,
            'detail': reason,
            'escalated_at': datetime.now(timezone.utc).isoformat(),
        })
        raise RecutEscalationError(
            f'Residual recut exceeded max_rounds={max_rounds} (attempted rev {next_rev}); halting for escalation: {esc_p}',
            esc_p,
        )

    entry = {
        'revision': next_rev,
        'deleted_hash': new_del_hash,
        'boundary_sha256': new_bnd_sha,
        'reason': reason or f'residual_recut_rev_{next_rev}',
        'recorded_at': datetime.now(timezone.utc).isoformat(),
    }
    history.append(entry)
    stamped = {
        **new_approved,
        'revision': next_rev,
        'boundary_sha256': new_bnd_sha,
        'recut_history': history,
    }
    _atomic_json(app_p, stamped)
    return {
        'revision': next_rev,
        'deleted_hash': new_del_hash,
        'boundary_sha256': new_bnd_sha,
        'changed': True,
        'recut_history': history,
    }


def build_dual_axis_residual_windows(course_path: Path, run_dir: Path) -> dict:
    """Regenerate residual-candidates.json + dual-coordinate (01 source + 02 output) residual-evidence-windows.json."""
    from interpretation_review import residual_index

    course = load(course_path)
    fps = float(Fraction(str(course['source']['rate'])))
    edit_p = run_dir / 'edit.json'
    snap02_p = run_dir / '02.sdk.json'
    idx01_p = run_dir / 'interpretation-candidates.json'
    require(edit_p.is_file() and snap02_p.is_file(), 'edit.json and 02.sdk.json required before regenerating residual inputs')

    edit = load(edit_p)
    snap02 = load(snap02_p)
    idx01 = load(idx01_p) if idx01_p.is_file() else {
        'course_sha256': sha(course_path),
        'voiced_source_ranges': [],
        'candidates': [],
    }
    res_idx = residual_index(idx01, snap02, edit, initial_findings=[])
    if idx01_p.is_file():
        res_idx['source_index_sha256'] = sha(idx01_p)
    scope_p = run_dir / 'scope.json'
    if scope_p.is_file():
        from interpretation_review import review_scope_state
        res_idx['source_scope_state'] = review_scope_state(load(scope_p))
    try:
        from speech_evidence import language_context
        res_idx['source_languages_signature'] = language_context(course_path, run_dir / 'reviews' / 'languages.json')['signature']
    except Exception:
        pass
    res_idx_p = run_dir / 'residual-candidates.json'
    _atomic_json(res_idx_p, res_idx)

    deleted = edit.get('deleted') or []
    base_fp = edit.get('baseline_fingerprint') or load(run_dir / '01.sdk.json')['fingerprint']
    edit_sha = sha(edit_p)
    cand_fp = res_idx['candidate_fingerprint']

    # Materialize per-candidate 01-axis audio WAVs (when source-mix.npy exists) and dual 01/02 coordinates
    pcm_p = run_dir / 'evidence' / 'acoustics' / 'source-mix.npy'
    pcm = None
    if pcm_p.is_file():
        import numpy as np
        pcm = np.load(pcm_p)

    media_dir = run_dir / 'evidence' / 'residual' / 'media'
    windows = []
    for idx_i, cand in enumerate(res_idx.get('candidates') or []):
        sa, sb = int(cand['source_frames'][0]), int(cand['source_frames'][1])
        ta, tb = mapped(sa, deleted), mapped(sb, deleted)
        row = {
            'candidate_id': str(cand['id']),
            'coordinate_axis_media': '01_source',
            'source_frames': [sa, sb],
            'timeline_frames': [ta, tb],
            'reasons': list(cand.get('reasons') or []),
            'baseline_fingerprint': base_fp,
            'candidate_fingerprint': cand_fp,
            'edit_sha256': edit_sha,
        }
        if pcm is not None and len(pcm) > 0:
            from boundary_adjudicator import _write_wav_slice
            pad_f = int(round(1.5 * fps))
            wlo = max(0, sa - pad_f)
            whi = min(int(course['source']['frames']), sb + pad_f)
            wav_p = media_dir / f'res_{idx_i:03d}_{wlo}_{whi}.wav'
            dur_s = _write_wav_slice(pcm, fps, wlo, whi, wav_p)
            row.update({
                'wav_source_frames': [wlo, whi],
                'wav_duration_s': dur_s,
                'wav_path': str(wav_p.resolve()),
                'wav_sha256': sha(wav_p),
            })
        windows.append(row)

    manifest = {
        'schema': 'residual-evidence-windows-v2',
        'remediation_status': PIPELINE_REMEDIATION_STATUS,
        'coordinate_axis_media': '01_source',
        'baseline_fingerprint': base_fp,
        'candidate_fingerprint': cand_fp,
        'edit_sha256': edit_sha,
        'residual_candidates_sha256': sha(res_idx_p),
        'window_count': len(windows),
        'windows': windows,
    }
    win_p = run_dir / 'residual-evidence-windows.json'
    _atomic_json(win_p, manifest)
    return {'residual_candidates': res_idx, 'residual_windows': manifest}


def recut_reconcile(
    course_path: Path,
    run_dir: Path,
    *,
    new_approved: dict | None = None,
    reason: str = '',
    max_rounds: int = MAX_RESIDUAL_RECUT_ROUNDS,
    include_downstream: bool = True,
    stop_after: str | None = None,
    step_hooks: dict | None = None,
) -> dict:
    """Execute or resume the full deterministic recut rebuild chain (crash-safe & idempotent)."""
    t0 = time.time()
    hooks = dict(step_hooks or {})
    state_p = run_dir / 'evidence' / 'recut-state.json'
    state = load(state_p) if state_p.is_file() else {}

    # Step 1: commit_boundary
    if new_approved is not None:
        commit_res = commit_boundary_revision(run_dir, new_approved, reason=reason, max_rounds=max_rounds)
        bnd_sha = commit_res['boundary_sha256']
        rev = commit_res['revision']
        if state.get('boundary_sha256') != bnd_sha:
            state = {
                'schema': 'recut-state-v1',
                'remediation_status': PIPELINE_REMEDIATION_STATUS,
                'revision': rev,
                'boundary_sha256': bnd_sha,
                'deleted_hash': commit_res['deleted_hash'],
                'status': 'in_progress',
                'completed_steps': ['commit_boundary'],
                'step_receipts': {'commit_boundary': commit_res},
            }
            _atomic_json(state_p, state)
    else:
        app_p = run_dir / 'evidence' / 'approved-boundaries.json'
        require(app_p.is_file(), f'Missing {app_p} for recut_reconcile resume')
        cur_app = load(app_p)
        bnd_sha = cur_app.get('boundary_sha256') or _boundary_content_sha(cur_app)
        rev = int(cur_app.get('revision', 0))
        if state.get('boundary_sha256') != bnd_sha:
            cur_del = [c['source_frames'] for c in (cur_app.get('cuts') or []) if isinstance(c, dict) and c.get('source_frames')]
            state = {
                'schema': 'recut-state-v1',
                'remediation_status': PIPELINE_REMEDIATION_STATUS,
                'revision': rev,
                'boundary_sha256': bnd_sha,
                'deleted_hash': canonical_deleted_hash(cur_del),
                'status': 'in_progress',
                'completed_steps': ['commit_boundary'],
                'step_receipts': {},
            }
            _atomic_json(state_p, state)

    completed = set(state.get('completed_steps') or [])
    executed_this_call: list[str] = []

    def _mark(step_name: str, receipt: dict) -> None:
        completed.add(step_name)
        state['completed_steps'] = [s for s in REBUILD_CHAIN_STEPS if s in completed]
        state.setdefault('step_receipts', {})[step_name] = receipt
        _atomic_json(state_p, state)

    def _run_step(step_name: str, default_fn):
        if step_name in completed:
            return state.get('step_receipts', {}).get(step_name)
        fn = hooks.get(step_name, default_fn)
        receipt = fn(course_path, run_dir)
        executed_this_call.append(step_name)
        _mark(step_name, receipt if isinstance(receipt, dict) else {'ok': True})
        return receipt

    # Step 2: compile_decisions
    def _do_compile_decisions(cp: Path, rd: Path) -> dict:
        from deterministic_compiler import compile_decisions as det_compile_decisions
        res = det_compile_decisions(cp, rd)
        res['decisions_sha256'] = sha(rd / 'reviews' / 'decisions.json')
        return res

    _run_step('compile_decisions', _do_compile_decisions)

    # Step 3: rebuild_02 (edit.json + edited.srt + scope.json + 02-unanchored.otio + 02.sdk.json)
    def _do_rebuild_02(cp: Path, rd: Path) -> dict:
        from course_workflow import compile_decisions as native_compile_decisions
        import headless_timeline
        old_env = os.environ.get('LV_ROUGH_OFFLINE_FIXTURE')
        os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = '1'
        try:
            native_compile_decisions(cp, rd, no_interpretation=False, require_languages=True)
        finally:
            if old_env is None:
                os.environ.pop('LV_ROUGH_OFFLINE_FIXTURE', None)
            else:
                os.environ['LV_ROUGH_OFFLINE_FIXTURE'] = old_env
        headless_timeline.stage(Namespace(stage='resolve_02', course=cp, run=rd), rd, load(cp))
        return {
            'edit_sha256': sha(rd / 'edit.json'),
            'edited_srt_sha256': sha(rd / 'edited.srt'),
            'snap02_fingerprint': load(rd / '02.sdk.json')['fingerprint'],
        }

    _run_step('rebuild_02', _do_rebuild_02)

    # Step 4: regenerate_residual_inputs (01/02 dual-coordinate windows + fresh candidate_fingerprint)
    def _do_regen_residual(cp: Path, rd: Path) -> dict:
        out = build_dual_axis_residual_windows(cp, rd)
        return {
            'candidate_fingerprint': out['residual_candidates']['candidate_fingerprint'],
            'candidate_count': len(out['residual_candidates'].get('candidates') or []),
            'residual_windows_sha256': sha(rd / 'residual-evidence-windows.json'),
        }

    _run_step('regenerate_residual_inputs', _do_regen_residual)

    if stop_after == 'regenerate_residual_inputs':
        state['status'] = 'awaiting_fresh_stage3_verification'
        state['elapsed_seconds'] = round(time.time() - t0, 3)
        if (run_dir / 'edit.json').is_file():
            state['edit_sha256'] = sha(run_dir / 'edit.json')
        if (run_dir / 'reviews' / 'decisions.json').is_file():
            state['decisions_sha256'] = sha(run_dir / 'reviews' / 'decisions.json')
        _atomic_json(state_p, state)
        return {**state, 'executed_steps_this_call': executed_this_call}

    # Step 5: compile_residual (rejects stale obs-res-*.json against new edit_sha256/candidate_fingerprint!)
    def _do_compile_residual(cp: Path, rd: Path) -> dict:
        from deterministic_compiler import compile_residual as det_compile_residual
        res = det_compile_residual(cp, rd)
        res['residual_sha256'] = sha(rd / 'reviews' / 'residual.json')
        return res

    _run_step('compile_residual', _do_compile_residual)

    # Step 6: rebuild_anchors (reviews/anchors.json + 02.otio + anchored.sdk.json)
    def _do_rebuild_anchors(cp: Path, rd: Path) -> dict:
        from course_workflow import prepare_anchors
        from deterministic_compiler import compile_anchors as det_compile_anchors
        import headless_timeline
        res = det_compile_anchors(cp, rd)
        prepare_anchors(rd)
        headless_timeline.stage(Namespace(stage='anchors', course=cp, run=rd), rd, load(cp))
        res['anchored_fingerprint'] = load(rd / 'anchored.sdk.json')['fingerprint']
        return res

    _run_step('rebuild_anchors', _do_rebuild_anchors)

    # Step 7: rebuild_downstream (readback / picture / cleanup / joins_evidence / finish / 03)
    if include_downstream:
        def _do_downstream(cp: Path, rd: Path) -> dict:
            from deterministic_compiler import compile_finish, compile_picture
            import headless_timeline
            from joins_evidence import prepare_join_evidence
            manifest = load(cp)
            headless_timeline.stage(Namespace(stage='readback', course=cp, run=rd), rd, manifest)
            pic_res = compile_picture(cp, rd)
            jman = prepare_join_evidence(cp, rd)
            fin_res = None
            if (rd / 'picture-final.sdk.json').is_file() and (rd / 'cleanup.json').is_file() and (rd / 'picture-plan.json').is_file():
                fin_res = compile_finish(cp, rd)
            headless_timeline.stage(Namespace(stage='resolve_03', course=cp, run=rd), rd, manifest)
            return {
                'picture': pic_res,
                'joins_manifest_edit_sha256': jman['edit_sha256'],
                'finish': fin_res,
            }

        _run_step('rebuild_downstream', _do_downstream)

    state['status'] = 'completed'
    state['elapsed_seconds'] = round(time.time() - t0, 3)
    if (run_dir / 'edit.json').is_file():
        state['edit_sha256'] = sha(run_dir / 'edit.json')
    if (run_dir / 'reviews' / 'decisions.json').is_file():
        state['decisions_sha256'] = sha(run_dir / 'reviews' / 'decisions.json')
    _atomic_json(state_p, state)
    return {
        **state,
        'executed_steps_this_call': executed_this_call,
    }
