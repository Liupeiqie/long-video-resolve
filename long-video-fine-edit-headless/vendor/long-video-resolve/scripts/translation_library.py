"""Resolve approved team subtitles from a configured, read-only manifest shelf."""
import argparse
import json
from pathlib import Path

from course_plan import load, require, sha
from subtitles import parse

BINDING_FIELDS = {'project','content','timeline_id','fingerprint','project_id','source_srt_sha256'}


def select(root, binding, language_code, version=None):
    require(root.is_dir(), '翻译库目录尚未配置或不可读')
    root = root.resolve(strict=True)
    require(BINDING_FIELDS <= binding.keys() and all(binding[k] for k in BINDING_FIELDS),
            '二号交付版本绑定不完整')
    require(isinstance(language_code, str) and bool(language_code.strip()), '缺目标语代码')
    matches = []
    for path in sorted(p for p in root.rglob('*.translation.json') if not p.name.startswith('._')):
        require(path.is_file() and path.resolve().is_relative_to(root), '翻译库清单路径越界')
        data = load(path)
        if (data.get('binding') == binding and data.get('language_code') == language_code
                and data.get('status') == 'approved-final' and (version is None or data.get('version') == version)):
            matches.append((path,data))
    require(matches, f'翻译库无同版审定稿：{language_code} / {version or "未指定版本"}')
    require(len(matches)==1, f'翻译库有多份同版审定稿：{language_code}，请核准唯一版本')
    path,data = matches[0]
    require(data.get('language') and data.get('version'), '审定稿缺语言或版本')
    entry = data['srt']
    relative = Path(entry['path'])
    require(not relative.is_absolute() and '..' not in relative.parts, '库内字幕须用相对路径')
    srt = (path.parent / relative).resolve(strict=True)
    require(srt.is_relative_to(root) and srt.is_file() and sha(srt)==entry['sha256'],
            '库内字幕路径越界或文件与审定版本不符')
    require(bool(parse(srt.read_bytes()).cues), '库内审定字幕为空')
    return {**data, 'srt':{'path':str(srt),'sha256':entry['sha256']},
            'library_manifest':{'path':str(path.resolve()),'sha256':sha(path)}}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--binding',type=Path,required=True)
    p.add_argument('--language-code',required=True)
    p.add_argument('--version')
    a = p.parse_args()
    data = load(a.binding)
    print(json.dumps(select(a.root,data.get('binding',data),a.language_code,a.version),ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
