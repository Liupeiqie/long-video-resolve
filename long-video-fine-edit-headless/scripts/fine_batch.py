"""Bounded multi-language process concurrency and course-level rollup."""
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from stat import S_ISREG
import json
import os
import subprocess
import sys
import time

from fine_runtime import (DEFAULT_RUN_DIRECTORY, RunLockBusy, bound_file, default_resource_root,
                          obs, require, run_directory, run_lock)
from delivery_plan import segment_receipt
from performance_report import interval_union


PATH_OPTIONS = ('config', 'adapter_registry', 'sentence_review', 'subtitle_selection', 'profile', 'subtitle_style', 'reviews', 'probe_cache', 'outro_dir')
WORKER_OPTIONS = ('scene_workers', 'probe_workers')
FORWARDED_OPTIONS = (*PATH_OPTIONS, *WORKER_OPTIONS, 'stop_after')
REPORT_FORMAT = 'rc19-headless-batch-v1'


def declared_paths(value, field):
    if isinstance(value, dict):
        path = value.get('path')
        if isinstance(path, str) and path and '\x00' not in path and 'sha256' in value:
            yield field, path
        for key, child in value.items():
            yield from declared_paths(child, f'{field}.{key}')
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from declared_paths(child, f'{field}[{index}]')


def handoff_paths(handoff, label):
    """Read declared file paths without hashing or probing media in the dispatcher."""
    data = obs.load(obs.io_path(handoff))
    yield from declared_paths(data, label)
    shared = data.get('shared_plan') if isinstance(data, dict) else None
    path = shared.get('path') if isinstance(shared, dict) else None
    if not isinstance(path, str) or not path:
        return
    shared_path = obs.io_path(path).resolve()
    yield f'{label}.shared_plan return-tasks.json', shared_path.parent / 'return-tasks.json'
    plan = obs.load(shared_path)
    yield from declared_paths(plan, f'{label}.shared_plan')
    segments = plan.get('segments') if isinstance(plan, dict) else None
    if isinstance(segments, list):
        for index, row in enumerate(segments):
            if not isinstance(row, dict):
                continue
            field = f'{label}.shared_plan.segments[{index}]'
            video = row.get('video')
            if isinstance(video, str) and video and '\x00' not in video:
                yield f'{field}.video', video
            ordinal = row.get('ordinal')
            if type(ordinal) is int:
                receipt = segment_receipt(shared_path.parent / 'verified-exports', f'{ordinal:02d}', shared_path)
                yield f'{field} verified export', receipt
                yield from declared_paths(obs.load(receipt), f'{field} verified export')


def check_report_path(report, inputs, protected_dirs, optional_paths=(), *, requested=None):
    try:
        report_stat = report.stat()
    except FileNotFoundError:
        report_stat = None
    for name, directory in protected_dirs:
        directory = obs.io_path(directory).absolute()
        require(not (requested and requested.is_relative_to(directory))
                and not report.is_relative_to(directory.resolve()),
                f'--report conflicts with {name}: {report}')

    def check(name, path, *, optional=False):
        path = obs.io_path(path).absolute()
        require(report != path, f'--report conflicts with {name}: {report}')
        try:
            resolved = path.resolve()
            require(report != resolved, f'--report conflicts with {name}: {report}')
            if report_stat and report_stat.st_nlink > 1 and os.path.samestat(report_stat, resolved.stat()):
                raise ValueError(f'--report conflicts with {name}: {report}')
        except (FileNotFoundError, NotADirectoryError):
            return
        except PermissionError:
            if not optional:
                raise

    for name, path in inputs:
        check(name, path)
    for name, path, used in optional_paths:
        path = obs.io_path(path).absolute()
        require(report != path, f'--report conflicts with {name}: {report}')
        if used:
            check(name, path, optional=True)


@contextmanager
def locked_report(report, manifest):
    report.parent.mkdir(parents=True, exist_ok=True)
    lock = report.with_name(report.name + '.lock')
    owner = {'report_format': REPORT_FORMAT, 'manifest': str(manifest)}

    def current_file():
        try:
            info = report.lstat()
        except FileNotFoundError:
            return None
        require(S_ISREG(info.st_mode) and info.st_nlink == 1,
                f'--report must be a regular, unlinked output file: {report}')
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    try:
        with run_lock(lock):
            expected = current_file()
            if expected is not None:
                saved = obs.load(report)
                require(isinstance(saved, dict) and saved.get('report_format') == REPORT_FORMAT
                        and isinstance(saved.get('manifest'), str) and Path(saved['manifest']) == manifest
                        and saved.get('status') in ('running', 'finished', 'failed')
                        and type(saved.get('jobs')) is int and isinstance(saved.get('runs'), list),
                        f'--report already exists and belongs to another batch or format. '
                        f'Choose a new report path: {report}')

            def write(value):
                nonlocal expected
                require(current_file() == expected, f'--report changed during this batch: {report}')
                payload = {**owner, **value}
                try:
                    obs.atomic(report, payload, exclusive=expected is None)
                except FileExistsError as exc:
                    raise ValueError(f'--report appeared during batch startup: {report}') from exc
                expected = current_file()
                require(expected is not None, f'--report was removed during this batch: {report}')
                return payload

            yield write
    except RunLockBusy as exc:
        raise ValueError(f'--report is already in use by another batch: {report}') from exc


