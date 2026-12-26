"""Auto-detect and normalize the DaVinci Resolve Media Pool folder hierarchy.

Canonical layout under Master (pool.GetRootFolder()):
  Master/
    口型翻译前/
      (rough-cut source media, rough-cut timelines, 合并字幕_中文主基准对齐, ...)
    口型翻译后/
      <语种>/
        【对齐与静音刀口对照·...】_<语种>
        ..._<语种> 过程
        素材/
          Headless Silence <hash>
          Headless <hash>
          Headless Course Outro & Flyers
"""
from __future__ import annotations

from pathlib import Path
import re

PRE_TRANSLATION_BIN = '口型翻译前'
POST_TRANSLATION_BIN = '口型翻译后'
ASSETS_BIN = '素材'

PRE_TRANSLATION_SUBBINS = frozenset({
    '合并字幕_中文主基准对齐',
    '口型翻译前（可删）',
    '粗剪工作依赖',
})

TIMELINE_CLIP_TYPES = frozenset({'Timeline', '时间线'})

# Canonical language folder name -> accepted codes and Chinese aliases.
# Matches vendor/long-video-resolve/assets/language-rates.json plus common extras.
LANGUAGE_ALIASES: dict[str, tuple[str, ...]] = {
    '印尼语': ('id', '印尼语', '印度尼西亚语', '印尼'),
    '德语': ('de', '德语'),
    '法语': ('fr', '法语'),
    '意大利语': ('it', '意大利语'),
    '希伯来语': ('he', 'iw', '希伯来语'),
    '马达加斯加语': ('mg', '马达加斯加语', '马尔加什语', '马达语'),
    '蒙古语': ('mn', '蒙古语', '蒙语'),
    '缅甸语': ('my', '缅甸语', '缅语'),
    '泰米尔语': ('ta', '泰米尔语'),
    '土耳其语': ('tr', '土耳其语'),
    '乌克兰语': ('uk', '乌克兰语'),
    '英语': ('en', '英语', '英文'),
    '日语': ('ja', '日语', '日文'),
    '韩语': ('ko', '韩语', '韩文', '朝鲜语'),
    '西班牙语': ('es', '西班牙语'),
    '葡萄牙语': ('pt', '葡萄牙语'),
    '俄语': ('ru', '俄语'),
    '阿拉伯语': ('ar', '阿拉伯语'),
    '越南语': ('vi', '越南语'),
    '泰语': ('th', '泰语'),
}

_ALIAS_TO_CANONICAL: dict[str, str] = {}
for _canon, _aliases in LANGUAGE_ALIASES.items():
    _ALIAS_TO_CANONICAL[_canon.casefold()] = _canon
    for _alias in _aliases:
        _ALIAS_TO_CANONICAL[_alias.casefold()] = _canon

# Longest non-ASCII aliases first so e.g. '印度尼西亚语' matches before '印尼语'.
_CHINESE_ALIASES: tuple[str, ...] = tuple(
    sorted(
        {a for aliases in LANGUAGE_ALIASES.values() for a in aliases if not a.isascii()},
        key=len,
        reverse=True,
    )
)
_ALIAS_ALT = '|'.join(re.escape(a) for a in _CHINESE_ALIASES)

_PRE_TIMELINE_RE = re.compile(
    r'^(?:【(?:粗剪|场景编辑检测|观众及中插|合并字幕)[·\]]|0[1-4]\.)'
)
_POST_TIMELINE_RE = re.compile(
    rf'(?:^【对齐与静音刀口对照|[_-](?:{_ALIAS_ALT})(?:\s+过程|（(?:旧版|组装)|$)|\s+过程(?:（(?:旧版|组装)|$))'
)
_TIMELINE_LANG_RE = re.compile(
    rf'[_-]({_ALIAS_ALT})(?=\s+过程|（(?:旧版|组装)|\s*$)'
)
_FILE_LANG_SUFFIX_RE = re.compile(
    rf'[_-]({_ALIAS_ALT})(?=\.[^.]+$|[\s._-])'
)
_FILE_LANG_PREFIX_RE = re.compile(
    rf'^({_ALIAS_ALT})(?=[\s._-]|莲师|片尾|回向)'
)
_STATIC_TITLE_CODE_RE = re.compile(r'(?:^|[\\/])static-titles[\\/]([a-z]{2,3})(?:[\\/]|$)', re.IGNORECASE)
_FINE_EDIT_SEG_RE = re.compile(r'(?:^|[\\/])(?:fine-edit|languages|merged)[\\/]([^\\/]+)(?:[\\/]|$)', re.IGNORECASE)


