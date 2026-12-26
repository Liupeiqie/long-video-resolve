#!/usr/bin/env python3
"""Healthy FFmpeg/FFprobe binary discovery, timeout-enforced subprocess wrappers, and atomic file I/O.

Bypasses broken system binaries (e.g. Homebrew ffmpeg with broken dylibs) by probing candidates in
strict priority order:
  1. Explicit LV_FFMPEG_BIN / LV_FFPROBE_BIN environment override (when healthy)
  2. Active Python venv sibling binary (`<venv>/bin/ffmpeg`) or workspace `.venv-headless/bin/ffmpeg`
  3. `/opt/homebrew/opt/ffmpeg-full/bin` and `/usr/local/opt/ffmpeg-full/bin`
  4. Healthy entries discovered along PATH
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
from typing import Any


_CACHE_LOCK = threading.Lock()
_BIN_CACHE: dict[tuple[str, ...], tuple[str, str]] = {}
_INFO_CACHE: dict[tuple[str, ...], dict[str, Any]] = {}
_PROBE_CACHE: dict[tuple[Any, ...], dict[str, Any] | None] = {}
_FILTER_FLAG_CACHE: dict[str, str] = {}
_ENCODERS_CACHE: dict[str, set[str]] = {}
_SELF_HEALED_DYLIB_ENTRIES: set[tuple[str, str]] = set()

_FALLBACK_LOCK = threading.Lock()
_HW_FALLBACK_COUNTS: dict[str, int] = {}
_HW_FALLBACK_EVENTS: list[dict[str, str]] = []


def clear_cache() -> None:
    """Reset cached binary discovery and encoder probes (primarily for unit tests)."""
    with _CACHE_LOCK:
        _BIN_CACHE.clear()
        _INFO_CACHE.clear()
        _PROBE_CACHE.clear()
        _FILTER_FLAG_CACHE.clear()
        _ENCODERS_CACHE.clear()


def record_hw_fallback(kind: str, reason: str, *, emit_stderr: bool = True) -> None:
    """Record a hardware decode/encode fallback so degradations are observable rather than silent."""
    with _FALLBACK_LOCK:
        _HW_FALLBACK_COUNTS[kind] = _HW_FALLBACK_COUNTS.get(kind, 0) + 1
        _HW_FALLBACK_EVENTS.append({'kind': str(kind), 'reason': str(reason)[:300]})
    if emit_stderr:
        print(f'[ffmpeg_env] hw_fallback kind={kind} reason={reason}', file=sys.stderr)


def get_hw_fallback_stats() -> dict[str, Any]:
    with _FALLBACK_LOCK:
        return {
            'counts': dict(_HW_FALLBACK_COUNTS),
            'total': sum(_HW_FALLBACK_COUNTS.values()),
            'events': list(_HW_FALLBACK_EVENTS),
        }


def reset_hw_fallback_stats() -> None:
    with _FALLBACK_LOCK:
        _HW_FALLBACK_COUNTS.clear()
        _HW_FALLBACK_EVENTS.clear()


def _exe_name(stem: str) -> str:
    return f'{stem}.exe' if os.name == 'nt' else stem


def _dedup_ordered(items: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _merge_env_paths(env: Mapping[str, str], var_name: str, dirs: list[str] | tuple[str, ...]) -> dict[str, str]:
    merged_env = dict(env)
    existing = [p for p in str(merged_env.get(var_name, '')).split(os.pathsep) if p.strip()]
    merged = _dedup_ordered([*dirs, *existing])
    if merged:
        merged_env[var_name] = os.pathsep.join(merged)
    return merged_env


def _strip_self_healed_dylibs(env: Mapping[str, str]) -> dict[str, str]:
    cleaned = dict(env)
    with _CACHE_LOCK:
        healed = set(_SELF_HEALED_DYLIB_ENTRIES)
    if not healed:
        return cleaned
    for var_name in ('DYLD_FALLBACK_LIBRARY_PATH', 'DYLD_LIBRARY_PATH'):
        raw = cleaned.get(var_name, '')
        if not raw:
            continue
        kept = [p for p in raw.split(os.pathsep) if p and (var_name, p) not in healed]
        if kept:
            cleaned[var_name] = os.pathsep.join(kept)
        else:
            cleaned.pop(var_name, None)
    return cleaned


def _parse_version_tuple(name: str) -> tuple[tuple[int, int | str], ...]:
    tokens = re.findall(r'\d+|[A-Za-z]+', name)
    return tuple((1, int(tok)) if tok.isdigit() else (0, tok.lower()) for tok in tokens)


def _extra_dylib_dirs() -> list[str]:
    raw = os.environ.get('LV_FFMPEG_DYLIB_DIRS', '')
    dirs: list[str] = []
    for part in raw.split(os.pathsep):
        p = part.strip()
        if p and Path(p).is_dir():
            dirs.append(p)
    return _dedup_ordered(dirs)


def _cellar_roots_for_binary(path_str: str) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add_root(candidate: Path) -> None:
        try:
            if candidate.is_dir():
                rkey = str(candidate.resolve())
                if rkey not in seen:
                    seen.add(rkey)
                    roots.append(candidate)
        except OSError:
            pass

    skip_ancestors = {Path('/'), Path('/tmp'), Path('/var'), Path('/private'), Path('/private/tmp')}
    for raw_p in (Path(path_str), Path(path_str).resolve()):
        try:
            for anc in raw_p.parents:
                if anc in skip_ancestors or len(anc.parts) <= 2:
                    continue
                _add_root(anc / 'Cellar')
        except OSError:
            pass

    for known in (Path('/opt/homebrew/Cellar'), Path('/usr/local/Cellar')):
        _add_root(known)
    return roots


def _missing_dylib_refs(path_str: str, stderr_text: str) -> list[tuple[str | None, str]]:
    refs: list[tuple[str | None, str]] = []
    seen: set[tuple[str | None, str]] = set()

    def _add(pkg: str | None, dylib: str) -> None:
        key = (pkg, dylib)
        if dylib and key not in seen:
            seen.add(key)
            refs.append(key)

    for pkg, dylib in re.findall(r'Library not loaded:\s+[^\s]*/opt/([^/]+)/lib/([^/\s\'"]+)', stderr_text):
        _add(pkg, dylib)
    for dylib in re.findall(r'Library not loaded:\s+@(?:rpath|loader_path)/([^/\s\'"]+)', stderr_text):
        _add(None, dylib)
    for full_path in re.findall(r'Library not loaded:\s+([^\s\'"]+\.dylib)', stderr_text):
        _add(None, Path(full_path).name)

    if not refs and sys.platform == 'darwin' and Path(path_str).is_file():
        try:
            proc = subprocess.run(
                ['otool', '-L', str(path_str)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.splitlines()[1:]:
                    m = re.match(r'^\s+([^\s]+/opt/([^/]+)/lib/([^/\s]+\.dylib))\s+\(', line)
                    if m and not Path(m.group(1)).exists():
                        _add(m.group(2), m.group(3))
        except (subprocess.SubprocessError, OSError):
            pass
    return refs


def _find_dylib_dirs_for_refs(
    refs: list[tuple[str | None, str]],
    cellar_roots: list[Path],
    extra_dirs: list[str],
) -> list[str]:
    found: list[str] = []
    for extra in extra_dirs:
        ep = Path(extra)
        if not refs or any((ep / dylib).exists() for _, dylib in refs):
            found.append(extra)

    for pkg, dylib in refs:
        matches: list[Path] = []
        for cellar in cellar_roots:
            pkg_dirs = [cellar / pkg] if pkg else [d for d in cellar.iterdir() if d.is_dir()]
            for pdir in pkg_dirs:
                if not pdir.is_dir():
                    continue
                for ver_dir in pdir.iterdir():
                    if not ver_dir.is_dir():
                        continue
                    lib_dir = ver_dir / 'lib'
                    if (lib_dir / dylib).exists():
                        matches.append(lib_dir)
        matches.sort(key=lambda ld: _parse_version_tuple(ld.parent.name), reverse=True)
        for ld in matches:
            found.append(str(ld))
            break

    if not found and extra_dirs:
        found.extend(extra_dirs)
    return _dedup_ordered(found)


def _first_version_line(stdout: str | None) -> str | None:
    if not stdout:
        return None
    for line in stdout.splitlines():
        s = line.strip()
        if s:
            return s
    return None


def _probe_binary_with_dylib_heal(
    path_str: str,
    expected_prefix: str,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Probe a candidate ffmpeg/ffprobe binary, resolving broken macOS Homebrew dylib paths when needed."""
    if not path_str:
        return None
    p = Path(path_str)
    if (os.sep in path_str or (os.altsep and os.altsep in path_str)) and not p.is_file():
        return None

    extra_dirs = _extra_dylib_dirs()
    dylib_cache_tag = (
        tuple(sorted(extra_dirs)),
        '' if base_env is not None else os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', ''),
        '' if base_env is not None else os.environ.get('DYLD_LIBRARY_PATH', ''),
    )
    use_probe_cache = base_env is None
    probe_key = (path_str, expected_prefix, dylib_cache_tag)
    if use_probe_cache:
        with _CACHE_LOCK:
            if probe_key in _PROBE_CACHE:
                cached = _PROBE_CACHE[probe_key]
                return dict(cached) if cached is not None else None

    clean_env = dict(base_env) if base_env is not None else _strip_self_healed_dylibs(os.environ)

    def _run_ver(run_env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(path_str), '-version'],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=dict(run_env),
        )

    def _cache_and_return(res: dict[str, Any] | None) -> dict[str, Any] | None:
        if use_probe_cache:
            with _CACHE_LOCK:
                _PROBE_CACHE[probe_key] = dict(res) if res is not None else None
        return dict(res) if res is not None else None

    try:
        proc = _run_ver(clean_env)
    except (subprocess.SubprocessError, OSError):
        return _cache_and_return(None)

    ver_line = _first_version_line(proc.stdout)
    if proc.returncode == 0 and ver_line and expected_prefix in ver_line.lower():
        return _cache_and_return({
            'version': ver_line,
            'dylib_fallback_dirs': [],
            'dylib_env_var': None,
            'healed_by_dylib_fallback': False,
        })

    if sys.platform != 'darwin':
        return _cache_and_return(None)

    stderr_text = proc.stderr or ''
    if 'dyld' not in stderr_text and 'Library not loaded' not in stderr_text and not extra_dirs:
        return _cache_and_return(None)

    cellar_roots = _cellar_roots_for_binary(path_str)
    found_dirs: list[str] = []
    tried_without_new = False
    for _pass in range(4):
        refs = _missing_dylib_refs(path_str, stderr_text)
        new_dirs = _find_dylib_dirs_for_refs(refs, cellar_roots, extra_dirs)
        merged = _dedup_ordered([*found_dirs, *new_dirs])
        if merged == found_dirs:
            if not found_dirs or tried_without_new:
                break
            tried_without_new = True
        found_dirs = merged
        if not found_dirs:
            break
        fb_env = _merge_env_paths(clean_env, 'DYLD_FALLBACK_LIBRARY_PATH', found_dirs)
        try:
            proc_fb = _run_ver(fb_env)
        except (subprocess.SubprocessError, OSError):
            return _cache_and_return(None)
        ver_fb = _first_version_line(proc_fb.stdout)
        if proc_fb.returncode == 0 and ver_fb and expected_prefix in ver_fb.lower():
            return _cache_and_return({
                'version': ver_fb,
                'dylib_fallback_dirs': list(found_dirs),
                'dylib_env_var': 'DYLD_FALLBACK_LIBRARY_PATH',
                'healed_by_dylib_fallback': True,
            })
        stderr_text = proc_fb.stderr or stderr_text

    if found_dirs:
        lib_env = _merge_env_paths(clean_env, 'DYLD_LIBRARY_PATH', found_dirs)
        try:
            proc_lib = _run_ver(lib_env)
        except (subprocess.SubprocessError, OSError):
            return _cache_and_return(None)
        ver_lib = _first_version_line(proc_lib.stdout)
        if proc_lib.returncode == 0 and ver_lib and expected_prefix in ver_lib.lower():
            return _cache_and_return({
                'version': ver_lib,
                'dylib_fallback_dirs': list(found_dirs),
                'dylib_env_var': 'DYLD_LIBRARY_PATH',
                'healed_by_dylib_fallback': True,
            })

    return _cache_and_return(None)


