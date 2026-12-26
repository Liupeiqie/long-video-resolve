"""Course (video_category=course) per-language Lotus Master dedication outro support.

Responsibilities (single owner):
1. Determine whether a content category requires a per-language dedication outro
   strictly by ``video_category`` (``course`` -> True; ``speech``/``lecture`` and
   ``qa`` -> False; no separate category for informal labels like 开示).
2. Resolve and persist the ``多语种莲师片尾16-9`` folder path before fine-edit starts
   (CLI ``--outro-dir``, handoff/course field, course-level ``outro-config.json``,
   ``silence-preferences.json``, or machine-level user config).
3. Detect legacy rough-cut Lotus Master outro middle inserts (e.g. ``念咒006`` /
   tail ``protected-mantra-*``) so 5.7/5.5 skip inserting them as middle inserts.
4. Locate the matching ``<语言名>莲师片尾16-9.mp4`` while ignoring macOS ``._*`` files.
5. Conform source media (e.g. 30 fps -> 50 fps CFR, 48 kHz stereo PCM .mov) into a
   deterministic cache so Resolve SDK import and frame-exact readback succeed.
6. Append the dedication outro strictly after ``main_frames`` (V1 + A1 linked,
   ``end = main_frames + outro_frames``, ``main_frames`` unchanged so V4 flyers
   and S1 subtitles end cleanly at main feature end with zero flyers on the outro).
"""
from copy import deepcopy
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import subprocess

from fine_runtime import bound_file, load, obs, record, require
from fine_content_category import canonical as canonical_category
from fine_media import probe, stream
from fine_timeline import media_row, rate_of, rebind
from fine_title_pack import canonical_locale

OUTRO_POLICY = 'course-dedication-outro-v1'
VIDEO_EXTENSIONS = frozenset(('.mp4', '.mov', '.mkv', '.m4v'))

# Canonical locale -> accepted Chinese language name prefixes in 多语种莲师片尾16-9.
LOCALE_OUTRO_ALIASES = {
    'id': ('印尼语', '印度尼西亚语'),
    'de': ('德语',),
    'fr': ('法语',),
    'it': ('意大利语',),
    'he': ('希伯来语',),
    'mg': ('马尔加什语', '马达加斯加语', '马达语'),
    'mn': ('蒙古语', '蒙语'),
    'my': ('缅甸语', '缅语'),
    'ta': ('泰米尔语',),
    'tr': ('土耳其语',),
    'uk': ('乌克兰语',),
}

_LOTUS_OUTRO_KEYWORDS = re.compile(
    r'莲师|回向|片尾|padmasambhava|guru\s*rinpoche|vajra\s*guru|benza\s*guru|嗡啊吽|班匝格热',
    re.IGNORECASE,
)


def is_outro_required(category, handoff=None, course=None):
    """Return True strictly for video_category='course'; False for 'speech'/'lecture' and 'qa'."""
    cat = canonical_category(category) if isinstance(category, str) else None
    if cat == 'course':
        return True
    if cat in ('lecture', 'qa'):
        return False
    # Respect locked video_category / content_route first
    for data in (handoff, (handoff or {}).get('binding') if isinstance(handoff, dict) else None, course):
        if not isinstance(data, dict):
            continue
        route = data.get('content_route')
        if isinstance(route, dict):
            vcat = str(route.get('video_category') or '').strip().casefold()
            if vcat in ('speech', 'qa', 'course'):
                return vcat == 'course'
        vcat = str(data.get('video_category') or '').strip().casefold()
        if vcat in ('speech', 'qa', 'course'):
            return vcat == 'course'
    for data in (handoff, (handoff or {}).get('binding') if isinstance(handoff, dict) else None, course):
        if not isinstance(data, dict):
            continue
        for key in ('content_category', 'content'):
            c = canonical_category(data.get(key))
            if c in ('lecture', 'qa', 'course'):
                return c == 'course'
    return False