def canonical_language_name(language=None, language_code=None) -> str | None:
    """Normalize a language code or display name to the canonical Chinese folder name."""
    for candidate in (language, language_code):
        if candidate is None:
            continue
        text = str(candidate).strip()
        if not text:
            continue
        hit = _ALIAS_TO_CANONICAL.get(text.casefold())
        if hit:
            return hit
    if language is not None:
        text = str(language).strip()
        if text:
            return text
    return None


def detect_language_from_timeline_name(name: str | None) -> str | None:
    """Extract canonical language name from a fine-edit timeline title."""
    text = str(name or '').strip()
    if not text or _PRE_TIMELINE_RE.search(text):
        return None
    m = _TIMELINE_LANG_RE.search(text)
    if m:
        return canonical_language_name(m.group(1))
    return None


def detect_language_from_file_path(file_path: str | None) -> str | None:
    """Extract language from filename or post-`fine-edit/` segment only.

    Intentionally ignores ancestor directories like `资料组-印尼语` so shared
    course files are never misclassified by the parent workspace path.
    """
    raw = str(file_path or '').strip()
    if not raw:
        return None
    m_static = _STATIC_TITLE_CODE_RE.search(raw)
    if m_static:
        hit = canonical_language_name(language_code=m_static.group(1))
        if hit:
            return hit
    m_seg = _FINE_EDIT_SEG_RE.search(raw)
    if m_seg:
        hit = _ALIAS_TO_CANONICAL.get(m_seg.group(1).strip().casefold())
        if hit:
            return hit
    fname = Path(raw).name
    if not fname:
        return None
    m_suf = _FILE_LANG_SUFFIX_RE.search(fname)
    if m_suf:
        return canonical_language_name(m_suf.group(1))
    m_pre = _FILE_LANG_PREFIX_RE.search(fname)
    if m_pre:
        return canonical_language_name(m_pre.group(1))
    return None


def is_headless_bin_name(name: str | None) -> bool:
    return str(name or '').startswith('Headless ')


def is_pre_translation_timeline_name(name: str | None) -> bool:
    return bool(_PRE_TIMELINE_RE.search(str(name or '').strip()))


def is_post_translation_timeline_name(name: str | None) -> bool:
    text = str(name or '').strip()
    if not text or is_pre_translation_timeline_name(text):
        return False
    return bool(_POST_TIMELINE_RE.search(text))


def _safe_list(value) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _clip_type(clip) -> str:
    try:
        return str(clip.GetClipProperty('Type') or '').strip()
    except Exception:
        return ''


def _clip_path(clip) -> str:
    try:
        return str(clip.GetClipProperty('File Path') or '').strip()
    except Exception:
        return ''


def _is_timeline_clip(clip, project_timeline_names: set[str]) -> bool:
    ctype = _clip_type(clip)
    if ctype in TIMELINE_CLIP_TYPES:
        return True
    name = str(clip.GetName() or '').strip()
    return bool(name and name in project_timeline_names and not _clip_path(clip))


def _pool_supports_hierarchy(pool) -> bool:
    """Return False for lightweight unit-test mocks without real folder lists."""
    if pool is None:
        return False
    root = getattr(pool, 'GetRootFolder', None)
    if not callable(root):
        return False
    root_folder = root()
    if root_folder is None:
        return False
    subs = getattr(root_folder, 'GetSubFolderList', None)
    clips = getattr(root_folder, 'GetClipList', None)
    if not (callable(subs) and callable(clips)):
        return False
    return isinstance(subs(), (list, tuple)) and isinstance(clips(), (list, tuple))


def _find_subfolder(parent, name: str):
    for sf in _safe_list(parent.GetSubFolderList()):
        if sf.GetName() == name:
            return sf
    return None


def _ensure_subfolder(pool, parent, name: str):
    existing = _find_subfolder(parent, name)
    if existing is not None:
        return existing
    created = pool.AddSubFolder(parent, name)
    if created is None:
        raise ValueError(f'无法创建素材箱：{name}')
    return created


