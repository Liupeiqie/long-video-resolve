"""Build the complete, core-update and font resource archives for a release."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import json
import re
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from install import FONT_ROOT, NAME, PACKAGE, font_payload, verify_files


def build_packages(source, output):
    raw = (source / 'PACKAGE.json').read_bytes()
    manifest = json.loads(raw)
    version = manifest['version']
    if manifest.get('name') != NAME or not re.fullmatch(r'[A-Za-z0-9.-]+', version):
        raise ValueError('Invalid package name or version')
    files = manifest['files']
    verify_files(source, files)
    fonts = {path: expected for path, expected in files.items() if font_payload(path)}
    licenses = [path for path in files if path.startswith(FONT_ROOT + 'licenses/')]
    if not fonts:
        raise ValueError('The source package has no font payload')
    font_manifest = {'files': fonts, 'licenses': {path: files[path] for path in licenses}}
    font_manifest_bytes = (json.dumps(font_manifest, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')
    font_id = sha256(font_manifest_bytes).hexdigest()[:16]
    filenames = {
        'complete': f'{NAME}-{version}.zip',
        'core': f'{NAME}-{version}-core.zip',
        'fonts': f'{NAME}-fonts-{font_id}.zip',
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(f'Use a new output directory: {output}')
    with TemporaryDirectory(prefix='.headless-package-', dir=output.parent) as directory:
        staged = Path(directory) / 'archives'
        staged.mkdir()
        for kind in ('complete', 'core'):
            with ZipFile(staged / filenames[kind], 'x', compression=ZIP_DEFLATED, compresslevel=9) as archive:
                archive.writestr(f'{NAME}/PACKAGE.json', raw)
                for path in sorted(files):
                    if kind == 'complete' or path not in fonts:
                        archive.write(source / path, f'{NAME}/{path}')
        with ZipFile(staged / filenames['fonts'], 'x', compression=ZIP_DEFLATED, compresslevel=9) as archive:
            root = f'{NAME}-fonts-{font_id}'
            archive.writestr(f'{root}/FONT-RESOURCES.json', font_manifest_bytes)
            for expected, path in sorted({sha: path for path, sha in fonts.items()}.items()):
                archive.write(source / path, f'{root}/fonts-by-sha/{expected}')
            for path in sorted(licenses):
                archive.write(source / path, f'{root}/{path}')
        staged.rename(output)
    return {kind: {'path': str(output / name), 'bytes': (output / name).stat().st_size}
            for kind, name in filenames.items()}


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = build_packages(PACKAGE, args.output.expanduser().absolute())
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(result, ensure_ascii=False))
