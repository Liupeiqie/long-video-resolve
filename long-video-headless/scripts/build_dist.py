#!/usr/bin/env python3
"""Build a clean runtime-only distribution package of long-video-headless (excluding tests & dev files)."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import zipfile

from setup_env import DEFAULT_ENGINES, load_package_manifest

TOP_FILES = ('SKILL.md', 'BASELINE.json', 'requirements.txt', 'requirements.lock.txt')
RUNTIME_DIRS = ('assets', 'prompts', 'references', 'scripts')
EXCLUDED_SCRIPT_NAMES = {'build_dist.py', 'replay_harness.py'}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _is_excluded(rel: Path) -> bool:
    if '__pycache__' in rel.parts or rel.suffix == '.pyc':
        return True
    if rel.name.startswith('._') or rel.name == '.DS_Store':
        return True
    if len(rel.parts) >= 2 and rel.parts[0] == 'scripts':
        if rel.name.startswith('test_') and rel.suffix == '.py':
            return True
        if rel.name in EXCLUDED_SCRIPT_NAMES:
            return True
    return False


def build_dist(skill_root: Path, out_dir: Path, *, zip_path: Path | None = None, overwrite: bool = False) -> dict:
    src = Path(skill_root).resolve(strict=True)
    dst = Path(out_dir).resolve()
    if dst == src or dst in src.parents or src in dst.parents:
        raise ValueError(
            f'Refusing to build or overwrite distribution overlapping skill source directory: src={src}, dst={dst}'
        )
    if dst.exists():
        if not overwrite:
            raise FileExistsError(f'Distribution output directory already exists: {dst} (pass --overwrite to replace)')
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)

    # Count ALL non-ignored files in source tree for a consistent, honest total-file denominator
    src_total_files = 0
    src_total_bytes = 0
    for p in sorted(src.rglob('*')):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        if '__pycache__' in rel.parts or rel.suffix == '.pyc' or rel.name.startswith('._') or rel.name == '.DS_Store':
            continue
        src_total_files += 1
        src_total_bytes += p.stat().st_size

    for name in TOP_FILES:
        p = src / name
        if p.is_file():
            shutil.copy2(p, dst / name)

    for dname in RUNTIME_DIRS:
        d = src / dname
        if not d.is_dir():
            continue
        for p in sorted(d.rglob('*')):
            if not p.is_file():
                continue
            rel = p.relative_to(src)
            if _is_excluded(rel):
                continue
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)

    # Regenerate PACKAGE.json strictly for runtime_dist contents
    src_pkg = load_package_manifest(src)
    dist_files: dict[str, str] = {}
    for p in sorted(dst.rglob('*')):
        if not p.is_file():
            continue
        rel_str = p.relative_to(dst).as_posix()
        dist_files[rel_str] = _sha256(p)

    dist_pkg = {
        'name': src_pkg.get('name', 'long-video-headless'),
        'version': src_pkg.get('version', '1.0.0-rc19-headless.2'),
        'status': src_pkg.get('status', 'remediated_v3_rc19'),
        'distribution_mode': 'runtime_dist',
        'base_commit': src_pkg.get('base_commit'),
        **{k: src_pkg[k] for k in ('revision', 'content_policy_version') if k in src_pkg},
        'engines': dict(DEFAULT_ENGINES, **(src_pkg.get('engines') if isinstance(src_pkg.get('engines'), dict) else {})),
        'files': dict(sorted(dist_files.items())),
    }
    pkg_out = dst / 'PACKAGE.json'
    pkg_out.write_text(json.dumps(dist_pkg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    # Write SHA256SUMS.txt covering all files in dist (including PACKAGE.json)
    sums = []
    for p in sorted(dst.rglob('*')):
        if p.is_file() and p.name != 'SHA256SUMS.txt':
            sums.append(f'{_sha256(p)}  {p.relative_to(dst).as_posix()}')
    (dst / 'SHA256SUMS.txt').write_text('\n'.join(sums) + '\n', encoding='utf-8')

    # Count FINAL emitted files in dist (including PACKAGE.json and SHA256SUMS.txt)
    final_dist_files = sorted(p.relative_to(dst).as_posix() for p in dst.rglob('*') if p.is_file())
    dist_total_bytes = sum((dst / rel).stat().st_size for rel in final_dist_files)

    summary = {
        'schema': 'headless-dist-summary-v1',
        'source_root': str(src),
        'dist_dir': str(dst),
        'distribution_mode': 'runtime_dist',
        'source_file_count': src_total_files,
        'dist_file_count': len(final_dist_files),
        'file_reduction_ratio': round(1.0 - (len(final_dist_files) / max(1, src_total_files)), 4),
        'source_bytes': src_total_bytes,
        'dist_bytes': dist_total_bytes,
        'test_files_included': sum(1 for k in final_dist_files if Path(k).name.startswith('test_')),
        'manifest_entry_count': len(dist_files),
    }

    if zip_path is not None:
        zp = Path(zip_path).resolve()
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for p in sorted(dst.rglob('*')):
                if p.is_file():
                    zf.write(p, arcname=f'{dst.name}/{p.relative_to(dst).as_posix()}')
        summary['zip_path'] = str(zp)
        summary['zip_sha256'] = _sha256(zp)
        summary['zip_bytes'] = zp.stat().st_size

    return summary


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--skill-root', type=Path, default=Path(__file__).resolve().parent.parent)
    p.add_argument('--out-dir', type=Path, required=True)
    p.add_argument('--zip', dest='zip_path', type=Path, default=None)
    p.add_argument('--overwrite', action='store_true')
    a = p.parse_args(argv)
    res = build_dist(a.skill_root, a.out_dir, zip_path=a.zip_path, overwrite=a.overwrite)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