def _ensure_language_folder(pool, post_bin, language_name: str):
    """Find an existing matching language bin (including aliases) or create canonical one."""
    canon = canonical_language_name(language_name) or language_name
    aliases = {a.casefold() for a in LANGUAGE_ALIASES.get(canon, (canon,))}
    aliases.add(canon.casefold())
    for sf in _safe_list(post_bin.GetSubFolderList()):
        if str(sf.GetName() or '').strip().casefold() in aliases:
            return sf
    return _ensure_subfolder(pool, post_bin, canon)


def ensure_language_bins(pool, language=None, *, language_code=None, asset_bin_name: str | None = None):
    """Ensure `口型翻译前`, `口型翻译后/<语种>/素材`, and optional run asset bin exist.

    Returns `(lang_bin, assets_bin, run_asset_bin)` or `(None, None, None)` when
    the pool is a lightweight test mock or language cannot be determined.
    """
    if not _pool_supports_hierarchy(pool):
        return None, None, None
    lang = canonical_language_name(language, language_code)
    if not lang:
        return None, None, None
    root = pool.GetRootFolder()
    _ensure_subfolder(pool, root, PRE_TRANSLATION_BIN)
    post_bin = _ensure_subfolder(pool, root, POST_TRANSLATION_BIN)
    lang_bin = _ensure_language_folder(pool, post_bin, lang)
    assets_bin = _ensure_subfolder(pool, lang_bin, ASSETS_BIN)
    run_bin = _ensure_subfolder(pool, assets_bin, asset_bin_name) if asset_bin_name else assets_bin
    return lang_bin, assets_bin, run_bin


def _walk_folders(folder):
    yield folder
    for sf in _safe_list(folder.GetSubFolderList()):
        yield from _walk_folders(sf)


def _collect_project_timeline_state(project):
    """Return `(timeline_names, used_media_pool_uids)` across all project timelines."""
    names: set[str] = set()
    used_uids: set[str] = set()
    count_fn = getattr(project, 'GetTimelineCount', None)
    if not callable(count_fn):
        return names, used_uids
    tl_count = int(count_fn() or 0)
    for idx in range(1, tl_count + 1):
        tl = project.GetTimelineByIndex(idx)
        if not tl:
            continue
        tname = str(tl.GetName() or '').strip()
        if tname:
            names.add(tname)
        for ttype in ('video', 'audio', 'subtitle'):
            tc_fn = getattr(tl, 'GetTrackCount', None)
            tc = int(tc_fn(ttype) or 0) if callable(tc_fn) else 0
            for ti in range(1, tc + 1):
                for item in _safe_list(tl.GetItemListInTrack(ttype, ti)):
                    mpi = item.GetMediaPoolItem()
                    if mpi:
                        uid = mpi.GetUniqueId()
                        if uid:
                            used_uids.add(uid)
    return names, used_uids


def _detect_folder_language(folder, timeline_names: set[str], fallback_lang: str | None = None) -> str | None:
    """Infer a single language for a loose `Headless ...` bin from its timelines and clips."""
    langs: list[str] = []
    for f in _walk_folders(folder):
        for clip in _safe_list(f.GetClipList()):
            if _is_timeline_clip(clip, timeline_names):
                hit = detect_language_from_timeline_name(clip.GetName())
                if hit and hit not in langs:
                    langs.append(hit)
    if len(langs) == 1:
        return langs[0]
    file_langs: dict[str, int] = {}
    for f in _walk_folders(folder):
        for clip in _safe_list(f.GetClipList()):
            if _is_timeline_clip(clip, timeline_names):
                continue
            hit = detect_language_from_file_path(_clip_path(clip) or clip.GetName())
            if hit:
                file_langs[hit] = file_langs.get(hit, 0) + 1
    if file_langs:
        return max(file_langs.items(), key=lambda kv: kv[1])[0]
    return fallback_lang


def _folder_has_any_referenced_clip(folder, used_uids: set[str], timeline_names: set[str]) -> bool:
    for f in _walk_folders(folder):
        for clip in _safe_list(f.GetClipList()):
            if _is_timeline_clip(clip, timeline_names):
                continue
            uid = clip.GetUniqueId()
            if uid and uid in used_uids:
                return True
    return False


def _folder_has_any_timeline(folder, timeline_names: set[str]) -> bool:
    for f in _walk_folders(folder):
        for clip in _safe_list(f.GetClipList()):
            if _is_timeline_clip(clip, timeline_names):
                return True
    return False


def _folder_is_empty(folder) -> bool:
    return not _safe_list(folder.GetClipList()) and not _safe_list(folder.GetSubFolderList())


