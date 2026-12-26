#!/usr/bin/env python3
"""Unified, fail-closed host-subscription scheduler sharing api_batch_runner tasks, validators, and aggregators."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import api_batch_runner as abr
from course_plan import load, require, safe_replace, sha
import observability as obs

SUPPORTED_STAGES = (
    'intake',
    'stage1',
    'stage2',
    'stage2-followups',
    'stage3',
    'stage3-recut',
    'stage4',
    'stage6',
)

STAGE_DISPATCH = {
    'intake': abr.cmd_intake,
    'stage1': abr.cmd_stage1,
    'stage2': abr.cmd_stage2,
    'stage2-followups': abr.cmd_stage2_followups,
    'stage3': abr.cmd_stage3,
    'stage3-recut': abr.cmd_stage3_recut,
    'stage4': abr.cmd_stage4,
    'stage6': abr.cmd_stage6,
}


class _CaptureStop(Exception):
    """Internal control-flow signal to stop stage execution right after capturing exact tasks."""


def _write_json_atomic(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp.json'
    try:
        with tmp.open('w', encoding='utf-8') as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
            fh.flush()
            os.fsync(fh.fileno())
        safe_replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _kernel_lock(lock_path: Path):
    """OS kernel-level non-blocking exclusive lock (auto-released by kernel on SIGKILL/crash)."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(f'Active lock held on {lock_path}') from exc
        else:
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError(f'Active lock held on {lock_path}') from exc
        os.ftruncate(fd, 0)
        os.write(fd, f'{os.getpid()}\n'.encode('ascii'))
        yield lock_path
    finally:
        try:
            if os.name == 'nt':
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _make_stage_args(
    stage: str,
    *,
    course: Path | None = None,
    run: Path | None = None,
    probe_dir: Path | None = None,
    round_idx: int = 0,
    dry_plan_only: bool = False,
    subscription_replay: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        cmd=stage,
        course=Path(course).resolve() if course else None,
        run=Path(run).resolve() if run else None,
        probe_dir=Path(probe_dir).resolve() if probe_dir else None,
        round=int(round_idx or 0),
        prepare_only=False,
        subscription_mode=True,
        subscription_replay=bool(subscription_replay),
        dry_plan_only=dry_plan_only,
        provider=None,
        model=None,
        thinking_budget=None,
        thinking_level=None,
        max_workers=1,
    )


def _plan_base_dir(stage: str, *, run: Path | None, probe_dir: Path | None) -> Path:
    base = Path(probe_dir).resolve() if stage == 'intake' else Path(run).resolve()
    return base / 'evidence' / 'subscription-plan'


def _plan_path_for(stage: str, *, run: Path | None, probe_dir: Path | None, round_idx: int = 0) -> Path:
    fname = f'{stage}-r{round_idx:02d}.json' if round_idx else f'{stage}.json'
    return _plan_base_dir(stage, run=run, probe_dir=probe_dir) / fname


def _capture_live_tasks(
    stage: str,
    *,
    course: Path | None = None,
    run: Path | None = None,
    probe_dir: Path | None = None,
    round_idx: int = 0,
) -> list[dict]:
    """Capture exact task dicts (including prompt, media_paths, version_key, validator, postprocess) with zero network calls."""
    require(stage in STAGE_DISPATCH, f'Unsupported subscription stage: {stage!r}')
    if stage == 'stage3-recut':
        ns = _make_stage_args(stage, course=course, run=run, round_idx=round_idx, dry_plan_only=True)
        res = abr.cmd_stage3_recut(ns)
        return list(res.get('tasks') or []) if isinstance(res, dict) and res.get('recut_needed') else []

    captured: list[dict] = []

    def _intercept(tasks, cfg, max_workers=1):
        captured.extend(tasks)
        raise _CaptureStop()

    ns = _make_stage_args(stage, course=course, run=run, probe_dir=probe_dir, round_idx=round_idx, subscription_replay=True)
    with patch.object(abr, 'run_api_batch', side_effect=_intercept):
        try:
            STAGE_DISPATCH[stage](ns)
        except _CaptureStop:
            pass
    return captured


def _media_descriptors(paths: list[str]) -> list[dict]:
    out = []
    seen = set()
    for raw in paths:
        p = Path(raw).expanduser().resolve()
        require(p.is_file(), f'Required media file missing on disk: {p}')
        ps = str(p)
        if ps not in seen:
            seen.add(ps)
            out.append({'path': ps, 'sha256': sha(p), 'bytes': p.stat().st_size})
    return out


def _validate_existing_obs(task: dict) -> tuple[bool, str]:
    """Strict already_done check: file exists + obs_contracts validator + media SHA256 + version_key + not forced."""
    if task.get('force_reobserve'):
        return False, 'force_reobserve'
    out_p = Path(task['output_path'])
    if not out_p.is_file():
        return False, 'missing'
    try:
        doc = load(out_p)
    except Exception as exc:
        return False, f'unreadable:{exc}'
    if not isinstance(doc, dict):
        return False, 'not_dict'
    if doc.get('version_key') != task.get('version_key'):
        return False, f"version_key_mismatch:{doc.get('version_key')!r}!={task.get('version_key')!r}"
    if doc.get('schema_version') != task.get('schema_version'):
        return False, 'schema_version_mismatch'
    expected_media = _media_descriptors(task.get('media_paths') or [])
    rec_media = doc.get('media_files')
    if not isinstance(rec_media, list) or len(rec_media) != len(expected_media):
        return False, 'media_count_mismatch'
    rec_map = {str(Path(m['path']).resolve()): m.get('sha256') for m in rec_media if isinstance(m, dict) and m.get('path')}
    for em in expected_media:
        if rec_map.get(em['path']) != em['sha256']:
            return False, f"media_sha_mismatch:{em['path']}"
    validator = task.get('validator')
    if validator is None:
        return False, 'missing_validator_contract'
    try:
        res = doc.get('result')
        if not isinstance(res, dict):
            return False, 'missing_result_dict'
        ok_v = validator(res)
        if ok_v is False:
            return False, 'validator_returned_false'
    except Exception as exc:
        return False, f'validator_failed:{exc}'
    return True, 'ok'


