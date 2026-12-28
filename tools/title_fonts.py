"""Only public, reproducible face metadata enters a template. Font files stay local."""
import hashlib
import json
import shutil
import sys
from pathlib import Path

from font_resources import SUFFIXES
from template_schema import ROOT, core_faces, read, require, style_rows, validate_data

PRIVATE = Path('assets/title-fonts')


class MissingFonts(ValueError):
    """An optional language can be skipped only on a missing exact file."""


def candidates(folders):
    for folder in folders:
        require(folder.is_dir(), f'未找到字体目录 {folder}')
        for path in sorted(folder.rglob('*')):
            if (path.suffix.lower() in SUFFIXES and not path.name.startswith('._')
                    and path.is_file() and not path.is_symlink()
                    and path.resolve().is_relative_to(folder.resolve())):
                yield path


def describe(path):
    from fontTools.ttLib import TTFont
    scripts = ROOT/'long-video-fine-edit-headless/vendor/long-video-resolve-fine-edit/scripts'
    sys.path.insert(0, str(scripts))
    try:
        from fine_font_parser import parse_font_file
    finally:
        sys.path.pop(0)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    for row in parse_font_file(path):
        item = {k: row[k] for k in ('family','style','postscript','face_index','variation_values')}
        with TTFont(path, fontNumber=row['face_index'], lazy=True) as font:
            item.update(sha256=digest, version=f"{font['head'].fontRevision:.6f}")
        yield item


def register(template, folders):
    require(folders, '请用 --title-fonts 指定本机授权字体 ZIP 或目录')
    data = read(template)
    used = {(r['font'],r['style']) for r in style_rows(data)}
    wanted = used - core_faces()
    require(wanted, '本语种只使用基础字体，无需单独登记')
    matched = {}
    for path in candidates(folders):
        for item in describe(path):
            key = item['family'],item['style']
            if key not in wanted:
                continue
            require(key not in matched or matched[key] == item,
                    f'{key} 存在多个版本。请只提供原设计采用的版本')
            matched[key] = item
    require(wanted == matched.keys(), f'字体资源中缺少原字形 {sorted(wanted-matched.keys())}')
    data['font_dependencies'] = [matched[k] for k in sorted(matched)]
    validate_data(data, template.parent.name)
    raw = (json.dumps(data, ensure_ascii=False, indent=2)+'\n').encode()
    require(len(raw)<32768, '模板超出 32 KB')
    template.write_bytes(raw)
    print(data['locale'], '已登记', len(matched), '个本机字形，请重新执行 preview、check')


def stage(data, skill, folders, previous=None):
    """Validate before modifying the disposable installation or preview copy."""
    deps = data.get('font_dependencies', [])
    if not deps:
        return
    code = data['locale']
    paths = list(folders)
    for base in (previous, skill):
        if base and (base/PRIVATE/code).is_dir():
            paths.append(base/PRIVATE/code)
    needed = {item['sha256'] for item in deps}
    found = {}
    for path in candidates(paths):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest in needed:
            found[digest] = path
        if found.keys() == needed:
            break
    missing = [f"{x['family']} {x['style']} ({x['sha256'][:12]})" for x in deps if x['sha256'] not in found]
    if missing:
        raise MissingFonts(f"{code} 缺少匹配版本的飞标字体 {', '.join(missing)}。请用 --title-fonts 指定授权字体 ZIP 或目录")
    for digest,path in found.items():
        actual = list(describe(path))
        require(all(x in actual for x in deps if x['sha256']==digest),
                f'{code} 字形或版本与文件不符，请核对原设计并重新登记')
    target = skill/PRIVATE/code
    target.mkdir(parents=True, exist_ok=True)
    for digest,path in found.items():
        dest = target/(digest+'.ttf')
        if dest != path:
            shutil.copyfile(path,dest)
        require(hashlib.sha256(dest.read_bytes()).hexdigest()==digest, '复制后字体校验失败')