def is_legacy_lotus_outro_insert(insert_row):
    """Identify rough-cut Lotus Master outro inserts that must no longer be added as middle inserts.

    Only matches tail inserts (``after.cue_id is None`` or explicit ``is_tail_outro``)
    whose metadata indicates Lotus Master mantra / dedication outro, so mid-video
    chanting inserts (e.g. 念咒001–念咒005 with a following subtitle cue) are preserved.
    """
    if not isinstance(insert_row, dict):
        return False
    after = insert_row.get('after')
    is_tail = (
        insert_row.get('is_tail_outro') is True
        or (isinstance(after, dict) and after.get('cue_id') is None)
    )
    if not is_tail:
        return False
    event_id = str(insert_row.get('event_id') or '')
    protected_kind = str(insert_row.get('protected_audio_kind') or '').strip().casefold()
    text_blob = ' '.join(
        str(insert_row.get(k) or '')
        for k in ('event_id', 'asset_id', 'name', 'reason', 'note')
    )
    if protected_kind == 'mantra' or 'mantra' in event_id.lower():
        return True
    if _LOTUS_OUTRO_KEYWORDS.search(text_blob):
        return True
    return False


def legacy_lotus_outro_insert_ids(handoff):
    """Return sorted event_ids of rough-cut Lotus Master outro inserts in a handoff."""
    if not isinstance(handoff, dict):
        return []
    return sorted({
        str(row['event_id'])
        for row in (handoff.get('inserts') or ())
        if isinstance(row, dict) and row.get('event_id') and is_legacy_lotus_outro_insert(row)
    })


def course_outro_config_path(handoff_path):
    """Course-level shared outro-config.json next to per-language fine-edit dirs."""
    path = Path(handoff_path).resolve()
    # Layout: <course>/临时/<content>/fine-edit/<language>/handoff.json
    # Or local intake: <course>/临时/<content>/fine-edit/<language>/handoffs/<rev>/handoff.json
    parent = path.parent
    if parent.parent.name == 'handoffs':
        return parent.parent.parent.parent / 'outro-config.json'
    return parent.parent / 'outro-config.json'


def user_outro_config_path():
    """Optional user-level dedication outro config path (overridable via env for test isolation)."""
    override = os.environ.get('LV_DEDICATION_OUTRO_CONFIG')
    if override is not None:
        return Path(override) if override.strip() else None
    return Path.home() / '.config' / 'resolve-fine' / 'dedication-outro.json'


def _read_config_dir(path):
    if path is None or not path.is_file():
        return None
    try:
        data = load(path)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get('outro_dir') or data.get('dedication_outro_dir')
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip())
    return None


def save_course_outro_config(handoff_path, outro_dir):
    """Persist validated outro directory at course level so sibling languages reuse it automatically."""
    target = course_outro_config_path(handoff_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'policy': OUTRO_POLICY,
        'outro_dir': str(Path(outro_dir).resolve()),
    }
    obs.atomic(target, payload)
    return record(target)


def save_user_outro_config(outro_dir):
    """Persist validated outro directory at machine/user level so future courses need not ask again."""
    target = user_outro_config_path()
    if target is None:
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'policy': OUTRO_POLICY,
        'outro_dir': str(Path(outro_dir).resolve()),
    }
    obs.atomic(target, payload)
    return record(target)


