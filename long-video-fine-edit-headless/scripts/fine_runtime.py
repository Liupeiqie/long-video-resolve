"""Pinned RC19 rules and local runner primitives."""
from contextlib import contextmanager
from functools import cached_property
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
from threading import Lock
from tempfile import gettempdir
import sys
import time
import traceback

PACKAGE = Path(__file__).resolve().parents[1]
DEFAULT_RUN_DIRECTORY = 'headless-rc19'
RESOURCE_WAIT_SECONDS = 3600
for name in ('long-video-resolve', 'long-video-resolve-fine-edit'):
    sys.path.insert(0, str(PACKAGE / 'vendor' / name / 'scripts'))
import observability as obs
from course_plan import load, require
from course_runner import run_lock, RunLockBusy
from resolve_revision import fingerprint
from delivery_plan import record, bound_file, adopt


class Pending(Exception):
    def __init__(self, path, reason, items=None, kind='needs-agent', *, template=None):
        super().__init__(reason)
        self.path = Path(path)
        self.items = items or [{'id': self.path.stem, 'reason': reason}]
        self.kind = kind
        self.template = template



def canonical_path(path):
    value=str(Path(path).resolve(strict=True))
    if value.startswith('\\\\?\\UNC\\'):
        value='\\\\'+value[8:]
    elif value.startswith('\\\\?\\'):
        value=value[4:]
    return Path(value)


def run_directory(handoff, binding=None):
    """Resume a matching legacy run or allocate a content-bound sibling."""
    handoff = canonical_path(handoff)
    legacy = handoff.parent / DEFAULT_RUN_DIRECTORY
    if binding is None:
        value = load(handoff)
        binding = {'handoff_id': value['handoff_id'], 'handoff': str(handoff),
                   'handoff_sha256': obs.sha(handoff)}
    state_path = obs.io_path(legacy / 'state.json')
    if not state_path.is_file() or load(state_path).get('binding') == binding:
        return legacy
    return handoff.parent / f"{DEFAULT_RUN_DIRECTORY}-{binding['handoff_sha256'][:20]}"

def wait_for_lock(path):
    return run_lock(path, wait=True)


def default_resource_root():
    """Use the same local queue for single runs and batches under this user."""
    return Path(gettempdir()) / 'resolve-fine-headless-resources'


_MEDIA_BINARY_CACHE = {}
_DYLIB_PROBE_CACHE = {}
_SELF_HEALED_DYLIB_ENTRIES = set()


def _dedup_ordered(items):
    out = []
    seen = set()
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _merge_env_paths(env, var_name, dirs):
    merged_env = dict(env)
    existing = [p for p in str(merged_env.get(var_name, '')).split(os.pathsep) if p.strip()]
    merged = _dedup_ordered([*dirs, *existing])
    if merged:
        merged_env[var_name] = os.pathsep.join(merged)
    return merged_env


def _strip_self_healed_dylibs(env):
    cleaned = dict(env)
    if not _SELF_HEALED_DYLIB_ENTRIES:
        return cleaned
    for var_name in ('DYLD_FALLBACK_LIBRARY_PATH', 'DYLD_LIBRARY_PATH'):
        raw = cleaned.get(var_name, '')
        if not raw:
            continue
        kept = [p for p in raw.split(os.pathsep) if p and (var_name, p) not in _SELF_HEALED_DYLIB_ENTRIES]
        if kept:
            cleaned[var_name] = os.pathsep.join(kept)
        else:
            cleaned.pop(var_name, None)
    return cleaned


def _parse_version_tuple(name):
    tokens = re.findall(r'\d+|[A-Za-z]+', name)
    return tuple((1, int(tok)) if tok.isdigit() else (0, tok.lower()) for tok in tokens)