def batch(manifest, jobs, report, *, ctc_slots=1, render_slots=1, resource_root=None):
    report = obs.io_path(report).absolute()
    require(not report.is_symlink(), f'--report must not be a symbolic link: {report}')
    resolved_report = report.resolve()
    manifest = obs.io_path(manifest).resolve()
    inputs = [('--manifest', manifest)]
    check_report_path(resolved_report, inputs, [])
    config = json.loads(manifest.read_text(encoding='utf-8-sig'))
    entries = config.get('runs') if isinstance(config, dict) else None
    require(isinstance(entries, list) and entries and jobs > 0, 'At least one run and positive jobs required')
    require(ctc_slots>0 and render_slots>0,'Resource slot limits must be positive')
    resource_root = Path(resource_root or default_resource_root()).resolve()
    started=time.time()
    rows = []
    valid = []
    protected_dirs = []
    optional_paths = []
    for ordinal, entry in enumerate(entries, 1):
        field = 'runs'
        try:
            require(isinstance(entry, dict), 'Expected a run object')
            for field in ('handoff', 'run'):
                if field == 'handoff' or field in entry:
                    value = entry.get(field)
                    require(isinstance(value, str) and value.strip() and '\x00' not in value,
                            'Expected a nonempty string without NUL')
            field = 'handoff'
            handoff = Path(entry['handoff']).resolve()
            prefix = f'entry {ordinal}'
            if 'run' not in entry:
                protected_dirs.append((f'{prefix} default run directory',handoff.parent/DEFAULT_RUN_DIRECTORY))
            field = 'run'
            run_path = Path(entry['run']) if 'run' in entry else run_directory(handoff)
            run = run_path.resolve()
            protected_dirs.append((f'{prefix} run directory', run_path))
            inputs.extend((f'{prefix} {name}', path) for name, path in (
                ('--handoff', handoff),
                ('source-reference.json', handoff.parent / 'source-reference.json'),
                ('render-hold.json', handoff.parent / 'render-hold.json')))
            inputs.extend(declared_paths(obs.load(obs.io_path(handoff.parent / 'source-reference.json')),
                                         f'runs[{ordinal}].source-reference.json'))
            field = 'handoff'
            inputs.extend(handoff_paths(handoff, f'runs[{ordinal}].handoff'))
            field = 'run'
            require(run != handoff.parent, 'Use an independent headless run directory')
            for field in PATH_OPTIONS:
                if field not in entry:
                    continue
                value = entry[field]
                require(isinstance(value, str) and value.strip() and '\x00' not in value,
                        'Expected a nonempty string without NUL')
                option = f'{prefix} --{field.replace("_", "-")}'
                path = obs.io_path(value)
                if field in ('reviews', 'probe_cache'):
                    protected_dirs.append((option, path))
                elif field == 'adapter_registry':
                    optional_paths.append((option, path,
                                           entry.get('stop_after') != 'check' and not entry.get('subtitle_selection')))
                else:
                    inputs.append((option, path))
                    if field == 'subtitle_selection':
                        selection = obs.load(path)
                        srt_path = selection.get('srt_path') if isinstance(selection, dict) else None
                        if isinstance(srt_path, str) and srt_path and '\x00' not in srt_path:
                            inputs.append((f'{option}.srt_path', srt_path))
            if 'config' not in entry and 'adapter_registry' not in entry:
                optional_paths.append((f'{prefix} default adapter registry',
                                       Path.home() / '.config' / 'resolve-fine' / 'alignment-adapters.json',
                                       entry.get('stop_after') != 'check' and not entry.get('subtitle_selection')))
            for field in WORKER_OPTIONS:
                if field in entry:
                    require(type(entry[field]) is int and entry[field] > 0, 'Expected a positive integer')
            field = 'stop_after'
            if field in entry:
                value = entry[field]
                require(isinstance(value, str) and value.strip() and '\x00' not in value,
                        'Expected a nonempty string without NUL')
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            rows.append({'entry': ordinal, 'field': field, 'status': 'failed',
                         'error': str(exc), 'exit_code': None})
        else:
            valid.append((ordinal, entry, handoff, run))
    check_report_path(resolved_report, inputs, protected_dirs, optional_paths, requested=report)
    run_counts = Counter(run for _, _, _, run in valid)

    def launch(ordinal,entry,handoff,run):
        actual=time.time()
        dispatch_id = obs.ident()
        run_path = obs.io_path(run)
        log = run_path / 'batch-logs' / f'{dispatch_id}.log'
        argv=[sys.executable,'-X','utf8',str(Path(__file__).with_name('fine_headless.py')),'--handoff',str(handoff),
              '--run',str(run),'--queue-seconds',str(max(0,actual-started)),
              '--dispatch-id',dispatch_id,
              '--resource-root',str(resource_root),'--ctc-slots',str(ctc_slots),'--render-slots',str(render_slots)]
        for key in FORWARDED_OPTIONS:
            if key in entry:
                argv.extend(['--'+key.replace('_','-'),str(entry[key])])
        row = {'entry': ordinal, 'run': str(run), 'handoff': str(handoff), 'dispatch_id': dispatch_id, 'status': 'failed',
               'exit_code': None, 'start_epoch': actual, 'queue_seconds': max(0, actual - started),
               'log': str(log), 'report': str(run / 'observability' / 'performance.html')}
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open('xb') as handle:
                proc = subprocess.run(argv, stdout=handle, stderr=subprocess.STDOUT)
            row['exit_code'] = proc.returncode
            state = obs.load(run_path / 'state.json')
            invocations = state.get('invocations') if isinstance(state, dict) else None
            invocation = next((item for item in reversed(invocations if isinstance(invocations, list) else [])
                               if isinstance(item, dict) and item.get('dispatch_id') == dispatch_id
                               and item.get('end_epoch')), {})
            if invocation.get('trace_id'):
                row['invocation_id'] = invocation['trace_id']
            if proc.returncode:
                row['error'] = invocation.get('error') or f'Fine edit exited with code {proc.returncode}. See the dispatch log.'
            elif not invocation.get('status') or invocation['status'] in {'running', 'interrupted'}:
                row['error'] = 'Fine edit exited without a completed invocation record for this dispatch.'
            else:
                if invocation['status'] == 'pre-render-ready':
                    record = state['stages']['pre_render_index']['result']['index']
                    index = obs.load(bound_file(record))
                    require(index['handoff_id'] == state['binding']['handoff_id']
                            and index['delivery_owner'] == 'manual',
                            'Batch result lacks the current manual handoff')
                    row['review_index'] = record['path']
                row['status'] = invocation['status']
                for field in ('pending', 'error'):
                    if field in invocation:
                        row[field] = invocation[field]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row['error'] = str(exc)
        row['end_epoch'] = time.time()
        return row
    with locked_report(resolved_report, manifest) as write_report:
        write_report({'status': 'running', 'runs': rows, 'jobs': jobs})
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            work = []
            for ordinal, entry, handoff, run in valid:
                if run_counts[run] > 1:
                    rows.append({'entry': ordinal, 'field': 'run', 'run': str(run), 'handoff': str(handoff),
                                 'status': 'failed', 'error': 'Duplicate run directory', 'exit_code': None})
                else:
                    work.append(pool.submit(launch, ordinal, entry, handoff, run))
            for future in as_completed(work):
                rows.append(future.result())
                write_report({'status': 'running', 'runs': rows, 'jobs': jobs})
        status = 'failed' if any(row['status'] == 'failed' for row in rows) else 'finished'
        return write_report({
            'status': status, 'jobs': jobs, 'ctc_slots': ctc_slots, 'render_slots': render_slots,
            'runs': sorted(rows, key=lambda row: row['entry']), 'wall_seconds': time.time() - started,
            'active_union_seconds': interval_union([
                (r['start_epoch'], r['end_epoch']) for r in rows if 'start_epoch' in r]),
        })


if __name__=='__main__':
    sys.stdout.reconfigure(encoding='utf-8',errors='backslashreplace')
    p=ArgumentParser(description=__doc__)
    p.add_argument('--manifest',type=Path,required=True)
    p.add_argument('--jobs',type=int,default=2)
    p.add_argument('--ctc-slots',type=int,default=1)
    p.add_argument('--render-slots',type=int,default=1)
    p.add_argument('--resource-root',type=Path)
    p.add_argument('--report',type=Path,required=True)
    a=p.parse_args()
    try:
        result = batch(a.manifest, a.jobs, a.report, ctc_slots=a.ctc_slots, render_slots=a.render_slots,
                       resource_root=a.resource_root)
    except (ValueError, OSError) as exc:
        p.exit(2, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(1 if result['status'] == 'failed' else 0)
