#!/usr/bin/env python3
"""Deterministic replay harness, environment preflight, and Golden diff normalizer.

Supports L2 real-course replay against external SHA256-locked acoustic/media fixtures
with zero silent fallbacks and full `evidence_integrity.py` live-disk SHA256 verification.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

SCRIPTS_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = SCRIPTS_DIR / 'fixtures' / 'replay_fixtures_manifest.json'
DEFAULT_FIXTURES_ROOT = Path(
    os.environ.get(
        'LVH_REPLAY_FIXTURES_ROOT',
        str(Path.home() / '.local/share/long-video-headless/replay-fixtures'),
    )
)

# Strictly bounded allowlist of volatile timestamp/runtime keys ignored in Golden diffing.
VOLATILE_IGNORE_KEYS = frozenset({
    'observed_at',
    'generated_at',
    'wall_seconds',
    'elapsed_s',
    'run_id',
})

REQUIRED_PYTHON_MODULES = ('numpy', 'opentimelineio', 'PIL', 'sherpa_onnx')


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def load_manifest(manifest_path: Path = MANIFEST_PATH) -> dict:
    return json.loads(manifest_path.read_text(encoding='utf-8'))


def check_locked_environment(manifest: dict | None = None) -> dict:
    """Verify locked Python dependencies and CAM++ ONNX model availability + SHA256."""
    report: dict[str, Any] = {
        'python': sys.executable,
        'version': sys.version.split()[0],
        'modules': {},
        'campplus': {},
    }
    missing = []
    for mod in REQUIRED_PYTHON_MODULES:
        try:
            m = importlib.import_module(mod)
            report['modules'][mod] = getattr(m, '__version__', 'installed')
        except Exception as exc:
            missing.append(f'{mod}: {exc}')
    if missing:
        raise RuntimeError(f'Locked test environment missing required modules: {"; ".join(missing)}')

    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    from setup_env import locate_campplus, models_root

    camp_p = locate_campplus(models_root())
    if camp_p is None or not Path(camp_p).is_file():
        raise FileNotFoundError(
            f'Required CAM++ ONNX model not found under {models_root()}; silent fallback is forbidden'
        )
    camp_path = Path(camp_p).resolve()
    camp_sha = sha256_file(camp_path)
    report['campplus'] = {'path': str(camp_path), 'sha256': camp_sha}
    if manifest and (manifest.get('campplus_model') or {}).get('sha256'):
        expected = manifest['campplus_model']['sha256']
        if camp_sha != expected:
            raise RuntimeError(
                f'CAM++ model SHA256 mismatch: disk={camp_sha}, manifest={expected} ({camp_path})'
            )
    return report


def canonical_deep_hash(obj: Any) -> str:
    """Compute a deterministic deep SHA256 hash over Python structures and numpy arrays without mutating them."""
    h = hashlib.sha256()

    def _feed(val: Any) -> None:
        if val is None:
            h.update(b'N;')
        elif isinstance(val, bool):
            h.update(b'B1;' if val else b'B0;')
        elif isinstance(val, int):
            h.update(f'I{val};'.encode('ascii'))
        elif isinstance(val, float):
            h.update(f'F{repr(val)};'.encode('ascii'))
        elif isinstance(val, Fraction):
            h.update(f'Q{val.numerator}/{val.denominator};'.encode('ascii'))
        elif isinstance(val, str):
            b = val.encode('utf-8')
            h.update(f'S{len(b)}:'.encode('ascii'))
            h.update(b)
            h.update(b';')
        elif isinstance(val, bytes):
            h.update(f'Y{len(val)}:'.encode('ascii'))
            h.update(val)
            h.update(b';')
        elif isinstance(val, Path):
            _feed(f'PATH:{val}')
        elif isinstance(val, np.ndarray):
            h.update(f'ND{val.shape}:{val.dtype}:'.encode('ascii'))
            h.update(np.ascontiguousarray(val).tobytes())
            h.update(b';')
        elif isinstance(val, dict):
            h.update(f'D{len(val)}['.encode('ascii'))
            for k in sorted(val.keys(), key=lambda x: str(x)):
                _feed(str(k))
                _feed(val[k])
            h.update(b'];')
        elif isinstance(val, (list, tuple)):
            tag = b'L' if isinstance(val, list) else b'T'
            h.update(tag + f'{len(val)}['.encode('ascii'))
            for item in val:
                _feed(item)
            h.update(b'];')
        elif isinstance(val, (set, frozenset)):
            h.update(f'E{len(val)}['.encode('ascii'))
            for item in sorted((canonical_deep_hash(x) for x in val)):
                _feed(item)
            h.update(b'];')
        else:
            if hasattr(val, '__dataclass_fields__'):
                h.update(f'DC{type(val).__name__}['.encode('ascii'))
                for f_name in sorted(val.__dataclass_fields__.keys()):
                    _feed(f_name)
                    _feed(getattr(val, f_name))
                h.update(b'];')
            else:
                _feed(repr(val))

    _feed(obj)
    return h.hexdigest()


def _normalize_string_paths(s: str, replacements: list[tuple[str, str]]) -> str:
    out = s
    for old, new in replacements:
        if old and old in out:
            out = out.replace(old, new)
    return out


def normalize_for_golden_diff(
    payload: Any,
    *,
    run_root: Path,
    media_root: Path | None = None,
    verify_proof_files: bool = True,
) -> Any:
    """Deterministically normalize a JSON payload for Golden structural equivalence checks.

    Rules (v3 P1-7):
    - Only keys in VOLATILE_IGNORE_KEYS are stripped.
    - All absolute prefixes matching run_root (or media_root) are replaced with <RUN_DIR> / <MEDIA_ROOT>.
    - Proof file descriptors {'path': '<run_root>/reviews/.../*.json', 'sha256': '...'} are live-verified
      against disk SHA256 when verify_proof_files=True, then their SHA256 is replaced with the hash of
      their normalized proof JSON content so path-only differences in proof files never cause false diffs
      while any semantic change in a proof file IS caught!
    """
    run_res = str(run_root.resolve())
    run_raw = str(run_root)
    parent_res = str(run_root.resolve().parent)
    parent_raw = str(run_root.parent)
    replacements: list[tuple[str, str]] = []
    for p in dict.fromkeys([run_res, run_raw]):
        replacements.append((p, '<RUN_DIR>'))
    for p in dict.fromkeys([parent_res, parent_raw]):
        replacements.append((p, '<SANDBOX_DIR>'))
    if media_root is not None:
        for p in dict.fromkeys([str(media_root.resolve()), str(media_root)]):
            replacements.append((p, '<MEDIA_ROOT>'))
    # Longest prefix first
    replacements.sort(key=lambda kv: len(kv[0]), reverse=True)

    proof_hash_cache: dict[str, str] = {}

    def _is_under_run_json(p_str: str) -> Path | None:
        try:
            p = Path(p_str)
            if not p.is_absolute() or p.suffix != '.json':
                return None
            p_res = p.resolve()
            for sub in ('reviews', 'evidence'):
                sub_res = (run_root / sub).resolve()
                try:
                    p_res.relative_to(sub_res)
                    return p_res
                except ValueError:
                    continue
            return None
        except Exception:
            return None

    def _norm_json_file_hash(json_p: Path) -> str:
        key_s = str(json_p)
        if key_s not in proof_hash_cache:
            sub_doc = json.loads(json_p.read_text(encoding='utf-8'))
            norm_sub = _walk(sub_doc)
            proof_hash_cache[key_s] = 'norm_json_sha256:' + hashlib.sha256(
                json.dumps(norm_sub, ensure_ascii=False, sort_keys=True).encode('utf-8')
            ).hexdigest()
        return proof_hash_cache[key_s]

    def _walk(val: Any) -> Any:
        if isinstance(val, str):
            return _normalize_string_paths(val, replacements)
        if isinstance(val, list):
            return [_walk(x) for x in val]
        if isinstance(val, dict):
            # Detect file descriptor {'path': ..., 'sha256': ...} or {'obs_path': ..., 'obs_sha256': ...}
            path_sha_pairs = []
            if isinstance(val.get('path'), str) and isinstance(val.get('sha256'), str):
                path_sha_pairs.append(('path', 'sha256'))
            if isinstance(val.get('obs_path'), str) and isinstance(val.get('obs_sha256'), str):
                path_sha_pairs.append(('obs_path', 'obs_sha256'))

            if path_sha_pairs:
                sha_overrides: dict[str, str] = {}
                for pk, sk in path_sha_pairs:
                    raw_path = val[pk]
                    p_obj = Path(raw_path)
                    if verify_proof_files and p_obj.is_absolute() and p_obj.is_file():
                        actual_sha = sha256_file(p_obj)
                        if actual_sha != val[sk]:
                            raise AssertionError(
                                f'Descriptor SHA256 mismatch on disk for {raw_path}: '
                                f'recorded={val[sk]}, disk={actual_sha}'
                            )
                    run_json_p = _is_under_run_json(raw_path)
                    if run_json_p is not None and run_json_p.is_file():
                        sha_overrides[sk] = _norm_json_file_hash(run_json_p)
                out_d = {}
                for k in sorted(val.keys()):
                    if k in VOLATILE_IGNORE_KEYS:
                        continue
                    if k in sha_overrides:
                        out_d[k] = sha_overrides[k]
                    else:
                        nk = _normalize_string_paths(k, replacements) if isinstance(k, str) else k
                        out_d[nk] = _walk(val[k])
                return out_d

            out = {}
            for k in sorted(val.keys()):
                if k in VOLATILE_IGNORE_KEYS:
                    continue
                nk = _normalize_string_paths(k, replacements) if isinstance(k, str) else k
                out[nk] = _walk(val[k])
            return out
        return val

    return _walk(payload)


def diff_normalized(expected: Any, actual: Any, path: str = '$', *, max_diffs: int = 50) -> list[str]:
    """Return a list of exact JSON-path differences between two normalized structures."""
    diffs: list[str] = []

    def _cmp(a: Any, b: Any, p: str) -> None:
        if len(diffs) >= max_diffs:
            return
        if type(a) is not type(b):
            diffs.append(f'{p}: type {type(a).__name__} ({a!r}) != {type(b).__name__} ({b!r})')
            return
        if isinstance(a, dict):
            ak, bk = set(a.keys()), set(b.keys())
            for k in sorted(ak - bk):
                diffs.append(f'{p}.{k}: missing in actual (expected={a[k]!r})')
            for k in sorted(bk - ak):
                diffs.append(f'{p}.{k}: unexpected in actual (actual={b[k]!r})')
            for k in sorted(ak & bk):
                _cmp(a[k], b[k], f'{p}.{k}')
        elif isinstance(a, list):
            if len(a) != len(b):
                diffs.append(f'{p}: list len {len(a)} != {len(b)}')
            for i in range(min(len(a), len(b))):
                _cmp(a[i], b[i], f'{p}[{i}]')
        else:
            if a != b:
                diffs.append(f'{p}: {a!r} != {b!r}')

    _cmp(expected, actual, path)
    return diffs


def _clone_or_copy(src: Path, dst: Path) -> None:
    """Clone using macOS APFS copy-on-write when possible, falling back to shutil.copy2."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == 'darwin':
        r = subprocess.run(['cp', '-c', str(src), str(dst)], capture_output=True)
        if r.returncode == 0:
            return
    shutil.copy2(src, dst)


