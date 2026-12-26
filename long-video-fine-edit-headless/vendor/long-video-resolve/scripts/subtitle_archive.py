"""Read one team-approved bilingual SRT from an explicitly selected ZIP; never extract."""
from dataclasses import replace
import hashlib
import os
from pathlib import PurePosixPath
import re
import stat
import unicodedata
import zipfile

from subtitles import parse, require, stamp

LANGUAGES = {'he':'希伯来语','my':'缅甸语','mn':'蒙古语','ta':'泰米尔语','uk':'乌克兰语',
             'fr':'法语','it':'意大利语','tr':'土耳其语','mg':'马尔加什语','de':'德语','id':'印尼语'}
HAN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]')
MAX_MEMBER_BYTES = 8 * 1024 * 1024


def normalized_key(key):
    key = unicodedata.normalize('NFC',key) if isinstance(key,str) else ''
    require(key and key not in {'.','..'} and not any(c in key for c in ('/','\\','\x00')),
            '字幕 ZIP 课程键须是完整课程文件夹名，不是路径')
    return key


def select(archive, course_key, language_code, original, binding, version=None):
    key = normalized_key(course_key)
    label = LANGUAGES.get(language_code)
    require(label, f'字幕 ZIP 不支持的精确语种代码：{language_code}')
    require(hashlib.sha256(original).hexdigest() == binding.get('source_srt_sha256'), '二号中文哈希与归档比对输入不符')
    filename = f'{key}_{label}.srt'
    members = []
    with archive.open('rb') as handle, zipfile.ZipFile(handle) as z:
        before = os.fstat(handle.fileno())
        for info in z.infolist():
            if info.is_dir() or info.filename.startswith('__MACOSX/'):
                continue
            try:
                raw = info.orig_filename if info.flag_bits & 2048 else info.orig_filename.encode('cp437').decode('utf-8')
            except UnicodeError:
                continue   # Not a UTF-8 path in the supported layout; cannot match it.
            parts = unicodedata.normalize('NFC',raw).split('/')
            if len(parts) not in {2,3} or parts[-2:] != [key,filename]:
                continue
            require(not any(part in {'','.','..'} or '\\' in part or '\x00' in part for part in parts)
                    and not PurePosixPath(raw).is_absolute(), '字幕 ZIP 中选中文件路径无效')
            members.append((raw, info))
        require(len(members)==1, f'字幕 ZIP 需有唯一精确匹配：{key} / {label}（找到 {len(members)}）')
        member,info = members[0]
        require(not stat.S_ISLNK(info.external_attr >> 16) and 0 < info.file_size <= MAX_MEMBER_BYTES,
                '字幕 ZIP 中选中文件不是安全大小的 SRT')
        with z.open(info) as stream:
            payload = stream.read(MAX_MEMBER_BYTES + 1)
        require(len(payload)==info.file_size, '字幕 ZIP 中选中文件长度无效')
        handle.seek(0)
        archive_digest = hashlib.sha256()
        for chunk in iter(lambda:handle.read(1024*1024),b''):
            archive_digest.update(chunk)
        after = os.fstat(handle.fileno())
        require((before.st_size,before.st_mtime_ns,before.st_ctime_ns)==
                (after.st_size,after.st_mtime_ns,after.st_ctime_ns), '读取时字幕 ZIP 被修改，请改用完整的替换文件')
    source = parse(original).cues
    # External timing is never adopted; known archives may include touching/overlapping cue times.
    try:
        translated = parse(payload,allow_overlap=True).cues
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f'{key} / {label} 的 ZIP SRT 格式不合法：{exc}') from exc
    require(len(source)==len(translated),
            f'{key} / {label}：ZIP 有 {len(translated)} 条，同版二号有 {len(source)} 条，不能直接采用')
    def plain(lines):
        return re.sub(r'\s+', '', unicodedata.normalize('NFC',''.join(lines)), flags=re.UNICODE)
    target = []
    for pos,(zh,bilingual) in enumerate(zip(source,translated),1):
        where = f'{key} / {label}：第 {pos} 条（ZIP #{bilingual.id} / 二号 #{zh.id}，{stamp(zh.start)}）'
        require(len(bilingual.lines)==2 and not HAN.search(bilingual.lines[0]) and HAN.search(bilingual.lines[1]),
                f'{where} 不是已验证的「目标语一行、中文一行」布局')
        require(plain(zh.lines)==plain(bilingual.lines[1:]),
                f'{where} 的中文与同版二号不同，不能直接采用')
        target.append(replace(zh,lines=(bilingual.lines[0],)))
    digest=hashlib.sha256(payload).hexdigest()
    revision=hashlib.sha256(('subtitle-archive-v1\0'+key+'\0'+language_code+'\0'+digest).encode()).hexdigest()
    require(version is None or version==f'archive-{revision}', '所选 ZIP 字幕并非指定修订版')
    return {'binding':binding,'language':label,'language_code':language_code,'status':'approved-final',
            'version':f'archive-{revision}','archive_selection':{'path':str(archive.resolve()),
               'member':member,'course_key':key,'member_sha256':digest,'archive_sha256':archive_digest.hexdigest(),'sha256':revision},
            'target':tuple(target)}