def _serialize_task(task: dict, *, force_reobserve: bool = False) -> dict:
    validator = task.get('validator')
    require(callable(validator), f"Task {task.get('task_id')!r} has no callable obs_contracts validator (fail-closed)")
    t_with_force = dict(task, force_reobserve=force_reobserve)
    done, reason = _validate_existing_obs(t_with_force)
    media_desc = _media_descriptors(task.get('media_paths') or [])
    return {
        'task_id': str(task['task_id']),
        'version_key': str(task.get('version_key') or ''),
        'schema_version': task.get('schema_version'),
        'normalizer_version': task.get('normalizer_version'),
        'output_path': str(Path(task['output_path']).resolve()),
        'media_paths': [m['path'] for m in media_desc],
        'expected_media': media_desc,
        'prompt': str(task.get('prompt') or ''),
        'validator_name': getattr(validator, '__name__', repr(validator)),
        'force_reobserve': bool(force_reobserve),
        'already_done': bool(done),
        'status_reason': reason,
        'meta': task.get('meta') or {},
    }


def _chunk_batches(items: list[dict], batch_size: int) -> list[dict]:
    bs = max(1, int(batch_size))
    pending = [it for it in items if not it.get('already_done')]
    batches = []
    for idx in range(0, len(pending), bs):
        chunk = pending[idx:idx + bs]
        batches.append({
            'batch_index': len(batches),
            'task_ids': [c['task_id'] for c in chunk],
            'count': len(chunk),
        })
    return batches


def _execute_recut_wal(plan_path: Path, plan_doc: dict, *, fault_hook=None) -> dict:
    """Idempotently execute pre_obs_copies -> archive_moves -> history commit -> status=prepared."""
    if fault_hook:
        fault_hook('before_first_move', plan_path, plan_doc)

    for cp_item in plan_doc.get('pre_obs_copies') or []:
        src = Path(cp_item['src'])
        dst = Path(cp_item['dst'])
        if dst.is_file():
            continue
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(dst))

    moves = plan_doc.get('archive_moves') or []
    for idx, mv in enumerate(moves):
        src = Path(mv['src'])
        dst = Path(mv['dst'])
        if not src.exists() and dst.is_file():
            continue
        require(src.is_file(), f'WAL recovery failed: both src and dst missing for archive move {mv}')
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        if fault_hook and idx == 0:
            fault_hook('mid_move', plan_path, plan_doc)

    if fault_hook:
        fault_hook('before_history_commit', plan_path, plan_doc)

    hist_p = Path(plan_doc['history_path'])
    hist = load(hist_p) if hist_p.is_file() else {'schema': 'stage3-recut-history-v1', 'rounds': []}
    rounds = list(hist.get('rounds') or [])
    entry = plan_doc['history_entry']
    if not any(r.get('round') == entry.get('round') for r in rounds):
        rounds.append(entry)
    _write_json_atomic(hist_p, {'schema': 'stage3-recut-history-v1', 'rounds': rounds})

    plan_doc['status'] = 'prepared'
    plan_doc['prepared_at'] = datetime.now(timezone.utc).isoformat()
    _write_json_atomic(plan_path, plan_doc)
    return plan_doc