def _move_folder_or_merge(pool, src_folder, dst_parent) -> bool:
    """Move `src_folder` under `dst_parent`, merging if a same-named bin already exists."""
    existing = _find_subfolder(dst_parent, src_folder.GetName())
    if existing is None:
        return bool(pool.MoveFolders([src_folder], dst_parent))
    if existing is src_folder:
        return True
    clips = _safe_list(src_folder.GetClipList())
    if clips:
        if not pool.MoveClips(clips, existing):
            return False
    for sf in _safe_list(src_folder.GetSubFolderList()):
        if not _move_folder_or_merge(pool, sf, existing):
            return False
    if _folder_is_empty(src_folder):
        pool.DeleteFolders([src_folder])
    return True


def _hoist_timelines_from_tree(
    pool,
    folder,
    *,
    post_bin,
    pre_bin,
    timeline_names: set[str],
    default_lang_bin=None,
    fallback_lang: str | None = None,
    moved_timelines: list[dict],
) -> None:
    """Move any timeline clip nested inside `folder` up to its target language/pre bin."""
    for f in list(_walk_folders(folder)):
        for clip in _safe_list(f.GetClipList()):
            if not _is_timeline_clip(clip, timeline_names):
                continue
            tname = str(clip.GetName() or '').strip()
            if is_pre_translation_timeline_name(tname):
                target = pre_bin
            else:
                detected = detect_language_from_timeline_name(tname) or fallback_lang
                if detected:
                    target = _ensure_language_folder(pool, post_bin, detected)
                elif default_lang_bin is not None:
                    target = default_lang_bin
                else:
                    continue
            if f is target:
                continue
            if pool.MoveClips([clip], target):
                moved_timelines.append({'timeline': tname, 'from': f.GetName(), 'to': target.GetName()})


def place_timeline_in_language_bin(
    pool,
    timeline_name: str,
    lang_bin,
    *,
    search_folders=(),
) -> bool:
    """Move the Media Pool entry for `timeline_name` directly into `lang_bin`."""
    if not (lang_bin and timeline_name and _pool_supports_hierarchy(pool)):
        return False
    candidates = list(search_folders) or [pool.GetRootFolder()]
    seen_ids = set()
    for base in candidates:
        if base is None:
            continue
        for folder in _walk_folders(base):
            fid = id(folder)
            if fid in seen_ids:
                continue
            seen_ids.add(fid)
            for clip in _safe_list(folder.GetClipList()):
                if str(clip.GetName() or '').strip() == timeline_name and _is_timeline_clip(clip, {timeline_name}):
                    if folder is lang_bin:
                        return True
                    return bool(pool.MoveClips([clip], lang_bin))
    return False