def _cellar_roots_for_binary(candidate):
    roots = []
    seen = set()

    def _add_root(p):
        try:
            if p.is_dir():
                rkey = str(p.resolve())
                if rkey not in seen:
                    seen.add(rkey)
                    roots.append(p)
        except OSError:
            pass

    skip = {Path('/'), Path('/tmp'), Path('/var'), Path('/private'), Path('/private/tmp')}
    cpath = Path(candidate)
    paths = [cpath]
    try:
        paths.append(cpath.resolve())
    except OSError:
        pass
    for raw_p in paths:
        for anc in raw_p.parents:
            if anc in skip or len(anc.parts) <= 2:
                continue
            _add_root(anc / 'Cellar')
    for known in (Path('/opt/homebrew/Cellar'), Path('/usr/local/Cellar')):
        _add_root(known)
    return roots


def _missing_dylib_refs(candidate, stderr_text):
    refs = []
    seen = set()

    def _add(pkg, dylib):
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
    if not refs and sys.platform == 'darwin' and Path(candidate).is_file():
        try:
            proc = subprocess.run(['otool', '-L', str(candidate)], capture_output=True, text=True, timeout=5, check=False)
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.splitlines()[1:]:
                    m = re.match(r'^\s+([^\s]+/opt/([^/]+)/lib/([^/\s]+\.dylib))\s+\(', line)
                    if m and not Path(m.group(1)).exists():
                        _add(m.group(2), m.group(3))
        except (OSError, subprocess.SubprocessError):
            pass
    return refs


def _find_dylib_dirs(refs, cellar_roots, extra_dirs):
    found = []
    for extra in extra_dirs:
        ep = Path(extra)
        if not refs or any((ep / dylib).exists() for _, dylib in refs):
            found.append(extra)
    for pkg, dylib in refs:
        matches = []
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


def _probe_binary_healthy(candidate):
    key = str(candidate)
    clean_env = _strip_self_healed_dylibs(os.environ)
    kw = {'env': clean_env} if clean_env != dict(os.environ) else {}
    stderr_text = ''
    try:
        out = subprocess.check_output(
            [key, '-version'],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=15,
            **kw,
        )
        _DYLIB_PROBE_CACHE[key] = {'dylib_fallback_dirs': [], 'dylib_env_var': None, 'healed_by_dylib_fallback': False}
        return out.decode('utf-8', errors='replace')
    except subprocess.CalledProcessError as exc:
        raw_err = exc.stderr
        stderr_text = raw_err.decode('utf-8', errors='replace') if isinstance(raw_err, (bytes, bytearray)) else str(raw_err or '')
    except (OSError, subprocess.SubprocessError):
        return None

    if sys.platform != 'darwin':
        return None
    extra_dirs = [p.strip() for p in os.environ.get('LV_FFMPEG_DYLIB_DIRS', '').split(os.pathsep) if p.strip() and Path(p.strip()).is_dir()]
    if 'dyld' not in stderr_text and 'Library not loaded' not in stderr_text and not extra_dirs:
        return None

    cellar_roots = _cellar_roots_for_binary(candidate)
    found_dirs = []
    tried_without_new = False
    for _ in range(4):
        refs = _missing_dylib_refs(candidate, stderr_text)
        new_dirs = _find_dylib_dirs(refs, cellar_roots, extra_dirs)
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
            out = subprocess.check_output(
                [key, '-version'],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=15,
                env=fb_env,
            )
            _DYLIB_PROBE_CACHE[key] = {
                'dylib_fallback_dirs': list(found_dirs),
                'dylib_env_var': 'DYLD_FALLBACK_LIBRARY_PATH',
                'healed_by_dylib_fallback': True,
            }
            return out.decode('utf-8', errors='replace')
        except subprocess.CalledProcessError as exc2:
            raw_err2 = exc2.stderr
            stderr_text = raw_err2.decode('utf-8', errors='replace') if isinstance(raw_err2, (bytes, bytearray)) else str(raw_err2 or stderr_text)
        except (OSError, subprocess.SubprocessError):
            return None

    if found_dirs:
        lib_env = _merge_env_paths(clean_env, 'DYLD_LIBRARY_PATH', found_dirs)
        try:
            out = subprocess.check_output(
                [key, '-version'],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=15,
                env=lib_env,
            )
            _DYLIB_PROBE_CACHE[key] = {
                'dylib_fallback_dirs': list(found_dirs),
                'dylib_env_var': 'DYLD_LIBRARY_PATH',
                'healed_by_dylib_fallback': True,
            }
            return out.decode('utf-8', errors='replace')
        except (OSError, subprocess.SubprocessError):
            return None
    return None