def _is_healthy_binary(path_str: str, expected_prefix: str) -> bool:
    """Verify a candidate ffmpeg/ffprobe binary executes cleanly (catches dyld/missing-lib crashes)."""
    return _probe_binary_with_dylib_heal(path_str, expected_prefix) is not None


def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(d: Path) -> None:
        key = str(d)
        if key not in seen:
            seen.add(key)
            dirs.append(d)

    # 1. Well-known full-featured Homebrew ffmpeg-full locations (matches bootstrap.py priority)
    for known in (
        Path('/opt/homebrew/opt/ffmpeg-full/bin'),
        Path('/usr/local/opt/ffmpeg-full/bin'),
    ):
        if known.is_dir():
            _add(known)

    # 2. Active Python venv/interpreter bin dir (check unresolved symlink locations BEFORE .resolve())
    bin_sub = 'Scripts' if os.name == 'nt' else 'bin'
    try:
        prefix_bin = Path(sys.prefix) / bin_sub
        if prefix_bin.is_dir():
            _add(prefix_bin)
    except OSError:
        pass
    try:
        exe_parent = Path(sys.executable).parent
        if exe_parent.is_dir():
            _add(exe_parent)
        _add(Path(sys.executable).resolve().parent)
    except OSError:
        pass

    # 3. Ancestor workspace .venv-headless/bin relative to this script
    here = Path(__file__).resolve()
    for anc in list(here.parents)[:5]:
        cand = anc / '.venv-headless' / bin_sub
        if cand.is_dir():
            _add(cand)

    # 4. Every directory on PATH in order (so a broken first entry doesn't block later healthy entries)
    for raw in os.environ.get('PATH', '').split(os.pathsep):
        raw = raw.strip()
        if raw:
            _add(Path(raw))

    return dirs