def plan_stage(
    stage: str,
    *,
    course: Path | None = None,
    run: Path | None = None,
    probe_dir: Path | None = None,
    round_idx: int = 0,
    batch_size: int = 3,
    fault_hook=None,
) -> dict:
    """Build a zero-network, deterministic subscription plan for any of the 8 stages."""
    require(stage in SUPPORTED_STAGES, f'Unsupported stage {stage!r}; expected one of {SUPPORTED_STAGES}')
    if stage == 'intake':
        require(probe_dir is not None, '--probe-dir is required for stage=intake')
    else:
        require(run is not None, f'--run is required for stage={stage}')
        if stage in ('stage1', 'stage2', 'stage2-followups', 'stage3', 'stage3-recut'):
            require(course is not None, f'--course is required for stage={stage}')

    from content_contract import resolve_content_route, require_stage_allowed
    route = resolve_content_route(load(course), required=False) if course else None
    if route and stage in ('stage3', 'stage3-recut'):
        require_stage_allowed(route, 'stage3')
    plan_path = _plan_path_for(stage, run=run, probe_dir=probe_dir, round_idx=round_idx)
    planned_at_epoch = time.time()
    run_resolved = Path(run).resolve() if run is not None else None
    has_run_state = bool(run_resolved is not None and (run_resolved / 'state.json').is_file())
    open_request_id = obs.safe(obs.find_open_request_id, run_resolved, stage) if has_run_state else None

    def _annotate_batches(raw_batches: list[dict]) -> list[dict]:
        annotated = []
        for b in raw_batches:
            item = {**b, 'planned_epoch': planned_at_epoch}
            if run_resolved is not None:
                item['obs_batch_id'] = obs.digest([str(run_resolved), stage, int(round_idx), sorted(b['task_ids'])])[:32]
            annotated.append(item)
        return annotated

    if stage == 'stage3-recut':
        lock_path = plan_path.with_suffix('.lock')
        with _kernel_lock(lock_path):
            if plan_path.is_file():
                existing = load(plan_path)
                if route:
                    require(existing.get('content_route') == route,
                            'Stale recut content_route; resolve the previous WAL before reclassification and re-plan Stage 3')
                if existing.get('status') == 'prepared':
                    return {'plan_path': str(plan_path), 'resumed_existing': True, **existing}
                if existing.get('status') == 'preparing':
                    done_doc = _execute_recut_wal(plan_path, existing, fault_hook=fault_hook)
                    return {'plan_path': str(plan_path), 'recovered_wal': True, **done_doc}

            ns = _make_stage_args(stage, course=course, run=run, round_idx=round_idx, dry_plan_only=True)
            dry = abr.cmd_stage3_recut(ns)
            if not dry.get('recut_needed'):
                doc = {
                    'schema': 'subscription-plan-v1',
                    **({'content_route': route} if route else {}),
                    'stage': stage,
                    'round': int(round_idx),
                    'status': 'prepared',
                    'recut_needed': False,
                    'course': str(Path(course).resolve()) if course else None,
                    'run': str(run_resolved) if run_resolved else None,
                    'planned_at_epoch': planned_at_epoch,
                    **({'request_id': open_request_id} if open_request_id else {}),
                    'tasks': [],
                    'batches': [],
                    'created_at': datetime.now(timezone.utc).isoformat(),
                }
                _write_json_atomic(plan_path, doc)
                return {'plan_path': str(plan_path), **doc}

            ser_tasks = [_serialize_task(t, force_reobserve=True) for t in dry['tasks']]
            wal_batches = _annotate_batches(_chunk_batches(ser_tasks, batch_size))
            wal_doc = {
                'schema': 'subscription-plan-v1',
                **({'content_route': route} if route else {}),
                'stage': stage,
                'round': int(dry['round']),
                'status': 'preparing',
                'recut_needed': True,
                'course': str(Path(course).resolve()),
                'run': str(run_resolved),
                'probe_dir': None,
                'batch_size': int(batch_size),
                'planned_at_epoch': planned_at_epoch,
                **({'request_id': open_request_id} if open_request_id else {}),
                'tasks': ser_tasks,
                'batches': wal_batches,
                'pre_obs_copies': dry['pre_obs_copies'],
                'archive_moves': dry['archive_moves'],
                'history_path': dry['history_path'],
                'history_entry': dry['history_entry'],
                'upstream_hashes': _upstream_dependency_hashes(
                    course, run, stage=stage, exclude_paths={t['output_path'] for t in ser_tasks}
                ),
                'created_at': datetime.now(timezone.utc).isoformat(),
            }
            # Write WAL BEFORE touching any file on disk!
            _write_json_atomic(plan_path, wal_doc)
            done_doc = _execute_recut_wal(plan_path, wal_doc, fault_hook=fault_hook)
            if has_run_state:
                obs.safe(obs.emit, run_resolved, 'subscription_plan', stage=stage, round=int(dry['round']),
                         request_id=open_request_id, total_tasks=len(ser_tasks),
                         pending_count=len(ser_tasks), batch_count=len(wal_batches), plan_path=str(plan_path))
            return {'plan_path': str(plan_path), **done_doc}

    live_tasks = _capture_live_tasks(stage, course=course, run=run, probe_dir=probe_dir, round_idx=round_idx)
    ser_tasks = [_serialize_task(t, force_reobserve=False) for t in live_tasks]
    profile_routing = None
    if course is not None and Path(course).is_file():
        from category_router import resolve_profile, prompt_guidance_for_profile
        routed = resolve_profile(Path(course))
        profile_routing = {
            'category': routed['category'],
            'subprofile': routed['subprofile'],
            'difficulty_tier': routed['difficulty_tier'],
            'guidance': prompt_guidance_for_profile(routed),
        }
    batches = _annotate_batches(_chunk_batches(ser_tasks, batch_size))
    doc = {
        'schema': 'subscription-plan-v1',
        **({'content_route': route} if route else {}),
        'stage': stage,
        'round': int(round_idx),
        'status': 'prepared',
        'course': str(Path(course).resolve()) if course else None,
        'run': str(run_resolved) if run_resolved else None,
        'probe_dir': str(Path(probe_dir).resolve()) if probe_dir else None,
        'batch_size': int(batch_size),
        'planned_at_epoch': planned_at_epoch,
        **({'request_id': open_request_id} if open_request_id else {}),
        'profile_routing': profile_routing,
        'upstream_hashes': _upstream_dependency_hashes(
            course, run, stage=stage, exclude_paths={t['output_path'] for t in ser_tasks}
        ),
        'tasks': ser_tasks,
        'batches': batches,
        'dispatch': {'mode': 'parallel_batches', 'max_concurrency': 4,
                     'coordinator_reads_media': False, 'worker_writes_observations': False,
                     'instruction': 'Run independent batches in parallel on audio-capable host workers; return task_id/payload JSON only. Coordinator records and verifies centrally. If unavailable, use configured REST API or report the missing capability; do not silently serialize full-course media in the coordinator.'},
        'total_tasks': len(ser_tasks),
        'already_done_count': sum(1 for t in ser_tasks if t['already_done']),
        'pending_count': sum(1 for t in ser_tasks if not t['already_done']),
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    for batch in doc['batches']:
        job_path = plan_path.parent / (plan_path.stem + '-batches') / f'batch-{batch["batch_index"]:03d}.json'
        batch['job_path'] = str(job_path)
        _write_json_atomic(job_path, {
            'stage': stage,
            'round': int(round_idx),
            'batch_index': batch['batch_index'],
            **({'obs_batch_id': batch['obs_batch_id']} if 'obs_batch_id' in batch else {}),
            **({'request_id': open_request_id} if open_request_id else {}),
            'planned_epoch': planned_at_epoch,
            'plan_path': str(plan_path),
            'instruction': doc['dispatch']['instruction'],
            'tasks': [t for t in ser_tasks if t['task_id'] in batch['task_ids']],
        })
    _write_json_atomic(plan_path, doc)
    if has_run_state:
        obs.safe(obs.emit, run_resolved, 'subscription_plan', stage=stage, round=int(round_idx),
                 request_id=open_request_id, total_tasks=len(ser_tasks),
                 pending_count=doc['pending_count'], batch_count=len(doc['batches']), plan_path=str(plan_path))
    return {'plan_path': str(plan_path), **doc}


def _load_live_task_map(plan_doc: dict) -> dict[str, dict]:
    stage = plan_doc['stage']
    from content_contract import resolve_content_route, require_stage_allowed
    if plan_doc.get('course') and Path(plan_doc['course']).is_file():
        route = resolve_content_route(load(plan_doc['course']), required=False)
        if route and stage in ('stage3', 'stage3-recut'):
            require_stage_allowed(route, 'stage3')
            require(all(':policy:' + route['policy_digest'] in t.get('version_key', '') for t in plan_doc.get('tasks') or []),
                    'Stale recut policy_digest; regenerate plan')
    course = Path(plan_doc['course']) if plan_doc.get('course') else None
    run = Path(plan_doc['run']) if plan_doc.get('run') else None
    probe_dir = Path(plan_doc['probe_dir']) if plan_doc.get('probe_dir') else None
    round_idx = int(plan_doc.get('round') or 0)
    if stage == 'stage3-recut':
        # Re-hydrate tasks from plan_doc + obs_contracts validator lookup because archive_moves already ran
        return _rehydrate_recut_validators(plan_doc)
    live = _capture_live_tasks(stage, course=course, run=run, probe_dir=probe_dir, round_idx=round_idx)
    return {str(t['task_id']): t for t in live}


def _rehydrate_recut_validators(plan_doc: dict) -> dict[str, dict]:
    import obs_contracts as oc
    out = {}
    for t in plan_doc.get('tasks') or []:
        tid = str(t['task_id'])
        vname = t.get('validator_name')
        validator = getattr(oc, vname, None) if isinstance(vname, str) else None
        require(callable(validator), f'Unknown or non-callable obs_contracts validator for {tid}: {vname!r} (fail-closed)')
        out[tid] = {
            **t,
            'validator': validator,
            'postprocess': abr._unwrap_dict,
        }
    return out


def _upstream_dependency_hashes(
    course: Path | None,
    run: Path | None,
    *,
    stage: str | None = None,
    exclude_paths: set[str] | None = None,
) -> dict[str, str]:
    """Snapshot SHA256 of key upstream artifacts so stale plans (including stage3-recut) are always caught (F-002).

    Mutable observation files belonging to the current stage's own targets (`exclude_paths`) or
    stage2/non-recut perception outputs are excluded so re-observation / multi-batch recording
    never falsely triggers `plan_stale_upstream_changed`.
    """
    excluded = {str(Path(p).resolve()) for p in (exclude_paths or ())}
    out: dict[str, str] = {}
    if course is not None:
        cp_p = Path(course).resolve()
        if cp_p.is_file():
            out[str(cp_p)] = sha(cp_p)
    if run is not None:
        rdir = Path(run).resolve()
        for rel in (
            'scan.json',
            'scenes.json',
            '01.sdk.json',
            'evidence/perception/plan.json',
            'evidence/perception/perception-plan.json',
            'edit.json',
            '02.sdk.json',
            'anchored.sdk.json',
            'evidence/anchors/visual-browse-plan.json',
            *({
                'stage4': ('evidence/approved-boundaries.json', 'evidence/anchors/event-verify-plan.json', 'edited.srt'),
                'stage6': ('evidence/join-review/manifest.json', 'cleanup.json'),
            }.get(stage, ())),
        ):
            p = rdir / rel
            if p.is_file():
                ps = str(p.resolve())
                if ps not in excluded:
                    out[ps] = sha(p)
        # Only snapshot immutable sibling perception obs files for stage3-recut (or default legacy caller stage=None),
        # never mixing this stage's own mutable obs-*.json targets into upstream_hashes.
        if stage in (None, 'stage3-recut'):
            perc_dir = rdir / 'evidence' / 'perception'
            if perc_dir.is_dir():
                for op in sorted(perc_dir.glob('obs-*.json')):
                    if op.is_file() and not op.name.startswith('._'):
                        ops = str(op.resolve())
                        if ops not in excluded:
                            out[ops] = sha(op)
    return out


def _live_expected_media(lt: dict) -> list[dict]:
    if isinstance(lt.get('expected_media'), list):
        return [
            {'path': str(Path(m['path']).resolve()), 'sha256': m['sha256']}
            for m in lt['expected_media']
            if isinstance(m, dict) and m.get('path') and m.get('sha256')
        ]
    out = []
    seen = set()
    for raw in (lt.get('media_paths') or lt.get('media_files') or []):
        mp = Path(raw['path'] if isinstance(raw, dict) else raw).expanduser().resolve()
        ps = str(mp)
        if ps in seen:
            continue
        seen.add(ps)
        if not mp.is_file():
            out.append({'path': ps, 'sha256': None})
        else:
            out.append({'path': ps, 'sha256': sha(mp)})
    return out


def _check_plan_vs_live_contract(plan_doc: dict, live_map: dict[str, dict]) -> list[dict]:
    """Compare saved plan tasks & upstream artifacts against live state (F-002)."""
    drifts: list[dict] = []
    for up_path_str, expected_sha in (plan_doc.get('upstream_hashes') or {}).items():
        up_p = Path(up_path_str)
        if not up_p.is_file():
            drifts.append({'task_id': '__upstream__', 'reason': 'plan_stale_upstream_missing', 'path': up_path_str})
        elif sha(up_p) != expected_sha:
            drifts.append({'task_id': '__upstream__', 'reason': 'plan_stale_upstream_changed', 'path': up_path_str})

    plan_tasks_by_id = {str(t['task_id']): t for t in (plan_doc.get('tasks') or [])}
    plan_ids = set(plan_tasks_by_id.keys())
    live_ids = set(live_map.keys())
    for tid in sorted(live_ids - plan_ids):
        drifts.append({'task_id': tid, 'reason': 'plan_missing_live_task'})
    for tid in sorted(plan_ids - live_ids):
        drifts.append({'task_id': tid, 'reason': 'plan_stale_removed_task'})
    for tid in sorted(plan_ids & live_ids):
        pt = plan_tasks_by_id[tid]
        lt = live_map[tid]
        if str(pt.get('version_key') or '') != str(lt.get('version_key') or ''):
            drifts.append({
                'task_id': tid,
                'reason': 'plan_stale_version_key',
                'plan_version_key': pt.get('version_key'),
                'live_version_key': lt.get('version_key'),
            })
            continue
        if str(Path(pt['output_path']).resolve()) != str(Path(lt['output_path']).resolve()):
            drifts.append({'task_id': tid, 'reason': 'plan_stale_output_path'})
            continue
        if (
            str(pt.get('schema_version', '2.0')) != str(lt.get('schema_version', '2.0'))
            or str(pt.get('normalizer_version', 'norm-v1')) != str(lt.get('normalizer_version', 'norm-v1'))
        ):
            drifts.append({'task_id': tid, 'reason': 'plan_stale_schema'})
            continue
        if 'prompt' in lt and 'prompt' in pt and str(pt.get('prompt') or '') != str(lt.get('prompt') or ''):
            drifts.append({'task_id': tid, 'reason': 'plan_stale_prompt_context'})
            continue
        if 'meta' in lt and 'meta' in pt and (pt.get('meta') or {}) != (lt.get('meta') or {}):
            drifts.append({'task_id': tid, 'reason': 'plan_stale_meta_context'})
            continue
        plan_media = [
            {'path': str(Path(m['path']).resolve()), 'sha256': m['sha256']}
            for m in (pt.get('expected_media') or [])
            if isinstance(m, dict) and m.get('path')
        ]
        live_media = _live_expected_media(lt)
        if [m['path'] for m in plan_media] != [m['path'] for m in live_media]:
            drifts.append({'task_id': tid, 'reason': 'plan_stale_media_set'})
            continue
        if any(pm['sha256'] != lm['sha256'] or lm['sha256'] is None for pm, lm in zip(plan_media, live_media)):
            drifts.append({'task_id': tid, 'reason': 'plan_stale_media_sha256'})
            continue
    return drifts


def _finalize_stage_if_complete(plan_doc: dict, live_map: dict[str, dict]) -> dict | None:
    """When ALL live stage tasks pass full version/media/validator verification, replay through api_batch_runner aggregator."""
    stage = plan_doc['stage']
    if stage in ('stage3-recut',):
        return None
    tasks_meta = plan_doc.get('tasks') or []
    if not tasks_meta:
        return None
    if _check_plan_vs_live_contract(plan_doc, live_map):
        return None

    recorded_by_id = {}
    for pt in tasks_meta:
        tid = str(pt['task_id'])
        lt = live_map.get(tid)
        if not lt or not callable(lt.get('validator')):
            return None
        check_task = {
            **pt,
            'version_key': lt['version_key'],
            'validator': lt['validator'],
            'force_reobserve': False,
        }
        ok, _reason = _validate_existing_obs(check_task)
        if not ok:
            return None
        recorded_by_id[tid] = load(Path(pt['output_path']))

    def _replay_batch(tasks, cfg, max_workers=1):
        recs = []
        for t in tasks:
            tid = str(t['task_id'])
            require(tid in recorded_by_id, f'Missing recorded observation for {tid} during stage finalization')
            recs.append(recorded_by_id[tid])
        return recs

    course = Path(plan_doc['course']) if plan_doc.get('course') else None
    run = Path(plan_doc['run']) if plan_doc.get('run') else None
    probe_dir = Path(plan_doc['probe_dir']) if plan_doc.get('probe_dir') else None
    round_idx = int(plan_doc.get('round') or 0)
    ns = _make_stage_args(stage, course=course, run=run, probe_dir=probe_dir, round_idx=round_idx, subscription_replay=True)
    with patch.object(abr, 'run_api_batch', side_effect=_replay_batch):
        return STAGE_DISPATCH[stage](ns)


def _normalize_record_items(raw_items) -> list[dict]:
    """Normalize host-submitted JSON into a non-empty list of {'task_id', 'payload'} dicts (fail-closed)."""
    items = raw_items
    if isinstance(items, dict):
        if 'task_id' in items:
            items = [items]
        elif isinstance(items.get('results'), list):
            items = items['results']
        elif isinstance(items.get('items'), list):
            items = items['items']
        elif isinstance(items.get('tasks'), list):
            items = items['tasks']
    require(
        isinstance(items, list) and items,
        'Results payload must be a non-empty JSON list: [{"task_id": "...", "payload": {...}}] '
        '(also accepts a single {"task_id": "...", "payload": {...}} object or {"results": [...]})',
    )
    normalized: list[dict] = []
    for item in items:
        require(isinstance(item, dict), 'Each result entry must be a JSON object with keys "task_id" and "payload"')
        has_payload = 'payload' in item and item['payload'] is not None
        has_result = 'result' in item and item['result'] is not None
        if has_payload and has_result:
            require(item['payload'] == item['result'], f'Task {item.get("task_id")!r} has conflicting "payload" and "result" keys')
        if not has_payload and has_result:
            item = {**item, 'payload': item['result']}
        normalized.append(item)
    return normalized


def _extract_record_envelope(raw_items) -> dict:
    """Extract optional batch timing/model/token metadata from an envelope dict (never raises on list inputs)."""
    if not isinstance(raw_items, dict) or 'task_id' in raw_items:
        return {}
    keys = (
        'batch_index', 'batch_id', 'started_at_epoch', 'ended_at_epoch',
        'elapsed_seconds', 'model', 'audio_capability', 'token_usage', 'usage',
        'submission_id',
    )
    return {k: raw_items[k] for k in keys if k in raw_items and raw_items[k] is not None}


def _merge_item_usage(items: list[dict]) -> dict | None:
    acc: dict[str, int] = {}
    observed = False
    for it in items:
        raw_u = it.get('token_usage') if it.get('token_usage') is not None else it.get('usage')
        norm = obs.normalize_token_usage(raw_u)
        if norm:
            observed = True
            for k, v in norm.items():
                acc[k] = acc.get(k, 0) + v
    return obs.normalize_token_usage(acc) if observed else None


def record_results(
    plan_path: Path,
    results_items: list[dict] | dict,
    *,
    finalize: bool = True,
    batch_meta: dict | None = None,
) -> dict:
    """Validate host-submitted payloads against exact obs_contracts validators, bind real media SHA256, and write atomically."""
    plan_path = Path(plan_path).resolve(strict=True)
    plan_doc = load(plan_path)
    require(plan_doc.get('schema') == 'subscription-plan-v1', f'Invalid subscription plan schema: {plan_path}')
    require(plan_doc.get('status') == 'prepared', f'Subscription plan is not prepared (status={plan_doc.get("status")!r})')
    env_meta = _extract_record_envelope(results_items)
    results_items = _normalize_record_items(results_items)

    merged_meta: dict = {**env_meta, **{k: v for k, v in (batch_meta or {}).items() if v is not None}}

    plan_tasks_by_id = {str(t['task_id']): t for t in (plan_doc.get('tasks') or [])}
    live_map = _load_live_task_map(plan_doc)
    drifts = _check_plan_vs_live_contract(plan_doc, live_map)
    require(
        not drifts,
        f'Subscription plan is stale against live task contract; re-run `subscription_runner.py plan`: {drifts}',
    )

    # Phase 1: Validate EVERY item before writing ANY file (fail-closed)
    staged_writes: list[tuple[Path, dict]] = []
    for item in results_items:
        require(isinstance(item, dict), 'Each result entry must be a JSON object')
        tid = str(item.get('task_id') or '')
        require(tid in plan_tasks_by_id, f'Unknown task_id not in subscription plan: {tid!r}')
        require(tid in live_map, f'Unable to resolve live validator contract for task_id: {tid!r}')
        pt = plan_tasks_by_id[tid]
        lt = live_map[tid]
        validator = lt.get('validator')
        require(callable(validator), f'Missing callable validator for task_id: {tid!r} (fail-closed)')

        raw_payload = item.get('payload')
        require(isinstance(raw_payload, (dict, list)), f'Task {tid!r} payload must be a JSON object or list')
        post = lt.get('postprocess')
        processed = post(raw_payload) if callable(post) else raw_payload
        validated = validator(processed)
        require(validated is not False, f'Validator {getattr(validator, "__name__", validator)} rejected task {tid!r}')
        if isinstance(validated, dict):
            processed = validated
        require(isinstance(processed, dict), f'Task {tid!r} normalized payload must be a JSON object')

        # Verify real media on disk matches plan SHA256
        media_files = []
        for em in pt.get('expected_media') or []:
            mp = Path(em['path'])
            require(mp.is_file(), f'Media file missing on disk for {tid!r}: {mp}')
            actual_sha = sha(mp)
            require(actual_sha == em['sha256'], f'Media SHA256 mismatch on disk for {tid!r}: {mp}')
            media_files.append({'path': str(mp.resolve()), 'sha256': actual_sha})

        item_usage = obs.normalize_token_usage(item.get('token_usage') if item.get('token_usage') is not None else item.get('usage'))
        item_model = item.get('model') if isinstance(item.get('model'), str) and item.get('model').strip() else None
        item_elapsed = item.get('elapsed_seconds') if isinstance(item.get('elapsed_seconds'), (int, float)) else item.get('wall_seconds')
        item_cap = item.get('audio_capability') if item.get('audio_capability') in ('native_audio', 'text_only', 'unknown') else None

        obs_doc = {
            'task_id': tid,
            'version_key': lt['version_key'],
            'schema_version': lt.get('schema_version', pt['schema_version']),
            'normalizer_version': lt.get('normalizer_version', pt['normalizer_version']),
            'backend': 'subscription',
            'provider': 'host_subscription',
            **({'model': item_model} if item_model else {}),
            **({'audio_capability': item_cap} if item_cap else {}),
            **({'wall_seconds': float(item_elapsed)} if isinstance(item_elapsed, (int, float)) and float(item_elapsed) >= 0 else {}),
            **({'usage': item_usage} if item_usage else {}),
            'media_files': media_files,
            'meta': pt.get('meta') or {},
            'result': processed,
            'recorded_at': datetime.now(timezone.utc).isoformat(),
        }
        staged_writes.append((Path(pt['output_path']), obs_doc))

    # Phase 2: Atomic writes
    written = []
    for out_p, obs_doc in staged_writes:
        _write_json_atomic(out_p, obs_doc)
        written.append(str(out_p))

    obs_batch = None
    run_str = plan_doc.get('run')
    if run_str and Path(run_str).is_dir():
        run_p = Path(run_str).resolve()
        sub_tids = sorted(str(it['task_id']) for it in results_items)
        planned_batches = plan_doc.get('batches') or []
        matched_batch = None
        if merged_meta.get('batch_index') is not None:
            b_idx = int(merged_meta['batch_index'])
            matched_batch = next((b for b in planned_batches if b.get('batch_index') == b_idx), None)
        if matched_batch is None:
            sub_set = set(sub_tids)
            matched_batch = next((b for b in planned_batches if set(b.get('task_ids') or []) == sub_set), None)
        planned_ep = (
            (matched_batch or {}).get('planned_epoch')
            or next((b.get('planned_epoch') for b in planned_batches if set(b.get('task_ids') or []) & set(sub_tids) and b.get('planned_epoch')), None)
            or plan_doc.get('planned_at_epoch')
        )

        raw_bid = merged_meta.get('batch_id')
        resolved_bid = str(raw_bid) if raw_bid else (matched_batch.get('obs_batch_id') if matched_batch else None)

        exp_start = merged_meta.get('started_at_epoch')
        if exp_start is None:
            starts = [float(it['started_at_epoch']) for it in results_items if isinstance(it.get('started_at_epoch'), (int, float))]
            exp_start = min(starts) if starts else None
        exp_end = merged_meta.get('ended_at_epoch')
        if exp_end is None:
            ends = [float(it['ended_at_epoch']) for it in results_items if isinstance(it.get('ended_at_epoch'), (int, float))]
            exp_end = max(ends) if ends else None
        exp_elapsed = merged_meta.get('elapsed_seconds')
        if exp_elapsed is None:
            els = [float(it['elapsed_seconds']) for it in results_items if isinstance(it.get('elapsed_seconds'), (int, float)) and float(it['elapsed_seconds']) >= 0]
            exp_elapsed = max(els) if els else None

        now_ep = time.time()
        if exp_start is not None and exp_end is not None:
            s_ep = float(exp_start)
            e_ep = max(s_ep, float(exp_end))
            t_key = {'mode': 'explicit_bounds', 'start': round(s_ep, 6), 'end': round(e_ep, 6)}
            attr_src = 'explicit'
        elif exp_start is not None:
            s_ep = float(exp_start)
            el_val = float(exp_elapsed) if exp_elapsed is not None else None
            e_ep = s_ep + el_val if el_val is not None else max(s_ep, now_ep)
            t_key = {'mode': 'explicit_start', 'start': round(s_ep, 6), 'elapsed': round(el_val, 6) if el_val is not None else None}
            attr_src = 'explicit'
        elif exp_end is not None:
            e_ep = float(exp_end)
            el_val = float(exp_elapsed) if exp_elapsed is not None else None
            s_ep = max(0.0, e_ep - el_val) if el_val is not None else min(e_ep, float(planned_ep or e_ep))
            t_key = {'mode': 'explicit_end', 'end': round(e_ep, 6), 'elapsed': round(el_val, 6) if el_val is not None else None}
            attr_src = 'explicit'
        elif exp_elapsed is not None:
            el_val = max(0.0, float(exp_elapsed))
            e_ep = now_ep
            s_ep = max(0.0, e_ep - el_val)
            t_key = {'mode': 'explicit_duration', 'elapsed': round(el_val, 6)}
            attr_src = 'explicit'
        else:
            e_ep = now_ep
            s_ep = min(e_ep, float(planned_ep)) if isinstance(planned_ep, (int, float)) else e_ep
            t_key = {'mode': 'implicit'}
            attr_src = 'plan_to_record'

        eff_tokens = obs.normalize_token_usage(
            merged_meta.get('token_usage') if merged_meta.get('token_usage') is not None else merged_meta.get('usage')
        )
        if eff_tokens is None:
            eff_tokens = _merge_item_usage(results_items)

        eff_model = merged_meta.get('model')
        if not eff_model:
            item_models = {str(it['model']).strip() for it in results_items if isinstance(it.get('model'), str) and it['model'].strip()}
            if len(item_models) == 1:
                eff_model = next(iter(item_models))

        eff_cap = merged_meta.get('audio_capability') or 'unknown'
        if eff_cap == 'unknown':
            item_caps = {it['audio_capability'] for it in results_items if it.get('audio_capability') in ('native_audio', 'text_only')}
            if len(item_caps) == 1:
                eff_cap = next(iter(item_caps))

        payload_digest = obs.digest([{'task_id': doc['task_id'], 'result': doc['result']} for _p, doc in staged_writes])
        obs_batch = obs.safe(
            obs.record_subscription_batch,
            run_p,
            batch_id=resolved_bid,
            request_id=plan_doc.get('request_id'),
            stage=plan_doc['stage'],
            task_ids=sub_tids,
            start_epoch=s_ep,
            end_epoch=e_ep,
            status='submitted',
            audio_capability=eff_cap,
            model=eff_model,
            token_usage=eff_tokens,
            token_source='subscription-reported' if eff_tokens else None,
            attribution_source=attr_src,
            payload_digest=payload_digest,
            timing_key=t_key,
            submission_id=merged_meta.get('submission_id'),
        )

    finalized = _finalize_stage_if_complete(plan_doc, live_map) if finalize else None
    if run_str and (Path(run_str) / 'state.json').is_file() and (obs_batch is not None or finalized is not None):
        try:
            from performance_report import generate as _perf_generate
            obs.safe(_perf_generate, Path(run_str).resolve())
        except Exception:
            pass
    return {
        'ok': True,
        'stage': plan_doc['stage'],
        'recorded_count': len(written),
        'written_paths': written,
        'finalized': finalized is not None,
        'finalize_summary': finalized,
        **({'observability_batch': obs_batch} if obs_batch else {}),
    }


def verify_plan(plan_path: Path) -> dict:
    """Verify all tasks in a subscription plan match live task contracts and have valid, media-verified obs files."""
    plan_path = Path(plan_path).resolve(strict=True)
    plan_doc = load(plan_path)
    require(plan_doc.get('schema') == 'subscription-plan-v1', f'Invalid subscription plan schema: {plan_path}')
    live_map = _load_live_task_map(plan_doc)
    drifts = _check_plan_vs_live_contract(plan_doc, live_map)
    drift_by_tid = {d['task_id']: d for d in drifts}

    done = []
    missing = []
    invalid = [d for d in drifts if d['reason'] in ('plan_missing_live_task', 'plan_stale_upstream_missing', 'plan_stale_upstream_changed')]
    for pt in plan_doc.get('tasks') or []:
        tid = str(pt['task_id'])
        if tid in drift_by_tid:
            invalid.append(drift_by_tid[tid])
            continue
        lt = live_map.get(tid)
        if not lt or not callable(lt.get('validator')):
            invalid.append({'task_id': tid, 'reason': 'missing_validator_contract'})
            continue
        check_task = {
            **pt,
            'version_key': lt['version_key'],
            'validator': lt['validator'],
            'force_reobserve': False,
        }
        ok, reason = _validate_existing_obs(check_task)
        if ok:
            done.append(tid)
        elif reason == 'missing':
            missing.append(tid)
        else:
            invalid.append({'task_id': tid, 'reason': reason})

    ok_all = (len(missing) == 0 and len(invalid) == 0)
    return {
        'ok': ok_all,
        'stage': plan_doc['stage'],
        'plan_path': str(plan_path),
        'total': len(plan_doc.get('tasks') or []),
        'done': len(done),
        'missing': missing,
        'invalid': invalid,
        'plan_drifts': drifts,
    }


def _compact_plan_output(res: dict) -> dict:
    batches = res.get('batches') or []
    batches_dir = None
    for b in batches:
        jp = b.get('job_path')
        if jp:
            batches_dir = str(Path(jp).parent)
            break
    compact_batches = [
        {
            'i': b['batch_index'],
            'count': b['count'],
            **({'job': Path(b['job_path']).name} if b.get('job_path') else {}),
        }
        for b in batches
    ]
    disp = res.get('dispatch') or {}
    compact = {
        'ok': True,
        'schema': res.get('schema'),
        'stage': res.get('stage'),
        'round': res.get('round'),
        'status': res.get('status'),
        'plan_path': res.get('plan_path'),
        **({'batches_dir': batches_dir} if batches_dir else {}),
        'batch_size': res.get('batch_size'),
        'total_tasks': res.get('total_tasks', len(res.get('tasks') or [])),
        'already_done_count': res.get('already_done_count', 0),
        'pending_count': res.get('pending_count', 0),
        'batches': compact_batches,
        'dispatch': {k: disp[k] for k in ('mode', 'max_concurrency') if k in disp},
        'observability': {'request_id': res.get('request_id')},
    }
    def _utf8_len(obj: dict) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))

    if _utf8_len(compact) > 1536 and compact['batches']:
        compact['batches_count'] = len(compact['batches'])
        compact['batches_truncated'] = True
        while compact['batches'] and _utf8_len(compact) > 1536:
            compact['batches'].pop()
    if _utf8_len(compact) > 1536:
        for opt_key in ('batches_dir', 'dispatch', 'observability', 'schema', 'round', 'batch_size', 'already_done_count', 'batches_count', 'batches_truncated', 'batches'):
            compact.pop(opt_key, None)
            if _utf8_len(compact) <= 1536:
                break
    if _utf8_len(compact) > 1536 and compact.get('plan_path'):
        full_pp = str(compact.pop('plan_path'))
        compact['plan_path_truncated'] = True
        pname = Path(full_pp).name
        compact['plan_file'] = pname
        if _utf8_len(compact) > 1536:
            while len(pname) > 16 and _utf8_len(compact) > 1536:
                pname = pname[:max(16, len(pname) // 2)]
                compact['plan_file'] = pname + '...'
            while len(compact['plan_file']) > 4 and _utf8_len(compact) > 1536:
                compact['plan_file'] = compact['plan_file'][:-1]
    return compact


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    pl = sub.add_parser('plan', help='Generate zero-network deterministic subscription plan')
    pl.add_argument('--stage', choices=SUPPORTED_STAGES, required=True)
    pl.add_argument('--course', type=Path, default=None)
    pl.add_argument('--run', type=Path, default=None)
    pl.add_argument('--probe-dir', type=Path, default=None)
    pl.add_argument('--round', type=int, default=0)
    pl.add_argument('--batch-size', type=int, default=3)
    pl.add_argument('--full', action='store_true', help='Print full plan JSON to stdout instead of compact summary')
    pl.add_argument('--compact', action='store_true', help='Compatibility alias for default compact stdout')

    rc = sub.add_parser(
        'record',
        help='Validate and atomically record host subscription results: [{"task_id": "...", "payload": {...}}]',
    )
    rc.add_argument('--plan', type=Path, required=True)
    rc.add_argument(
        '--input',
        required=True,
        help='JSON file path or "-" for stdin; expects [{"task_id": "...", "payload": {...}}] (single object or {"results": [...]} also accepted)',
    )
    rc.add_argument('--no-finalize', action='store_true')
    rc.add_argument('--batch-index', type=int, default=None)
    rc.add_argument('--batch-id', default=None)
    rc.add_argument('--started-epoch', type=float, default=None)
    rc.add_argument('--ended-epoch', type=float, default=None)
    rc.add_argument('--duration-seconds', type=float, default=None)
    rc.add_argument('--model', default=None)
    rc.add_argument('--audio-capability', choices=('native_audio', 'text_only', 'unknown'), default=None)
    rc.add_argument('--usage-json', default=None, help='Optional JSON string or path to token usage dict')
    rc.add_argument('--full', action='store_true', help='Print full record JSON to stdout instead of compact summary')
    rc.add_argument('--compact', action='store_true', help='Compatibility alias for default compact stdout')

    vf = sub.add_parser('verify', help='Verify all observations in a subscription plan')
    vf.add_argument('--plan', type=Path, default=None)
    vf.add_argument('--stage', choices=SUPPORTED_STAGES, default=None)
    vf.add_argument('--run', type=Path, default=None)
    vf.add_argument('--probe-dir', type=Path, default=None)
    vf.add_argument('--round', type=int, default=0)
    vf.add_argument('--full', action='store_true', help='Print full verify JSON to stdout instead of compact summary')
    vf.add_argument('--compact', action='store_true', help='Compatibility alias for default compact stdout')

    args = p.parse_args(argv)
    if args.cmd == 'plan' and args.stage not in ('intake', 'stage1'):
        from content_contract import require_production_route
        if args.course:
            require_production_route(args.course)
        else:
            evidence = Path(args.run)/('evidence/anchors/visual-browse-plan.json' if args.stage == 'stage4' else 'anchored.sdk.json')
            require_production_route(load(evidence))
    is_full = bool(getattr(args, 'full', False)) and not bool(getattr(args, 'compact', False))
    if args.cmd == 'plan':
        res = plan_stage(
            args.stage, course=args.course, run=args.run, probe_dir=args.probe_dir,
            round_idx=args.round, batch_size=args.batch_size,
        )
        if is_full:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(_compact_plan_output(res), ensure_ascii=False, separators=(',', ':')))
        return 0
    if args.cmd == 'record':
        raw_text = sys.stdin.read() if args.input == '-' else Path(args.input).read_text(encoding='utf-8')
        items = json.loads(raw_text)
        usage_val = None
        if args.usage_json:
            up = Path(args.usage_json)
            usage_val = json.loads(up.read_text(encoding='utf-8')) if up.is_file() else json.loads(args.usage_json)
        cli_meta = {
            'batch_index': args.batch_index,
            'batch_id': args.batch_id,
            'started_at_epoch': args.started_epoch,
            'ended_at_epoch': args.ended_epoch,
            'elapsed_seconds': args.duration_seconds,
            'model': args.model,
            'audio_capability': args.audio_capability,
            'token_usage': usage_val,
        }
        res = record_results(args.plan, items, finalize=not args.no_finalize, batch_meta=cli_meta)
        plan_p = Path(args.plan).resolve()
        rec_summary_path = plan_p.parent / f'{plan_p.stem}-last-record.json'
        try:
            _write_json_atomic(rec_summary_path, res)
        except OSError:
            rec_summary_path = None
        if is_full:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            ob = res.get('observability_batch') or {}
            compact = {
                'ok': res.get('ok'),
                'stage': res.get('stage'),
                'plan_path': str(plan_p),
                'recorded_count': res.get('recorded_count'),
                'finalized': res.get('finalized'),
                'finalize_status': 'finalized' if res.get('finalized') else 'pending',
                'record_summary_path': str(rec_summary_path) if rec_summary_path else None,
                'batch_id': ob.get('batch_id'),
                'wall_seconds': round(ob['wall_seconds'], 3) if isinstance(ob.get('wall_seconds'), (int, float)) else None,
            }
            print(json.dumps(compact, ensure_ascii=False, separators=(',', ':')))
        return 0
    if args.cmd == 'verify':
        pp = (args.plan or _plan_path_for(args.stage, run=args.run, probe_dir=args.probe_dir, round_idx=args.round)).resolve()
        res = verify_plan(pp)
        verify_path = pp.parent / f'{pp.stem}-verify.json'
        try:
            _write_json_atomic(verify_path, res)
        except OSError:
            verify_path = None
        if is_full:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            compact = {
                'ok': res.get('ok'),
                'stage': res.get('stage'),
                'plan_path': res.get('plan_path'),
                'total': res.get('total'),
                'done': res.get('done'),
                'missing_count': len(res.get('missing') or []),
                'invalid_count': len(res.get('invalid') or []),
                'drift_count': len(res.get('plan_drifts') or []),
                'missing_preview': list(res.get('missing') or [])[:5],
                'invalid_preview': list(res.get('invalid') or [])[:5],
                'verify_path': str(verify_path) if verify_path else None,
            }
            print(json.dumps(compact, ensure_ascii=False, separators=(',', ':')))
        return 0 if res['ok'] else 1
    return 2


if __name__ == '__main__':
    raise SystemExit(obs.traced_cli(main, 'subscription_runner.py'))