def resolve_legacy_outro_deletion_spans(handoff, source_reference, snapshot):
    """Map skipped mode='replace' legacy Lotus Master outro inserts onto snapshot V1 frames for 5.5 removal.

    Prevents double Lotus Master outros when the HeyGen return video still contains the
    original Chinese Lotus Master mantra outro at its tail.
    """
    skipped_ids = set(legacy_lotus_outro_insert_ids(handoff))
    if not skipped_ids or not isinstance(source_reference, dict):
        return []
    inserts_by_id = {
        str(row['event_id']): row
        for row in (handoff.get('inserts') or ())
        if isinstance(row, dict) and row.get('event_id')
    }
    seg_by_ord = {
        int(seg['ordinal']): seg
        for seg in (handoff.get('segments') or ())
        if isinstance(seg, dict) and seg.get('ordinal') is not None
    }
    v1_clips = [r for r in (snapshot.get('tracks') or {}).get('video') or () if r.get('track') == 1]
    spans = []
    for event in source_reference.get('restoration_required') or ():
        eid = str(event.get('event_id') or '')
        if eid not in skipped_ids:
            continue
        ins = inserts_by_id.get(eid) or {}
        if ins.get('mode', 'replace') != 'replace':
            continue
        rf = event.get('return_frames')
        if not (isinstance(rf, list) and len(rf) == 2 and rf[0] < rf[1]):
            continue
        seg = seg_by_ord.get(int(event.get('ordinal', 0)))
        if not seg or not seg.get('video'):
            continue
        returned = bound_file(seg['video'])
        a, b = int(rf[0]), int(rf[1])
        mapped_parts = []
        for clip in v1_clips:
            if not clip.get('path') or Path(clip['path']).resolve() != returned:
                continue
            left = max(a, int(clip['src']))
            right = min(b, int(clip['src']) + int(clip['end']) - int(clip['start']))
            if left < right:
                base = int(clip['start']) - int(clip['src'])
                mapped_parts.append([left + base, right + base])
        if mapped_parts:
            lo = min(p[0] for p in mapped_parts)
            hi = max(p[1] for p in mapped_parts)
            if lo < hi:
                spans.append({
                    'deletion_id': f'legacy-lotus-outro-{eid}',
                    'event_id': eid,
                    'frames': [lo, hi],
                    'reason': '课程类（video_category=course）跳过旧版莲师中插并切除回片残留旧片尾，改由正片后追加多语种回向片尾',
                })
    return spans


def resolve_outro_dir(handoff, course=None, *, explicit_dir=None, handoff_path=None, preferences_data=None):
    """Resolve the 多语种莲师片尾16-9 folder path in precedence order.

    Returns ``(Path | None, source_label | None)``.
    """
    if explicit_dir is not None and str(explicit_dir).strip():
        return Path(explicit_dir), 'cli'
    for label, data in (('handoff', handoff), ('course', course), ('silence-preferences', preferences_data)):
        if isinstance(data, dict):
            raw = data.get('dedication_outro_dir') or data.get('outro_dir')
            if isinstance(raw, str) and raw.strip():
                return Path(raw.strip()), label
    if handoff_path is not None:
        cfg = _read_config_dir(course_outro_config_path(handoff_path))
        if cfg is not None:
            return cfg, 'course-outro-config'
    user_cfg = _read_config_dir(user_outro_config_path())
    if user_cfg is not None:
        return user_cfg, 'user-outro-config'
    return None, None


def _language_prefixes(language, language_code=None):
    prefixes = []
    locale = None
    for candidate in (language_code, language):
        if not candidate:
            continue
        try:
            locale = canonical_locale(str(candidate))
            break
        except ValueError:
            pass
    if locale and locale in LOCALE_OUTRO_ALIASES:
        prefixes.extend(LOCALE_OUTRO_ALIASES[locale])
    if language and str(language).strip():
        raw = str(language).strip()
        if raw not in prefixes:
            prefixes.insert(0, raw)
    return prefixes, locale


