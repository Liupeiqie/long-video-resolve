#!/usr/bin/env python3
"""Pinned, offline font setup for current Resolve templates (macOS & Windows, user scope)."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import tempfile

from fine_font_parser import windows_probe, windows_register_user_font, windows_resolve_app_version
from fine_platform import atomic_publish_no_clobber, file_lock

DEFAULT_MANIFEST = Path(__file__).resolve().parents[1] / 'assets/fonts/manifest.json'
SCHEMA = 'resolve-fine-fonts-v1'
MACOS_SYSTEM_FONT_ROOTS = ('/System/Library/Fonts/',)
WINDOWS_SYSTEM_FONT_ROOTS = ('c:/windows/fonts/',)


def _is_system_font_path(path):
    if not path:
        return False
    text = str(path)
    if text.startswith(MACOS_SYSTEM_FONT_ROOTS):
        return True
    norm = text.replace('\\', '/').lower()
    windir_fonts = (os.environ.get('WINDIR', r'C:\Windows').replace('\\', '/').rstrip('/') + '/fonts/').lower()
    return norm.startswith(WINDOWS_SYSTEM_FONT_ROOTS) or norm.startswith(windir_fonts)


def local_environment(resolve_version=None):
    """Receipt identity for this machine; do not publish a host name or home path."""
    identity='|'.join((platform.node(),platform.system(),platform.machine()))
    app_version=None
    if platform.system()=='Darwin':
        for path in [Path('/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Info.plist'),
                     Path('/Applications/DaVinci Resolve Studio/DaVinci Resolve Studio.app/Contents/Info.plist')]:
            if path.is_file():
                with path.open('rb') as stream:
                    info=plistlib.load(stream)
                app_version=str(info.get('CFBundleVersion') or info.get('CFBundleShortVersionString') or '')
                break
    elif platform.system()=='Windows':
        app_version=windows_resolve_app_version() or (str(resolve_version) if resolve_version else None)
    return {'machine_fingerprint':hashlib.sha256(identity.encode()).hexdigest(),
            'system':platform.system(),'release':platform.release(),'architecture':platform.machine(),
            'resolve_app_version':app_version,'resolve_sdk_version':resolve_version,
            'font_manifest_sha256':sha256(DEFAULT_MANIFEST)}


class FontError(ValueError):
    pass


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def contained(root, relative):
    root = Path(root).resolve()
    value = Path(relative)
    if value.is_absolute() or '..' in value.parts or not value.parts:
        raise FontError(f'Unsafe font bundle path: {relative}')
    result = (root / value).resolve()
    if not result.is_relative_to(root):
        raise FontError(f'Font bundle path escapes root: {relative}')
    return result


def load_manifest(path=None):
    path = Path(path or DEFAULT_MANIFEST).resolve()
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('schema') != SCHEMA:
        raise FontError('Unsupported font manifest schema')
    files = data.get('files', [])
    ids = [entry.get('id') for entry in files]
    if len(ids) != len(set(ids)) or not files:
        raise FontError('Font manifest has no files or duplicate file IDs')
    for entry in files:
        if not re.fullmatch('[0-9a-f]{64}', str(entry.get('sha256', ''))) or entry['id'] != entry['sha256']:
            raise FontError('Font file ID must equal its SHA256')
        candidate = contained(path.parent, entry['path'])
        if candidate.suffix.lower() not in ('.ttf', '.otf', '.ttc', '.otc') or int(entry['size']) <= 0:
            raise FontError('Unsupported font file type or size')
    pairs = []
    for face in data.get('faces', []):
        if face.get('file_id') not in ids or not all(face.get(key) for key in ('family', 'style', 'postscript')):
            raise FontError('Incomplete font face mapping')
        pairs.append((face['family'], face['style']))
        for key, value in face.get('variation_values', {}).items():
            if not str(key).isdigit() or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise FontError('Invalid variable-font axis mapping')
    if not pairs or len(pairs) != len(set(pairs)):
        raise FontError('Font manifest has no faces or duplicate family/style pairs')
    return path, data


def selected_faces(data, locale='all', scope='all', required_pairs=None):
    if scope not in ('all', 'body', 'flying'):
        raise FontError('Unknown font scope')
    locales = {code for face in data['faces'] for code in face['languages']}
    if locale != 'all' and locale not in locales:
        raise FontError(f'Unknown font locale: {locale}')
    pairs = set(tuple(pair) for pair in required_pairs) if required_pairs is not None else None
    if pairs is not None:
        unknown = pairs - {(face['family'], face['style']) for face in data['faces']}
        if unknown:
            raise FontError(f'Unpinned font faces: {sorted(unknown)}')
    chosen = []
    for face in data['faces']:
        if pairs is not None and (face['family'], face['style']) not in pairs:
            continue
        if locale != 'all' and locale not in face['languages']:
            continue
        if scope != 'all':
            if face.get('usages'):
                if not any(use['scope'] == scope and (locale == 'all' or use['locale'] == locale) for use in face['usages']):
                    continue
            elif not any(use.startswith(scope) for use in face['uses']):
                continue
        chosen.append(face)
    if not chosen:
        raise FontError('No font faces selected')
    return chosen


def inspect_bundle(path, data, faces, bundle_dir=None):
    selected = {face['file_id'] for face in faces}
    roots = [path.parent]
    if bundle_dir:
        root = Path(bundle_dir).expanduser().resolve()
        if root not in roots:
            roots.append(root)
    results = []
    for entry in data['files']:
        if entry['id'] not in selected:
            continue
        row = {'file_id': entry['id'], 'bundled': entry['bundled'], 'redistribution': entry['redistribution'], 'path': entry['path']}
        candidates = [contained(root, entry['path']) for root in roots]
        existing = [candidate for candidate in candidates if candidate.exists()]
        if not existing:
            row['status'] = 'missing-bundled' if entry['bundled'] else 'external-file-required'
        else:
            # A corrupt built-in file is an error; an external overlay cannot hide it.
            for candidate in existing:
                if candidate.is_file() and candidate.stat().st_size == entry['size'] and sha256(candidate) == entry['sha256']:
                    continue
                row.update(status='hash-mismatch', actual_path=str(candidate))
                break
            else:
                row.update(status='available', actual_path=str(existing[0]))
        results.append(row)
    issues = []
    for license_entry in data.get('licenses', []):
        candidate = contained(path.parent, license_entry['path'])
        if not candidate.is_file() or sha256(candidate) != license_entry['sha256']:
            issues.append({'license_id': license_entry['id'], 'status': 'missing-or-mismatched-license', 'path': license_entry['path']})
    return results, issues


def native_probe(faces, files=()):
    system = platform.system()
    if system == 'Windows':
        return windows_probe(faces, files)
    if system != 'Darwin':
        raise FontError(f'Installed font verification requires macOS CoreText or Windows font probe (got {system})')
    executable = shutil.which('swift')
    if not executable:
        raise FontError('Missing Swift runtime for AppKit/CoreText font verification')
    request = {'faces': faces, 'files': [str(path) for path in files]}
    with tempfile.TemporaryDirectory(prefix='resolve-fine-font-probe-') as temp:
        request_path = Path(temp) / 'request.json'
        request_path.write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
        result = subprocess.run([executable, str(Path(__file__).with_name('fine_fonts_probe.swift')), str(request_path)], capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise FontError(f'CoreText font probe failed ({result.returncode}): {result.stderr.strip()}')
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise FontError(f'CoreText font probe returned invalid JSON: {error}; stderr={result.stderr.strip()}') from error
    if data.get('schema') != 'resolve-fine-font-probe-v1':
        raise FontError('CoreText font probe returned an unsupported schema')
    return data


def _variations_equal(expected, actual):
    expected, actual = expected or {}, actual or {}
    return set(expected) == set(actual) and all(math.isclose(float(expected[key]), float(actual[key]), abs_tol=0.000001) for key in expected)


def _postscript_system_compatible(expected_ps, actual_ps):
    """Match canonical Windows VF PostScript names (e.g. NotoSansSC-Regular) against Google VF default-master names (NotoSansSC-Thin_Regular)."""
    if expected_ps == actual_ps:
        return True
    if not (expected_ps and actual_ps and '-' in expected_ps and '_' in expected_ps):
        return False
    prefix, suffix = expected_ps.split('-', 1)
    _, instance = suffix.rsplit('_', 1)
    return actual_ps == f'{prefix}-{instance}'


def compare_installed(data, faces, probe):
    files = {entry['id']: entry for entry in data['files']}
    lookup = {(entry['family'], entry['style']): entry['members'] for entry in probe['requirements']}
    hashed = {}
    results = []
    for face in faces:
        members = lookup.get((face['family'], face['style']), [])
        candidates = [member for member in members if member.get('appkit_style') == face['style']]
        exact = []
        system_compatible = []
        candidate_rows = []
        for member in candidates:
            path = member.get('path')
            if path and path not in hashed:
                hashed[path] = sha256(path) if Path(path).is_file() else None
            actual = dict(member, file_sha256=hashed.get(path))
            candidate_rows.append(actual)
            if (member.get('family') == face['family'] and member.get('style') == face['style'] and _variations_equal(face.get('variation_values'), member.get('variation_values'))):
                if member.get('postscript') == face['postscript'] and actual['file_sha256'] == files[face['file_id']]['sha256']:
                    exact.append(actual)
                elif _is_system_font_path(path) and actual['file_sha256'] and _postscript_system_compatible(face['postscript'], member.get('postscript')):
                    system_compatible.append(actual)
        if exact:
            status = 'exact' if len(exact) == len(candidates) else 'ambiguous-installed-versions'
        elif system_compatible:
            status = 'system-compatible' if len(system_compatible) == len(candidates) else 'ambiguous-installed-versions'
        else:
            status = 'different-version-or-face' if candidates else 'missing'
        row = {'family': face['family'], 'style': face['style'], 'postscript': face['postscript'], 'file_id': face['file_id'], 'variation_values': face.get('variation_values', {}), 'status': status, 'candidates': candidate_rows}
        if exact:
            row['actual'] = exact[0]
            row['match_kind'] = 'exact-sha256'
        elif system_compatible:
            row['actual'] = system_compatible[0]
            norm_path = str(system_compatible[0].get('path', '')).replace('\\', '/').lower()
            row['match_kind'] = 'windows-system-face' if norm_path.startswith(WINDOWS_SYSTEM_FONT_ROOTS) else 'macos-system-face'
        results.append(row)
    return results


def preflight(required_pairs=None, *, locale='all', scope='all', manifest_path=None, bundle_dir=None, probe_fn=None):
    """Read-only API; ready means exact local font bytes/faces (or exact-face macOS system fonts), never Resolve cache proof."""
    path, data = load_manifest(manifest_path)
    faces = selected_faces(data, locale, scope, required_pairs)
    payloads, license_issues = inspect_bundle(path, data, faces, bundle_dir)
    probe = (probe_fn or native_probe)(faces)
    actual = compare_installed(data, faces, probe)
    payload_issues = [row for row in payloads if row['status'] in ('missing-bundled', 'hash-mismatch')]
    ready = all(row['status'] in ('exact', 'system-compatible') for row in actual) and not payload_issues and not license_issues
    return {'schema': 'resolve-fine-font-check-v1', 'revision': data['revision'], 'status': 'ready' if ready else 'blocked', 'locale': locale, 'scope': scope, 'face_count': len(actual), 'exact_count': sum(row['status'] == 'exact' for row in actual), 'compatible_count': sum(row['status'] == 'system-compatible' for row in actual), 'faces': actual, 'payloads': payloads, 'payload_issues': payload_issues, 'license_issues': license_issues, 'resolve_font_cache_verified': False}


@contextlib.contextmanager
def install_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / '.resolve-fine-fonts.lock'
    if lock_path.is_symlink():
        raise FontError('Font lock path is a symlink')
    with file_lock(lock_path, wait=False, error_cls=FontError, busy_message='Another font setup operation holds the user font lock'):
        yield


def _atomic_copy(source, target, expected_sha):
    target = Path(target)
    if target.exists() or target.is_symlink():
        if target.is_file() and not target.is_symlink() and sha256(target) == expected_sha:
            return 'already-present'
        raise FontError(f'Refusing to overwrite a conflicting font file: {target}')
    fd, temporary = tempfile.mkstemp(prefix='.resolve-fine-', dir=target.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, 'wb') as output, Path(source).open('rb') as stream:
            shutil.copyfileobj(stream, output)
            output.flush(); os.fsync(output.fileno())
        if sha256(temporary) != expected_sha:
            raise FontError('Font bytes changed during copy')
        try:
            atomic_publish_no_clobber(temporary, target)
        except FileExistsError as exc:
            raise FontError(f'Refusing to overwrite a conflicting font file: {target}') from exc
        return 'copied'
    finally:
        temporary.unlink(missing_ok=True)


def _file_conflicts(probe, file_id, minimum_face_count=1):
    row = next((item for item in probe.get('files', []) if item['path'] == file_id), None)
    if row is None or len(row.get('faces', [])) < minimum_face_count:
        raise FontError(f'CoreText could not inspect every face in candidate font file: {file_id}')
    conflicts = []
    expected_sha = sha256(file_id)
    for face in row['faces']:
        if not all(face.get(key) for key in ('family', 'style', 'postscript')):
            raise FontError('Font candidate has an unidentifiable face; installation blocked')
        for installed in face.get('installed', []):
            path = installed.get('path')
            if not path or not Path(path).is_file() or sha256(path) != expected_sha:
                conflicts.append({'candidate': {key: face[key] for key in ('family', 'style', 'postscript')}, 'installed': installed})
    return conflicts


def _default_user_font_dir():
    if platform.system() == 'Windows':
        return Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData/Local')) / 'Microsoft/Windows/Fonts'
    return Path.home() / 'Library/Fonts'


def install(required_pairs=None, *, locale='all', scope='all', manifest_path=None, bundle_dir=None, probe_fn=None, _install_dir=None, _register_fn=None):
    """Install missing, conflict-free files in user Fonts; never overwrite any face."""
    directory = Path(_install_dir) if _install_dir else _default_user_font_dir()
    with install_lock(directory):
        current = preflight(required_pairs, locale=locale, scope=scope, manifest_path=manifest_path, bundle_dir=bundle_dir, probe_fn=probe_fn)
        current['action'] = 'install'
        current['installed_files'] = []
        if current['status'] == 'ready':
            current['install_status'] = 'already-exact' if all(face['status'] == 'exact' for face in current['faces']) else 'already-compatible'
            return current
        if current['payload_issues'] or current['license_issues'] or any(face['status'] not in ('exact', 'system-compatible', 'missing') for face in current['faces']):
            current['install_status'] = 'blocked-integrity-or-conflict'
            return current
        missing_ids = {face['file_id'] for face in current['faces'] if face['status'] not in ('exact', 'system-compatible')}
        needed = [row for row in current['payloads'] if row['file_id'] in missing_ids]
        if any(row['status'] != 'available' for row in needed):
            current['install_status'] = 'blocked-missing-external-file'
            return current
        path, data = load_manifest(manifest_path)
        faces = selected_faces(data, locale, scope, required_pairs)
        paths = [row['actual_path'] for row in needed]
        inspection = (probe_fn or native_probe)(faces, paths)
        file_entries = {entry['id']: entry for entry in data['files']}
        conflicts = [conflict for row in needed for conflict in _file_conflicts(inspection, row['actual_path'], file_entries[row['file_id']].get('face_count', 1))]
        if conflicts:
            current.update(install_status='blocked-collection-face-conflict', collection_conflicts=conflicts)
            return current
        targets = []
        for row in needed:
            source = Path(row['actual_path'])
            target = directory / f'ResolveFine-{row["file_id"]}{source.suffix.lower()}'
            if target.is_symlink() or (target.exists() and (not target.is_file() or sha256(target) != row['file_id'])):
                raise FontError(f'Refusing to overwrite a conflicting font file: {target}')
            targets.append((row, source, target))
        for row, source, target in targets:
            state = _atomic_copy(source, target, row['file_id'])
            if _register_fn is not None or platform.system() == 'Windows':
                reg = _register_fn or windows_register_user_font
                reg(target, f'ResolveFine-{row["file_id"]}')
            current['installed_files'].append({'path': str(target), 'sha256': row['file_id'], 'status': state})
        after = preflight(required_pairs, locale=locale, scope=scope, manifest_path=manifest_path, bundle_dir=bundle_dir, probe_fn=probe_fn)
        after.update(action='install', installed_files=current['installed_files'], install_status='installed-and-coretext-verified' if after['status'] == 'ready' else 'pending-font-cache', resolve_font_cache_verified=False)
        if after['status'] != 'ready':
            after['next_step'] = 'Restart the application/font session, then rerun check; Resolve discovery is still unverified.'
        return after


def extract(*, destination, locale='all', scope='all', manifest_path=None, bundle_dir=None, available_only=False):
    path, data = load_manifest(manifest_path)
    faces = selected_faces(data, locale, scope)
    payloads, license_issues = inspect_bundle(path, data, faces, bundle_dir)
    unavailable = [row for row in payloads if row['status'] != 'available']
    if license_issues or any(row['status'] in ('missing-bundled', 'hash-mismatch') for row in unavailable) or (unavailable and not available_only):
        return {'status': 'blocked', 'action': 'extract', 'payloads': payloads, 'license_issues': license_issues, 'extracted': []}
    root = Path(destination).expanduser().resolve()
    extracted = []
    with install_lock(root):
        for row in payloads:
            if row['status'] != 'available':
                continue
            target = contained(root, row['path'])
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted.append({'path': str(target), 'sha256': row['file_id'], 'status': _atomic_copy(row['actual_path'], target, row['file_id'])})
        for entry in data.get('licenses', []):
            target = contained(root, entry['path'])
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_copy(contained(path.parent, entry['path']), target, entry['sha256'])
    return {'status': 'partial' if unavailable else 'ready', 'action': 'extract', 'revision': data['revision'], 'extracted': extracted, 'unavailable': unavailable, 'font_activation_performed': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('list', 'check', 'install', 'extract'))
    parser.add_argument('--locale', default='all')
    parser.add_argument('--scope', default='all', choices=('all', 'body', 'flying'))
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--bundle-dir', type=Path, help='Additional local font bundle root; expected payload/<SHA>.<ext> paths')
    parser.add_argument('--dest', type=Path, help='Extract fonts without activation')
    parser.add_argument('--available-only', action='store_true', help='Extract only available files, explicitly reporting omitted external files')
    args = parser.parse_args(argv)
    try:
        kwargs = dict(locale=args.locale, scope=args.scope, manifest_path=args.manifest, bundle_dir=args.bundle_dir)
        if args.action == 'list':
            path, data = load_manifest(args.manifest)
            faces = selected_faces(data, args.locale, args.scope)
            payloads, issues = inspect_bundle(path, data, faces, args.bundle_dir)
            result = {'status': 'ready' if not issues and not any(row['status'] in ('missing-bundled', 'hash-mismatch') for row in payloads) else 'blocked', 'revision': data['revision'], 'faces': faces, 'payloads': payloads, 'license_issues': issues}
        elif args.action == 'check':
            result = preflight(**kwargs)
        elif args.action == 'install':
            result = install(**kwargs)
        else:
            if not args.dest:
                parser.error('extract requires --dest')
            result = extract(destination=args.dest, available_only=args.available_only, **kwargs)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['status'] == 'ready' else 2
    except (FontError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({'status': 'error', 'error': str(error)}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
