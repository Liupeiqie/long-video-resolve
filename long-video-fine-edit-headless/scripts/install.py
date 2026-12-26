"""Install the checked Headless fine-edit package on Windows or macOS."""
from argparse import ArgumentParser
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import re
from stat import FILE_ATTRIBUTE_REPARSE_POINT
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4


PACKAGE = Path(__file__).resolve().parents[1]
NAME = 'long-video-fine-edit-headless'
FONT_ROOT = 'vendor/long-video-resolve-fine-edit/assets/fonts/'


def font_payload(name):
    return name.startswith(FONT_ROOT + 'payload/') and PurePosixPath(name).suffix in {'.ttf', '.ttc', '.otf'}


def io_path(path):
    value = str(path)
    if os.name != 'nt' or value.startswith('\\\\?\\'):
        return path
    if value.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + value[2:])
    return Path('\\\\?\\' + value)


def physical_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f'安装目录必须是实际目录 {path}')


def package_path(root, name):
    relative = PurePosixPath(name)
    if not relative.parts or relative.is_absolute() or '..' in relative.parts or '\\' in name or ':' in name:
        raise ValueError(f'安装清单包含无效路径 {name}')
    file = root.joinpath(*relative.parts)
    if not file.resolve().is_relative_to(root.resolve()):
        raise ValueError(f'文件超出安装包目录 {name}')
    return file


def verify_files(root, files):
    for name, digest in files.items():
        file = package_path(root, name)
        if not file.is_file():
            raise ValueError(f'安装包缺少文件 {name}')
        if sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError(f'安装包校验失败 {name}')


def find_font(name, digest, installed, resources):
    if not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError(f'字体摘要无效 {name}')
    candidates = [(installed, name)]
    if resources is not None:
        candidates.append((resources, f'fonts-by-sha/{digest}'))
    for folder, relative in candidates:
        path = package_path(folder, relative)
        if path.is_file() and sha256(path.read_bytes()).hexdigest() == digest:
            return path
    raise ValueError(f'缺少版本匹配的字体 {name}。请使用完整包，或用 --font-resources 指定已解压的字体资源目录。')


def install(skill_root, backup_root, font_resources=None):
    sys.path.insert(0, str(PACKAGE/'vendor/long-video-resolve-fine-edit/scripts'))
    from fine_platform import file_lock

    source = io_path(PACKAGE)
    raw = (source/'PACKAGE.json').read_bytes()
    manifest = json.loads(raw)
    if manifest.get('name') != NAME or not manifest.get('files'):
        raise ValueError('安装包名称或文件清单无效')
    files = manifest['files']
    bundled = {name: digest for name, digest in files.items()
               if not font_payload(name) or package_path(source, name).exists()}
    verify_files(source, bundled)
    installed = skill_root/NAME
    skill_directory = io_path(skill_root)
    backups = io_path(backup_root)
    target = skill_directory/NAME
    resources = io_path(font_resources) if font_resources is not None else None
    resolved_target = target.resolve()
    if (resolved_target.is_relative_to(source.resolve()) or source.resolve().is_relative_to(resolved_target)
            or backups.resolve().is_relative_to(resolved_target)):
        raise ValueError('源包、安装位置和备份位置不能重叠')
    physical_directory(skill_directory)

    backup = None
    with file_lock(skill_directory/f'.{NAME}.install.lock'):
        if target.is_symlink() or target.exists():
            physical_directory(target)
        with TemporaryDirectory(prefix=f'.{NAME}-', dir=skill_directory) as temporary:
            pending = Path(temporary)/NAME
            pending.mkdir()
            for name, digest in files.items():
                destination = pending/name
                destination.parent.mkdir(parents=True, exist_ok=True)
                input_path = source/name if name in bundled else find_font(name, digest, target, resources)
                shutil.copyfile(input_path, destination)
            (pending/'PACKAGE.json').write_bytes(raw)
            verify_files(pending, files)
            if target.exists():
                physical_directory(backups)
                stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
                folder = backups/f'{stamp}-{uuid4().hex[:8]}'
                folder.mkdir()
                backup = folder/NAME
                target.rename(backup)
            try:
                pending.rename(target)
            except OSError:
                if backup is not None:
                    backup.rename(target)
                raise
    return {'version': manifest['version'], 'installed': str(installed),
            'backup': str(backup_root/backup.parent.name/NAME) if backup else None}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--skill-root', type=Path, default=Path.home()/'.codex/skills')
    parser.add_argument('--backup-root', type=Path, default=Path.home()/'.codex/resolve-skill-backups')
    parser.add_argument('--font-resources', type=Path, help='Directory of an extracted matching font resource package')
    args = parser.parse_args()
    try:
        result = install(args.skill_root.expanduser().absolute(), args.backup_root.expanduser().absolute(),
                         args.font_resources.expanduser().absolute() if args.font_resources else None)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