def resolve_outro_file(outro_dir, language, language_code=None):
    """Locate the unique target-language Lotus Master dedication outro video in ``outro_dir``.

    Ignores hidden files and macOS AppleDouble ``._*`` sidecar files.
    """
    directory = Path(outro_dir)
    require(directory.is_dir(), f'片尾回向素材目录不存在：{directory}')
    candidates = [
        p for p in sorted(directory.iterdir(), key=lambda x: x.name)
        if p.is_file()
        and not p.name.startswith('.')
        and not p.name.startswith('._')
        and p.suffix.lower() in VIDEO_EXTENSIONS
    ]
    prefixes, _ = _language_prefixes(language, language_code)
    require(prefixes, f'无法识别目标语种以匹配莲师片尾素材：{language!r} / {language_code!r}')

    # Pass 1: exact canonical pattern "<语言>莲师片尾16-9.<ext>"
    exact = [
        p for p in candidates
        if any(p.stem.casefold() == f'{pref}莲师片尾16-9'.casefold() for pref in prefixes)
    ]
    if len(exact) == 1:
        return exact[0]
    require(len(exact) <= 1, f'目录 {directory} 中存在多个匹配的 {language} 莲师片尾文件：{[p.name for p in exact]}')

    # Pass 2: prefix match "<语言>*片尾*" or "<语言>*回向*"
    prefixed = [
        p for p in candidates
        if any(p.stem.casefold().startswith(pref.casefold()) for pref in prefixes)
        and ('片尾' in p.stem or '回向' in p.stem or '莲师' in p.stem)
    ]
    if len(prefixed) == 1:
        return prefixed[0]
    require(len(prefixed) <= 1, f'目录 {directory} 中存在多个候选的 {language} 片尾文件：{[p.name for p in prefixed]}')
    raise ValueError(
        f'目录 {directory} 中未找到 {language}（{language_code or ""}）对应的莲师片尾回向素材'
        f'（期望文件名如 {prefixes[0]}莲师片尾16-9.mp4）'
    )


def _rate_tag(rate):
    frac = Fraction(rate)
    return str(frac.numerator) if frac.denominator == 1 else f'{frac.numerator}_{frac.denominator}'


def conform_outro_media(rt, source_path, *, target_rate, target_resolution, cache_dir, language='', language_code=''):
    """Ensure the dedication outro matches timeline fps/resolution/48kHz stereo PCM for frame-exact Resolve import."""
    source_path = Path(source_path).resolve()
    require(source_path.is_file(), f'片尾回向素材不存在：{source_path}')
    src_ref = record(source_path)
    target_rate = Fraction(target_rate)
    width, height = int(target_resolution[0]), int(target_resolution[1])

    info = probe(rt, source_path)
    video = stream(info, 'video')
    audio = stream(info, 'audio')
    src_fps = Fraction(video['avg_frame_rate'])
    src_w, src_h = int(video['width']), int(video['height'])
    src_sr = int(audio['sample_rate'])
    src_ch = int(audio['channels'])
    src_frames = int(video.get('nb_read_frames') or video.get('nb_frames') or 0)

    needs_conform = not (
        src_fps == target_rate
        and (src_w, src_h) == (width, height)
        and src_sr == 48000
        and src_ch == 2
        and src_frames > 0
    )

    if not needs_conform:
        return {
            'policy': OUTRO_POLICY,
            'language': language,
            'language_code': language_code,
            'source': src_ref,
            'media': src_ref,
            'conformed': False,
            'frames': src_frames,
            'rate': str(target_rate),
            'resolution': [width, height],
            'gain_db': 0.0,
        }

    cache_root = Path(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)
    safe_stem = re.sub(r'[<>:"/\\|?*]+', '_', source_path.stem)
    out_path = cache_root / f'{safe_stem}-{src_ref["sha256"][:12]}-{width}x{height}-{_rate_tag(target_rate)}fps.mov'
    receipt_path = out_path.with_suffix('.json')

    if out_path.is_file() and receipt_path.is_file():
        cached = load(receipt_path)
        if (isinstance(cached, dict)
                and cached.get('policy') == OUTRO_POLICY
                and (cached.get('source') or {}).get('sha256') == src_ref['sha256']
                and cached.get('rate') == str(target_rate)
                and cached.get('resolution') == [width, height]
                and int(cached.get('frames') or 0) > 0):
            try:
                bound_file(cached['media'])
                return {**cached, 'language': language, 'language_code': language_code}
            except (OSError, ValueError):
                pass

    ffmpeg = rt.render_environment['ffmpeg']['path']
    vf_parts = []
    if (src_w, src_h) != (width, height):
        vf_parts.append(
            f'scale={width}:{height}:force_original_aspect_ratio=decrease,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black'
        )
    vf_parts.append(f'fps={target_rate.numerator}/{target_rate.denominator}')
    tmp_path = out_path.with_name(out_path.stem + '.tmp.mov')
    cmd = [
        ffmpeg, '-nostdin', '-v', 'error', '-y',
        '-i', str(source_path),
        '-map', '0:v:0', '-map', '0:a:0',
        '-vf', ','.join(vf_parts),
        '-c:v', 'libx264', '-crf', '14', '-preset', 'medium', '-pix_fmt', 'yuv420p',
        '-vsync', 'cfr',
        '-c:a', 'pcm_s24le', '-ar', '48000', '-ac', '2',
        '-movflags', '+faststart',
        str(tmp_path),
    ]
    subprocess.run(cmd, check=True)
    os.replace(tmp_path, out_path)

    out_info = probe(rt, out_path)
    out_video = stream(out_info, 'video')
    out_audio = stream(out_info, 'audio')
    out_frames = int(out_video['nb_read_frames'])
    require(
        Fraction(out_video['avg_frame_rate']) == target_rate
        and int(out_video['width']) == width
        and int(out_video['height']) == height
        and int(out_audio['sample_rate']) == 48000
        and int(out_audio['channels']) == 2
        and out_frames > 0,
        f'片尾回向素材转码校验失败：{out_path}',
    )
    meta = {
        'policy': OUTRO_POLICY,
        'language': language,
        'language_code': language_code,
        'source': src_ref,
        'media': record(out_path),
        'conformed': True,
        'source_rate': str(src_fps),
        'source_resolution': [src_w, src_h],
        'frames': out_frames,
        'rate': str(target_rate),
        'resolution': [width, height],
        'gain_db': 0.0,
    }
    obs.atomic(receipt_path, meta)
    return meta