def _rebind_json_paths(json_path: Path, old_roots: list[str], new_root: str) -> bool:
    """Replace old run_root path strings inside a JSON file, returning True if modified."""
    raw = json_path.read_text(encoding='utf-8')
    updated = raw
    for old in old_roots:
        if old and old in updated:
            updated = updated.replace(old, new_root)
    if updated != raw:
        # Validate JSON integrity after string replacement
        json.loads(updated)
        json_path.write_text(updated, encoding='utf-8')
        return True
    return False


def materialize_replay_sandbox(
    course_id: str,
    dest_dir: Path,
    *,
    manifest_path: Path = MANIFEST_PATH,
    fixtures_root: Path = DEFAULT_FIXTURES_ROOT,
    verify_pinned_sha: bool = True,
) -> tuple[Path, Path]:
    """Create an isolated, runnable sandbox copy of a real-course replay fixture.

    - Large binary media (.npy/.wav/.png) are APFS-cloned (zero extra physical disk space, isolated).
    - Key acoustic & model assets are verified against replay_fixtures_manifest.json SHA256 locks.
    - All embedded run_root paths in JSON files are cleanly rebound to dest_dir/rough-cut.
    - Returns (course_json_path, run_dir_path).
    """
    manifest = load_manifest(manifest_path)
    entry = (manifest.get('courses') or {}).get(course_id)
    if not entry:
        raise KeyError(f'Unknown replay fixture course_id: {course_id!r}')

    src_course_dir = fixtures_root / course_id
    if not src_course_dir.is_dir():
        raise FileNotFoundError(
            f'External replay fixture directory missing: {src_course_dir}. '
            'Verify LVH_REPLAY_FIXTURES_ROOT or re-freeze Phase 0 fixtures.'
        )

    if verify_pinned_sha:
        for rel, expected_sha in (entry.get('pinned_sha256') or {}).items():
            fp = src_course_dir / rel
            if not fp.is_file():
                raise FileNotFoundError(f'Missing pinned fixture asset: {fp}')
            actual = sha256_file(fp)
            if actual != expected_sha:
                raise RuntimeError(f'Pinned fixture SHA256 mismatch for {fp}: {actual} != {expected_sha}')

    dest_dir.mkdir(parents=True, exist_ok=True)
    src_course_json = src_course_dir / 'course.json'
    dst_course_json = dest_dir / 'course.json'
    _clone_or_copy(src_course_json, dst_course_json)

    src_run = src_course_dir / 'rough-cut'
    dst_run = dest_dir / 'rough-cut'
    for src_f in src_run.rglob('*'):
        if not src_f.is_file():
            continue
        rel = src_f.relative_to(src_run)
        dst_f = dst_run / rel
        if src_f.suffix == '.json':
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)
        else:
            _clone_or_copy(src_f, dst_f)

    # Rebind recorded run_root paths ONLY in evidence & window manifest JSONs so immutable upstream
    # artifacts (edit.json, *.sdk.json, scenes.json, scan.json, scope.json, picture-plan.json, etc.)
    # preserve their exact cryptographic sha256 / timeline fingerprint!
    old_roots = sorted(
        {p for p in [entry.get('original_run_root', ''), str(src_run.resolve())] if p},
        key=len,
        reverse=True,
    )
    new_root = str(dst_run.resolve())
    rebind_top_files = {
        'scene-evidence.json',
        'residual-evidence-windows.json',
        'finish-evidence.json',
        'decision-evidence-windows.json',
        'evidence-windows.json',
    }
    for jf in sorted(p for p in dst_run.rglob('*.json') if not p.name.startswith('._')):
        rel = jf.relative_to(dst_run)
        if rel.parts[0] == 'evidence' or (len(rel.parts) == 1 and rel.name in rebind_top_files):
            _rebind_json_paths(jf, old_roots, new_root)

    return dst_course_json, dst_run
