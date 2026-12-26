#!/usr/bin/env python3
"""Fail-closed, topologically ordered, journal-recoverable course directory relocator (D.2)."""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

import opentimelineio as otio

from course_plan import is_hidden_metadata_file, load, require, safe_replace, sha, to_course_relpath
from headless_timeline import read_snapshot
from resolve_revision import fingerprint, source_identity
import scene_detection as scene

JOURNAL_NAME = '.relocate-journal.json'
STAGE_DIR_NAME = '.relocate-stage'
BACKUP_DIR_NAME = '.relocate-backup'
PORTABLE_MANIFEST_NAME = 'portable-manifest.json'


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def _write_json_atomic(path: Path, obj: dict) -> str:
    data = _json_bytes(obj)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.reloc-', suffix='.json', delete=False) as fh:
        fh.write(data)
        tmp = Path(fh.name)
    try:
        safe_replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return _sha_bytes(data)


def _find_course_manifest(course_dir: Path) -> Path:
    hits = sorted(p for p in course_dir.glob('*.course.json') if p.is_file() and not is_hidden_metadata_file(p))
    require(len(hits) == 1, f'Expected exactly one *.course.json in {course_dir}, found {len(hits)}')
    return hits[0]


def _replace_prefixes(obj, replacements: list[tuple[str, str]]):
    if isinstance(obj, str):
        out = obj
        for old, new in replacements:
            if old and old in out:
                out = out.replace(old, new)
        return out
    if isinstance(obj, list):
        return [_replace_prefixes(x, replacements) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_prefixes(v, replacements) for k, v in obj.items()}
    return obj


def _replace_exact_tokens(obj, token_map: dict[str, str]):
    if isinstance(obj, str):
        return token_map.get(obj, obj)
    if isinstance(obj, list):
        return [_replace_exact_tokens(x, token_map) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_exact_tokens(v, token_map) for k, v in obj.items()}
    return obj


def _clip_structure_summary(timeline) -> dict:
    tracks = []
    for tr in timeline.tracks:
        clips = []
        for item in tr:
            sr = item.source_range
            rec = {
                'type': type(item).__name__,
                'name': item.name,
                'start': int(sr.start_time.value) if sr else None,
                'dur': int(sr.duration.value) if sr else None,
                'rate': float(sr.duration.rate) if sr else None,
            }
            if hasattr(item, 'media_reference') and item.media_reference is not None:
                rec['ref_type'] = type(item.media_reference).__name__
            clips.append(rec)
        tracks.append({'name': tr.name, 'kind': str(tr.kind), 'clips': clips})
    markers = [
        {
            'name': m.name,
            'color': str(m.color),
            'start': int(m.marked_range.start_time.value),
            'dur': int(m.marked_range.duration.value),
        }
        for m in timeline.tracks.markers
    ]
    return {'tracks': tracks, 'markers': markers}


def _classify_otio(otio_path: Path, run_dir: Path) -> dict:
    t = otio.adapters.read_from_file(str(otio_path))
    meta = dict(t.metadata.items()) if t.metadata is not None else {}
    name = otio_path.name
    if name.endswith('.resolve-review.otio') or name.endswith('.resolve.otio'):
        return {'path': otio_path, 'kind': 'resolve_review', 'snapshot': None}
    if 'rc18_shared_base' in meta or name.startswith('shared-base-'):
        return {'path': otio_path, 'kind': 'rc18_shared_base', 'snapshot': None}
    if 'rc16' in meta:
        # F-011: historical revisions under timeline-versions/ are saved by headless_timeline.py:150-158
        # without sidecar .sdk.json/.snapshot.json files; preserve & rebind them without requiring sidecars.
        if 'timeline-versions' in otio_path.parts:
            return {'path': otio_path, 'kind': 'rc16_history', 'snapshot': None}
        snap = None
        cands: list[Path] = []
        if name == '02-unanchored.otio':
            # Standard headless_timeline.py:194-198 publishes 02-unanchored.otio receipt to 02.sdk.json
            cands.append(run_dir / '02.sdk.json')
        elif name == '02.otio':
            # When 02-unanchored.otio exists, 02.otio is the anchored timeline owning anchored.sdk.json
            if (run_dir / '02-unanchored.otio').is_file() and (run_dir / 'anchored.sdk.json').is_file():
                cands.append(run_dir / 'anchored.sdk.json')
        cands.extend([
            otio_path.with_suffix('.sdk.json'),
            otio_path.with_suffix('.snapshot.json'),
        ])
        if name == '02.otio' and (run_dir / 'anchored.sdk.json') not in cands:
            cands.append(run_dir / 'anchored.sdk.json')
        for cand in cands:
            if cand.is_file():
                snap = cand
                break
        require(snap is not None, f'Missing required snapshot (.sdk.json or .snapshot.json) for rc16 timeline {otio_path}')
        return {'path': otio_path, 'kind': 'rc16', 'snapshot': snap}
    raise ValueError(f'Unsupported OTIO metadata type in {otio_path}: keys={sorted(meta.keys())}')