def _probe_env_for_result(base_env: Mapping[str, str] | None, probe_res: Mapping[str, Any] | None) -> dict[str, str]:
    env = dict(base_env) if base_env is not None else _strip_self_healed_dylibs(os.environ)
    if probe_res and probe_res.get('dylib_env_var') and probe_res.get('dylib_fallback_dirs'):
        env = _merge_env_paths(env, str(probe_res['dylib_env_var']), list(probe_res['dylib_fallback_dirs']))
    return env


def _has_libass_filter(path_str: str, *, env: Mapping[str, str] | None = None) -> bool:
    """Return True when the candidate ffmpeg binary supports libass ('ass' or 'subtitles' filter)."""
    try:
        run_env = dict(env) if env is not None else ffmpeg_subprocess_env(bin_path=path_str)
        proc = subprocess.run(
            [str(path_str), '-hide_banner', '-filters'],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=run_env,
        )
        if proc.returncode != 0:
            return False
        out = proc.stdout or ''
        return bool(re.search(r'(?m)^\s*[T\.SC]{2,3}\s+(?:ass|subtitles)\s+', out)) or ' ass ' in out or ' subtitles ' in out
    except (subprocess.SubprocessError, OSError):
        return False


def _has_libx264_encoder(path_str: str, *, env: Mapping[str, str] | None = None) -> bool:
    """Return True when the candidate ffmpeg binary supports libx264."""
    try:
        run_env = dict(env) if env is not None else ffmpeg_subprocess_env(bin_path=path_str)
        proc = subprocess.run(
            [str(path_str), '-hide_banner', '-encoders'],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=run_env,
        )
        if proc.returncode != 0:
            return False
        out = proc.stdout or ''
        return bool(re.search(r'(?m)^\s*[VASF\.D]{6}\s+libx264\s+', out)) or 'libx264' in out
    except (subprocess.SubprocessError, OSError):
        return False