_LIBASS_PROBE_CACHE = {}


def _probe_ffmpeg_has_libass(candidate, version_text=''):
    key = str(candidate)
    if key in _LIBASS_PROBE_CACHE:
        return _LIBASS_PROBE_CACHE[key]
    if '--enable-libass' in (version_text or ''):
        _LIBASS_PROBE_CACHE[key] = True
        return True
    dylib_info = _DYLIB_PROBE_CACHE.get(key) or {}
    kw = {}
    if dylib_info.get('dylib_env_var') and dylib_info.get('dylib_fallback_dirs'):
        kw['env'] = _merge_env_paths(
            _strip_self_healed_dylibs(os.environ),
            dylib_info['dylib_env_var'],
            dylib_info['dylib_fallback_dirs'],
        )
    try:
        out = subprocess.check_output(
            [key, '-hide_banner', '-filters'],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            **kw,
        ).decode('utf-8', errors='replace')
        ok = bool(re.search(r'(?m)^\s*[T.S]{1,3}[C.]?\s+(?:ass|subtitles)\s+', out))
    except (OSError, subprocess.SubprocessError):
        ok = False
    _LIBASS_PROBE_CACHE[key] = ok
    return ok


def media_resolution_info(name='ffmpeg'):
    """Resolve media binary and report any macOS Cellar dylib fallback directories used."""
    exe, version = resolve_media_binary(name, with_version=True)
    dinfo = _DYLIB_PROBE_CACHE.get(str(exe)) or {}
    return {
        name: exe,
        'version': version,
        'dylib_fallback_dirs': list(dinfo.get('dylib_fallback_dirs') or []),
        'dylib_env_var': dinfo.get('dylib_env_var'),
        'healed_by_dylib_fallback': bool(dinfo.get('healed_by_dylib_fallback')),
    }


def media_subprocess_env(base_env=None, *, bin_path=None):
    """Build subprocess environment with healed PATH and macOS Cellar dylib fallback directories."""
    env = dict(os.environ if base_env is None else base_env)
    if bin_path is not None:
        bp = Path(bin_path)
        if not bp.is_file():
            return env
        dinfo = _DYLIB_PROBE_CACHE.get(str(bp))
        if dinfo is None:
            try:
                dinfo = _DYLIB_PROBE_CACHE.get(str(bp.resolve()))
            except OSError:
                dinfo = None
        if dinfo is None:
            if _probe_binary_healthy(bp) is not None:
                dinfo = _DYLIB_PROBE_CACHE.get(str(bp))
        if dinfo and dinfo.get('dylib_env_var') and dinfo.get('dylib_fallback_dirs'):
            env = _merge_env_paths(env, dinfo['dylib_env_var'], dinfo['dylib_fallback_dirs'])
        return env
    for tool in ('ffmpeg', 'ffprobe'):
        try:
            exe = resolve_media_binary(tool)
            dinfo = _DYLIB_PROBE_CACHE.get(str(exe)) or {}
            if dinfo.get('dylib_env_var') and dinfo.get('dylib_fallback_dirs'):
                env = _merge_env_paths(env, dinfo['dylib_env_var'], dinfo['dylib_fallback_dirs'])
        except Exception:
            pass
    return env


