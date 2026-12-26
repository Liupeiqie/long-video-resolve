#!/usr/bin/env python3
"""Standalone environment setup, ONNX model cache installer, and preflight verifier for long-video-headless.

Zero external repo/skill dependencies: manages its own local ONNX acoustic & speaker-embedding models
(EmreAkgul/omniASR-CTC-300M-v2-ONNX and sherpa-onnx 3dspeaker CAM++ zh-en advanced) plus optional
pluggable multimodal API config (defaults cleanly to host `subscription` backend when no API key is set).
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

DEFAULT_SHARE_DIR = Path.home() / '.local' / 'share' / 'long-video-headless'
DEFAULT_CONFIG_DIR = Path.home() / '.config' / 'long-video-headless'
SKILL_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ENGINES = {
    'python': '>=3.10,<3.14',
    'ffmpeg': '>=7.0,<10.0',
    'ffprobe': '>=7.0,<10.0',
}

OMNI_SPEC = {
    'name': 'omni-ctc',
    'repo': 'EmreAkgul/omniASR-CTC-300M-v2-ONNX',
    'revision': '6c1096d65763f1d268a7ed61fe8874596f0a4eb8',
    'files': {
        'model.onnx': '5456d762fdd2f37de86999cddcd6829cee93ef0729f2cb485c5fc7830b0ebeeb',
        'tokenizer.model': '8aa11a1092142ef472537476ef6e76541123e2f0d789b79f3ebd119008240b1e',
    },
}

CAMPPLUS_SPEC = {
    'name': 'campplus-zh-en',
    'filename': '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx',
    'url': 'https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/'
           '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx',
    'expected_bytes': 28281165,
    'sha256': '53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b',
}

REQUIRED_MODULES = ['numpy', 'PIL', 'onnxruntime', 'sherpa_onnx', 'opentimelineio']
OPTIONAL_MODULES = ['huggingface_hub']


def models_root(override=None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    env_dir = os.environ.get('LV_HEADLESS_MODELS_DIR')
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (DEFAULT_SHARE_DIR / 'models').resolve()


def receipt_path(mroot: Path) -> Path:
    return mroot.parent / 'env-receipt.json'


def provider_config_path() -> Path:
    env_cfg = os.environ.get('LV_HEADLESS_PROVIDER_CONFIG')
    if env_cfg:
        return Path(env_cfg).expanduser().resolve()
    return (DEFAULT_CONFIG_DIR / 'provider.json').resolve()


def heygen_config_path() -> Path:
    env_cfg = os.environ.get('LV_HEADLESS_HEYGEN_CONFIG')
    if env_cfg:
        return Path(env_cfg).expanduser().resolve()
    return (DEFAULT_CONFIG_DIR / 'heygen.json').resolve()


def heygen_key_path() -> Path:
    return heygen_config_path().with_name('heygen.key')


def resolve_heygen_api_key() -> tuple[str | None, str | None]:
    env_val = (os.environ.get('HEYGEN_API_KEY') or '').strip()
    if env_val:
        return env_val, 'env:HEYGEN_API_KEY'
    kp = heygen_key_path()
    if kp.is_file():
        val = kp.read_text(encoding='utf-8').strip()
        if val:
            return val, f'file:{kp}'
    return None, None


def check_heygen_config() -> dict:
    cfg_p = heygen_config_path()
    cfg = {}
    if cfg_p.is_file():
        try:
            cfg = json.loads(cfg_p.read_text(encoding='utf-8'))
        except Exception:
            cfg = {}
    key_val, key_src = resolve_heygen_api_key()
    ego_bin = shutil.which('ego-browser')
    api_ready = bool(key_val)
    browser_ready = bool(ego_bin)
    actions = []
    if not api_ready:
        actions.append(
            '如需通过官方 v3 API 上传底板视频/创建校对及轮询回片：设置环境变量 HEYGEN_API_KEY，'
            '或运行 setup_env.py configure-heygen --account <账号> --workspace <工作区> --api-key-file <只读密钥文件>（不将密钥写入仓库）。'
        )
    if not browser_ready:
        actions.append(
            '如需向已有校对项目导入多语种合并 Excel：需安装并登录 ego-browser（官方网页校对页）。'
        )
    return {
        'config_path': str(cfg_p),
        'config_exists': cfg_p.is_file(),
        'account': cfg.get('account'),
        'workspace': cfg.get('workspace'),
        'api_key_configured': api_ready,
        'api_key_source': key_src,
        'ego_browser_available': browser_ready,
        'ego_browser_path': ego_bin,
        'routes': {
            'v3_api_upload_and_poll': api_ready,
            'official_web_excel_submit': browser_ready,
        },
        'ready': api_ready or browser_ready,
        'recommended_actions': actions,
    }


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _download_url(url: str, dest: Path, expected_bytes: int | None = None, proxy: str | None = None) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + '.part')
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
    opener = urllib.request.build_opener(*handlers)
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'long-video-headless-setup/1.0'})
            with opener.open(req, timeout=120) as resp, tmp.open('wb') as out:
                while True:
                    buf = resp.read(1 << 18)
                    if not buf:
                        break
                    out.write(buf)
            sz = tmp.stat().st_size
            if expected_bytes is not None and sz != expected_bytes:
                raise ValueError(f'Size mismatch for {dest.name}: got {sz}, expected {expected_bytes}')
            os.replace(tmp, dest)
            return file_sha256(dest)
        except Exception as exc:
            last_err = exc
            tmp.unlink(missing_ok=True)
            if attempt < 2:
                time.sleep(2 ** attempt)
    raise RuntimeError(f'Failed downloading {url}: {last_err}')


def locate_omni(mroot: Path) -> dict | None:
    """Locate existing verified omniASR-CTC-300M-v2-ONNX directory (local share dir or HF hub cache)."""
    candidates = [
        mroot / 'omni-ctc',
        Path.home() / '.cache' / 'huggingface' / 'hub' / 'models--EmreAkgul--omniASR-CTC-300M-v2-ONNX' / 'snapshots' / OMNI_SPEC['revision'],
    ]
    hf_root = Path.home() / '.cache' / 'huggingface' / 'hub' / 'models--EmreAkgul--omniASR-CTC-300M-v2-ONNX' / 'snapshots'
    if hf_root.is_dir():
        for sub in sorted(hf_root.iterdir()):
            if sub.is_dir() and sub not in candidates:
                candidates.append(sub)
    for folder in candidates:
        if all((folder / fn).is_file() for fn in OMNI_SPEC['files']):
            return {
                'folder': str(folder.resolve()),
                'model_onnx': str((folder / 'model.onnx').resolve()),
                'tokenizer_model': str((folder / 'tokenizer.model').resolve()),
            }
    return None


def verify_omni(info: dict, *, check_sha: bool = True) -> dict:
    folder = Path(info['folder'])
    files_meta = {}
    for fn, expected in OMNI_SPEC['files'].items():
        p = folder / fn
        if not p.is_file():
            raise FileNotFoundError(f'Missing {p}')
        digest = file_sha256(p) if check_sha else expected
        if check_sha and digest != expected:
            raise ValueError(f'SHA256 mismatch for {p}: got {digest}, expected {expected}')
        files_meta[fn] = {'path': str(p.resolve()), 'bytes': p.stat().st_size, 'sha256': digest}
    return {'status': 'ready', 'folder': str(folder.resolve()), 'revision': OMNI_SPEC['revision'], 'files': files_meta}


def install_omni(mroot: Path, proxy: str | None = None) -> dict:
    found = locate_omni(mroot)
    if found:
        try:
            return verify_omni(found, check_sha=True)
        except Exception:
            pass
    dest_dir = mroot / 'omni-ctc'
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Try huggingface_hub first (supports resumable cache), fall back to direct HTTPS resolve URLs.
    try:
        os.environ.setdefault('HF_HUB_DISABLE_XET', '1')
        os.environ.setdefault('HF_HUB_ETAG_TIMEOUT', '20')
        os.environ.setdefault('HF_HUB_DOWNLOAD_TIMEOUT', '60')
        from huggingface_hub import snapshot_download
        folder = Path(snapshot_download(
            OMNI_SPEC['repo'],
            revision=OMNI_SPEC['revision'],
            allow_patterns=list(OMNI_SPEC['files'].keys()),
            max_workers=2,
        ))
        # Symlink or copy into local share dir for clean self-contained discovery
        for fn in OMNI_SPEC['files']:
            target = dest_dir / fn
            if not target.exists():
                try:
                    target.symlink_to((folder / fn).resolve())
                except OSError:
                    shutil.copy2(folder / fn, target)
        return verify_omni({'folder': str(dest_dir)}, check_sha=True)
    except Exception:
        base_url = f"https://huggingface.co/{OMNI_SPEC['repo']}/resolve/{OMNI_SPEC['revision']}"
        for fn, expected in OMNI_SPEC['files'].items():
            digest = _download_url(f'{base_url}/{fn}', dest_dir / fn, proxy=proxy)
            if digest != expected:
                (dest_dir / fn).unlink(missing_ok=True)
                raise ValueError(f'SHA256 mismatch after download for {fn}: {digest} != {expected}')
        return verify_omni({'folder': str(dest_dir)}, check_sha=True)


def locate_campplus(mroot: Path) -> Path | None:
    p = mroot / 'campplus' / CAMPPLUS_SPEC['filename']
    return p.resolve() if p.is_file() else None


def install_campplus(mroot: Path, proxy: str | None = None) -> dict:
    dest = mroot / 'campplus' / CAMPPLUS_SPEC['filename']
    if dest.is_file() and dest.stat().st_size == CAMPPLUS_SPEC['expected_bytes']:
        digest = file_sha256(dest)
        if CAMPPLUS_SPEC['sha256'] is None or digest == CAMPPLUS_SPEC['sha256']:
            return {
                'status': 'ready', 'path': str(dest.resolve()),
                'bytes': dest.stat().st_size, 'sha256': digest,
            }
    digest = _download_url(CAMPPLUS_SPEC['url'], dest, expected_bytes=CAMPPLUS_SPEC['expected_bytes'], proxy=proxy)
    if CAMPPLUS_SPEC['sha256'] is not None and digest != CAMPPLUS_SPEC['sha256']:
        dest.unlink(missing_ok=True)
        raise ValueError(f'SHA256 mismatch for {dest.name}: {digest} != {CAMPPLUS_SPEC["sha256"]}')
    return {
        'status': 'ready', 'path': str(dest.resolve()),
        'bytes': dest.stat().st_size, 'sha256': digest,
    }


def parse_version_tuple(text: str | None) -> tuple[int, int, int] | None:
    if not text:
        return None
    m = re.search(r'(?:version\s+)?n?(\d+)\.(\d+)(?:\.(\d+))?', str(text))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def version_satisfies(ver: tuple[int, int, int] | None, spec: str) -> bool:
    """Check a (major, minor, patch) tuple against a comma-separated comparator spec like '>=7.0,<10.0'."""
    if ver is None:
        return False
    for part in str(spec).split(','):
        part = part.strip()
        if not part:
            continue
        m = re.match(r'^(>=|<=|==|!=|>|<)\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?$', part)
        if not m:
            raise ValueError(f'Unsupported version comparator: {part!r}')
        op = m.group(1)
        target = (int(m.group(2)), int(m.group(3) or 0), int(m.group(4) or 0))
        ok = (
            (ver >= target) if op == '>=' else
            (ver <= target) if op == '<=' else
            (ver == target) if op == '==' else
            (ver != target) if op == '!=' else
            (ver > target) if op == '>' else
            (ver < target)
        )
        if not ok:
            return False
    return True


def load_package_manifest(skill_root: Path | None = None) -> dict:
    root = Path(skill_root) if skill_root else SKILL_ROOT
    pkg = root / 'PACKAGE.json'
    if not pkg.is_file():
        return {}
    return json.loads(pkg.read_text(encoding='utf-8'))


REQUIRED_FFMPEG_ENCODERS = ('ffv1', 'prores_ks', 'aac')
HEVC_FFMPEG_ENCODERS = ('libx265', 'hevc_videotoolbox', 'hevc_nvenc')


def _ffmpeg_run_env(bin_path: str | None = None) -> dict[str, str] | None:
    try:
        from ffmpeg_env import ffmpeg_subprocess_env
        return ffmpeg_subprocess_env(bin_path=bin_path)
    except Exception:
        return None


def _ffmpeg_dylib_info() -> dict:
    try:
        from ffmpeg_env import ffmpeg_resolution_info
        info = ffmpeg_resolution_info()
        dirs = list(info.get('dylib_fallback_dirs') or [])
        var = info.get('dylib_env_var')
        return {
            'dylib_fallback_dirs': dirs,
            'dylib_env_var': var,
            'healed_by_dylib_fallback': bool(info.get('healed_by_dylib_fallback')),
            'recommended_env': {str(var): os.pathsep.join(dirs)} if (var and dirs) else {},
        }
    except Exception:
        return {
            'dylib_fallback_dirs': [],
            'dylib_env_var': None,
            'healed_by_dylib_fallback': False,
            'recommended_env': {},
        }


def resolve_binary(tool: str) -> str | None:
    """Resolve ffmpeg/ffprobe honoring LV_FFMPEG_BIN / LV_FFPROBE_BIN overrides and healthy binary probing."""
    env_var = {'ffmpeg': 'LV_FFMPEG_BIN', 'ffprobe': 'LV_FFPROBE_BIN'}.get(tool)
    if env_var:
        override = (os.environ.get(env_var) or '').strip()
        if override:
            p = Path(override).expanduser()
            if p.is_file():
                return str(p.resolve())
            found = shutil.which(override)
            if found:
                return found
            return None
    if tool in ('ffmpeg', 'ffprobe'):
        try:
            from ffmpeg_env import ffmpeg_bin, ffprobe_bin
            cand = ffmpeg_bin() if tool == 'ffmpeg' else ffprobe_bin()
            if cand:
                cp = Path(cand).expanduser()
                if cp.is_file():
                    return str(cp.resolve())
                found = shutil.which(cand)
                if found:
                    return found
        except ImportError:
            pass
    return shutil.which(tool)


def probe_ffmpeg_capabilities(ffmpeg_bin: str | None = None) -> dict:
    """Inspect FFmpeg encoders and filters for required codecs (ffv1, prores_ks, aac, HEVC) and libass."""
    exe = ffmpeg_bin or resolve_binary('ffmpeg') or 'ffmpeg'
    run_env = _ffmpeg_run_env(exe)
    dylib_meta = _ffmpeg_dylib_info()
    try:
        enc_out = subprocess.check_output(
            [exe, '-hide_banner', '-encoders'], text=True, stderr=subprocess.PIPE, timeout=10, env=run_env,
        )
        flt_out = subprocess.check_output(
            [exe, '-hide_banner', '-filters'], text=True, stderr=subprocess.PIPE, timeout=10, env=run_env,
        )
    except Exception as exc:
        return {
            'ok': False,
            'binary': exe,
            'error': str(exc),
            'required_encoders': {},
            'hevc_encoders': [],
            'has_libass': False,
            'missing': [f'probe_failed:{exc}'],
            **dylib_meta,
        }
    enc_names = set(re.findall(r'^\s*[VAS\.][F\.][S\.][X\.][B\.][D\.]\s+([A-Za-z0-9_]+)\b', enc_out, flags=re.M))
    flt_names = set(re.findall(r'^\s*[T\.][S\.][C\.]?\s+([A-Za-z0-9_]+)\b', flt_out, flags=re.M))
    req_map = {name: (name in enc_names) for name in REQUIRED_FFMPEG_ENCODERS}
    hevc_avail = [name for name in HEVC_FFMPEG_ENCODERS if name in enc_names]
    has_libass = ('ass' in flt_names) or ('subtitles' in flt_names)
    missing = [f'encoder:{k}' for k, ok in req_map.items() if not ok]
    if not hevc_avail:
        missing.append('encoder:hevc(libx265|hevc_videotoolbox|hevc_nvenc)')
    return {
        'ok': len(missing) == 0,
        'binary': exe,
        'required_encoders': req_map,
        'hevc_encoders': hevc_avail,
        'has_libass': has_libass,
        'missing': missing,
        **dylib_meta,
    }


def resolve_api_key_source(cfg: dict | None = None) -> tuple[str | None, str | None]:
    """Locate an API key from env vars, explicit api_key_file, or ~/.config/long-video-headless/{provider}.key.

    Returns (source_label, key_value). Callers logging diagnostics MUST only log source_label, never key_value.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    provider = str(os.environ.get('LV_HEADLESS_API_PROVIDER') or cfg.get('provider') or '').strip().lower()
    env_candidates: list[str] = []
    if cfg.get('api_key_env'):
        env_candidates.append(str(cfg['api_key_env']))
    if provider == 'gemini' or not provider:
        env_candidates.extend(['GEMINI_API_KEY', 'GOOGLE_API_KEY'])
    if provider in ('openai', 'openai_compatible') or not provider:
        env_candidates.append('OPENAI_API_KEY')
    for env_name in dict.fromkeys(env_candidates):
        val = (os.environ.get(env_name) or '').strip()
        if val:
            return f'env:{env_name}', val

    file_candidates: list[Path] = []
    if cfg.get('api_key_file'):
        file_candidates.append(Path(str(cfg['api_key_file'])).expanduser())
    cfg_dir = provider_config_path().parent
    if provider == 'gemini' or not provider:
        file_candidates.append(cfg_dir / 'gemini.key')
    if provider in ('openai', 'openai_compatible') or not provider:
        file_candidates.append(cfg_dir / 'openai.key')
    for fp in file_candidates:
        try:
            if fp.is_file():
                val = fp.read_text(encoding='utf-8').strip()
                if val:
                    return f'file:{fp.resolve()}', val
        except OSError:
            continue
    return None, None