def _find_fallback_ffprobe_for_candidate(ff_p: Path) -> tuple[str, dict[str, Any] | None]:
    fp_name = _exe_name('ffprobe')
    bin_sub = 'Scripts' if os.name == 'nt' else 'bin'
    candidates: list[Path] = [ff_p.parent / fp_name]
    try:
        candidates.append(ff_p.resolve().parent / fp_name)
    except OSError:
        pass
    candidates.extend([
        Path(sys.prefix) / bin_sub / fp_name,
        Path(sys.executable).parent / fp_name,
    ])
    which_fp = shutil.which('ffprobe')
    if which_fp:
        candidates.append(Path(which_fp))

    seen: set[str] = set()
    for cand in candidates:
        c_str = str(cand)
        if c_str in seen or not cand.is_file():
            continue
        seen.add(c_str)
        res = _probe_binary_with_dylib_heal(c_str, 'ffprobe')
        if res is not None:
            return c_str, res
    return '', None


def probe_ffmpeg_candidate(
    ff_path: str | Path,
    fp_path: str | Path | None = None,
    *,
    check_libass: bool = True,
) -> dict[str, Any] | None:
    """Probe an explicit ffmpeg/ffprobe candidate, applying Homebrew Cellar dylib fallback when needed."""
    ff_p = Path(ff_path)
    ff_res = _probe_binary_with_dylib_heal(str(ff_p), 'ffmpeg')
    if ff_res is None:
        return None

    fp_str = ''
    fp_res: dict[str, Any] | None = None
    if fp_path is not None:
        fp_p = Path(fp_path)
        fp_res = _probe_binary_with_dylib_heal(str(fp_p), 'ffprobe')
        if fp_res is None:
            return None
        fp_str = str(fp_p)
    else:
        fp_str, fp_res = _find_fallback_ffprobe_for_candidate(ff_p)

    merged_dirs = _dedup_ordered([
        *(ff_res.get('dylib_fallback_dirs') or []),
        *((fp_res or {}).get('dylib_fallback_dirs') or []),
    ])
    dylib_env_var = ff_res.get('dylib_env_var') or (fp_res or {}).get('dylib_env_var')
    if ff_res.get('dylib_env_var') == 'DYLD_LIBRARY_PATH' or (fp_res or {}).get('dylib_env_var') == 'DYLD_LIBRARY_PATH':
        dylib_env_var = 'DYLD_LIBRARY_PATH'
    healed = bool(ff_res.get('healed_by_dylib_fallback') or (fp_res or {}).get('healed_by_dylib_fallback'))

    probe_env = _probe_env_for_result(None, {'dylib_env_var': dylib_env_var, 'dylib_fallback_dirs': merged_dirs})
    try:
        enc = subprocess.run(
            [str(ff_p), '-hide_banner', '-encoders'],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=probe_env,
        )
        if enc.returncode != 0:
            return None
        enc_out = enc.stdout or ''
        has_x264 = bool(re.search(r'(?m)^\s*[VASF\.D]{6}\s+libx264\s+', enc_out)) or 'libx264' in enc_out

        has_libass = False
        if check_libass:
            flt = subprocess.run(
                [str(ff_p), '-hide_banner', '-filters'],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                env=probe_env,
            )
            if flt.returncode != 0:
                return None
            flt_out = flt.stdout or ''
            has_libass = bool(re.search(r'(?m)^\s*[T\.SC]{2,3}\s+(?:ass|subtitles)\s+', flt_out)) or ' ass ' in flt_out or ' subtitles ' in flt_out
    except (subprocess.SubprocessError, OSError):
        return None

    return {
        'dir': str(ff_p.parent),
        'ffmpeg': str(ff_p),
        'ffprobe': fp_str,
        'version': ff_res.get('version'),
        'has_libass': has_libass,
        'has_libx264': has_x264,
        'dylib_fallback_dirs': merged_dirs,
        'dylib_env_var': dylib_env_var,
        'healed_by_dylib_fallback': healed,
    }


