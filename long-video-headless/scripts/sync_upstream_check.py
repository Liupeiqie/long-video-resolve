#!/usr/bin/env python3
"""Verify long-video-headless upstream baseline hashes and classify drift vs upstream refs."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

TEXT_EXTENSIONS = {'.py', '.md', '.json', '.txt', '.srt', '.csv', '.yaml', '.yml', '.sh'}
EXCLUDED_SKILL_OWNED = {'SKILL.md', 'PACKAGE.json'}


def normalized_sha256(raw: bytes, rel_path: str) -> str:
    """Compute SHA-256 after normalizing CRLF -> LF for text files."""
    if Path(rel_path).suffix.lower() in TEXT_EXTENSIONS:
        raw = raw.replace(b'\r\n', b'\n')
    return sha256(raw).hexdigest()


def file_sha256(root: Path, rel_path: str) -> str:
    return normalized_sha256((root / rel_path).read_bytes(), rel_path)


def _is_test_script(rel: str) -> bool:
    p = Path(rel)
    return len(p.parts) >= 2 and p.parts[0] == 'scripts' and p.name.startswith('test_') and p.suffix == '.py'


def detect_mode(root: Path, mode: str = 'auto') -> str:
    if mode in ('source', 'dist'):
        return mode
    pkg_p = root / 'PACKAGE.json'
    if pkg_p.is_file():
        try:
            pkg = json.loads(pkg_p.read_text(encoding='utf-8'))
            if pkg.get('distribution_mode') == 'runtime_dist':
                return 'dist'
        except Exception:
            pass
    return 'source'


def check_local(root: Path, baseline: dict, *, mode: str = 'auto', repo_root: Path | None = None) -> dict:
    """Compare local skill files against BASELINE.json files, patches, and archived_files."""
    eff_mode = detect_mode(root, mode)
    files = baseline.get('files', {})
    patches = baseline.get('patches', {})
    archived = baseline.get('archived_files', {}) or {}
    repo_base = (repo_root or root.parent).resolve()

    clean_ok = []
    patched_ok = []
    archived_ok = []
    dist_skipped_tests = []
    missing = []
    archived_missing = []
    archived_drift = []
    unwhitelisted_drift = []
    patch_drift = []
    stale_whitelist = []

    for rel, up_sha in sorted(files.items()):
        if rel in archived:
            if eff_mode == 'dist':
                archived_ok.append(rel)
                continue
            arch_meta = archived[rel]
            arch_rel = arch_meta.get('archive_path') if isinstance(arch_meta, dict) else None
            if not arch_rel:
                archived_missing.append(rel)
                continue
            arch_target = repo_base / arch_rel
            if not arch_target.is_file():
                archived_missing.append(f'{rel} -> {arch_rel}')
                continue
            actual_arch = normalized_sha256(arch_target.read_bytes(), rel)
            expected_arch = (arch_meta.get('local_sha256') if isinstance(arch_meta, dict) else None) or up_sha
            if actual_arch != expected_arch:
                archived_drift.append({
                    'path': rel,
                    'archive_path': arch_rel,
                    'expected_sha256': expected_arch,
                    'actual_sha256': actual_arch,
                })
            else:
                archived_ok.append(rel)
            continue

        if eff_mode == 'dist' and _is_test_script(rel):
            dist_skipped_tests.append(rel)
            continue

        target = root / rel
        if not target.is_file():
            missing.append(rel)
            continue
        actual = file_sha256(root, rel)
        if rel in patches:
            expected_patch = patches[rel].get('local_sha256')
            if actual == up_sha:
                stale_whitelist.append(rel)
            elif expected_patch and actual != expected_patch:
                patch_drift.append({
                    'path': rel,
                    'expected_local_sha256': expected_patch,
                    'actual_local_sha256': actual,
                    'reason': patches[rel].get('reason', ''),
                })
            else:
                patched_ok.append(rel)
        else:
            if actual == up_sha:
                clean_ok.append(rel)
            else:
                unwhitelisted_drift.append({
                    'path': rel,
                    'upstream_sha256': up_sha,
                    'actual_local_sha256': actual,
                })

    extra_patches = sorted(set(patches) - set(files))
    extra_archived = sorted(set(archived) - set(files))
    ok = not (
        missing
        or archived_missing
        or archived_drift
        or unwhitelisted_drift
        or patch_drift
        or stale_whitelist
        or extra_patches
        or extra_archived
    )
    return {
        'ok': ok,
        'mode': eff_mode,
        'version': baseline.get('version'),
        'commit': baseline.get('commit'),
        'clean_count': len(clean_ok),
        'patched_count': len(patched_ok),
        'archived_count': len(archived_ok),
        'dist_skipped_tests_count': len(dist_skipped_tests),
        'missing': missing,
        'archived_missing': archived_missing,
        'archived_drift': archived_drift,
        'unwhitelisted_drift': unwhitelisted_drift,
        'patch_drift': patch_drift,
        'stale_whitelist': stale_whitelist,
        'extra_patches': extra_patches,
        'extra_archived': extra_archived,
    }


def check_upstream(repo_root: Path, baseline: dict, ref: str, prefix: str = 'long-video-resolve') -> dict:
    """Compare BASELINE.json against a git upstream ref and classify needed sync actions."""
    files = baseline.get('files', {})
    patches = baseline.get('patches', {})
    ls = subprocess.check_output(
        ['git', '-C', str(repo_root), 'ls-tree', '-r', '--name-only', ref, prefix],
        text=True,
    ).splitlines()
    up_paths = sorted(
        p[len(prefix) + 1:] for p in ls
        if p.startswith(prefix + '/') and p[len(prefix) + 1:] not in EXCLUDED_SKILL_OWNED
    )
    up_set = set(up_paths)
    base_set = set(files)

    safe_fast_forward = []
    needs_merge = []
    unchanged = 0
    for rel in sorted(up_set & base_set):
        raw = subprocess.check_output(
            ['git', '-C', str(repo_root), 'show', f'{ref}:{prefix}/{rel}'],
        )
        ref_sha = normalized_sha256(raw, rel)
        if ref_sha == files[rel]:
            unchanged += 1
        elif rel in patches:
            needs_merge.append({'path': rel, 'baseline_sha256': files[rel], 'ref_sha256': ref_sha,
                                'patch_reason': patches[rel].get('reason', '')})
        else:
            safe_fast_forward.append({'path': rel, 'baseline_sha256': files[rel], 'ref_sha256': ref_sha})

    upstream_added = sorted(up_set - base_set)
    upstream_removed = sorted(base_set - up_set)
    ref_commit = subprocess.check_output(['git', '-C', str(repo_root), 'rev-parse', ref], text=True).strip()
    return {
        'ref': ref,
        'ref_commit': ref_commit,
        'in_sync': not (safe_fast_forward or needs_merge or upstream_added or upstream_removed),
        'unchanged_count': unchanged,
        'safe_fast_forward': safe_fast_forward,
        'needs_merge': needs_merge,
        'upstream_added': upstream_added,
        'upstream_removed': upstream_removed,
    }


def check_sibling_fine_edit_vendor(skill_root: Path) -> dict | None:
    """When sibling long-video-fine-edit-headless exists, verify its vendored shared files match rough-cut."""
    fe_root = skill_root.parent / 'long-video-fine-edit-headless'
    sync_script = fe_root / 'scripts' / 'sync_vendor.py'
    if not sync_script.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, '-X', 'utf8', str(sync_script), '--check', '--rough-root', str(skill_root)],
        capture_output=True, text=True, timeout=30,
    )
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return {'ok': False, 'error': (proc.stderr or proc.stdout).strip()[-500:]}
    return {
        'ok': bool(data.get('ok')),
        'tracked_count': data.get('tracked_count'),
        'in_sync_count': data.get('in_sync_count'),
        'vendor_vs_source_drift_count': len(data.get('vendor_vs_source_drift') or []),
        'package_drifted_count': len((data.get('package_integrity') or {}).get('drifted') or []),
        'fix_command': data.get('fix_command'),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default_root = Path(__file__).resolve().parent.parent
    parser.add_argument('--skill-root', type=Path, default=default_root)
    parser.add_argument('--baseline', type=Path, default=None)
    parser.add_argument('--mode', choices=('auto', 'source', 'dist'), default='auto')
    parser.add_argument('--upstream-ref', default=None, help='Optional git ref (e.g. origin/rc19) to diff against BASELINE.json')
    parser.add_argument('--upstream-prefix', default='long-video-resolve')
    parser.add_argument('--repo-root', type=Path, default=None)
    parser.add_argument('--fail-on-upstream-drift', action='store_true')
    parser.add_argument('--skip-fine-edit-sync', action='store_true',
                        help='Skip sibling long-video-fine-edit-headless vendor sync check')
    args = parser.parse_args(argv)

    skill_root = args.skill_root.resolve()
    baseline_path = (args.baseline or (skill_root / 'BASELINE.json')).resolve()
    baseline = json.loads(baseline_path.read_text(encoding='utf-8'))

    repo_root = (args.repo_root or skill_root.parent).resolve()
    report = {'local': check_local(skill_root, baseline, mode=args.mode, repo_root=repo_root)}
    ok = report['local']['ok']
    if args.upstream_ref:
        report['upstream'] = check_upstream(repo_root, baseline, args.upstream_ref, args.upstream_prefix)
        if args.fail_on_upstream_drift and not report['upstream']['in_sync']:
            ok = False
    if not args.skip_fine_edit_sync:
        fe_sync = check_sibling_fine_edit_vendor(skill_root)
        if fe_sync is not None:
            report['fine_edit_vendor_sync'] = fe_sync
            if not fe_sync['ok']:
                ok = False

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
