#!/usr/bin/env python3
"""Enforce standard 6-dir project workspace integrity and formal export/upload naming."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from course_plan import (
    PROJECT_DIRECTORIES,
    delivery_name,
    load,
    require,
    require_no_symlinks,
    safe,
)

REQUIRED_PROJECT_DIRS = PROJECT_DIRECTORIES
_MOV_EXTS = {'.mov'}


def _resolve_manifest(course_or_manifest) -> tuple[dict, Path]:
    if isinstance(course_or_manifest, (str, Path)):
        manifest = load(Path(course_or_manifest))
    elif isinstance(course_or_manifest, dict):
        manifest = course_or_manifest
    else:
        raise ValueError('项目清单须为 dict 或 course.json 路径')
    root_raw = manifest.get('root')
    require(isinstance(root_raw, str) and root_raw.strip(), '项目清单缺少 root 目录')
    root = Path(root_raw).expanduser().resolve()
    return manifest, root


def _formal_video_pattern(manifest: dict) -> re.Pattern[str] | None:
    course_name = safe(str(manifest.get('course') or '').strip())
    content_name = safe(str(manifest.get('content') or '').strip())
    if not course_name or not content_name:
        return None
    prefix = re.escape(f'{course_name}{content_name}')
    return re.compile(rf'^{prefix}-\d{{2,}}$')


def audit_project_workspace(course_or_manifest, *, allow_extra_top_entries=()) -> dict:
    """Audit the 6 required dirs, stray top-level files/dirs, and formal delivery filenames."""
    manifest, root = _resolve_manifest(course_or_manifest)
    require(root.is_dir(), f'项目根目录不存在：{root}')
    require_no_symlinks(root)

    missing_dirs: list[str] = []
    for name in REQUIRED_PROJECT_DIRS:
        candidate = root / name
        if candidate.is_symlink() or not candidate.is_dir():
            missing_dirs.append(name)

    allowed_dirs = set(REQUIRED_PROJECT_DIRS) | {str(x) for x in allow_extra_top_entries if str(x).strip()}
    stray_entries: list[str] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.name.startswith('.'):
            continue
        if child.is_dir() and child.name in allowed_dirs:
            continue
        if child.is_file() and (child.name == 'course.json' or child.name.endswith('.course.json')):
            continue
        if child.name in allowed_dirs:
            continue
        stray_entries.append(child.name)

    naming_violations: list[dict] = []
    stem_pat = _formal_video_pattern(manifest)
    temp_dir = root / '临时'
    if stem_pat is not None and temp_dir.is_dir():
        for mov in sorted(temp_dir.glob('*')):
            if mov.is_file() and mov.suffix.lower() in _MOV_EXTS and not stem_pat.fullmatch(mov.stem):
                naming_violations.append({
                    'path': str(mov),
                    'reason': f'临时目录 MOV 命名不符 delivery_name 规范（应为 <course><content>-<序号>.mov）：{mov.name}',
                })
        shared_dir = temp_dir / '共用底板'
        if shared_dir.is_dir():
            for mov in sorted(shared_dir.glob('*/*')):
                if mov.is_file() and mov.suffix.lower() in _MOV_EXTS and not stem_pat.fullmatch(mov.stem):
                    naming_violations.append({
                        'path': str(mov),
                        'reason': f'共用底板 MOV 命名不符 delivery_name 规范：{mov.name}',
                    })
        sub_dir = temp_dir / '字幕'
        if sub_dir.is_dir():
            course_content_prefix = f"{safe(manifest['course'])}{safe(manifest['content'])}-"
            for item in sorted(sub_dir.glob('*')):
                if not item.is_file():
                    continue
                if item.name == 'merged.srt' or (
                    item.suffix.lower() in ('.srt', '.xlsx')
                    and (not item.name.startswith(course_content_prefix) or '_' not in item.stem)
                ):
                    naming_violations.append({
                        'path': str(item),
                        'reason': f'临时/字幕 文件命名不符 <course><content>-<序号>_<语种>.srt/.xlsx 规范：{item.name}',
                    })

    ok = not missing_dirs and not stray_entries and not naming_violations
    return {
        'schema': 'workspace-guard-v1',
        'root': str(root),
        'required_dirs': list(REQUIRED_PROJECT_DIRS),
        'ok': ok,
        'missing_dirs': missing_dirs,
        'stray_entries': stray_entries,
        'naming_violations': naming_violations,
    }


def verify_export_and_upload_names(
    course: dict,
    *,
    ordinal: int,
    video_path=None,
    upload_video_filename: str | None = None,
    upload_srt_filename: str | None = None,
    heygen_title: str | None = None,
) -> dict:
    """Verify MOV export, HeyGen video/SRT filenames, and HeyGen project title match delivery_name()."""
    expected_stem = delivery_name(course, ordinal=int(ordinal))
    expected_video_name = delivery_name(course, ordinal=int(ordinal), extension='.mov')
    expected_srt_name = delivery_name(course, ordinal=int(ordinal), language='中文', extension='.srt')

    if video_path is not None:
        actual_video = Path(video_path).name
        require(
            actual_video == expected_video_name,
            f'正式 MOV 底板文件名必须为 {expected_video_name}，禁止自造文件名（实际：{actual_video}）',
        )
    if upload_video_filename is not None:
        require(
            upload_video_filename == expected_video_name,
            f'HeyGen 上传视频文件名必须为 {expected_video_name}（实际：{upload_video_filename}）',
        )
    if upload_srt_filename is not None:
        require(
            upload_srt_filename == expected_srt_name,
            f'HeyGen 上传来源字幕文件名必须为 {expected_srt_name}，禁止直接上传 {upload_srt_filename}',
        )
    if heygen_title is not None:
        require(
            heygen_title == expected_stem,
            f'HeyGen 校对项目标题必须为 {expected_stem}，禁止使用 "-段01" 等自造后缀（实际：{heygen_title}）',
        )
    return {
        'expected_stem': expected_stem,
        'expected_video_filename': expected_video_name,
        'expected_srt_filename': expected_srt_name,
        'expected_heygen_title': expected_stem,
    }


def require_clean_workspace(course_or_manifest, *, allow_extra_top_entries=()) -> dict:
    """Raise ValueError if any standard directory is missing, deleted, or cluttered with stray items."""
    report = audit_project_workspace(course_or_manifest, allow_extra_top_entries=allow_extra_top_entries)
    if report['ok']:
        return report
    reasons = []
    if report['missing_dirs']:
        reasons.append(f'缺少标准目录（禁止删改默认 6 目录）：{report["missing_dirs"]}')
    if report['stray_entries']:
        reasons.append(f'根目录存在未归位的散落文件/目录：{report["stray_entries"]}')
    if report['naming_violations']:
        reasons.append(f'正式导出/字幕命名违规：{report["naming_violations"][0]["reason"]}')
    raise ValueError('；'.join(reasons))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('cmd', choices=('check',))
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--strict', action='store_true')
    p.add_argument('--allow-extra', action='append', default=[])
    a = p.parse_args(argv)
    report = (
        require_clean_workspace(a.course, allow_extra_top_entries=a.allow_extra)
        if a.strict
        else audit_project_workspace(a.course, allow_extra_top_entries=a.allow_extra)
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'workspace_guard.py')