def _discover_resolution() -> dict[str, Any]:
    env_ff = (os.environ.get('LV_FFMPEG_BIN') or '').strip()
    env_fp = (os.environ.get('LV_FFPROBE_BIN') or '').strip()
    path_env = os.environ.get('PATH', '')
    dylib_override = os.environ.get('LV_FFMPEG_DYLIB_DIRS', '')
    cache_key = (
        env_ff,
        env_fp,
        path_env,
        dylib_override,
        os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', ''),
        os.environ.get('DYLD_LIBRARY_PATH', ''),
        sys.executable,
    )
    with _CACHE_LOCK:
        cached = _INFO_CACHE.get(cache_key)
        if cached is not None:
            return {
                **cached,
                'dylib_fallback_dirs': list(cached.get('dylib_fallback_dirs') or []),
            }

    ff_name = _exe_name('ffmpeg')
    fp_name = _exe_name('ffprobe')

    chosen_ff: str | None = None
    chosen_ff_res: dict[str, Any] | None = None
    if env_ff:
        env_res = _probe_binary_with_dylib_heal(env_ff, 'ffmpeg')
        if env_res is not None:
            chosen_ff = env_ff
            chosen_ff_res = env_res

    if chosen_ff is None:
        first_healthy: tuple[str, dict[str, Any]] | None = None
        seen_cands: set[str] = set()
        cand_list: list[str] = []
        for d in _candidate_dirs():
            cand = d / ff_name
            try:
                is_file = cand.is_file()
            except OSError:
                continue
            if is_file:
                c_str = str(cand)
                if c_str not in seen_cands:
                    seen_cands.add(c_str)
                    cand_list.append(c_str)
        which_ff = shutil.which('ffmpeg')
        if which_ff and which_ff not in seen_cands:
            seen_cands.add(which_ff)
            cand_list.append(which_ff)

        for c_str in cand_list:
            c_res = _probe_binary_with_dylib_heal(c_str, 'ffmpeg')
            if c_res is None:
                continue
            if first_healthy is None:
                first_healthy = (c_str, c_res)
            if _has_libass_filter(c_str, env=_probe_env_for_result(None, c_res)):
                chosen_ff = c_str
                chosen_ff_res = c_res
                break

        if chosen_ff is None and first_healthy is not None:
            chosen_ff, chosen_ff_res = first_healthy

    if chosen_ff is None:
        chosen_ff = env_ff or 'ffmpeg'

    chosen_fp: str | None = None
    chosen_fp_res: dict[str, Any] | None = None
    if env_fp:
        fp_res = _probe_binary_with_dylib_heal(env_fp, 'ffprobe')
        if fp_res is not None:
            chosen_fp = env_fp
            chosen_fp_res = fp_res

    # Prefer sibling ffprobe next to chosen_ff for version consistency
    if chosen_fp is None:
        try:
            sib = Path(chosen_ff).parent / fp_name
            if sib.is_file():
                sib_res = _probe_binary_with_dylib_heal(str(sib), 'ffprobe')
                if sib_res is not None:
                    chosen_fp = str(sib)
                    chosen_fp_res = sib_res
        except OSError:
            pass

    if chosen_fp is None:
        for d in _candidate_dirs():
            cand = d / fp_name
            try:
                is_file = cand.is_file()
            except OSError:
                continue
            if is_file:
                c_res = _probe_binary_with_dylib_heal(str(cand), 'ffprobe')
                if c_res is not None:
                    chosen_fp = str(cand)
                    chosen_fp_res = c_res
                    break

    if chosen_fp is None:
        which_fp = shutil.which('ffprobe')
        if which_fp:
            w_res = _probe_binary_with_dylib_heal(which_fp, 'ffprobe')
            if w_res is not None:
                chosen_fp = which_fp
                chosen_fp_res = w_res

    if chosen_fp is None:
        chosen_fp = env_fp or 'ffprobe'

    dylib_dirs = _dedup_ordered([
        *((chosen_ff_res or {}).get('dylib_fallback_dirs') or []),
        *((chosen_fp_res or {}).get('dylib_fallback_dirs') or []),
    ])
    dylib_env_var = (chosen_ff_res or {}).get('dylib_env_var') or (chosen_fp_res or {}).get('dylib_env_var')
    if (chosen_ff_res or {}).get('dylib_env_var') == 'DYLD_LIBRARY_PATH' or (chosen_fp_res or {}).get('dylib_env_var') == 'DYLD_LIBRARY_PATH':
        dylib_env_var = 'DYLD_LIBRARY_PATH'
    healed_by_dylib = bool(
        (chosen_ff_res or {}).get('healed_by_dylib_fallback')
        or (chosen_fp_res or {}).get('healed_by_dylib_fallback')
    )

    path_prepend: str | None = None
    try:
        ff_path = Path(chosen_ff)
        if ff_path.is_file():
            path_prepend = str(ff_path.parent)
    except OSError:
        path_prepend = None

    # Self-heal process PATH & dylib fallback env so downstream bare invocations (including legacy fixtures)
    # automatically use healthy ffmpeg/ffprobe without manual DYLD_* setup.
    new_path_env = path_env
    if not env_ff and path_prepend:
        try:
            resolved_dir = str(Path(path_prepend).resolve())
            parts = [p for p in path_env.split(os.pathsep) if p]
            if not parts or str(Path(parts[0]).resolve()) != resolved_dir:
                new_path_env = os.pathsep.join([path_prepend, *parts]) if parts else path_prepend
                os.environ['PATH'] = new_path_env
        except OSError:
            pass

    if healed_by_dylib and dylib_env_var and dylib_dirs:
        merged_env = _merge_env_paths(os.environ, dylib_env_var, dylib_dirs)
        os.environ[dylib_env_var] = merged_env[dylib_env_var]
        with _CACHE_LOCK:
            for d in dylib_dirs:
                _SELF_HEALED_DYLIB_ENTRIES.add((dylib_env_var, d))

    pair = (chosen_ff, chosen_fp)
    info = {
        'ffmpeg': chosen_ff,
        'ffprobe': chosen_fp,
        'path_prepend': path_prepend,
        'dylib_fallback_dirs': list(dylib_dirs),
        'dylib_env_var': dylib_env_var,
        'healed_by_dylib_fallback': healed_by_dylib,
    }
    post_key = (
        env_ff,
        env_fp,
        os.environ.get('PATH', ''),
        dylib_override,
        os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', ''),
        os.environ.get('DYLD_LIBRARY_PATH', ''),
        sys.executable,
    )
    with _CACHE_LOCK:
        _BIN_CACHE[cache_key] = pair
        _INFO_CACHE[cache_key] = dict(info)
        _BIN_CACHE[post_key] = pair
        _INFO_CACHE[post_key] = dict(info)
    return {**info, 'dylib_fallback_dirs': list(dylib_dirs)}