def _rebind_otio_to_stage(
    otio_info: dict,
    *,
    old_source: str,
    new_source: str,
    old_root: str,
    new_root: str,
    new_srt: str | None,
    stage_otio_path: Path,
    final_otio_path: Path,
) -> dict:
    """Rebind one OTIO into stage_otio_path and verify 100% frame/track/marker structural equivalence."""
    src_otio = otio_info['path']
    kind = otio_info['kind']
    t = otio.adapters.read_from_file(str(src_otio))
    before_struct = _clip_structure_summary(t)

    for clip in t.find_clips():
        ref = clip.media_reference
        if isinstance(ref, otio.schema.ExternalReference) and ref.target_url:
            if ref.target_url == old_source:
                ref.target_url = new_source
            elif old_root and old_root in ref.target_url:
                ref.target_url = ref.target_url.replace(old_root, new_root)

    if kind in ('rc16', 'rc16_history'):
        rc16 = t.metadata['rc16']
        orig_tid = rc16.get('timeline_id')
        if isinstance(orig_tid, str) and old_root and old_root in orig_tid:
            rc16['timeline_id'] = orig_tid.replace(old_root, new_root)
        else:
            rc16['timeline_id'] = str(final_otio_path)
        if 'project_id' in rc16 and isinstance(rc16['project_id'], str) and old_root in rc16['project_id']:
            rc16['project_id'] = rc16['project_id'].replace(old_root, new_root)
        if 'caption' in rc16 and isinstance(rc16['caption'], str):
            if old_root in rc16['caption']:
                rc16['caption'] = rc16['caption'].replace(old_root, new_root)
            elif new_srt and Path(rc16['caption']).suffix.lower() == '.srt':
                rc16['caption'] = new_srt
    elif kind == 'rc18_shared_base':
        sb = t.metadata.get('rc18_shared_base')
        if isinstance(sb, dict):
            t.metadata['rc18_shared_base'] = _replace_prefixes(sb, [(old_source, new_source), (old_root, new_root)])

    stage_otio_path.parent.mkdir(parents=True, exist_ok=True)
    otio.adapters.write_to_file(t, str(stage_otio_path))
    reloaded = otio.adapters.read_from_file(str(stage_otio_path))
    after_struct = _clip_structure_summary(reloaded)
    require(before_struct == after_struct, f'OTIO structural mismatch after rebinding {src_otio}')

    out = {'kind': kind, 'otio_target': str(final_otio_path), 'otio_staged': str(stage_otio_path)}
    if kind == 'rc16':
        actual_snap = read_snapshot(stage_otio_path)
        actual_snap['timeline_id'] = t.metadata['rc16']['timeline_id']
        actual_snap['sources'] = {new_source: source_identity(new_source)}
        for tr_kind in ('video', 'audio'):
            for row in actual_snap['tracks'][tr_kind]:
                if row.get('path') == old_source or row.get('path') == new_source:
                    row['path'] = new_source
        actual_snap['fingerprint'] = fingerprint(actual_snap)
        out['snapshot_obj'] = actual_snap
    return out


def export_portable(course_dir: Path) -> dict:
    """Export portable-manifest.json while old source media is still readable on disk."""
    cdir = Path(course_dir).expanduser().resolve(strict=True)
    course_p = _find_course_manifest(cdir)
    manifest = load(course_p)
    src_video = Path(manifest['source']['path'])
    src_srt = Path(manifest['srt'])
    require(src_video.is_file(), f'Original source video not readable for export-portable: {src_video}')
    require(src_srt.is_file(), f'Original source SRT not readable for export-portable: {src_srt}')

    video_sha = sha(src_video)
    srt_sha = sha(src_srt)
    require(srt_sha == manifest['srt_sha256'], 'Source SRT SHA256 does not match course manifest')

    from content_contract import resolve_content_route
    route = resolve_content_route(manifest, required=False)
    otios = [to_course_relpath(p, cdir) for p in sorted(cdir.rglob('*.otio')) if not is_hidden_metadata_file(p)]
    portable = {
        'schema': 'course-portable-manifest-v1',
        **({'content_route': route, 'policy_digest': route['policy_digest']} if route else {}),
        'course_file': to_course_relpath(course_p, cdir),
        'original_root': manifest['root'],
        'original_source_video': str(src_video),
        'original_source_srt': str(src_srt),
        'source_video_sha256': video_sha,
        'source_srt_sha256': srt_sha,
        'otio_files': otios,
        'exported_at': datetime.now(timezone.utc).isoformat(),
    }
    out_p = cdir / PORTABLE_MANIFEST_NAME
    _write_json_atomic(out_p, portable)
    return {'manifest_path': str(out_p), **portable}


