"""Single HD video master (with flying titles and subtitles) plus matching SRT; preserve the adopted edit."""
from datetime import date
from pathlib import Path
import re
import stat

from course_plan import load, require, safe
from fine_naming import language_label

NATIVE_ASSETS = Path(__file__).resolve().parents[1]/'vendor/long-video-resolve-fine-edit/assets'
require(load(NATIVE_ASSETS/'fine-delivery-policy.json')['policy'] == 'fine-final-hd-video-srt-v3',
        'Headless delivery needs the matching RC19 HD and SRT policy')
POLICY = 'fine-resolve-native-hd-video-srt-v1'
DATE = re.compile(r'^\s*(\d{4})[./-](\d{1,2})[./-](\d{1,2})[.\s]*')


def delivery_prefix(course, language):
    name = course['course'].strip()
    project = course.get('project', '')
    found = DATE.match(name) or DATE.match(project)
    explicit = course.get('date')
    if explicit:
        match = DATE.match(str(explicit))
        require(match, '交付日期须为YYYY.MM.DD、YYYY/MM/DD或YYYY-MM-DD')
        wanted = date(*map(int, match.groups()))
        require(not found or wanted == date(*map(int, found.groups())), '课程日期与完整工程名冲突')
    else:
        require(found, '交付名称缺课程日期，须补课程元数据；不使用本次导出日期')
        wanted = date(*map(int, found.groups()))
    existing = DATE.match(name)
    if existing:
        name = name[existing.end():]
    require('【' in name and '】' in name, '交付名称须保留完整地址和【主题】')
    return safe(f'{wanted:%Y.%m.%d}. {name}{course["content"]}-{language_label(language)}')


def guard_path(path):
    for entry in (path, *path.parents):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        junction = getattr(info, 'st_reparse_tag', None) == 0xA0000003  # Windows junction / mount point
        require(not stat.S_ISLNK(info.st_mode) and not junction,
                f'成品输出路径不得包含符号链接或联接点：{entry}')
    return path


def delivery_product_dir(course, overrides=None):
    """Resolve and validate the course destination before any encoding or publication."""
    require(course.get('root'), '课程配置缺少 root，无法解析同级成品目录')
    project = guard_path(Path(course['root']).expanduser().absolute()).resolve()
    keys = ('product_dir', 'delivery_dir', 'product_root')
    settings = overrides if overrides and any(overrides.get(k) for k in keys) else course
    explicit = settings.get('product_dir') or settings.get('delivery_dir')
    if explicit:
        dest = Path(explicit).expanduser().absolute()
        require(dest.parent.is_dir(), f'显式指定的成品目录上级不存在：{dest.parent}')
    else:
        relative = Path(project.name)
        root = settings.get('product_root')
        if root:
            base = Path(root).expanduser().absolute()
        else:
            project_container = next((p for p in (project, *project.parents) if p.name == '项目目录'), None)
            if project_container is None:
                base = project.parent/'成品目录'
            else:
                relative = project.relative_to(project_container)
                require(relative.parts, f'课程路径指向项目目录本身：{project}')
                base = project_container.parent/'成品目录'
        require(base.is_dir(), f'成品根目录不存在：{base}')
        dest = base/relative
    dest = guard_path(dest).resolve()
    require(dest != project and project not in dest.parents and '项目目录' not in dest.parts,
            f'禁止导出到项目目录内部：{dest}')
    return dest
