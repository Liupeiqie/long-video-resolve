#!/usr/bin/env python3
"""Offline zero-API-call observation migration tool (v3 P0-1).

Validates existing evidence `obs-*.json` files against `obs_contracts.py` WITHOUT
calling any LLM and WITHOUT fabricating any missing boolean observation facts:
- Records that PASS both live-disk media SHA256 verification and the strict contract
  validator have `schema_version` and `normalizer_version` stamped into their envelope
  (and optional `task_sha256` recomputed if task specs are provided) via `atomic_write_json`.
- Records that FAIL validation are never modified or silently patched; they are listed
  under `needs_reobserve` for explicit re-observation with original media.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from evidence_integrity import verify_observation_media
from obs_contracts import (
    CONTRACT_SCHEMA_VERSIONS,
    ContractViolationError,
    NORMALIZER_VERSION,
    atomic_write_json,
    validate_anchor_refine_obs,
    validate_anchors_visual_obs,
    validate_conflict_obs,
    validate_inserts_obs,
    validate_interaction_obs,
    validate_intro_obs,
    validate_join_review_obs,
    validate_mid_packaging_obs,
    validate_onset_obs,
    validate_residual_obs,
    validate_short_clip_obs,
    validate_window_obs,
)


def classify_obs_file(ev_dir: Path, obs_path: Path) -> tuple[str, Any] | None:
    """Classify an observation JSON path under run_dir/evidence into (artifact_key, validator)."""
    try:
        rel = obs_path.relative_to(ev_dir)
    except ValueError:
        return None
    if len(rel.parts) != 2:
        return None
    subdir, name = rel.parts[0], rel.name
    if not name.startswith('obs-') or not name.endswith('.json'):
        return None
    if subdir == 'perception':
        if name == 'obs-intro.json':
            return 'obs_intro', validate_intro_obs
        if name.startswith('obs-w'):
            return 'obs_window', validate_window_obs
        if name.startswith('obs-pkg-'):
            return 'obs_mid_packaging', validate_mid_packaging_obs
        return None
    if subdir == 'conflict-review' and name.startswith('obs-conflict-'):
        return 'obs_conflict', validate_conflict_obs
    if subdir == 'onset-review' and name.startswith('obs-onset-'):
        return 'obs_onset', validate_onset_obs
    if subdir == 'interaction-review' and name.startswith('obs-inter-'):
        return 'obs_interaction', validate_interaction_obs
    if subdir == 'short-review' and name.startswith('obs-short-'):
        return 'obs_short_clip', validate_short_clip_obs
    if subdir == 'anchors':
        if name == 'obs-anchors-visual.json':
            return 'obs_anchors_visual', validate_anchors_visual_obs
        if name == 'obs-inserts.json':
            return 'obs_inserts', validate_inserts_obs
        if name.startswith('obs-anchor-refine-'):
            return 'obs_anchor_refine', validate_anchor_refine_obs
    if subdir == 'residual' and name.startswith('obs-res-'):
        return 'obs_residual', validate_residual_obs
    if subdir == 'join-review':
        return 'obs_join_review', validate_join_review_obs
    return None


def migrate_run_observations(
    run_dir: Path,
    *,
    dry_run: bool = False,
    verify_media: bool = True,
    rehash_fn=None,
) -> dict:
    """Validate and stamp schema/normalizer versions on all valid historical obs-*.json files.

    Never invokes any LLM and never fabricates missing fields in `result`.
    """
    ev_dir = Path(run_dir) / 'evidence'
    if not ev_dir.is_dir():
        raise FileNotFoundError(f'Missing evidence directory: {ev_dir}')

    migrated: list[dict] = []
    already_current: list[str] = []
    needs_reobserve: list[dict] = []
    total_scanned = 0

    for obs_p in sorted(ev_dir.rglob('obs-*.json')):
        if not obs_p.is_file():
            continue
        cls = classify_obs_file(ev_dir, obs_p)
        if cls is None:
            continue
        artifact_key, validator = cls
        total_scanned += 1
        rel_str = str(obs_p.relative_to(ev_dir))
        s_ver = CONTRACT_SCHEMA_VERSIONS[artifact_key]
        n_ver = NORMALIZER_VERSION

        try:
            rec = json.loads(obs_p.read_text(encoding='utf-8'))
            if not isinstance(rec, dict):
                raise ContractViolationError('envelope must be a JSON object')
            if verify_media:
                verify_observation_media(rec, None, context=f'migrate:{rel_str}')
            res = rec.get('result') if isinstance(rec.get('result'), dict) else rec
            validator(res, context=f'migrate:{rel_str}')
        except Exception as exc:
            needs_reobserve.append({
                'path': rel_str,
                'artifact_key': artifact_key,
                'error': str(exc),
            })
            continue

        cur_s = rec.get('schema_version')
        cur_n = rec.get('normalizer_version')
        new_sha = rehash_fn(obs_p, rec, s_ver, n_ver) if callable(rehash_fn) else rec.get('task_sha256')
        if cur_s == s_ver and cur_n == n_ver and new_sha == rec.get('task_sha256'):
            already_current.append(rel_str)
            continue

        updated = dict(rec)
        updated['schema_version'] = s_ver
        updated['normalizer_version'] = n_ver
        if new_sha is not None:
            updated['task_sha256'] = new_sha
        if not dry_run:
            atomic_write_json(obs_p, updated)
        migrated.append({
            'path': rel_str,
            'artifact_key': artifact_key,
            'schema_version': s_ver,
            'normalizer_version': n_ver,
        })

    return {
        'run_dir': str(Path(run_dir).resolve()),
        'dry_run': bool(dry_run),
        'api_calls': 0,
        'total_scanned': total_scanned,
        'migrated_count': len(migrated),
        'already_current_count': len(already_current),
        'needs_reobserve_count': len(needs_reobserve),
        'migrated': migrated,
        'needs_reobserve': needs_reobserve,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run', type=Path, required=True, help='Run directory containing evidence/')
    p.add_argument('--dry-run', action='store_true', help='Validate and report without writing files')
    p.add_argument('--report', type=Path, default=None, help='Optional path to write migration JSON report')
    args = p.parse_args()
    summary = migrate_run_observations(args.run, dry_run=args.dry_run)
    if args.report:
        atomic_write_json(args.report, summary)
    print(json.dumps({
        k: summary[k]
        for k in ('run_dir', 'dry_run', 'api_calls', 'total_scanned', 'migrated_count', 'already_current_count', 'needs_reobserve_count')
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