def _commit_journal(course_dir: Path, *, fault_hook=None) -> dict:
    """Idempotently finish a staged relocation commit recorded in .relocate-journal.json."""
    cdir = Path(course_dir).expanduser().resolve(strict=True)
    journal_p = cdir / JOURNAL_NAME
    require(journal_p.is_file(), f'No relocation journal found at {journal_p}')
    journal = load(journal_p)
    require(journal.get('schema') == 'course-relocate-journal-v1', f'Invalid relocation journal: {journal_p}')

    stage_dir = cdir / STAGE_DIR_NAME
    backup_dir = cdir / BACKUP_DIR_NAME

    if journal.get('status') == 'staging':
        # Never started overwriting targets -> clean up safely
        shutil.rmtree(stage_dir, ignore_errors=True)
        shutil.rmtree(backup_dir, ignore_errors=True)
        journal_p.unlink(missing_ok=True)
        return {'status': 'cleaned_aborted_staging', 'course_dir': str(cdir)}

    require(journal.get('status') == 'committing', f'Unexpected journal status: {journal.get("status")!r}')
    ops = journal.get('operations') or []
    for idx, op in enumerate(ops):
        target = Path(op['target'])
        staged = Path(op['staged'])
        expected_sha = op['expected_sha256']
        if target.is_file() and sha(target) == expected_sha:
            continue
        require(staged.is_file(), f'Missing staged file during recovery: {staged}')
        require(sha(staged) == expected_sha, f'Staged file SHA256 mismatch during recovery: {staged}')
        target.parent.mkdir(parents=True, exist_ok=True)
        safe_replace(staged, target)
        if fault_hook and idx == 0:
            fault_hook('mid_commit', journal_p, journal)

    if fault_hook:
        fault_hook('before_receipt', journal_p, journal)

    receipt_p = cdir / 'relocate-receipt.json'
    map_p = cdir / 'relocate-map.json'
    _write_json_atomic(map_p, journal['relocate_map'])
    _write_json_atomic(receipt_p, journal['receipt'])

    journal_p.unlink(missing_ok=True)
    shutil.rmtree(stage_dir, ignore_errors=True)
    shutil.rmtree(backup_dir, ignore_errors=True)
    return {
        'status': 'rebound',
        'course_dir': str(cdir),
        'receipt_path': str(receipt_p),
        'map_path': str(map_p),
        'files_updated': len(ops),
    }


def recover_relocation(course_dir: Path, *, fault_hook=None) -> dict:
    return _commit_journal(course_dir, fault_hook=fault_hook)