def append_outro_to_snapshot(snapshot, outro_meta):
    """Append the dedication outro clip onto V1 & A1 strictly after ``main_frames``.

    - ``snapshot['main_frames']`` is preserved unchanged so V4 flyers and S1 subtitles
      remain strictly bounded to ``[0, main_frames)`` (片尾回向无飞标、无字幕).
    - ``snapshot['end']`` becomes ``main_frames + outro_frames``.
    - Idempotent: re-calling replaces any prior ``is_dedication_outro`` clip cleanly.
    """
    require(isinstance(outro_meta, dict) and outro_meta.get('policy') == OUTRO_POLICY,
            '缺少有效的片尾回向素材元数据')
    media_path = bound_file(outro_meta['media'])
    outro_frames = int(outro_meta['frames'])
    require(outro_frames > 0, '片尾回向素材帧数必须为正整数')
    snap_rate = rate_of(snapshot)
    require(Fraction(outro_meta['rate']) == snap_rate,
            f'片尾回向素材帧率 {outro_meta["rate"]} 与时间线帧率 {snap_rate} 不符')

    model = deepcopy(snapshot)
    main_end = int(model['main_frames'])
    gain_db = float(outro_meta.get('gain_db', 0.0))

    # Strip any prior outro clip if re-applied (idempotent)
    model['tracks']['video'] = [
        r for r in model['tracks']['video'] if not r.get('is_dedication_outro')
    ]
    model['tracks']['audio'] = [
        r for r in model['tracks']['audio'] if not r.get('is_dedication_outro')
    ]

    v_clip = media_row(media_path, main_end, main_end + outro_frames, 0, 1)
    v_clip['audio_links'] = [[main_end, main_end + outro_frames]]
    v_clip['is_dedication_outro'] = True
    a_clip = media_row(media_path, main_end, main_end + outro_frames, 0, 1)
    a_clip['gain_db'] = gain_db
    a_clip['fade_in_frames'] = 0
    a_clip['fade_out_frames'] = 0
    a_clip['is_dedication_outro'] = True

    model['tracks']['video'].append(v_clip)
    model['tracks']['video'].sort(key=lambda r: (r['track'], r['start']))
    model['tracks']['audio'].append(a_clip)
    model['tracks']['audio'].sort(key=lambda r: (r['track'], r['start']))
    model['end'] = main_end + outro_frames
    model['dedication_outro'] = {
        **outro_meta,
        'frames_range': [main_end, main_end + outro_frames],
    }
    return rebind(model)