def _discover_pair() -> tuple[str, str]:
    info = _discover_resolution()
    return (info['ffmpeg'], info['ffprobe'])


def ffmpeg_resolution_info() -> dict[str, Any]:
    """Return resolved ffmpeg/ffprobe metadata including macOS Homebrew dylib fallback directories."""
    return _discover_resolution()


def ffmpeg_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    bin_path: str | Path | None = None,
) -> dict[str, str]:
    """Build a subprocess environment injecting resolved PATH and macOS Cellar dylib fallbacks when needed."""
    env = dict(os.environ if base_env is None else base_env)
    if bin_path is not None:
        bp_str = str(bin_path)
        bp = Path(bp_str)
        if not bp.is_file():
            return env
        expected = 'ffprobe' if 'ffprobe' in bp.name.lower() else 'ffmpeg'
        probe_res = _probe_binary_with_dylib_heal(bp_str, expected)
        if probe_res and probe_res.get('dylib_env_var') and probe_res.get('dylib_fallback_dirs'):
            return _merge_env_paths(env, str(probe_res['dylib_env_var']), list(probe_res['dylib_fallback_dirs']))
        return env

    info = _discover_resolution()
    path_prepend = info.get('path_prepend')
    if path_prepend:
        parts = [p for p in env.get('PATH', '').split(os.pathsep) if p]
        try:
            target_resolved = str(Path(path_prepend).resolve())
            already_first = bool(parts) and str(Path(parts[0]).resolve()) == target_resolved
        except OSError:
            already_first = bool(parts) and parts[0] == path_prepend
        if not already_first:
            env['PATH'] = os.pathsep.join([path_prepend, *parts]) if parts else path_prepend

    dylib_var = info.get('dylib_env_var')
    dylib_dirs = info.get('dylib_fallback_dirs') or []
    if dylib_var and dylib_dirs:
        env = _merge_env_paths(env, str(dylib_var), list(dylib_dirs))
    return env