def resolve_api_key_value(cfg: dict | None = None) -> str | None:
    """Return resolved API key string (or None) without printing or logging it."""
    _, val = resolve_api_key_source(cfg)
    return val


def check_engines(skill_root: Path | None = None, *, binaries: dict | None = None, smoke_ffmpeg: bool = False) -> dict:
    """Enforce Node.js-style engines constraints from PACKAGE.json (fail-fast when out of range)."""
    pkg = load_package_manifest(skill_root)
    engines = dict(DEFAULT_ENGINES)
    if isinstance(pkg.get('engines'), dict):
        engines.update({str(k): str(v) for k, v in pkg['engines'].items()})
    bins = binaries if binaries is not None else check_binaries()
    observed = {
        'python': '.'.join(str(x) for x in sys.version_info[:3]),
        'ffmpeg': bins.get('ffmpeg', {}).get('version'),
        'ffprobe': bins.get('ffprobe', {}).get('version'),
    }
    failures = []
    py_ver = (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
    if 'python' in engines and not version_satisfies(py_ver, engines['python']):
        failures.append(f"python {observed['python']} does not satisfy engines.python ({engines['python']})")
    for tool in ('ffmpeg', 'ffprobe'):
        if tool not in engines:
            continue
        binfo = bins.get(tool) or {}
        if not binfo.get('ok'):
            failures.append(f'{tool} not found on PATH (requires {engines[tool]})')
            continue
        tver = parse_version_tuple(binfo.get('version'))
        if not version_satisfies(tver, engines[tool]):
            failures.append(f"{tool} ({binfo.get('version')}) does not satisfy engines.{tool} ({engines[tool]})")
    smoke = None
    capabilities = None
    ffmpeg_path = (bins.get('ffmpeg') or {}).get('path')
    if smoke_ffmpeg and (bins.get('ffmpeg') or {}).get('ok'):
        capabilities = probe_ffmpeg_capabilities(ffmpeg_path)
        if not capabilities['ok']:
            failures.append('ffmpeg missing required capabilities: ' + ', '.join(capabilities['missing']))
        try:
            from media_engine import filter_complex_script_flag
            flag = filter_complex_script_flag()
            with tempfile.TemporaryDirectory() as tmp:
                sc = Path(tmp) / 'smoke.txt'
                sc.write_text('[0:v]null[v]', encoding='utf-8')
                subprocess.run(
                    [ffmpeg_path or 'ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=16x16:d=0.04:r=25',
                     flag, str(sc), '-map', '[v]', '-frames:v', '1', '-f', 'null', '-'],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15,
                    env=_ffmpeg_run_env(ffmpeg_path or 'ffmpeg'),
                )
            smoke = {'ok': True, 'filter_script_flag': flag}
        except Exception as exc:
            smoke = {'ok': False, 'error': str(exc)}
            failures.append(f'ffmpeg filter-script smoke test failed: {exc}')
    dylib_meta = _ffmpeg_dylib_info()
    return {
        'ok': len(failures) == 0,
        'engines': engines,
        'observed': observed,
        'capabilities': capabilities,
        'smoke': smoke,
        'failures': failures,
        'dylib_fallback_dirs': dylib_meta['dylib_fallback_dirs'],
        'recommended_env': dylib_meta['recommended_env'],
    }


def check_package_integrity(skill_root: Path | None = None) -> dict:
    """Verify every file listed in PACKAGE.json matches its recorded SHA256 (detects version drift or rogue edits)."""
    root = Path(skill_root) if skill_root else SKILL_ROOT
    pkg = load_package_manifest(root)
    files = pkg.get('files') if isinstance(pkg.get('files'), dict) else {}
    if not files:
        return {'ok': False, 'version': pkg.get('version'), 'checked': 0, 'missing': ['PACKAGE.json'], 'modified': []}
    missing = []
    modified = []
    for rel, expected in sorted(files.items()):
        p = root / rel
        if not p.is_file():
            missing.append(rel)
        elif file_sha256(p) != expected:
            modified.append(rel)
    return {
        'ok': not missing and not modified,
        'version': pkg.get('version'),
        'base_commit': pkg.get('base_commit'),
        'checked': len(files),
        'missing': missing,
        'modified': modified,
    }


def update_package_manifest(skill_root: Path | None = None) -> dict:
    """Refresh PACKAGE.json file hashes and ensure engines block is present."""
    root = Path(skill_root) if skill_root else SKILL_ROOT
    pkg_p = root / 'PACKAGE.json'
    pkg = load_package_manifest(root)
    pkg['engines'] = dict(DEFAULT_ENGINES, **(pkg.get('engines') if isinstance(pkg.get('engines'), dict) else {}))
    tracked_top = ['BASELINE.json', 'SKILL.md', 'requirements.lock.txt', 'requirements.txt']
    tracked_dirs = ['assets', 'benchmarks', 'prompts', 'references', 'scripts']
    files = {}
    for name in tracked_top:
        p = root / name
        if p.is_file():
            files[name] = file_sha256(p)
    for dname in tracked_dirs:
        d = root / dname
        if not d.is_dir():
            continue
        for p in sorted(d.rglob('*')):
            if not p.is_file():
                continue
            if '__pycache__' in p.parts or p.suffix == '.pyc' or p.name.startswith('._') or p.name == '.DS_Store':
                continue
            files[p.relative_to(root).as_posix()] = file_sha256(p)
    pkg['files'] = dict(sorted(files.items()))
    pkg_p.write_text(json.dumps(pkg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'package_path': str(pkg_p), 'version': pkg.get('version'), 'engines': pkg['engines'], 'file_count': len(files)}


def probe_workdir(workdir: Path) -> dict:
    wd = Path(workdir).expanduser().resolve()
    if not wd.exists():
        return {'path': str(wd), 'exists': False, 'writable': False, 'hardlink_supported': None}
    writable = False
    hardlink_supported = False
    err = None
    try:
        with tempfile.NamedTemporaryFile(dir=wd, prefix='.lv-probe-', delete=False) as fh:
            a = Path(fh.name)
            fh.write(b'ok')
        writable = True
        b = a.with_name(a.name + '.link')
        try:
            os.link(a, b)
            hardlink_supported = True
        except OSError:
            hardlink_supported = False
        finally:
            b.unlink(missing_ok=True)
            a.unlink(missing_ok=True)
    except Exception as exc:
        err = str(exc)
    return {
        'path': str(wd),
        'exists': True,
        'writable': writable,
        'hardlink_supported': hardlink_supported,
        'exfat_fallback_ready': True,
        'error': err,
    }


def check_binaries() -> dict:
    out = {}
    dylib_meta = _ffmpeg_dylib_info()
    for tool in ('ffmpeg', 'ffprobe'):
        p = resolve_binary(tool)
        ver = None
        if p:
            try:
                ver = subprocess.check_output(
                    [p, '-version'], text=True, timeout=5, env=_ffmpeg_run_env(p),
                ).splitlines()[0]
            except Exception:
                ver = 'unknown'
        out[tool] = {
            'path': p,
            'ok': bool(p),
            'version': ver,
            'dylib_fallback_dirs': list(dylib_meta.get('dylib_fallback_dirs') or []),
            'dylib_env_var': dylib_meta.get('dylib_env_var'),
            'healed_by_dylib_fallback': bool(dylib_meta.get('healed_by_dylib_fallback')),
        }
    return out


def check_modules() -> dict:
    out = {}
    for mod in REQUIRED_MODULES + OPTIONAL_MODULES:
        try:
            m = __import__(mod)
            out[mod] = {'ok': True, 'required': mod in REQUIRED_MODULES, 'version': getattr(m, '__version__', 'installed')}
        except Exception as exc:
            out[mod] = {'ok': False, 'required': mod in REQUIRED_MODULES, 'error': str(exc)}
    return out


def check_provider_config() -> dict:
    cfg_p = provider_config_path()
    cfg = {}
    if cfg_p.is_file():
        try:
            cfg = json.loads(cfg_p.read_text(encoding='utf-8'))
        except Exception:
            cfg = {}
    env_keys = {k: bool(os.environ.get(k)) for k in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY')}
    key_source, _ = resolve_api_key_source(cfg)
    explicit_route = (os.environ.get('LV_AUDIO_ROUTE') or os.environ.get('LV_HEADLESS_BACKEND') or cfg.get('backend') or '').strip()
    if explicit_route:
        active_backend = explicit_route
    elif key_source:
        active_backend = 'api'
    else:
        active_backend = 'subscription'

    host_cap = (os.environ.get('LV_HOST_AUDIO_CAPABILITY') or '').strip().lower()
    standalone_codex = (
        bool(os.environ.get('CODEX_SANDBOX') or os.environ.get('CODEX_THREAD_ID'))
        and not bool(os.environ.get('T3_CODE_SESSION') or os.environ.get('T3_THREAD_ID'))
    )

    ready = True
    blocking_reason = None
    recommended_action = None
    if active_backend == 'api':
        if not key_source:
            ready = False
            blocking_reason = (
                '当前配置为 api 听审后端，但未检测到有效 API Key（未设置 GEMINI_API_KEY/OPENAI_API_KEY 环境变量，'
                '且未找到 ~/.config/long-video-headless/gemini.key 或 openai.key）。'
            )
            recommended_action = (
                '请三选一：① 配置有效 API Key；② 在 T3 Code 中启用跨模型委派（LV_AUDIO_ROUTE=t3-cross-provider）；'
                '③ 切换至支持原生听 WAV 的 Antigravity 并运行 setup_env.py configure-api --backend subscription。'
            )
    elif active_backend == 't3-cross-provider':
        ready = True
    elif active_backend == 'subscription':
        if host_cap == 'text_only' or standalone_codex:
            ready = False
            blocking_reason = (
                '当前宿主不支持直接读取 .wav 原声（text_only / 独立 Codex 环境）且未配置多模态 API Key，'
                '启动后将在真实听审阶段卡死或无法签发 final_pass。'
            )
            recommended_action = (
                '请勿在纯文本宿主里硬跑粗剪：改用 Antigravity 原生听审、在 T3 Code 中通过 delegate_task 委派给支持听音的模型，'
                '或配置正式 Gemini/OpenAI API Key（setup_env.py configure-api --backend api）。'
            )
    else:
        ready = False
        blocking_reason = f'未知听审后端配置：{active_backend!r}（仅支持 api / subscription / t3-cross-provider）'
        recommended_action = '请运行 setup_env.py configure-api 重新配置有效后端。'

    provider = os.environ.get('LV_HEADLESS_API_PROVIDER') or cfg.get('provider') or (
        'gemini' if (env_keys['GEMINI_API_KEY'] or env_keys['GOOGLE_API_KEY'] or (key_source and 'gemini.key' in key_source))
        else 'openai' if (env_keys['OPENAI_API_KEY'] or (key_source and 'openai.key' in key_source))
        else 'host_subscription'
    )
    return {
        'config_path': str(cfg_p),
        'config_exists': cfg_p.is_file(),
        'active_backend': active_backend,
        'provider': provider,
        'model': os.environ.get('LV_HEADLESS_API_MODEL') or cfg.get('model') or ('gemini-3.8-flash' if active_backend == 'api' else 'flash'),
        'api_env_present': env_keys,
        'api_key_source': key_source,
        'host_audio_capability_hint': host_cap or ('standalone_codex_text_only' if standalone_codex else 'unspecified'),
        'proxy': cfg.get('proxy') or os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy'),
        'ready': ready,
        'blocking_reason': blocking_reason,
        'recommended_action': recommended_action,
        'note': 'Supports 3 sanctioned audio routes: api (env or ~/.config/long-video-headless/*.key), subscription (native WAV host), and t3-cross-provider.',
    }


def run_check(mroot: Path, *, verify_sha: bool = False, check_package: bool = True, workdir: Path | None = None, smoke_ffmpeg: bool = False) -> dict:
    bins = check_binaries()
    mods = check_modules()
    engines_res = check_engines(binaries=bins, smoke_ffmpeg=smoke_ffmpeg)
    pkg_res = check_package_integrity() if check_package else None
    wd_res = probe_workdir(workdir) if workdir is not None else None
    omni_loc = locate_omni(mroot)
    omni = None
    if omni_loc:
        try:
            omni = verify_omni(omni_loc, check_sha=verify_sha)
        except Exception as exc:
            omni = {'status': 'error', 'error': str(exc), **omni_loc}
    else:
        omni = {'status': 'missing', 'expected_dir': str(mroot / 'omni-ctc')}

    camp_p = locate_campplus(mroot)
    if camp_p and camp_p.stat().st_size == CAMPPLUS_SPEC['expected_bytes']:
        camp = {
            'status': 'ready',
            'path': str(camp_p),
            'bytes': camp_p.stat().st_size,
            'sha256': file_sha256(camp_p) if verify_sha else None,
        }
    else:
        camp = {'status': 'missing', 'expected_path': str(mroot / 'campplus' / CAMPPLUS_SPEC['filename'])}

    prov = check_provider_config()
    missing = []
    for k, v in bins.items():
        if not v['ok']:
            missing.append(f'binary:{k}')
    if not engines_res['ok']:
        for fmsg in engines_res['failures']:
            missing.append(f'engine:{fmsg}')
    if pkg_res is not None and not pkg_res['ok']:
        missing.append('package:integrity_mismatch')
    if wd_res is not None and not wd_res['writable']:
        missing.append(f'workdir:not_writable:{wd_res["path"]}')
    for k, v in mods.items():
        if v['required'] and not v['ok']:
            missing.append(f'python:{k}')
    if omni.get('status') != 'ready':
        missing.append('model:omni-ctc')
    if camp.get('status') != 'ready':
        missing.append('model:campplus-zh-en')
    if not prov.get('ready'):
        missing.append('audio_backend:' + (prov.get('blocking_reason') or 'unavailable'))

    return {
        'schema': 'long-video-headless-env-v1',
        'checked_at': datetime.now(timezone.utc).isoformat(),
        'python': sys.executable,
        'python_version': sys.version.split()[0],
        'models_root': str(mroot),
        'ready': len(missing) == 0,
        'missing': missing,
        'engines': engines_res,
        'package_integrity': pkg_res,
        'workdir': wd_res,
        'binaries': bins,
        'modules': mods,
        'models': {'omni_ctc': omni, 'campplus': camp},
        'multimodal_provider': prov,
        'heygen': check_heygen_config(),
    }


def run_install(mroot: Path, proxy: str | None = None) -> dict:
    mroot.mkdir(parents=True, exist_ok=True)
    omni = install_omni(mroot, proxy=proxy)
    camp = install_campplus(mroot, proxy=proxy)
    status = run_check(mroot, verify_sha=False)
    status['models'] = {'omni_ctc': omni, 'campplus': camp}
    status['installed_at'] = datetime.now(timezone.utc).isoformat()
    rec_p = receipt_path(mroot)
    rec_p.parent.mkdir(parents=True, exist_ok=True)
    rec_p.write_text(json.dumps(status, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    status['receipt_path'] = str(rec_p)
    return status


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    c = sub.add_parser('check', help='Verify engines, package integrity, binaries, Python deps, local ONNX models, and provider config')
    c.add_argument('--models-dir', default=None)
    c.add_argument('--verify-sha', action='store_true')
    c.add_argument('--skip-package-check', action='store_true')

    doc = sub.add_parser('doctor', help='Full pre-flight doctor: engines pin, FFmpeg smoke test, PACKAGE.json SHA, models, and workdir probe')
    doc.add_argument('--models-dir', default=None)
    doc.add_argument('--workdir', type=Path, default=None)
    doc.add_argument('--verify-sha', action='store_true')

    sub.add_parser('update-manifest', help='Regenerate PACKAGE.json file SHA256 hashes and engines specification')

    ins = sub.add_parser('install', help='Download and SHA256-verify local Omni CTC + CAM++ ONNX models')
    ins.add_argument('--models-dir', default=None)
    ins.add_argument('--proxy', default=None)

    cfg = sub.add_parser('configure-api', help='Write provider.json for pluggable API or subscription backend')
    cfg.add_argument('--backend', choices=['subscription', 'api'], required=True)
    cfg.add_argument('--provider', choices=['host_subscription', 'gemini', 'openai', 'openai_compatible'], default='host_subscription')
    cfg.add_argument('--model', default=None)
    cfg.add_argument('--base-url', default=None)
    cfg.add_argument('--api-key-env', default=None, help='Env var name holding API key (e.g. GEMINI_API_KEY)')
    cfg.add_argument('--proxy', default=None)
    cfg.add_argument('--thinking-budget', type=int, default=None, help='Gemini thinkingConfig.thinkingBudget (default 0 for gemini perception)')
    cfg.add_argument('--thinking-level', default=None, help='Optional Gemini thinkingConfig.thinkingLevel (low/medium/high)')

    hg = sub.add_parser('configure-heygen', help='Save HeyGen workspace metadata and optional private API key under ~/.config/long-video-headless/')
    hg.add_argument('--account', required=True, help='HeyGen account email or identifier')
    hg.add_argument('--workspace', required=True, help='HeyGen workspace name')
    hg.add_argument('--api-key-file', type=Path, default=None, help='Path to a local file containing HEYGEN_API_KEY (copied to 0600 ~/.config/long-video-headless/heygen.key)')
    hg.add_argument('--api-key-stdin', action='store_true', help='Read HEYGEN_API_KEY from stdin (avoids exposing secret in argv)')

    args = p.parse_args()
    if args.cmd == 'check':
        res = run_check(models_root(args.models_dir), verify_sha=args.verify_sha, check_package=not args.skip_package_check)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res['ready']:
            sys.exit(2)
    elif args.cmd == 'doctor':
        res = run_check(
            models_root(args.models_dir),
            verify_sha=args.verify_sha,
            check_package=True,
            workdir=args.workdir,
            smoke_ffmpeg=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res['ready']:
            sys.exit(2)
    elif args.cmd == 'update-manifest':
        res = update_package_manifest()
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == 'install':
        res = run_install(models_root(args.models_dir), proxy=args.proxy)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res['ready']:
            sys.exit(2)
    elif args.cmd == 'configure-api':
        cp = provider_config_path()
        cp.parent.mkdir(parents=True, exist_ok=True)
        tb = args.thinking_budget if args.thinking_budget is not None else (0 if args.provider == 'gemini' else None)
        data = {
            'schema': 'long-video-headless-provider-v1',
            'backend': args.backend,
            'provider': args.provider,
            'model': args.model or ('gemini-3.8-flash' if args.provider == 'gemini' else 'gpt-audio-1.5' if args.provider == 'openai' else 'flash'),
            'base_url': args.base_url,
            'api_key_env': args.api_key_env or ('GEMINI_API_KEY' if args.provider == 'gemini' else 'OPENAI_API_KEY' if args.provider in ('openai', 'openai_compatible') else None),
            'proxy': args.proxy,
            'thinking_budget': tb,
            'thinking_level': args.thinking_level,
            'updated_at': datetime.now(timezone.utc).isoformat(),
        }
        cp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps({'config_path': str(cp), **data}, ensure_ascii=False, indent=2))
    elif args.cmd == 'configure-heygen':
        hcp = heygen_config_path()
        hcp.parent.mkdir(parents=True, exist_ok=True)
        key_saved = False
        secret = None
        if args.api_key_file is not None:
            secret = args.api_key_file.read_text(encoding='utf-8').strip()
        elif args.api_key_stdin:
            secret = sys.stdin.read().strip()
        if secret:
            kp = heygen_key_path()
            fd = os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, (secret + '\n').encode('utf-8'))
            finally:
                os.close(fd)
            key_saved = True
        data = {
            'schema': 'long-video-headless-heygen-v1',
            'account': args.account.strip(),
            'workspace': args.workspace.strip(),
            'updated_at': datetime.now(timezone.utc).isoformat(),
        }
        hcp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps({
            'config_path': str(hcp),
            'key_saved': key_saved,
            **check_heygen_config(),
        }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