def rebind_course(
    course_dir: Path,
    source_video: Path,
    *,
    source_srt: Path | None = None,
    expected_source_sha256: str | None = None,
    dry_run: bool = False,
    fault_hook=None,
) -> dict:
    """Rebind a relocated course directory following the 9-step topological DAG and journaled commit."""
    cdir = Path(course_dir).expanduser().resolve(strict=True)
    journal_p = cdir / JOURNAL_NAME
    if journal_p.is_file() and not dry_run:
        return _commit_journal(cdir, fault_hook=fault_hook)

    # --- Stage 0: Read-only preflight ---
    course_p = _find_course_manifest(cdir)
    manifest = load(course_p)
    old_root = str(manifest['root'])
    new_root = str(cdir)
    old_source = str(manifest['source']['path'])
    old_srt = str(manifest['srt'])

    new_video_p = Path(source_video).expanduser().resolve(strict=True)
    new_video = str(new_video_p)
    new_video_sha = sha(new_video_p)

    portable_p = cdir / PORTABLE_MANIFEST_NAME
    portable = load(portable_p) if portable_p.is_file() else {}
    from content_contract import resolve_content_route
    route = resolve_content_route(manifest, required=False)
    if portable.get('content_route'):
        require(portable['content_route'] == route, 'Portable content_route mismatch')
    trusted_old_sha = (
        manifest.get('source_video_sha256')
        or portable.get('source_video_sha256')
        or expected_source_sha256
    )
    require(
        bool(trusted_old_sha),
        'No trusted source_video_sha256 found in course.json, portable-manifest.json, or --expected-source-sha256; '
        'run export-portable before relocating legacy courses (fail-closed)',
    )
    require(
        new_video_sha == trusted_old_sha,
        f'Source video SHA256 mismatch: expected {trusted_old_sha}, got {new_video_sha}',
    )

    if source_srt is not None:
        new_srt_p = Path(source_srt).expanduser().resolve(strict=True)
        require(sha(new_srt_p) == manifest['srt_sha256'], 'Source SRT SHA256 mismatch against course.json srt_sha256')
        new_srt = str(new_srt_p)
    else:
        cand_srt = Path(old_srt.replace(old_root, new_root)) if old_root in old_srt else Path(old_srt)
        require(cand_srt.is_file() and sha(cand_srt) == manifest['srt_sha256'],
                f'Provide --source-srt; cannot verify SRT at {cand_srt}')
        new_srt = str(cand_srt.resolve())

    kind = manifest.get('content', '演讲')
    run_dir = cdir / '临时' / kind / 'rough-cut'

    # Classify ALL .otio files upfront (fail-closed before staging anything)
    otio_files = sorted(p for p in cdir.rglob('*.otio') if p.is_file() and not is_hidden_metadata_file(p) and STAGE_DIR_NAME not in p.parts and BACKUP_DIR_NAME not in p.parts)
    classified_otios = [_classify_otio(p, run_dir) for p in otio_files]

    if dry_run:
        return {
            'status': 'dry_run_ok',
            'old_root': old_root,
            'new_root': new_root,
            'source_video_sha256': new_video_sha,
            'otio_count': len(classified_otios),
            'otio_kinds': [{str(o['path'].relative_to(cdir)): o['kind']} for o in classified_otios],
        }

    # --- Build staged outputs in .relocate-stage/ following strict 9-step topological DAG ---
    stage_dir = cdir / STAGE_DIR_NAME
    backup_dir = cdir / BACKUP_DIR_NAME
    shutil.rmtree(stage_dir, ignore_errors=True)
    shutil.rmtree(backup_dir, ignore_errors=True)
    stage_dir.mkdir(parents=True, exist_ok=True)

    staged_ops: list[dict] = []
    staged_lookup: dict[Path, Path] = {}
    sha_map: dict[str, str] = {}
    fp_map: dict[str, str] = {}
    replacements = [(old_source, new_video), (old_srt, new_srt), (old_root, new_root)]

    def _stage_json(target: Path, obj: dict) -> str:
        rel = target.resolve().relative_to(cdir)
        sp = stage_dir / rel
        sp.parent.mkdir(parents=True, exist_ok=True)
        data = _json_bytes(obj)
        sp.write_bytes(data)
        new_h = _sha_bytes(data)
        if target.is_file():
            sha_map[sha(target)] = new_h
        staged_lookup[target.resolve()] = sp
        staged_ops.append({'target': str(target.resolve()), 'staged': str(sp.resolve()), 'expected_sha256': new_h})
        return new_h

    def _read_current(target: Path) -> dict:
        sp = staged_lookup.get(target.resolve())
        return load(sp if sp is not None else target)

    # Step 1: *.course.json
    new_manifest = deepcopy(manifest)
    new_manifest['root'] = new_root
    new_manifest['srt'] = new_srt
    new_manifest['source'] = dict(manifest['source'])
    new_manifest['source']['path'] = new_video
    new_manifest['source']['identity'] = scene.identity(new_video_p)
    new_manifest['source_video_sha256'] = new_video_sha
    new_manifest['relative_paths'] = {'course_file': course_p.name, 'run_dir': f'临时/{kind}/rough-cut'}
    new_course_sha = _stage_json(course_p, new_manifest)

    # Step 2: scan.json
    scan_p = run_dir / 'scan.json'
    new_scan_sha = None
    if scan_p.is_file():
        scan_obj = load(scan_p)
        if isinstance(scan_obj.get('source'), dict):
            scan_obj['source']['path'] = new_video
            scan_obj['source']['identity'] = dict(new_manifest['source']['identity'])
        new_scan_sha = _stage_json(scan_p, scan_obj)

    # Step 3: reviews/scenes.json & scenes.json
    for sp_name in (run_dir / 'reviews' / 'scenes.json', run_dir / 'scenes.json'):
        if sp_name.is_file():
            obj = _replace_prefixes(load(sp_name), replacements)
            if 'course_sha256' in obj:
                obj['course_sha256'] = new_course_sha
            if new_scan_sha and 'scan_sha256' in obj:
                obj['scan_sha256'] = new_scan_sha
            _stage_json(sp_name, obj)
    new_scenes_sha = sha_map.get(sha(run_dir / 'scenes.json')) if (run_dir / 'scenes.json').is_file() else None

    # Step 4: Baseline timeline 01.otio + 01.sdk.json / 01.snapshot.json
    new_01_fp = None
    new_baseline_snap_sha = None
    for oinfo in [o for o in classified_otios if o['path'].name == '01.otio']:
        rel = oinfo['path'].resolve().relative_to(cdir)
        sp_otio = stage_dir / rel
        res_o = _rebind_otio_to_stage(
            oinfo, old_source=old_source, new_source=new_video, old_root=old_root,
            new_root=new_root, new_srt=new_srt, stage_otio_path=sp_otio, final_otio_path=oinfo['path'].resolve(),
        )
        staged_ops.append({'target': str(oinfo['path'].resolve()), 'staged': str(sp_otio.resolve()), 'expected_sha256': sha(sp_otio)})
        if res_o.get('snapshot_obj'):
            snap_obj = res_o['snapshot_obj']
            new_01_fp = snap_obj['fingerprint']
            for sname in (run_dir / '01.sdk.json', run_dir / '01.snapshot.json'):
                if sname.is_file():
                    old_snap = load(sname)
                    if old_snap.get('fingerprint'):
                        fp_map[old_snap['fingerprint']] = new_01_fp
                    s_sha = _stage_json(sname, snap_obj)
                    if sname.name == '01.sdk.json' or new_baseline_snap_sha is None:
                        new_baseline_snap_sha = s_sha

    # Step 5: Stage 1/2 observations -> reviews/source-evidence/*.json
    obs_sha_updates: dict[str, str] = {}
    for pat_dir in (run_dir / 'evidence' / 'perception', run_dir / 'evidence' / 'replay-expected'):
        if pat_dir.is_dir():
            for p in sorted(x for x in pat_dir.glob('*.json') if not is_hidden_metadata_file(x)):
                obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), fp_map)
                if new_01_fp and 'baseline_fingerprint' in obj:
                    obj['baseline_fingerprint'] = new_01_fp
                obs_sha_updates[str(p.resolve())] = _stage_json(p, obj)

    proof_sha_by_path: dict[str, str] = {}
    src_ev_dir = run_dir / 'reviews' / 'source-evidence'
    if src_ev_dir.is_dir():
        for p in sorted(x for x in src_ev_dir.glob('*.json') if not is_hidden_metadata_file(x)):
            obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), {**fp_map, **sha_map})
            if new_01_fp and 'baseline_fingerprint' in obj:
                obj['baseline_fingerprint'] = new_01_fp
            if isinstance(obj.get('obs_path'), str) and obj['obs_path'] in obs_sha_updates:
                obj['obs_sha256'] = obs_sha_updates[obj['obs_path']]
            proof_sha_by_path[str(p.resolve())] = _stage_json(p, obj)

    # Step 6: reviews/decisions.json
    dec_p = run_dir / 'reviews' / 'decisions.json'
    new_decisions_sha = None
    if dec_p.is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(dec_p), replacements), {**fp_map, **sha_map})
        if 'course_sha256' in obj:
            obj['course_sha256'] = new_course_sha
        if new_scenes_sha and 'scenes_sha256' in obj:
            obj['scenes_sha256'] = new_scenes_sha
        if new_baseline_snap_sha and 'baseline_snapshot_sha256' in obj:
            obj['baseline_snapshot_sha256'] = new_baseline_snap_sha
        if new_01_fp and 'baseline_fingerprint' in obj:
            obj['baseline_fingerprint'] = new_01_fp
        if isinstance(obj.get('evidence_files'), dict):
            for _k, ev_row in obj['evidence_files'].items():
                if isinstance(ev_row, dict) and ev_row.get('path') in proof_sha_by_path:
                    ev_row['sha256'] = proof_sha_by_path[ev_row['path']]
        new_decisions_sha = _stage_json(dec_p, obj)

    # Step 7: edit.json (all 4 upstream hashes finalized!)
    edit_p = run_dir / 'edit.json'
    new_edit_sha = None
    if edit_p.is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(edit_p), replacements), {**fp_map, **sha_map})
        if 'course_sha256' in obj:
            obj['course_sha256'] = new_course_sha
        if new_scenes_sha and 'scenes_sha256' in obj:
            obj['scenes_sha256'] = new_scenes_sha
        if new_decisions_sha and 'decisions_sha256' in obj:
            obj['decisions_sha256'] = new_decisions_sha
        if new_baseline_snap_sha and 'baseline_snapshot_sha256' in obj:
            obj['baseline_snapshot_sha256'] = new_baseline_snap_sha
        if new_01_fp and 'baseline_fingerprint' in obj:
            obj['baseline_fingerprint'] = new_01_fp
        new_edit_sha = _stage_json(edit_p, obj)

    # Step 8: Candidate & derived timelines (02, 02-unanchored, 03, shared-base-*, *.resolve*.otio)
    new_02_fp = None
    new_anchored_fp = None
    new_anchored_sdk_sha = None
    has_unanchored_02 = any(o['path'].name == '02-unanchored.otio' for o in classified_otios)
    for oinfo in [o for o in classified_otios if o['path'].name != '01.otio']:
        rel = oinfo['path'].resolve().relative_to(cdir)
        sp_otio = stage_dir / rel
        res_o = _rebind_otio_to_stage(
            oinfo, old_source=old_source, new_source=new_video, old_root=old_root,
            new_root=new_root, new_srt=new_srt, stage_otio_path=sp_otio, final_otio_path=oinfo['path'].resolve(),
        )
        staged_ops.append({'target': str(oinfo['path'].resolve()), 'staged': str(sp_otio.resolve()), 'expected_sha256': sha(sp_otio)})
        if res_o.get('snapshot_obj'):
            snap_obj = res_o['snapshot_obj']
            if oinfo['path'].name == '02-unanchored.otio':
                sdk02_p = run_dir / '02.sdk.json'
                if sdk02_p.is_file():
                    old_02 = load(sdk02_p)
                    if old_02.get('fingerprint'):
                        fp_map[old_02['fingerprint']] = snap_obj['fingerprint']
                    new_02_fp = snap_obj['fingerprint']
                    _stage_json(sdk02_p, snap_obj)
            elif oinfo['path'].name == '02.otio':
                # Preserve distinct 02.sdk.json vs anchored.sdk.json fingerprints when markers differ!
                anchored_p = run_dir / 'anchored.sdk.json'
                sdk02_p = run_dir / '02.sdk.json'
                if anchored_p.is_file():
                    old_anch = load(anchored_p)
                    anch_new = deepcopy(old_anch)
                    anch_new['timeline_id'] = str(oinfo['path'].resolve())
                    anch_new['project_id'] = _replace_prefixes(anch_new.get('project_id', ''), replacements)
                    anch_new['sources'] = {new_video: source_identity(new_video)}
                    for tr_k in ('video', 'audio'):
                        for row in anch_new.get('tracks', {}).get(tr_k, []):
                            if row.get('path') == old_source:
                                row['path'] = new_video
                    anch_new['fingerprint'] = fingerprint(anch_new)
                    new_anchored_fp = anch_new['fingerprint']
                    if old_anch.get('fingerprint'):
                        fp_map[old_anch['fingerprint']] = new_anchored_fp
                    new_anchored_sdk_sha = _stage_json(anchored_p, anch_new)
                if sdk02_p.is_file() and not has_unanchored_02:
                    old_02 = load(sdk02_p)
                    s02_new = deepcopy(old_02)
                    s02_new['timeline_id'] = str(oinfo['path'].resolve())
                    s02_new['project_id'] = _replace_prefixes(s02_new.get('project_id', ''), replacements)
                    s02_new['sources'] = {new_video: source_identity(new_video)}
                    for tr_k in ('video', 'audio'):
                        for row in s02_new.get('tracks', {}).get(tr_k, []):
                            if row.get('path') == old_source:
                                row['path'] = new_video
                    s02_new['fingerprint'] = fingerprint(s02_new)
                    new_02_fp = s02_new['fingerprint']
                    if old_02.get('fingerprint'):
                        fp_map[old_02['fingerprint']] = new_02_fp
                    _stage_json(sdk02_p, s02_new)
                if new_anchored_fp is None:
                    new_anchored_fp = new_02_fp or snap_obj['fingerprint']
            elif oinfo.get('snapshot') is not None and oinfo['snapshot'].is_file():
                old_s = load(oinfo['snapshot'])
                if old_s.get('fingerprint'):
                    fp_map[old_s['fingerprint']] = snap_obj['fingerprint']
                _stage_json(oinfo['snapshot'], snap_obj)

    # Step 9: Downstream proof chains, readback, cleanup, reports, and state.json
    # 9a. Residual chain
    res_obs_dir = run_dir / 'evidence' / 'residual'
    if res_obs_dir.is_dir():
        for p in sorted(x for x in res_obs_dir.glob('*.json') if not is_hidden_metadata_file(x)):
            obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), {**fp_map, **sha_map})
            if new_edit_sha and 'edit_sha256' in obj:
                obj['edit_sha256'] = new_edit_sha
            obs_sha_updates[str(p.resolve())] = _stage_json(p, obj)
    for rdir in sorted(x for x in (run_dir / 'reviews').glob('residual-evidence*') if x.is_dir()) if (run_dir / 'reviews').is_dir() else []:
        for p in sorted(x for x in rdir.glob('*.json') if not is_hidden_metadata_file(x)):
            obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), {**fp_map, **sha_map})
            if isinstance(obj.get('obs_path'), str) and obj['obs_path'] in obs_sha_updates:
                obj['obs_sha256'] = obs_sha_updates[obj['obs_path']]
            proof_sha_by_path[str(p.resolve())] = _stage_json(p, obj)
    if (run_dir / 'reviews' / 'residual.json').is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(run_dir / 'reviews' / 'residual.json'), replacements), {**fp_map, **sha_map})
        _stage_json(run_dir / 'reviews' / 'residual.json', obj)

    # 9b. Anchor chain (baseline_fingerprint -> 02.sdk.json; snapshot_sha256 -> anchored.sdk.json; review_sha256 -> reviews/anchors.json)
    anc_obs_dir = run_dir / 'evidence' / 'anchors'
    if anc_obs_dir.is_dir():
        for p in sorted(x for x in anc_obs_dir.rglob('*.json') if not is_hidden_metadata_file(x)):
            obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), {**fp_map, **sha_map})
            obs_sha_updates[str(p.resolve())] = _stage_json(p, obj)
    anc_ev_dir = run_dir / 'reviews' / 'anchor-evidence'
    if anc_ev_dir.is_dir():
        for p in sorted(x for x in anc_ev_dir.glob('*.json') if not is_hidden_metadata_file(x)):
            obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), {**fp_map, **sha_map})
            if new_02_fp and 'baseline_fingerprint' in obj:
                obj['baseline_fingerprint'] = new_02_fp
            if isinstance(obj.get('obs_claim'), dict):
                vb = obj['obs_claim'].get('version_binding')
                if isinstance(vb, dict):
                    if new_02_fp and 'baseline_fingerprint' in vb:
                        vb['baseline_fingerprint'] = new_02_fp
                    if new_edit_sha and 'edit_sha256' in vb:
                        vb['edit_sha256'] = new_edit_sha
                if isinstance(obj['obs_claim'].get('obs_path'), str) and obj['obs_claim']['obs_path'] in obs_sha_updates:
                    obj['obs_claim']['obs_sha256'] = obs_sha_updates[obj['obs_claim']['obs_path']]
            if isinstance(obj.get('native_observation'), dict):
                np_str = obj['native_observation'].get('path')
                if isinstance(np_str, str) and np_str in obs_sha_updates:
                    obj['native_observation']['sha256'] = obs_sha_updates[np_str]
            proof_sha_by_path[str(p.resolve())] = _stage_json(p, obj)

    new_reviews_anchors_sha = None
    for ap in (run_dir / 'reviews' / 'anchors.json', run_dir / 'anchors.json'):
        if ap.is_file():
            obj = _replace_exact_tokens(_replace_prefixes(load(ap), replacements), {**fp_map, **sha_map})
            if new_02_fp and 'baseline_fingerprint' in obj:
                obj['baseline_fingerprint'] = new_02_fp
            if new_edit_sha and 'edit_sha256' in obj:
                obj['edit_sha256'] = new_edit_sha
            if isinstance(obj.get('evidence_files'), dict):
                for _k, ev_row in obj['evidence_files'].items():
                    if isinstance(ev_row, dict):
                        if new_02_fp and 'baseline_fingerprint' in ev_row:
                            ev_row['baseline_fingerprint'] = new_02_fp
                        if ev_row.get('path') in proof_sha_by_path:
                            ev_row['sha256'] = proof_sha_by_path[ev_row['path']]
            h = _stage_json(ap, obj)
            if ap == run_dir / 'reviews' / 'anchors.json':
                new_reviews_anchors_sha = h

    anc_rep_p = run_dir / 'anchor-report.json'
    if anc_rep_p.is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(anc_rep_p), replacements), {**fp_map, **sha_map})
        if new_anchored_fp and 'candidate_fingerprint' in obj:
            obj['candidate_fingerprint'] = new_anchored_fp
        if new_anchored_sdk_sha and 'snapshot_sha256' in obj:
            obj['snapshot_sha256'] = new_anchored_sdk_sha
        if new_reviews_anchors_sha and 'review_sha256' in obj:
            obj['review_sha256'] = new_reviews_anchors_sha
        _stage_json(anc_rep_p, obj)

    # 9c. Finish & Readback chain
    jr_dir = run_dir / 'evidence' / 'join-review'
    if jr_dir.is_dir():
        for p in sorted(x for x in jr_dir.glob('*.json') if not is_hidden_metadata_file(x)):
            obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), {**fp_map, **sha_map})
            if new_edit_sha and 'edit_sha256' in obj:
                obj['edit_sha256'] = new_edit_sha
            obs_sha_updates[str(p.resolve())] = _stage_json(p, obj)
    fin_ev_dir = run_dir / 'reviews' / 'finish-evidence'
    if fin_ev_dir.is_dir():
        for p in sorted(x for x in fin_ev_dir.glob('*.json') if not is_hidden_metadata_file(x)):
            obj = _replace_exact_tokens(_replace_prefixes(load(p), replacements), {**fp_map, **sha_map})
            if isinstance(obj.get('obs_path'), str) and obj['obs_path'] in obs_sha_updates:
                obj['obs_sha256'] = obs_sha_updates[obj['obs_path']]
            proof_sha_by_path[str(p.resolve())] = _stage_json(p, obj)

    fin_rev_p = run_dir / 'reviews' / 'finish.json'
    new_finish_rev_sha = None
    if fin_rev_p.is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(fin_rev_p), replacements), {**fp_map, **sha_map})
        # Plan r8 F-004: BOTH baseline_fingerprint and candidate_fingerprint in reviews/finish.json bind anchored.sdk.json!
        if new_anchored_fp:
            if 'baseline_fingerprint' in obj:
                obj['baseline_fingerprint'] = new_anchored_fp
            if 'candidate_fingerprint' in obj:
                obj['candidate_fingerprint'] = new_anchored_fp
        if new_edit_sha and 'edit_sha256' in obj:
            obj['edit_sha256'] = new_edit_sha
        if isinstance(obj.get('evidence_files'), dict):
            for _k, ev_row in obj['evidence_files'].items():
                if isinstance(ev_row, dict) and ev_row.get('path') in proof_sha_by_path:
                    ev_row['sha256'] = proof_sha_by_path[ev_row['path']]
        new_finish_rev_sha = _stage_json(fin_rev_p, obj)

    cleanup_p = run_dir / 'cleanup.json'
    new_cleanup_sha = None
    if cleanup_p.is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(cleanup_p), replacements), {**fp_map, **sha_map})
        if new_anchored_fp and 'fingerprint' in obj:
            obj['fingerprint'] = new_anchored_fp
        new_cleanup_sha = _stage_json(cleanup_p, obj)

    rb_p = run_dir / 'source-readback.json'
    new_readback_sha = None
    if rb_p.is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(rb_p), replacements), {**fp_map, **sha_map})
        if new_01_fp and 'baseline_fingerprint' in obj:
            obj['baseline_fingerprint'] = new_01_fp
        if new_anchored_fp and 'candidate_fingerprint' in obj:
            obj['candidate_fingerprint'] = new_anchored_fp
        new_readback_sha = _stage_json(rb_p, obj)

    fin_rep_p = run_dir / 'finish-report.json'
    if fin_rep_p.is_file():
        obj = _replace_exact_tokens(_replace_prefixes(load(fin_rep_p), replacements), {**fp_map, **sha_map})
        if new_anchored_fp and 'candidate_fingerprint' in obj:
            obj['candidate_fingerprint'] = new_anchored_fp
        if new_edit_sha and 'edit_sha256' in obj:
            obj['edit_sha256'] = new_edit_sha
        if new_finish_rev_sha and 'review_sha256' in obj:
            obj['review_sha256'] = new_finish_rev_sha
        if new_readback_sha and 'readback_sha256' in obj:
            obj['readback_sha256'] = new_readback_sha
        if new_cleanup_sha and 'cleanup_scan_sha256' in obj:
            obj['cleanup_scan_sha256'] = new_cleanup_sha
        _stage_json(fin_rep_p, obj)

    # 9d. 03.receipt.json & state.json
    for tail_p in (run_dir / '03.receipt.json', run_dir / 'state.json'):
        if tail_p.is_file():
            obj = _replace_exact_tokens(_replace_prefixes(load(tail_p), replacements), {**fp_map, **sha_map})
            _stage_json(tail_p, obj)

    # --- Prepare backup & write commit journal BEFORE touching any target file ---
    backup_dir.mkdir(parents=True, exist_ok=True)
    for op in staged_ops:
        tgt = Path(op['target'])
        if tgt.is_file():
            rel = tgt.relative_to(cdir)
            bp = backup_dir / rel
            bp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tgt, bp)
            op['backup'] = str(bp.resolve())

    relocate_map = {
        'schema': 'course-relocate-map-v1',
        'old_root': old_root,
        'new_root': new_root,
        'old_source_video': old_source,
        'new_source_video': new_video,
        'source_video_sha256': new_video_sha,
        'fingerprint_map': fp_map,
        'sha256_map': sha_map,
    }
    receipt = {
        'schema': 'course-relocate-receipt-v1',
        'course_dir': new_root,
        'source_video_sha256': new_video_sha,
        'files_updated': len(staged_ops),
        'otio_rebound': len(classified_otios),
        'completed_at': datetime.now(timezone.utc).isoformat(),
    }
    journal_doc = {
        'schema': 'course-relocate-journal-v1',
        'status': 'committing',
        'course_dir': new_root,
        'operations': staged_ops,
        'relocate_map': relocate_map,
        'receipt': receipt,
    }
    _write_json_atomic(journal_p, journal_doc)
    return _commit_journal(cdir, fault_hook=fault_hook)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    ep = sub.add_parser('export-portable', help='Export portable-manifest.json with source full SHA256 before moving')
    ep.add_argument('--course-dir', type=Path, required=True)

    rb = sub.add_parser('rebind', help='Rebind relocated course directory after verifying source SHA256')
    rb.add_argument('--course-dir', type=Path, required=True)
    rb.add_argument('--source-video', type=Path, required=True)
    rb.add_argument('--source-srt', type=Path, default=None)
    rb.add_argument('--expected-source-sha256', default=None)
    rb.add_argument('--dry-run', action='store_true')

    rc = sub.add_parser('recover', help='Recover an interrupted relocation from .relocate-journal.json')
    rc.add_argument('--course-dir', type=Path, required=True)

    args = p.parse_args(argv)
    if args.cmd == 'export-portable':
        res = export_portable(args.course_dir)
    elif args.cmd == 'rebind':
        res = rebind_course(
            args.course_dir,
            args.source_video,
            source_srt=args.source_srt,
            expected_source_sha256=args.expected_source_sha256,
            dry_run=args.dry_run,
        )
    elif args.cmd == 'recover':
        res = recover_relocation(args.course_dir)
    else:
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
