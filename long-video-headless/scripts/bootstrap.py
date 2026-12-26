#!/usr/bin/env python3
"""Unified one-command environment bootstrapper integrating install.py, setup_env.py, and environment_check.py."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import venv

import setup_env as se


def _atomic_write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write('\n')
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)

DEFAULT_FFMPEG_CANDIDATE_DIRS = (
    Path('/opt/homebrew/opt/ffmpeg-full/bin'),
    Path('/usr/local/opt/ffmpeg-full/bin'),
)
_LIBASS_FILTER_RE = re.compile(r'^\s*[T\.][S\.][C\.]?\s+(?:ass|subtitles)\b', flags=re.M)


def _probe_ffmpeg_pair(ff: Path, fp: Path | None, *, reported_dir: Path | None = None) -> dict | None:
    if not ff.is_file():
        return None
    if fp is None or not fp.is_file():
        probe_name = 'ffprobe.exe' if os.name == 'nt' else 'ffprobe'
        fp_cands: list[Path] = [ff.parent / probe_name]
        try:
            fp_cands.append(ff.resolve().parent / probe_name)
        except OSError:
            pass
        try:
            from ffmpeg_env import ffprobe_bin
            env_fp = ffprobe_bin()
            if env_fp:
                fp_cands.append(Path(env_fp).expanduser())
        except Exception:
            pass
        which_fp = shutil.which('ffprobe')
        if which_fp:
            fp_cands.append(Path(which_fp))
        fp = next((c for c in fp_cands if c.is_file()), None)
        if fp is None:
            return None
    probe_env = None
    dylib_dirs: list[str] = []
    dylib_var: str | None = None
    healed = False
    try:
        import ffmpeg_env
        if callable(getattr(ffmpeg_env, 'ffmpeg_subprocess_env', None)):
            probe_env = ffmpeg_env.ffmpeg_subprocess_env(bin_path=ff)
            if callable(getattr(ffmpeg_env, 'ffmpeg_resolution_info', None)):
                rinfo = ffmpeg_env.ffmpeg_resolution_info()
                if rinfo.get('ffmpeg') == str(ff):
                    dylib_dirs = list(rinfo.get('dylib_fallback_dirs') or [])
                    dylib_var = rinfo.get('dylib_env_var')
                    healed = bool(rinfo.get('healed_by_dylib_fallback'))
    except Exception:
        probe_env = None
    try:
        v = subprocess.run([str(ff), '-version'], capture_output=True, text=True, timeout=15, env=probe_env)
        if v.returncode != 0:
            # Try dylib-healed probe via ffmpeg_env.probe_ffmpeg_candidate if available
            try:
                import ffmpeg_env
                probe_fn = getattr(ffmpeg_env, 'probe_ffmpeg_candidate', None)
                if callable(probe_fn):
                    cand_info = probe_fn(ff, fp, check_libass=True)
                    if cand_info is not None:
                        dir_out = reported_dir if reported_dir is not None else ff.parent
                        return {
                            **cand_info,
                            'dir': str(dir_out),
                            'ffmpeg': str(ff),
                            'ffprobe': str(fp),
                        }
            except Exception:
                pass
            return None
        enc = subprocess.run([str(ff), '-hide_banner', '-encoders'], capture_output=True, text=True, timeout=15, env=probe_env)
        flt = subprocess.run([str(ff), '-hide_banner', '-filters'], capture_output=True, text=True, timeout=15, env=probe_env)
        if enc.returncode != 0 or flt.returncode != 0:
            return None
        flt_out = flt.stdout or ''
        has_libass = bool(_LIBASS_FILTER_RE.search(flt_out)) or ' ass ' in flt_out or ' subtitles ' in flt_out
        has_x264 = 'libx264' in (enc.stdout or '')
        dir_out = reported_dir if reported_dir is not None else ff.parent
        return {
            'dir': str(dir_out),
            'ffmpeg': str(ff),
            'ffprobe': str(fp),
            'version': (v.stdout or '').splitlines()[0] if v.stdout else None,
            'has_libass': has_libass,
            'has_libx264': has_x264,
            'dylib_fallback_dirs': dylib_dirs,
            'dylib_env_var': dylib_var,
            'healed_by_dylib_fallback': healed,
        }
    except Exception:
        return None


def _probe_ffmpeg_dir(candidate_dir: Path) -> dict | None:
    ff = candidate_dir / ('ffmpeg.exe' if os.name == 'nt' else 'ffmpeg')
    fp = candidate_dir / ('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
    if not (ff.is_file() and fp.is_file()):
        return None
    return _probe_ffmpeg_pair(ff, fp, reported_dir=candidate_dir)


def detect_preferred_ffmpeg_bin(explicit_dir: Path | None = None) -> dict | None:
    """Prefer explicit --ffmpeg-bin, then ffmpeg_env / ffmpeg-full with libass, then current PATH (symlink-safe)."""
    probes: list[tuple[Path, Path | None, Path | None, bool]] = []
    seen_ff: set[str] = set()

    def _add_dir(d: Path, *, is_explicit: bool = False) -> None:
        ff_name = 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg'
        fp_name = 'ffprobe.exe' if os.name == 'nt' else 'ffprobe'
        ff_p = d / ff_name
        key = str(ff_p)
        if key not in seen_ff and ff_p.is_file():
            seen_ff.add(key)
            fp_p = d / fp_name
            probes.append((ff_p, fp_p if fp_p.is_file() else None, d, is_explicit))

    if explicit_dir is not None:
        exp = Path(explicit_dir).expanduser()
        _add_dir(exp, is_explicit=True)
        try:
            _add_dir(exp.resolve(), is_explicit=True)
        except OSError:
            pass
    try:
        from ffmpeg_env import ffmpeg_bin, ffprobe_bin
        env_ff = ffmpeg_bin()
        if env_ff:
            ep = Path(env_ff).expanduser()
            if ep.is_file():
                key = str(ep)
                if key not in seen_ff:
                    seen_ff.add(key)
                    env_fp = ffprobe_bin()
                    fp_p = Path(env_fp).expanduser() if env_fp else None
                    probes.append((ep, fp_p if (fp_p and fp_p.is_file()) else None, ep.parent, False))
    except Exception:
        pass
    for d in DEFAULT_FFMPEG_CANDIDATE_DIRS:
        if d.is_dir():
            _add_dir(d)
    path_ff = shutil.which('ffmpeg')
    if path_ff:
        raw_p = Path(path_ff)
        _add_dir(raw_p.parent)
        try:
            _add_dir(raw_p.resolve().parent)
        except OSError:
            pass
    if not (os.environ.get('LV_FFMPEG_BIN') or '').strip():
        _add_dir(Path(sys.prefix) / ('Scripts' if os.name == 'nt' else 'bin'))
        _add_dir(Path(sys.executable).parent)

    fallback = None
    for ff_p, fp_p, rep_dir, is_explicit in probes:
        info = _probe_ffmpeg_pair(ff_p, fp_p, reported_dir=rep_dir)
        if info is None:
            continue
        if is_explicit:
            return info
        if info['has_libass'] and info['has_libx264']:
            return info
        if fallback is None:
            fallback = info
    return fallback


@contextmanager
def _with_ffmpeg_env(ff_info_or_dir):
    ff_info = {'dir': ff_info_or_dir} if isinstance(ff_info_or_dir, (str, Path)) else (ff_info_or_dir or {})
    ff_dir = str(ff_info['dir']) if ff_info.get('dir') else None
    dylib_dirs = [str(d) for d in (ff_info.get('dylib_fallback_dirs') or []) if str(d).strip()]
    dylib_var = ff_info.get('dylib_env_var') or 'DYLD_FALLBACK_LIBRARY_PATH'
    old_path = os.environ.get('PATH')
    old_dylib = os.environ.get(dylib_var)
    if ff_dir:
        os.environ['PATH'] = f'{ff_dir}{os.pathsep}{old_path}' if old_path else ff_dir
    if dylib_dirs:
        existing_parts = [p for p in (old_dylib or '').split(os.pathsep) if p]
        merged = [*existing_parts]
        for d in dylib_dirs:
            if d not in merged:
                merged.append(d)
        os.environ[dylib_var] = os.pathsep.join(merged)
    try:
        yield
    finally:
        if old_path is None:
            os.environ.pop('PATH', None)
        else:
            os.environ['PATH'] = old_path
        if dylib_dirs:
            if old_dylib is None:
                os.environ.pop(dylib_var, None)
            else:
                os.environ[dylib_var] = old_dylib


@contextmanager
def _with_ffmpeg_path(ffmpeg_dir: str | None):
    with _with_ffmpeg_env({'dir': ffmpeg_dir} if ffmpeg_dir else None):
        yield


def install_models_from_offline_dir(offline_dir: Path, target_mroot: Path) -> dict:
    """Verify SHA256 of offline ONNX models and copy cleanly into target_mroot with zero network access."""
    src_root = Path(offline_dir).expanduser().resolve(strict=True)
    dst_root = Path(target_mroot).expanduser().resolve()
    dst_root.mkdir(parents=True, exist_ok=True)

    # 1. Omni CTC
    omni_src = src_root / 'omni-ctc' if (src_root / 'omni-ctc').is_dir() else src_root
    omni_dst = dst_root / 'omni-ctc'
    omni_dst.mkdir(parents=True, exist_ok=True)
    for fname, expected_sha in se.OMNI_SPEC['files'].items():
        sp = omni_src / fname
        if not sp.is_file():
            raise FileNotFoundError(f'Offline omni-ctc file missing: {sp}')
        actual = se.file_sha256(sp)
        if actual != expected_sha:
            raise ValueError(f'Offline omni-ctc SHA256 mismatch for {fname}: expected {expected_sha}, got {actual}')
        dp = omni_dst / fname
        if not (dp.is_file() and se.file_sha256(dp) == expected_sha):
            shutil.copy2(sp, dp)

    # 2. CAM++ (canonical setup_env.py directory contract: <models_root>/campplus/<filename>)
    cam_fname = se.CAMPPLUS_SPEC['filename']
    cam_src = None
    for cand in (
        src_root / 'campplus' / cam_fname,
        src_root / 'campplus-zh-en' / cam_fname,
        src_root / cam_fname,
    ):
        if cand.is_file():
            cam_src = cand
            break
    if cam_src is None:
        raise FileNotFoundError(f'Offline CAM++ model missing under {src_root}: {cam_fname}')
    cam_actual = se.file_sha256(cam_src)
    if cam_actual != se.CAMPPLUS_SPEC['sha256']:
        raise ValueError(f'Offline CAM++ SHA256 mismatch: expected {se.CAMPPLUS_SPEC["sha256"]}, got {cam_actual}')
    cam_dst = dst_root / 'campplus' / cam_fname
    cam_dst.parent.mkdir(parents=True, exist_ok=True)
    if not (cam_dst.is_file() and se.file_sha256(cam_dst) == se.CAMPPLUS_SPEC['sha256']):
        shutil.copy2(cam_src, cam_dst)

    return {
        'mode': 'offline_copy',
        'source': str(src_root),
        'target': str(dst_root),
        'omni_ctc_verified': True,
        'campplus_verified': True,
        'campplus_path': str(cam_dst),
    }


def _default_bootstrap_report_path(report_path: Path | None = None) -> Path:
    if report_path is not None:
        return Path(report_path).expanduser().resolve()
    env_p = (os.environ.get('LV_BOOTSTRAP_REPORT_PATH') or '').strip()
    if env_p:
        return Path(env_p).expanduser().resolve()
    return (Path.home() / '.long-video-headless' / 'last-bootstrap-check.json').resolve()


def run_bootstrap_check(
    *,
    models_root: Path | None = None,
    ffmpeg_bin: Path | None = None,
    workdir: Path | None = None,
    verify_sha: bool = True,
    check_package: bool = True,
    smoke_ffmpeg: bool = True,
    require_libass: bool = True,
    report_path: Path | None = None,
    write_report: bool = False,
) -> dict:
    mroot = Path(models_root).expanduser().resolve() if models_root else (se.DEFAULT_SHARE_DIR / 'models')
    ff_info = detect_preferred_ffmpeg_bin(ffmpeg_bin)
    ff_dir = ff_info['dir'] if ff_info else None
    dylib_dirs = list((ff_info or {}).get('dylib_fallback_dirs') or [])
    dylib_var = (ff_info or {}).get('dylib_env_var')
    with _with_ffmpeg_env(ff_info):
        report = se.run_check(
            mroot,
            verify_sha=verify_sha,
            check_package=check_package,
            workdir=workdir,
            smoke_ffmpeg=smoke_ffmpeg,
        )
    missing = list(report.get('missing') or [])
    if ff_info is None:
        if 'ffmpeg' not in missing:
            missing.append('ffmpeg')
    else:
        if require_libass and not ff_info.get('has_libass'):
            if 'ffmpeg:libass' not in missing:
                missing.append('ffmpeg:libass')
        if not ff_info.get('has_libx264'):
            if 'ffmpeg:libx264' not in missing:
                missing.append('ffmpeg:libx264')
    report['missing'] = missing
    ready = bool(report.get('ready')) and len(missing) == 0
    report['ready'] = ready
    rec_env: dict[str, str] = {}
    if ff_dir:
        rec_env['PATH'] = f'{ff_dir}{os.pathsep}...'
    if dylib_dirs:
        rec_env[dylib_var or 'DYLD_FALLBACK_LIBRARY_PATH'] = os.pathsep.join(dylib_dirs)
    out = {
        'schema': 'headless-bootstrap-check-v1',
        'python': sys.executable,
        'sys_prefix': sys.prefix,
        'recommended_ffmpeg_bin': ff_dir,
        'dylib_fallback_dirs': dylib_dirs,
        'dylib_env_var': dylib_var,
        'recommended_ffmpeg_env': rec_env,
        'ffmpeg_probe': ff_info,
        'ready': ready,
        'missing': missing,
        'doctor': report,
    }
    if write_report or report_path is not None:
        dest = _default_bootstrap_report_path(report_path)
        out['report_path'] = str(dest)
        _atomic_write_json(dest, out)
    return out


def run_bootstrap_init(
    *,
    venv_dir: Path | None = None,
    wheelhouse: Path | None = None,
    models_dir: Path | None = None,
    target_models_root: Path | None = None,
    ffmpeg_bin: Path | None = None,
    workdir: Path | None = None,
    skip_pip: bool = False,
    report_path: Path | None = None,
) -> dict:
    skill_root = Path(__file__).resolve().parent.parent
    interpreter = Path(sys.executable)
    pip_report = {'skipped': True}

    if venv_dir is not None:
        env = Path(venv_dir).expanduser().resolve()
        if not (env / 'pyvenv.cfg').is_file():
            venv.EnvBuilder(with_pip=True).create(env)
        interpreter = env / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        if not skip_pip:
            lock_req = skill_root / 'requirements.lock.txt'
            req_file = lock_req if lock_req.is_file() else (skill_root / 'requirements.txt')
            cmd = [str(interpreter), '-m', 'pip', 'install', '-r', str(req_file)]
            if wheelhouse is not None:
                cmd += ['--no-index', '--find-links', str(Path(wheelhouse).resolve(strict=True))]
            subprocess.run(cmd, check=True)
            pip_report = {'skipped': False, 'requirements': str(req_file), 'wheelhouse': str(wheelhouse) if wheelhouse else None}

    mroot = Path(target_models_root).expanduser().resolve() if target_models_root else (se.DEFAULT_SHARE_DIR / 'models')
    if models_dir is not None:
        models_report = install_models_from_offline_dir(models_dir, mroot)
    else:
        models_report = se.run_install(mroot)

    if venv_dir is not None:
        # Always execute final check inside the target venv interpreter (even if it symlinks to the same base binary
        # as host sys.executable, so sys.prefix / site-packages of the target venv are actually inspected — F-007).
        check_cmd = [str(interpreter), str(Path(__file__).resolve()), 'check', '--full', '--models-dir', str(mroot)]
        if ffmpeg_bin is not None:
            check_cmd += ['--ffmpeg-bin', str(Path(ffmpeg_bin).expanduser().resolve())]
        if workdir is not None:
            check_cmd += ['--workdir', str(Path(workdir).expanduser().resolve())]
        if report_path is not None:
            check_cmd += ['--report-path', str(Path(report_path).expanduser().resolve())]
        proc = subprocess.run(check_cmd, capture_output=True, text=True)
        try:
            check_res = json.loads(proc.stdout)
        except Exception as exc:
            raise RuntimeError(
                f'Target venv bootstrap check failed to produce JSON (rc={proc.returncode}): {proc.stderr[-800:]}'
            ) from exc
    else:
        check_res = run_bootstrap_check(
            models_root=mroot,
            ffmpeg_bin=ffmpeg_bin,
            workdir=workdir,
            verify_sha=True,
            check_package=True,
            smoke_ffmpeg=True,
            report_path=report_path,
        )
    return {
        'schema': 'headless-bootstrap-init-v1',
        'interpreter': str(interpreter),
        'pip': pip_report,
        'models': models_report,
        'check': check_res,
        'ready': bool(check_res['ready']),
    }


def _compact_bootstrap_check(res: dict) -> dict:
    ffp = res.get('ffmpeg_probe') or {}
    result = {
        'schema': res.get('schema'),
        'ready': res.get('ready'),
        'missing': res.get('missing') or [],
        'python': res.get('python'),
        'sys_prefix': res.get('sys_prefix'),
        'recommended_ffmpeg_bin': res.get('recommended_ffmpeg_bin'),
        'dylib_fallback_dirs': res.get('dylib_fallback_dirs') or [],
        'ffmpeg_ok': bool(ffp),
        'has_libass': bool(ffp.get('has_libass')),
        'has_libx264': bool(ffp.get('has_libx264')),
        'report_path': res.get('report_path'),
    }
    # Keep the diagnosis and complete local paths in the full report.
    def oversized():
        return len(json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()) >= 600
    if oversized():
        result['missing'] = [('audio_backend:unavailable' if x.startswith('audio_backend:') else x)
                             for x in result['missing']]
    for key in ('sys_prefix', 'python', 'dylib_fallback_dirs', 'recommended_ffmpeg_bin'):
        if oversized():
            result[key] = [] if key=='dylib_fallback_dirs' else None
    return result


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    ck = sub.add_parser('check', help='Run unified environment & package preflight check')
    ck.add_argument('--models-dir', type=Path, default=None)
    ck.add_argument('--ffmpeg-bin', type=Path, default=None)
    ck.add_argument('--workdir', type=Path, default=None)
    ck.add_argument('--no-verify-sha', action='store_true')
    ck.add_argument('--report-path', type=Path, default=None)
    ck.add_argument('--full', action='store_true', help='Print full JSON report to stdout instead of compact summary')
    ck.add_argument('--compact', action='store_true', help='Compatibility alias for default compact stdout')

    ini = sub.add_parser('init', help='One-command venv, offline/online models, and preflight setup')
    ini.add_argument('--venv', type=Path, default=None)
    ini.add_argument('--wheelhouse', type=Path, default=None)
    ini.add_argument('--models-dir', type=Path, default=None, help='Offline verified models directory')
    ini.add_argument('--target-models-root', type=Path, default=None)
    ini.add_argument('--ffmpeg-bin', type=Path, default=None)
    ini.add_argument('--workdir', type=Path, default=None)
    ini.add_argument('--skip-pip', action='store_true')
    ini.add_argument('--report-path', type=Path, default=None)
    ini.add_argument('--full', action='store_true', help='Print full JSON report to stdout instead of compact summary')
    ini.add_argument('--compact', action='store_true', help='Compatibility alias for default compact stdout')

    args = p.parse_args(argv)
    is_full = bool(getattr(args, 'full', False)) and not bool(getattr(args, 'compact', False))
    if args.cmd == 'check':
        res = run_bootstrap_check(
            models_root=args.models_dir,
            ffmpeg_bin=args.ffmpeg_bin,
            workdir=args.workdir,
            verify_sha=not args.no_verify_sha,
            report_path=args.report_path,
            write_report=True,
        )
        if is_full:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(json.dumps(_compact_bootstrap_check(res), ensure_ascii=False, separators=(',', ':')))
        return 0 if res['ready'] else 1
    if args.cmd == 'init':
        res = run_bootstrap_init(
            venv_dir=args.venv,
            wheelhouse=args.wheelhouse,
            models_dir=args.models_dir,
            target_models_root=args.target_models_root,
            ffmpeg_bin=args.ffmpeg_bin,
            workdir=args.workdir,
            skip_pip=args.skip_pip,
            report_path=args.report_path,
        )
        if is_full:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            chk = res.get('check') or {}
            compact = {
                'schema': res.get('schema'),
                'interpreter': res.get('interpreter'),
                'ready': res.get('ready'),
                'missing': chk.get('missing') or [],
                'report_path': chk.get('report_path'),
            }
            print(json.dumps(compact, ensure_ascii=False, separators=(',', ':')))
        return 0 if res['ready'] else 1
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