def resolve_media_binary(name, *, with_version=False):
    """Locate a healthy ffmpeg/ffprobe binary, preferring libass-capable ffmpeg over minimal builds."""
    env_key = f'LV_{name.upper()}_BIN'
    env_override = os.environ.get(env_key, '').strip()
    cache_key = (
        name,
        env_override,
        os.environ.get('PATH', ''),
        os.environ.get('LV_FFMPEG_DYLIB_DIRS', ''),
        os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', ''),
        os.environ.get('DYLD_LIBRARY_PATH', ''),
        sys.executable,
    )
    cached = _MEDIA_BINARY_CACHE.get(cache_key)
    if cached is not None:
        return cached if with_version else cached[0]

    candidates = []
    if env_override:
        candidates.append(Path(env_override))
    if name == 'ffprobe' and not env_override:
        # Pair ffprobe with the healthy libass-capable ffmpeg when available.
        try:
            ff_path = resolve_media_binary('ffmpeg')
            candidates.append(Path(ff_path).parent / name)
        except Exception:
            pass
    if sys.platform == 'darwin':
        candidates.extend([
            Path('/opt/homebrew/opt/ffmpeg-full/bin') / name,
            Path('/usr/local/opt/ffmpeg-full/bin') / name,
        ])
    bin_sub = 'Scripts' if os.name == 'nt' else 'bin'
    candidates.append(Path(sys.prefix) / bin_sub / name)
    candidates.append(Path(sys.executable).parent / name)
    candidates.append(Path(sys.executable).resolve().parent / name)
    for anc in list(Path(__file__).resolve().parents)[:5]:
        vc = anc / '.venv-headless' / bin_sub / name
        if vc.is_file():
            candidates.append(vc)
    found = shutil.which(name)
    if found:
        candidates.append(Path(found))
    if sys.platform == 'darwin':
        candidates.extend([
            Path('/opt/homebrew/bin') / name,
            Path('/usr/local/bin') / name,
        ])

    seen = set()
    first_healthy = None
    chosen = None
    for raw in candidates:
        try:
            resolved = raw.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_file() or str(resolved) in seen:
            continue
        seen.add(str(resolved))
        version = _probe_binary_healthy(resolved)
        if version is None:
            continue
        if env_override and raw == Path(env_override):
            chosen = (resolved, version)
            break
        if first_healthy is None:
            first_healthy = (resolved, version)
        if name != 'ffmpeg' or _probe_ffmpeg_has_libass(resolved, version):
            chosen = (resolved, version)
            break

    if chosen is None:
        chosen = first_healthy
    if chosen is not None:
        resolved, version = chosen
        # Ensure vendored helpers / subprocesses using bare tool names also hit the healthy bin dir & dylibs.
        bin_dir = str(resolved.parent)
        cur_path = os.environ.get('PATH', '')
        if not cur_path.startswith(bin_dir + os.pathsep) and cur_path != bin_dir:
            first_which = shutil.which(name)
            if not first_which or Path(first_which).resolve() != resolved:
                os.environ['PATH'] = bin_dir + (os.pathsep + cur_path if cur_path else '')
        dinfo = _DYLIB_PROBE_CACHE.get(str(resolved)) or {}
        if dinfo.get('healed_by_dylib_fallback') and dinfo.get('dylib_env_var') and dinfo.get('dylib_fallback_dirs'):
            dvar = dinfo['dylib_env_var']
            ddirs = dinfo['dylib_fallback_dirs']
            merged_env = _merge_env_paths(os.environ, dvar, ddirs)
            os.environ[dvar] = merged_env[dvar]
            for d in ddirs:
                _SELF_HEALED_DYLIB_ENTRIES.add((dvar, d))
        result = (str(resolved), version)
        _MEDIA_BINARY_CACHE[cache_key] = result
        post_key = (
            name,
            env_override,
            os.environ.get('PATH', ''),
            os.environ.get('LV_FFMPEG_DYLIB_DIRS', ''),
            os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', ''),
            os.environ.get('DYLD_LIBRARY_PATH', ''),
            sys.executable,
        )
        _MEDIA_BINARY_CACHE[post_key] = result
        return result if with_version else result[0]
    require(False, f'No healthy {name} binary found (checked {env_key}, ffmpeg-full, venv, PATH)')