def ffmpeg_bin() -> str:
    """Return the cached path to a verified healthy ffmpeg binary."""
    return _discover_pair()[0]


def ffprobe_bin() -> str:
    """Return the cached path to a verified healthy ffprobe binary."""
    return _discover_pair()[1]


def filter_complex_script_flag() -> str:
    """Return '-/filter_complex' on FFmpeg 9+ (where -filter_complex_script was removed), else '-filter_complex_script'."""
    exe = ffmpeg_bin()
    with _CACHE_LOCK:
        cached = _FILTER_FLAG_CACHE.get(exe)
        if cached is not None:
            return cached
    flag = '-filter_complex_script'
    run_env = ffmpeg_subprocess_env(bin_path=exe)
    try:
        first = subprocess.check_output(
            [exe, '-version'], text=True, stderr=subprocess.DEVNULL, timeout=10, env=run_env,
        ).splitlines()[0]
        m = re.search(r'ffmpeg version\s+n?(\d+)\.', first)
        if m and int(m.group(1)) >= 9:
            flag = '-/filter_complex'
        else:
            help_out = subprocess.check_output(
                [exe, '-hide_banner', '-h'], text=True, stderr=subprocess.STDOUT, timeout=10, env=run_env,
            )
            if '-filter_complex_script' not in help_out and '/filter_complex' in help_out:
                flag = '-/filter_complex'
    except (subprocess.SubprocessError, OSError, IndexError):
        pass
    with _CACHE_LOCK:
        _FILTER_FLAG_CACHE[exe] = flag
    return flag


