#!/usr/bin/env python3
"""Two-level entry router (category x subprofile) and difficulty-tier policy loader for long-video-headless.

Categories:
  - speech: speech.interpreted (Tier H), speech.hosted_direct (Tier M), speech.solo_direct (Tier L)
  - qa:     qa.interpreted (Tier H), qa.direct_dialogue (Tier M), qa.card_reading (Tier L)
  - course: course.standard (Tier L), course.ppt_heavy (Tier L)

Backward compatible with legacy course.json manifests that only carry `content` + `interpretation`.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = SKILL_ROOT / 'assets' / 'profiles'

from content_contract import (VALID_CATEGORIES, SUBPROFILES_BY_CATEGORY, ALL_SUBPROFILES,
                              CONTENT_CONTRACTS, canonical_category, classify_filename_category,
                              resolve_content_route)

# Bilingual/Chinese subtitle clues for subtitled Tibetan recitation / liturgy / mantra
SUBTITLED_TIBETAN_CLUE_PATTERNS = (
    re.compile(r'[\u0F00-\u0FFF]{2,}'),  # Tibetan Unicode block directly in subtitle
    re.compile(r'(?:南无|顶礼|皈依|祈请|嗡|班杂|班匝|萨埵|吽|梭哈|玛尼|叭美|阿弥陀佛|咒语|念诵|仪轨|回向偈|发心偈|课诵|根本颂)'),
    re.compile(r'^[（(【\[]?(?:藏文|藏语|诵经|念诵|唱诵|咒|偈颂)'),
)

# Deictic / demonstrative subtitle clues for strict_deictic special gesture capture (course/solo)
DEICTIC_GESTURE_PATTERNS = (
    re.compile(r'(?:看这里|看这|你看|大家看|这张图|这个图|屏幕|幻灯片|PPT|视频|上面|下面|左边|右边|举起|拿这个|比喻|第一|第二|第三|一二三|手势|黑板|白板|写一下)'),
)

# Audio-only / caption-assisted audience interaction clues (when course has no audience camera)
NO_AUDIENCE_CAM_INTERACTION_PATTERNS = (
    re.compile(r'(?:听得见吗|听清了吗|大家觉得|你们觉得|是不是|对不对|同意吗|有没有|懂了吗|明白了吗|一起念|跟我念|大家笑|哈哈|鼓掌)'),
)


def _profile_path(subprofile: str) -> Path:
    if subprofile not in ALL_SUBPROFILES:
        raise ValueError(f'未知视频子类策略：{subprofile!r}；可选：{", ".join(ALL_SUBPROFILES)}')
    cat, name = subprofile.split('.', 1)
    path = PROFILES_DIR / cat / f'{name}.json'
    if not path.is_file():
        raise FileNotFoundError(f'缺少策略配置文件：{path}')
    return path


def load_profile(subprofile: str) -> dict[str, Any]:
    path = _profile_path(subprofile)
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('subprofile') != subprofile:
        raise ValueError(f'策略文件 {path} 中的 subprofile 与文件名不符')
    contract = CONTENT_CONTRACTS[subprofile]
    if data.get('category') != contract['video_category'] or data.get('enable_interpretation_pipeline') != contract['allow_interpretation_cuts'] or data.get('enable_stage3_residual') != contract['allow_interpretation_cuts']:
        raise ValueError(f'Profile routing drift: {subprofile}')
    for key, value in contract.items():
        if data.get(key) != value:
            raise ValueError(f'Profile contract drift: {subprofile}.{key}')
    return data


def resolve_profile(
    course_or_intake: dict[str, Any] | Path | str | None = None,
    *,
    category: str | None = None,
    subprofile: str | None = None,
    interpretation: str | None = None,
) -> dict[str, Any]:
    """Resolve the active two-level profile with full backward compatibility for legacy course.json."""
    doc: dict[str, Any] = {}
    if isinstance(course_or_intake, (Path, str)):
        p = Path(course_or_intake)
        if p.is_file():
            doc = json.loads(p.read_text(encoding='utf-8-sig'))
    elif isinstance(course_or_intake, dict):
        doc = course_or_intake

    # Only the legacy profile reader retains its historical empty-document fallback.
    # Production entry points require a locked route; filename candidates use their own parser.
    route = resolve_content_route(doc, required=False, video_category=category,
                                  video_subprofile=subprofile, interpretation=interpretation)
    if route:
        return load_profile(route['video_subprofile'])
    return load_profile('speech.hosted_direct' if interpretation == 'absent' else 'speech.interpreted')


def detect_subtitled_tibetan_recitation_clues(cues: list[Any]) -> list[dict[str, Any]]:
    """Detect cues that may contain subtitled Tibetan recitation/liturgy/mantra for fine-edit AV replacement."""
    clues = []
    for c in cues:
        def field(name, default=None):
            return c.get(name, default) if isinstance(c, dict) else getattr(c, name, default)
        cid = str(field('id', field('cue_id', '')))
        start = int(field('start', field('start_frame', 0)))
        end = int(field('end', field('end_frame', 0)))
        lines = field('lines')
        text = ' '.join(str(x).strip() for x in lines) if lines is not None else str(field('text', '')).strip()
        if not text:
            continue
        matched = [pat.pattern for pat in SUBTITLED_TIBETAN_CLUE_PATTERNS if pat.search(text)]
        if matched:
            clues.append({
                'cue_id': cid,
                **({'source_frames': [start, end],
                    'start_ms': round(field('start_s') * 1000) if field('start_s') is not None else None,
                    'end_ms': round(field('end_s') * 1000) if field('end_s') is not None else None}
                   if isinstance(c, dict) and ('text' in c or 'start_frame' in c)
                   else {'start_ms': start, 'end_ms': end}),
                'text': text[:120],
                'has_subtitle': True,
                'protected_audio_kind': 'tibetan_recitation',
                'restore_mode': 'replace_av_keep_subtitle',
                'matched_patterns': matched,
            })
    return clues


def detect_deictic_gesture_clues(cues: list[Any]) -> list[dict[str, Any]]:
    """Find subtitle cues mentioning explicit visual references/gestures for strict_deictic mode."""
    clues = []
    for c in cues:
        cid = str(getattr(c, 'id', c.get('id') if isinstance(c, dict) else ''))
        start = int(getattr(c, 'start', c.get('start', 0) if isinstance(c, dict) else 0))
        end = int(getattr(c, 'end', c.get('end', 0) if isinstance(c, dict) else 0))
        lines = getattr(c, 'lines', c.get('lines', ()) if isinstance(c, dict) else ())
        text = ' '.join(str(x).strip() for x in lines if str(x).strip())
        if any(pat.search(text) for pat in DEICTIC_GESTURE_PATTERNS):
            clues.append({'cue_id': cid, 'start_ms': start, 'end_ms': end, 'text': text[:120]})
    return clues


def detect_audio_interaction_clues(cues: list[Any]) -> list[dict[str, Any]]:
    """Find subtitle cues indicating likely off-camera audience interaction or laughter in fixed-cam courses."""
    clues = []
    for c in cues:
        cid = str(getattr(c, 'id', c.get('id') if isinstance(c, dict) else ''))
        start = int(getattr(c, 'start', c.get('start', 0) if isinstance(c, dict) else 0))
        end = int(getattr(c, 'end', c.get('end', 0) if isinstance(c, dict) else 0))
        lines = getattr(c, 'lines', c.get('lines', ()) if isinstance(c, dict) else ())
        text = ' '.join(str(x).strip() for x in lines if str(x).strip())
        if any(pat.search(text) for pat in NO_AUDIENCE_CAM_INTERACTION_PATTERNS):
            clues.append({'cue_id': cid, 'start_ms': start, 'end_ms': end, 'text': text[:120]})
    return clues


def recommend_profile_from_probe(
    video_path: Path | str,
    srt_path: Path | str,
    *,
    cues: list[Any] | None = None,
    has_interpretation_hint: bool | None = None,
) -> dict[str, Any]:
    """Recommend video_category, video_subprofile and difficulty_tier from filename and subtitle heuristics."""
    vname = Path(video_path).name
    sname = Path(srt_path).name
    joined = f'{vname} {sname}'
    reasons = []

    cat = classify_filename_category(joined)
    conflicts = []
    if cat == 'ambiguous_mixed':
        return {'recommended_category': cat, 'recommended_subprofile': None,
                'display_name': '演讲/问答混合待确认', 'difficulty_tier': None,
                'recommendation_reason': '文件名同时命中演讲与问答',
                'conflicts': [{'kind': 'ambiguous_mixed', 'options': ['speech', 'qa']}],
                'needs_confirmation': True, 'subtitled_tibetan_clues_count': 0,
                'subtitled_tibetan_clues_preview': []}
    reasons.append(f'文件名显式问答/演讲优先；其余默认课程：{cat}')
    if cat == 'course' and has_interpretation_hint is True:
        conflicts.append({'kind': 'course_with_interpretation', 'options': ['speech.interpreted', 'qa.interpreted', 'course.standard']})
    if has_interpretation_hint is None:
        conflicts.append({'kind': 'interpretation_evidence_missing', 'options': ['present', 'absent']})

    if cat == 'qa':
        sub = 'qa.direct_dialogue' if has_interpretation_hint is False else 'qa.interpreted'
    elif cat == 'course':
        if re.search(r'(?:ppt|课件|幻灯片|录屏)', joined, re.I):
            sub = 'course.ppt_heavy'
            reasons.append('文件名含 PPT/课件特征，推荐 course.ppt_heavy')
        else:
            sub = 'course.standard'
    else:
        sub = 'speech.hosted_direct' if has_interpretation_hint is False else 'speech.interpreted'

    prof = load_profile(sub)
    tibetan_clues = detect_subtitled_tibetan_recitation_clues(cues or [])
    if tibetan_clues:
        reasons.append(f'检出 {len(tibetan_clues)} 条疑似有字幕藏文念诵/仪轨线索（精剪需原声画替换并保留字幕）')
    return {
        'conflicts': conflicts,
        'needs_confirmation': bool(conflicts),
        'recommended_category': prof['category'],
        'recommended_subprofile': prof['subprofile'],
        'display_name': prof['display_name'],
        'difficulty_tier': prof['difficulty_tier'],
        'recommendation_reason': '；'.join(reasons),
        'subtitled_tibetan_clues_count': len(tibetan_clues),
        'subtitled_tibetan_clues_preview': tibetan_clues[:10],
    }


def prompt_guidance_for_profile(profile: dict[str, Any]) -> str:
    """Format concise category-specific instructions for multimodal perception workers."""
    focus = profile.get('prompt_focus') or []
    lines = [
        f"【当前视频路由】大类={profile.get('category')} / 子类={profile.get('subprofile')}（{profile.get('display_name')}，难度档位 Tier {profile.get('difficulty_tier')}）",
    ]
    for idx, item in enumerate(focus, 1):
        lines.append(f"  {idx}. {item}")
    return '\n'.join(lines)