def media_tool_signature(name):
    from scene_detection import identity
    executable, version = resolve_media_binary(name, with_version=True)
    path = Path(executable).resolve(strict=True)
    return {'path': str(path), 'identity': identity(path), 'version': version}


class Runtime:
    def __init__(self, run, binding, *, workers=2, resource_root=None, ctc_slots=1, render_slots=1):
        self.run = obs.io_path(run)
        self.run.mkdir(parents=True, exist_ok=True)
        self.state_path = self.run / 'state.json'
        self.state = load(self.state_path) if self.state_path.exists() else {
            'schema': 1, 'binding': binding, 'received_at_epoch': time.time(),
            'stages': {}, 'invocations': [], 'requests': []}
        require(self.state['binding'] == binding, 'Run input binding changed; use a new run directory')
        self.workers = workers
        self.state['scene_workers'] = workers
        self.attempt = None
        self._refs = {}
        self._command_metrics_lock = Lock()
        self.resource_root=Path(resource_root).resolve() if resource_root else None
        self.resource_limits={'ctc':ctc_slots,'render':render_slots}
        require(all(n>0 for n in self.resource_limits.values()),'Resource slot limits must be positive')
        self.state['resource_limits']=self.resource_limits if self.resource_root else None

    @cached_property
    def render_environment(self):
        scripts = Path(__file__).resolve().parent
        return {
            'implementation': {name: obs.sha(scripts / name) for name in ('fine_media.py', 'fine_timeline.py')},
            'ffmpeg': media_tool_signature('ffmpeg'),
            'ffprobe': media_tool_signature('ffprobe'),
        }

    @contextmanager
    def resource(self, kind):
        if self.resource_root is None:
            yield
            return
        self.resource_root.mkdir(parents=True,exist_ok=True)
        started=time.monotonic()
        queued_epoch=time.time()
        lease=None
        slot_path = None
        while lease is None:
            for slot in range(self.resource_limits[kind]):
                slot_path = self.resource_root / f'{kind}-{slot}.lock'
                candidate=run_lock(slot_path,wait=False)
                try:
                    candidate.__enter__()
                except RunLockBusy:
                    continue
                lease=candidate
                break
            if lease is None:
                if time.monotonic() - started >= RESOURCE_WAIT_SECONDS:
                    break
                time.sleep(0.2)
        if self.attempt is not None:
            elapsed=time.monotonic()-started
            self.attempt['executor_queue_seconds']+=elapsed
            self.attempt['resource_queue_seconds']=elapsed
            self.attempt['resource_wait_span']=[queued_epoch,time.time()]
            self.attempt['resource_kind']=kind
            self.attempt['resource_slot']=str(slot_path) if lease else None
        if lease is None:
            raise TimeoutError(f'Waited {RESOURCE_WAIT_SECONDS} s for a {kind} resource slot in {self.resource_root}')
        try:
            yield
        finally:
            lease.__exit__(None,None,None)

    def save(self):
        obs.atomic(self.state_path, self.state)

    @contextmanager
    def invocation(self, queue_seconds=0, start_epoch=None, *, active_start_epoch=None, dispatch_id=None,
                   resume=None):
        self.__dict__.pop('render_environment', None)
        # The runner holds the run lock when opening an invocation. Any older
        # running records represent interrupted work with an unknown end time.
        for previous in self.state['invocations']:
            if previous.get('status') == 'running':
                previous['status'] = 'interrupted'
        for row in self.state['stages'].values():
            if row.get('status') == 'running':
                row['status'] = 'interrupted'
            for attempt in row['attempts'][-1:]:
                if attempt.get('status') == 'running':
                    attempt['status'] = 'interrupted'
        invocation_start = start_epoch if start_epoch is not None else time.time()
        metadata_started = time.monotonic()
        metadata = obs.safe(obs.runtime_metadata) or {}
        invocation = {'trace_id': obs.ident(), 'start_epoch': invocation_start,
            'task_id': obs.task_id(self.run), 'runtime_metadata': metadata, 'status': 'running',
            'runtime_signature_seconds': time.monotonic() - metadata_started}
        invocation['active_start_epoch'] = active_start_epoch if active_start_epoch is not None else time.time()
        invocation['queue_seconds'] = queue_seconds
        if dispatch_id is not None:
            invocation['dispatch_id'] = dispatch_id
        self.invocation_id = invocation['trace_id']
        self.active_stage = None
        self.state['invocations'].append(invocation)
        obs.safe(obs.observe_resume, self.run, self.state.get('requests', []), self.invocation_id,
                 started_epoch=active_start_epoch if active_start_epoch is not None else invocation['start_epoch'])
        self.state['requests'] = []
        if self.state.get('human_wait_id'):
            obs.safe(obs.wait_event, self.run, 'end', wait_id=self.state.pop('human_wait_id'))
        self.state.pop('pending', None)
        self.state.pop('error', None)
        self.state['status'] = 'running'
        self.save()
        start = time.monotonic()
        startup_seconds = max(0, time.time() - invocation['start_epoch'])
        self.queue_seconds = queue_seconds
        try:
            yield
        except Pending as exc:
            self.state['status'] = exc.kind
            request = {'stage': self.active_stage, 'reason': str(exc),
                       'outputs_needed_from_agent': [str(exc.path)]}
            folder = self.run / 'request-items'
            filename = self.active_stage + '.json'
            path = folder / self.invocation_id / filename
            items = {'items': exc.items}
            template = exc.template
            if template is None:
                try:
                    from fine_review_templates import build_review_template
                    template = build_review_template(self.active_stage, exc.path, exc.items, state=self.state)
                except Exception:
                    template = None
            if template is not None:
                items['target_review_path'] = str(exc.path)
                items['review_template'] = template
            if exc.kind in ('needs-agent', 'needs-evidence'):
                from fine_review_templates import review_context
                items['target_review_path'] = str(exc.path)
                items['review_context'] = review_context(
                    self.active_stage, exc.kind, str(exc), self.state, template, resume)
            obs.atomic(path, items)
            obs.atomic(folder / filename, items)
            request['frame_locations'] = [{'report': str(path), 'field': 'items', 'coordinates': 'timeline/source as labelled'}]
            if exc.kind == 'needs-agent' or exc.kind == 'needs-evidence':
                request = obs.safe(obs.register_request, self.run, request, self.invocation_id, exc.kind) or request
                self.state['requests'] = [request]
            elif exc.kind == 'waiting-human':
                waiting = obs.safe(obs.wait_event, self.run, 'begin', kind='human')
                if waiting:
                    self.state['human_wait_id'] = waiting['wait_id']
            self.state['pending'] = request
            invocation['pending'] = request
        except BaseException as exc:
            self.state.update(status='failed', error=str(exc))
            invocation['error'] = str(exc)
            failure = invocation.setdefault('failure', {})
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            failure.update(stage=self.active_stage or 'dispatch', script=frame.filename,
                           function=frame.name, line=frame.lineno, reason=str(exc),
                           input_handoff=self.state['binding'].get('handoff'))
            if getattr(exc, 'filename', None):
                failure['input_path'] = str(exc.filename)
            raise
        finally:
            invocation.update(status=self.state['status'], end_epoch=time.time(),
                              preflight_seconds=startup_seconds,
                              machine_wall_seconds=startup_seconds+time.monotonic()-start)
            self.save()
            obs.safe(obs.invocation_finished, self.run, self.state, invocation)

    def stage(self, name, inputs, fn, *, validate=None):
        """Checkpoint only verified output references; never reuse mismatched inputs."""
        self.active_stage = name
        row = self.state['stages'].setdefault(name, {'attempts': []})
        attempt = {'invocation_id': self.invocation_id, 'start_epoch': time.time(),
                   'status': 'running', 'executor_queue_seconds': self.queue_seconds,
                   'subprocess_attempts': []}
        previous=row['attempts'][-1] if row['attempts'] else {}
        if previous.get('status')=='failed':
            attempt['resumed_after_failure']=True
            if previous.get('end_epoch'):
                attempt['retry_wait_seconds']=max(0,attempt['start_epoch']-previous['end_epoch'])
        if previous.get('status') == 'interrupted':
            attempt['resumed_after_interruption'] = True
        self.queue_seconds = 0
        row['attempts'].append(attempt)
        self.attempt = attempt
        started = time.monotonic()
        key = obs.digest(inputs)
        try:
            with obs.clock(attempt, 'cache_check_seconds'):
                cached = row.get('result')
                if cached and row.get('key') == key:
                    try:
                        for ref in cached.get('files', []):
                            bound_file(ref)
                        if validate:
                            validate(cached)
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                        cached = None
                        attempt['cache_miss_reason'] = 'output-verification-failed'
                    if cached is not None:
                        attempt['status'] = 'cache-hit'
                        row['status'] = 'passed'
                        return cached
                else:
                    attempt['cache_miss_reason'] = 'inputs-changed' if cached else 'no-checkpoint'
            row['status'] = 'running'
            self.save()
            result = fn()
            with obs.clock(attempt, 'output_check_seconds'):
                if validate:
                    validate(result)
                for ref in result.get('files', []):
                    bound_file(ref)
            row.update(key=key, result=result, status='passed')
            attempt['status'] = 'passed'
            return result
        except Pending as exc:
            row['status'] = attempt['status'] = exc.kind
            raise
        except BaseException as exc:
            row['status'] = attempt['status'] = 'failed'
            attempt['error'] = str(exc)
            refs = {}
            def collect(value):
                if isinstance(value, dict):
                    if value.get('path') and isinstance(value['path'], str):
                        refs[value['path']] = value.get('sha256')
                    else:
                        for item in value.values():
                            collect(item)
                elif isinstance(value, (tuple, list)):
                    for item in value:
                        collect(item)
            collect(inputs)
            failure = {'stage_inputs': refs, 'input_digest': key}
            commands = [c for c in attempt['subprocess_attempts'] if c.get('error')]
            if commands:
                failure['failed_calls'] = commands
            self.state['invocations'][-1]['failure'] = failure
            raise
        finally:
            attempt.update(seconds=time.monotonic()-started, end_epoch=time.time())
            self.attempt = None
            if attempt['status'] in ('passed', 'cache-hit'):
                self.active_stage = None
            self.save()

    def command(self, argv, *, cwd=None, capture=False, stdout=None, strict_stderr=False, telemetry=None):
        t = time.monotonic()
        epoch = time.time()
        result = None
        error = None
        tool = Path(str(argv[0])).name
        try:
            run_kw = {}
            if tool in ('ffmpeg', 'ffmpeg.exe', 'ffprobe', 'ffprobe.exe'):
                run_kw['env'] = media_subprocess_env(bin_path=str(argv[0]))
            result = subprocess.run([str(x) for x in argv], cwd=cwd, check=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else stdout,
                stderr=subprocess.PIPE if capture else None, **run_kw)
            if strict_stderr and result.stderr:
                raise ValueError(result.stderr.decode('utf-8', errors='replace').strip())
            return result.stdout if capture else result
        except BaseException as exc:
            error = type(exc).__name__
            if isinstance(exc, subprocess.CalledProcessError):
                result = exc
            raise
        finally:
            if self.attempt is not None:
                seconds = time.monotonic()-t
                with self._command_metrics_lock:
                    self.attempt['process_seconds'] = self.attempt.get('process_seconds', 0) + seconds
                    self.attempt['subprocess_attempts'].append({'tool': tool, 'seconds': seconds,
                        'exit_code': result.returncode if result is not None else None,
                        'error': error, 'start_epoch': epoch, 'end_epoch': time.time(), **(telemetry or {})})

    def ref(self, path):
        from scene_detection import identity
        path=Path(path).resolve(strict=True)
        current=identity(path)
        cached=self._refs.get(path)
        if cached and cached.get('identity')==current:
            return cached
        if self.attempt is None:
            ref=record(path)
        else:
            with obs.clock(self.attempt, 'hash_seconds'):
                ref=record(path)
        require(identity(path)==current,'File changed during hashing')
        ref['identity']=current
        self._refs[path]=ref
        return ref

    def snapshot(self, stage, snapshot):
        snapshot = dict(snapshot)
        snapshot['fingerprint'] = fingerprint(snapshot)
        data = (json.dumps(snapshot, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        checksum = sha256(data).hexdigest()
        folder = self.run / 'timeline'
        legacy = folder / f"{stage}-{snapshot['fingerprint']}.json"
        try:
            previous = legacy.read_bytes()
        except FileNotFoundError:
            previous = None
        # Old paths contain only the timeline fingerprint, which omits metadata.
        # A verified prior SHA-256 is needed to restore missing or corrupt bytes.
        legacy_path = legacy.resolve()
        prior_hashes = {
            ref['sha256']
            for row in self.state['stages'].values()
            for ref in row.get('result', {}).get('files', [])
            if ref.get('path') and ref.get('sha256') and obs.io_path(ref['path']) == legacy_path
        }
        if previous == data and prior_hashes <= {checksum}:
            return self.ref(legacy)
        actual = obs.load(legacy) if previous is not None else None
        valid_legacy = (isinstance(actual, dict) and actual.get('fingerprint')
                        == snapshot['fingerprint'] == fingerprint(actual))
        if prior_hashes == {checksum} and not valid_legacy:
            path = legacy
        else:
            # The full content digest protects distinct snapshots of the same edit.
            path = folder / f'{stage}-content-{checksum}.json'
        if not path.exists():
            adopt(path, data)
        elif obs.sha(path) != checksum:
            obs.atomic(path, snapshot)
        ref = self.ref(path)
        require(ref['sha256'] == checksum, 'Timeline file readback differs')
        return ref

    def review(self, path, snapshot, items=None):
        path = Path(path)
        if not path.is_file():
            raise Pending(path, '需要使用本版声画证据填写审查', items)
        value = load(path)
        if value.get('candidate_fingerprint') != snapshot['fingerprint']:
            raise Pending(path, '审查属于旧版时间线，请局部复核', items, 'needs-evidence')
        require(value.get('handoff_id') == self.state['binding']['handoff_id'], '审查交接不符')
        bad = find_template_placeholders(value)
        if bad:
            raise Pending(path, f'审查 JSON 仍含未填模板占位符：{bad[:5]}', items, 'needs-evidence')
        return value

    def review_key(self, path):
        return self.ref(path) if Path(path).is_file() else None


_PLACEHOLDER_RE = re.compile(r'^<[A-Z0-9_|a-z-]+>$')


def find_template_placeholders(value, prefix=''):
    """Return dotted paths of any unfilled template placeholders (e.g. '<FILL_...>', '<keep|adjust>')."""
    hits = []
    if isinstance(value, str):
        s = value.strip()
        if s.startswith('<FILL_') or _PLACEHOLDER_RE.match(s):
            hits.append(f'{prefix or "$"}={s}')
    elif isinstance(value, dict):
        for k, v in value.items():
            sub = f'{prefix}.{k}' if prefix else str(k)
            hits.extend(find_template_placeholders(v, sub))
    elif isinstance(value, list):
        for idx, v in enumerate(value):
            sub = f'{prefix}[{idx}]'
            hits.extend(find_template_placeholders(v, sub))
    return hits