def available_encoders() -> set[str]:
    """Return cached set of encoder names supported by the resolved healthy ffmpeg binary."""
    exe = ffmpeg_bin()
    with _CACHE_LOCK:
        cached = _ENCODERS_CACHE.get(exe)
        if cached is not None:
            return set(cached)
    found: set[str] = set()
    run_env = ffmpeg_subprocess_env(bin_path=exe)
    try:
        out = subprocess.check_output(
            [exe, '-hide_banner', '-encoders'], text=True, stderr=subprocess.DEVNULL, timeout=15, env=run_env,
        )
        for line in out.splitlines():
            m = re.match(r'^\s*[VASF\.D]{6}\s+([A-Za-z0-9_]+)\s+', line)
            if m:
                found.add(m.group(1))
    except (subprocess.SubprocessError, OSError):
        pass
    with _CACHE_LOCK:
        _ENCODERS_CACHE[exe] = found
    return set(found)


def has_encoder(name: str) -> bool:
    """Check cached availability of an FFmpeg encoder (e.g. 'aac_at', 'prores_videotoolbox')."""
    return str(name) in available_encoders()


def run_ffmpeg(
    args: list[Any] | tuple[Any, ...],
    *,
    timeout: float = 600,
    check: bool = True,
    capture_output: bool = False,
    raw: bool = False,
    **kw: Any,
) -> subprocess.CompletedProcess:
    """Run healthy ffmpeg with mandatory timeout enforcement."""
    exe = ffmpeg_bin()
    prefix = [exe] if raw else [exe, '-nostdin', '-v', 'error', '-xerror']
    run_kw = dict(kw)
    run_kw['env'] = ffmpeg_subprocess_env(run_kw.pop('env', None), bin_path=exe)
    return subprocess.run(
        [*prefix, *map(str, args)],
        check=check,
        timeout=timeout,
        capture_output=capture_output,
        **run_kw,
    )


def run_ffprobe(
    args: list[Any] | tuple[Any, ...],
    *,
    timeout: float = 60,
    check: bool = True,
    capture_output: bool = True,
    **kw: Any,
) -> subprocess.CompletedProcess:
    """Run healthy ffprobe with mandatory timeout enforcement."""
    exe = ffprobe_bin()
    run_kw = dict(kw)
    run_kw['env'] = ffmpeg_subprocess_env(run_kw.pop('env', None), bin_path=exe)
    return subprocess.run(
        [exe, *map(str, args)],
        check=check,
        timeout=timeout,
        capture_output=capture_output,
        **run_kw,
    )


def probe_media(path: Path | str, *, timeout: float = 60) -> dict:
    """Probe media streams & container format with a hard timeout."""
    proc = run_ffprobe(
        ['-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
        timeout=timeout,
        check=True,
        capture_output=True,
    )
    return json.loads(proc.stdout)


def _unique_tmp_path(dest: Path, suffix: str = '') -> Path:
    pid = os.getpid()
    tid = threading.get_ident()
    tok = secrets.token_hex(4)
    return dest.parent / f'.{dest.name}.tmp.{pid}.{tid}.{tok}{suffix}'


@contextmanager
def atomic_temp_path(dest: Path | str, *, suffix: str = ''):
    """Yield a unique pid.tid temp path in dest.parent, guaranteeing cleanup on failure."""
    dest_p = Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_tmp_path(dest_p, suffix=suffix)
    try:
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_bytes(path: Path | str, data: bytes) -> Path:
    """Atomically write bytes via pid.tid temp file + fsync + os.replace."""
    dest = Path(path)
    with atomic_temp_path(dest) as tmp:
        with tmp.open('wb') as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, dest)
    return dest


def atomic_write_text(path: Path | str, text: str, *, encoding: str = 'utf-8') -> Path:
    return atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: Path | str, data: Any, *, indent: int = 2) -> Path:
    payload = json.dumps(data, ensure_ascii=False, indent=indent) + '\n'
    return atomic_write_text(path, payload, encoding='utf-8')


# Proactively heal PATH on first import so bare `ffmpeg`/`ffprobe` subprocesses bypass broken system installs.
try:
    _discover_pair()
except Exception:
    pass
