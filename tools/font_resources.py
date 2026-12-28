"""Read local font kits into disposable staging. Never trust ZIP names as output paths."""
import hashlib
import stat
import zipfile
import zlib
from pathlib import Path, PureWindowsPath

SUFFIXES = {'.ttf', '.otf', '.ttc'}
MAX_FILE = 128 * 1024**2
MAX_TOTAL = 512 * 1024**2


def font_folder(source, dest, expected=()):
    source = source.expanduser()
    if source.is_dir():
        return source
    if not source.is_file():
        raise ValueError(f'找不到授权字体 ZIP 或目录 {source}')
    dest.mkdir(parents=True)
    total = 0
    try:
        with zipfile.ZipFile(source) as archive:
            if len(archive.infolist()) > 4096:
                raise ValueError('字体 ZIP 条目过多')
            for index, item in enumerate(archive.infolist()):
                path = PureWindowsPath(item.filename)
                if path.anchor or '..' in path.parts or stat.S_ISLNK(item.external_attr >> 16):
                    raise ValueError('字体 ZIP 含异常路径或链接')
                if item.is_dir() or '__MACOSX' in path.parts or path.name.startswith('._'):
                    continue
                suffix = path.suffix.lower()
                if path.name not in expected and suffix not in SUFFIXES:
                    continue
                total += item.file_size
                if item.file_size > MAX_FILE or total > MAX_TOTAL:
                    raise ValueError('字体 ZIP 解压内容过大')
                # Only numeric filenames or digests from the public manifest are used.
                name = path.name if path.name in expected else f'{index}{suffix}'
                (dest/name).write_bytes(archive.read(item))
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        raise ValueError('无法读取字体 ZIP，请检查文件是否完整、未加密') from exc
    return dest


def base_kit(package, source, old, scratch):
    wanted = {h for k,h in package['files'].items() if '/fonts/payload/' in k}
    if not wanted:
        raise ValueError('精剪包缺少基础字体清单')
    folder = font_folder(source, scratch/'fonts-in', wanted) if source else old
    kit = scratch/'kit/fonts-by-sha'
    kit.mkdir(parents=True)
    missing = wanted.copy()
    for path in folder.rglob('*'):
        if path.name not in wanted and path.suffix.lower() not in SUFFIXES:
            continue
        if (path.is_symlink() or not path.is_file() or path.name.startswith('._')
                or not path.resolve().is_relative_to(folder.resolve()) or path.stat().st_size > MAX_FILE):
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest in missing:
            (kit/digest).write_bytes(data)
            missing.remove(digest)
    if missing:
        ids = ', '.join(h[:12] for h in sorted(missing))
        raise ValueError(f'基础字体仅匹配 {len(wanted)-len(missing)}/{len(wanted)}，缺失或版本不符 {ids}。'
                         '请用 --font-resources 指定完整的授权基础字体 ZIP 或目录。原安装未替换。')
    return kit.parent