def ensure_media_pool_hierarchy(
    project,
    pool,
    *,
    current_language=None,
    current_language_code=None,
    current_timeline_names=(),
    prune_unreferenced_headless_bins: bool = True,
    protected_bins=(),
) -> dict:
    """Detect non-conforming Resolve Media Pool layout and auto-adjust safely.

    Safety invariants:
      - Never deletes any timeline.
      - Never deletes any non-`Headless ` user folder.
      - Never deletes a `Headless ` folder that still contains any timeline or
        any clip referenced by any timeline in the project.
    """
    if not _pool_supports_hierarchy(pool):
        return {'checked': False, 'adjusted': False, 'reason': 'unsupported-or-mock-pool'}

    root = pool.GetRootFolder()
    original_bin = pool.GetCurrentFolder() if callable(getattr(pool, 'GetCurrentFolder', None)) else None
    fallback_lang = canonical_language_name(current_language, current_language_code)
    timeline_names, used_uids = _collect_project_timeline_state(project)
    for tname in current_timeline_names or ():
        if tname:
            timeline_names.add(str(tname).strip())
    protected_names = {str(x) for x in protected_bins if x}

    created_bins: list[str] = []
    moved_timelines: list[dict] = []
    moved_folders: list[dict] = []
    moved_clips: list[dict] = []
    pruned_headless_bins: list[dict] = []
    skipped: list[dict] = []

    try:
        pre_bin = _find_subfolder(root, PRE_TRANSLATION_BIN)
        if pre_bin is None:
            pre_bin = _ensure_subfolder(pool, root, PRE_TRANSLATION_BIN)
            created_bins.append(PRE_TRANSLATION_BIN)
        post_bin = _find_subfolder(root, POST_TRANSLATION_BIN)
        if post_bin is None:
            post_bin = _ensure_subfolder(pool, root, POST_TRANSLATION_BIN)
            created_bins.append(POST_TRANSLATION_BIN)

        # 1. Normalize loose clips and timelines directly under Master/
        for clip in _safe_list(root.GetClipList()):
            cname = str(clip.GetName() or '').strip()
            if _is_timeline_clip(clip, timeline_names):
                if is_pre_translation_timeline_name(cname):
                    if pool.MoveClips([clip], pre_bin):
                        moved_timelines.append({'timeline': cname, 'from': root.GetName(), 'to': PRE_TRANSLATION_BIN})
                elif is_post_translation_timeline_name(cname) or cname in set(current_timeline_names or ()):
                    lang = detect_language_from_timeline_name(cname) or fallback_lang
                    if lang:
                        lbin = _ensure_language_folder(pool, post_bin, lang)
                        if pool.MoveClips([clip], lbin):
                            moved_timelines.append({'timeline': cname, 'from': root.GetName(), 'to': lbin.GetName()})
                    else:
                        skipped.append({'kind': 'timeline', 'name': cname, 'reason': 'unknown-language'})
                else:
                    if pool.MoveClips([clip], pre_bin):
                        moved_timelines.append({'timeline': cname, 'from': root.GetName(), 'to': PRE_TRANSLATION_BIN})
            else:
                lang = detect_language_from_file_path(_clip_path(clip) or cname)
                if lang:
                    lbin = _ensure_language_folder(pool, post_bin, lang)
                    assets = _ensure_subfolder(pool, lbin, ASSETS_BIN)
                    if pool.MoveClips([clip], assets):
                        moved_clips.append({'clip': cname, 'from': root.GetName(), 'to': f'{lbin.GetName()}/{ASSETS_BIN}'})
                else:
                    if pool.MoveClips([clip], pre_bin):
                        moved_clips.append({'clip': cname, 'from': root.GetName(), 'to': PRE_TRANSLATION_BIN})

        # 2. Normalize loose subfolders directly under Master/
        for sf in _safe_list(root.GetSubFolderList()):
            sname = str(sf.GetName() or '').strip()
            if sname in (PRE_TRANSLATION_BIN, POST_TRANSLATION_BIN):
                continue
            if sname in PRE_TRANSLATION_SUBBINS:
                if _move_folder_or_merge(pool, sf, pre_bin):
                    moved_folders.append({'folder': sname, 'from': root.GetName(), 'to': PRE_TRANSLATION_BIN})
                continue
            canon_lang = _ALIAS_TO_CANONICAL.get(sname.casefold())
            if canon_lang:
                target_lang = _ensure_language_folder(pool, post_bin, canon_lang)
                if target_lang is not sf:
                    if _move_folder_or_merge(pool, sf, post_bin):
                        moved_folders.append({'folder': sname, 'from': root.GetName(), 'to': POST_TRANSLATION_BIN})
                continue
            if is_headless_bin_name(sname):
                inferred = _detect_folder_language(sf, timeline_names, fallback_lang=fallback_lang)
                _hoist_timelines_from_tree(
                    pool,
                    sf,
                    post_bin=post_bin,
                    pre_bin=pre_bin,
                    timeline_names=timeline_names,
                    fallback_lang=inferred,
                    moved_timelines=moved_timelines,
                )
                has_tl = _folder_has_any_timeline(sf, timeline_names)
                has_ref = _folder_has_any_referenced_clip(sf, used_uids, timeline_names)
                if not has_tl and sname not in protected_names and (
                    _folder_is_empty(sf) or (prune_unreferenced_headless_bins and not has_ref)
                ):
                    clip_cnt = len(_safe_list(sf.GetClipList()))
                    if pool.DeleteFolders([sf]):
                        pruned_headless_bins.append({'folder': sname, 'clips': clip_cnt, 'from': root.GetName()})
                elif inferred:
                    lbin = _ensure_language_folder(pool, post_bin, inferred)
                    assets = _ensure_subfolder(pool, lbin, ASSETS_BIN)
                    if _move_folder_or_merge(pool, sf, assets):
                        moved_folders.append({'folder': sname, 'from': root.GetName(), 'to': f'{lbin.GetName()}/{ASSETS_BIN}'})
                else:
                    skipped.append({'kind': 'folder', 'name': sname, 'reason': 'unknown-language'})
            else:
                skipped.append({'kind': 'folder', 'name': sname, 'reason': 'user-root-folder-preserved'})

        # 3. Normalize inside 口型翻译后/<语种>/
        for lbin in _safe_list(post_bin.GetSubFolderList()):
            lname = str(lbin.GetName() or '').strip()
            canon_lang = canonical_language_name(lname) or lname
            assets_bin = _find_subfolder(lbin, ASSETS_BIN)

            # Move loose non-timeline clips in <语种>/ root into <语种>/素材/
            loose_non_tls = [
                c for c in _safe_list(lbin.GetClipList())
                if not _is_timeline_clip(c, timeline_names)
            ]
            if loose_non_tls:
                assets_bin = assets_bin or _ensure_subfolder(pool, lbin, ASSETS_BIN)
                if pool.MoveClips(loose_non_tls, assets_bin):
                    for c in loose_non_tls:
                        moved_clips.append({'clip': str(c.GetName() or ''), 'from': lname, 'to': f'{lname}/{ASSETS_BIN}'})

            # Move Headless ... bins sitting directly under <语种>/ into <语种>/素材/
            for sf in _safe_list(lbin.GetSubFolderList()):
                sname = str(sf.GetName() or '').strip()
                if sname == ASSETS_BIN:
                    continue
                if is_headless_bin_name(sname):
                    _hoist_timelines_from_tree(
                        pool,
                        sf,
                        post_bin=post_bin,
                        pre_bin=pre_bin,
                        timeline_names=timeline_names,
                        default_lang_bin=lbin,
                        fallback_lang=canon_lang,
                        moved_timelines=moved_timelines,
                    )
                    has_tl = _folder_has_any_timeline(sf, timeline_names)
                    has_ref = _folder_has_any_referenced_clip(sf, used_uids, timeline_names)
                    if not has_tl and sname not in protected_names and (
                        _folder_is_empty(sf) or (prune_unreferenced_headless_bins and not has_ref)
                    ):
                        clip_cnt = len(_safe_list(sf.GetClipList()))
                        if pool.DeleteFolders([sf]):
                            pruned_headless_bins.append({'folder': sname, 'clips': clip_cnt, 'from': lname})
                    else:
                        assets_bin = assets_bin or _ensure_subfolder(pool, lbin, ASSETS_BIN)
                        if _move_folder_or_merge(pool, sf, assets_bin):
                            moved_folders.append({'folder': sname, 'from': lname, 'to': f'{lname}/{ASSETS_BIN}'})

            # Hoist any timelines nested inside <语种>/素材/ and prune empty/0-ref Headless bins
            assets_bin = _find_subfolder(lbin, ASSETS_BIN)
            if assets_bin is not None:
                _hoist_timelines_from_tree(
                    pool,
                    assets_bin,
                    post_bin=post_bin,
                    pre_bin=pre_bin,
                    timeline_names=timeline_names,
                    default_lang_bin=lbin,
                    fallback_lang=canon_lang,
                    moved_timelines=moved_timelines,
                )
                for sf in _safe_list(assets_bin.GetSubFolderList()):
                    sname = str(sf.GetName() or '').strip()
                    if not is_headless_bin_name(sname) or sname in protected_names:
                        continue
                    has_tl = _folder_has_any_timeline(sf, timeline_names)
                    has_ref = _folder_has_any_referenced_clip(sf, used_uids, timeline_names)
                    if not has_tl and (
                        _folder_is_empty(sf) or (prune_unreferenced_headless_bins and not has_ref)
                    ):
                        clip_cnt = len(_safe_list(sf.GetClipList()))
                        if pool.DeleteFolders([sf]):
                            pruned_headless_bins.append({'folder': sname, 'clips': clip_cnt, 'from': f'{lname}/{ASSETS_BIN}'})
    finally:
        if original_bin is not None and callable(getattr(pool, 'SetCurrentFolder', None)):
            try:
                pool.SetCurrentFolder(original_bin)
            except Exception:
                pass

    adjusted = bool(created_bins or moved_timelines or moved_folders or moved_clips or pruned_headless_bins)
    return {
        'checked': True,
        'adjusted': adjusted,
        'created_bins': created_bins,
        'moved_timelines': moved_timelines,
        'moved_folders': moved_folders,
        'moved_clips': moved_clips,
        'pruned_headless_bins': pruned_headless_bins,
        'skipped': skipped,
    }
