#!/usr/bin/env python3
"""Single Source of Truth for editorial rules across long-video-headless.

Centralizes:
  1. Language config resolution (`languages`, `source_languages`, `source-languages.json`, str/dict/list)
  2. Protected non-dub audio taxonomy & safe Tibetan/mantra classification (P0-10, P0-11)
  3. Five-factor repeat-interpretation auto-delete eligibility guard (Step 3)
  4. Unified flash-cut thresholds
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any


FLASH_CUT_MIN_S = 0.50
TRUNCATED_FLASH_CUT_MIN_S = 0.60

PROTECTED_AUDIO_KINDS = (
    'tibetan_recitation',
    'mantra',
    'applause',
    'laughter',
    'music_or_bell',
    'other_ambient',
)

PROTECTED_MARKER_LABELS = {
    'tibetan_recitation': '藏文念诵（不配音·保留原声）',
    'mantra': '念咒（不配音·保留原声）',
    'tibetan_and_mantra': '藏文念诵与念咒（不配音·保留原声）',
    'applause': '现场掌声（不配音）',
    'laughter': '现场笑声（不配音）',
    'music_or_bell': '法器与现场音乐（不配音）',
    'other_ambient': '现场原声（不配音）',
}

_LANG_ALIASES = {
    'chinese': 'zh', 'mandarin': 'zh', 'zh-cn': 'zh', 'zh-tw': 'zh', 'zh-hans': 'zh', 'zh-hant': 'zh', 'cmn': 'zh', '中文': 'zh', '汉语': 'zh',
    'english': 'en', 'en-us': 'en', 'en-gb': 'en', 'eng': 'en', '英文': 'en', '英语': 'en',
    'tibetan': 'bo', 'bod': 'bo', 'tib': 'bo', '藏文': 'bo', '藏语': 'bo',
    'sanskrit': 'sa', 'san': 'sa', '梵文': 'sa', '梵语': 'sa',
    'japanese': 'ja', 'jpn': 'ja', '日语': 'ja',
    'korean': 'ko', 'kor': 'ko', '韩语': 'ko',
    'french': 'fr', 'fra': 'fr', '法语': 'fr',
    'german': 'de', 'deu': 'de', '德语': 'de',
    'spanish': 'es', 'spa': 'es', '西班牙语': 'es',
}

_MANTRA_RE = re.compile(
    r'(mantra|dharani|dhāraṇī|om\s+mani|om\s+ah\s+hum|om\s+tare|vajrasattva|namo\s+buddh|namo\s+guru|'
    r'念咒|心咒|真言|陀罗尼|嗡玛尼|嗡嘛呢|嗡班杂|嗡阿吽|百字明|金刚萨埵|绿度母心咒|莲师心咒|咒语)',
    re.IGNORECASE,
)
_RECITATION_RE = re.compile(
    r'(tibetan\s+recit|tibetan\s+chant|tibetan\s+prayer|tibetan\s+verse|sanskrit\s+refuge|sutra\s+recit|'
    r'chanting|reciting|recitation|prayer|dedication|refuge\s+verse|seven[- ]line|'
    r'藏文念诵|藏语念诵|念诵|诵经|念经|经文念诵|颂词|偈颂|祈祷文|回向偈|回向文|皈依偈|发心偈|七支供|仪轨|课诵)',
    re.IGNORECASE,
)
_APPLAUSE_RE = re.compile(r'(applause|clapping|clap|掌声|鼓掌)', re.IGNORECASE)
_LAUGHTER_RE = re.compile(r'(laughter|laughing|chuckle|giggle|笑声|发笑|大笑|哄笑)', re.IGNORECASE)
_MUSIC_RE = re.compile(r'(music|bell|chime|singing\s+bowl|gong|bgm|音乐|法器|铃声|引磬|敲钟)', re.IGNORECASE)
_LECTURER_PROMPT_TRANSLATE_RE = re.compile(
    r'(你翻译一下|请翻译一下|帮我翻译|翻译一下好吧|翻译给她|翻译给他|translate\s+this|please\s+translate)',
    re.IGNORECASE,
)
_TIBETAN_SCRIPT_RE = re.compile(r'[\u0F00-\u0FFF]')


def normalize_lang_code(val: Any) -> str:
    """Normalize a single language code/name/dict to lowercase short ISO code."""
    if isinstance(val, dict):
        for k in ('code', 'lang', 'language', 'name'):
            if val.get(k):
                return normalize_lang_code(val[k])
        return ''
    if not isinstance(val, str):
        return ''
    s = val.strip().lower()
    if not s or s in ('none', 'null', 'unknown', 'n/a'):
        return ''
    if s in _LANG_ALIASES:
        return _LANG_ALIASES[s]
    # Strip region suffix (e.g. en-us -> en)
    if '-' in s and s.split('-', 1)[0] in ('zh', 'en', 'bo', 'sa', 'ja', 'ko', 'fr', 'de', 'es'):
        return s.split('-', 1)[0]
    return s


def normalize_lang_list(val: Any) -> list[str]:
    """Normalize str / dict / list / slash-separated language value into deduplicated ISO code list."""
    out: list[str] = []
    if isinstance(val, (list, tuple, set)):
        for item in val:
            for code in normalize_lang_list(item):
                if code and code not in out:
                    out.append(code)
    elif isinstance(val, dict):
        code = normalize_lang_code(val)
        if code:
            out.append(code)
    elif isinstance(val, str):
        for part in re.split(r'[/,;|]+', val):
            code = normalize_lang_code(part)
            if code and code not in out:
                out.append(code)
    return out


def resolve_course_languages(course: dict | None, run_dir: Path | None = None) -> dict:
    """Single source of truth for resolving lecturer / interpreter / subtitle languages.

    Reads `run_dir/source-languages.json`, `course['source_languages']`, and `course['languages']`,
    handling str, dict, and list values cleanly.
    """
    merged: dict[str, Any] = {}
    if run_dir is not None:
        sl_p = Path(run_dir) / 'source-languages.json'
        if sl_p.is_file():
            try:
                sl_doc = json.loads(sl_p.read_text(encoding='utf-8'))
                if isinstance(sl_doc, dict):
                    src_map = sl_doc.get('source_languages') or sl_doc.get('languages') or sl_doc
                    if isinstance(src_map, dict):
                        for k, v in src_map.items():
                            if v not in (None, '', []):
                                merged[k] = v
            except Exception:
                pass
    if isinstance(course, dict):
        for key in ('source_languages', 'languages'):
            d = course.get(key)
            if isinstance(d, dict):
                for k, v in d.items():
                    if v not in (None, '', []):
                        merged[k] = v

    lec_list = normalize_lang_list(merged.get('lecturer'))
    interp_list = normalize_lang_list(merged.get('interpreter'))
    sub_list = normalize_lang_list(merged.get('subtitle'))

    lec = lec_list[0] if lec_list else ''
    sub = sub_list[0] if sub_list else lec
    return {
        'lecturer': lec,
        'lecturer_langs': set(lec_list),
        'interpreter': interp_list,
        'interpreter_display': '/'.join(interp_list) if interp_list else 'none',
        'interp_langs': set(interp_list),
        'subtitle': sub,
        'primary_langs': set(lec_list) | ({sub} if sub else set()),
    }


def classify_protected_audio_kind(
    *,
    raw_kind: str = '',
    content_type: str = '',
    summary: str = '',
    transcript: str = '',
    language: str = '',
    lecturer_lang: str = 'zh',
) -> str | None:
    """Safely classify protected non-dub audio without Tibetan-primary false-positive floods (P0-10/P0-11)."""
    rk = str(raw_kind or '').strip().lower()
    ct = str(content_type or '').strip().lower()
    lang = normalize_lang_code(language)
    lec = normalize_lang_code(lecturer_lang) or 'zh'
    text_blob = f'{rk} {ct} {summary} {transcript}'.strip()

    # 1. Explicit mantra / chanting
    if rk in ('mantra', 'dharani') or ct in ('mantra', 'dharani'):
        return 'mantra'
    # Guard against Chinese discourse merely mentioning the word "心咒"/"经文" while speaking normal Chinese
    is_normal_zh_speech = (ct == 'speech' and lang == 'zh' and not _TIBETAN_SCRIPT_RE.search(text_blob))
    if not is_normal_zh_speech and _MANTRA_RE.search(text_blob):
        return 'mantra'

    # 2. Tibetan / Sanskrit recitation (strict guard when lecturer's primary language IS Tibetan!)
    if rk in ('tibetan_recitation', 'recitation', 'sutra_recitation', 'chant', 'chanting') or ct in ('tibetan_recitation', 'recitation', 'chant', 'chanting', 'prayer'):
        return 'tibetan_recitation'
    if not is_normal_zh_speech and _RECITATION_RE.search(text_blob):
        return 'tibetan_recitation'
    # Language-only Tibetan cue is ONLY valid when primary lecture language is NOT Tibetan (e.g. Chinese lecture quoting Tibetan verse)
    if lec != 'bo' and lang in ('bo', 'sa') and ct not in ('repeat_interpretation', 'silence', 'silence_gap'):
        return 'tibetan_recitation'
    if lec != 'bo' and _TIBETAN_SCRIPT_RE.search(transcript or summary):
        return 'tibetan_recitation'

    # 3. Applause / Laughter / Music / Bell
    if rk == 'applause' or ct == 'applause' or _APPLAUSE_RE.search(text_blob):
        return 'applause'
    if rk == 'laughter' or ct == 'laughter' or _LAUGHTER_RE.search(text_blob):
        return 'laughter'
    if rk in ('music', 'music_or_bell', 'bell') or ct in ('music', 'music_or_bell', 'bell') or _MUSIC_RE.search(text_blob):
        return 'music_or_bell'
    if rk == 'other_ambient':
        return 'other_ambient'
    return None


def is_explicit_captioned_mantra(seg: dict) -> bool:
    """Return True when a segment is explicitly tagged as mantra/chanting even if carrying phonetic subtitles."""
    ct = str(seg.get('content_type') or seg.get('kind') or '').strip().lower()
    pk = str(seg.get('protected_kind') or '').strip().lower()
    if ct in ('mantra', 'dharani', 'chant', 'chanting') or pk == 'mantra':
        return True
    summary = str(seg.get('summary') or seg.get('reason') or '')
    return bool(_MANTRA_RE.search(summary) and ('chant' in summary.lower() or '念' in summary or '诵' in summary or 'mantra' in summary.lower()))


def evaluate_five_factor_repeat_delete(
    finding: dict,
    *,
    lang_info: dict,
    cues_01: list[tuple[int, int]] | None = None,
    protected_spans_01: list[tuple[int, int]] | None = None,
    fps: float = 50.0,
    min_auto_delete_s: float = 0.80,
) -> dict:
    """Evaluate the Codex-mandated Five-Factor Gate before auto-proposing a Stage 3 local deletion.

    Factors:
      1. repeated_source_turn: repeats lecturer/audience/host AND adjacent subtitled context exists
      2. interpreter_role_and_lang: speaker=='interpreter' and language in configured interp_langs
      3. semantic_and_verbatim_evidence: audio_observed==True and verbatim_transcript >= 6 non-space chars
      4. no_overlap_with_retained: overlaps_with_retained_speech==False and action_spans_01 do not invade cues/protected spans
      5. clear_boundaries_and_non_borderline: boundary_clear==True, action dur >= 0.80s, and NOT a short lecturer-prompted line
    """
    cat = str(finding.get('category') or '').strip().lower()
    if cat == 'evidence_missing':
        return {'eligible': False, 'route': 'evidence_missing', 'factors': {}, 'failed_factors': ['evidence_missing']}
    if cat == 'human_review_borderline':
        return {'eligible': False, 'route': 'human_review_borderline', 'factors': {}, 'failed_factors': ['model_marked_borderline']}
    if cat != 'repeat_interpretation':
        return {'eligible': False, 'route': 'no_delete', 'factors': {}, 'failed_factors': [f'category:{cat}']}

    rep_tgt = str(finding.get('repeats_prior_or_next') or '').strip().lower()
    prev_cues = finding.get('preceding_cues') or []
    next_cues = finding.get('following_cues') or []
    f1 = (rep_tgt in ('lecturer', 'audience', 'host')) and bool(prev_cues or next_cues)

    spk = str(finding.get('speaker') or '').strip().lower()
    seg_lang = normalize_lang_code(finding.get('language'))
    interp_langs: set[str] = set(lang_info.get('interp_langs') or set())
    primary_langs: set[str] = set(lang_info.get('primary_langs') or set())
    lang_ok = (seg_lang in interp_langs) if interp_langs else (bool(seg_lang) and seg_lang not in primary_langs)
    f2 = (spk == 'interpreter') and lang_ok

    vt = str(finding.get('verbatim_transcript') or '').strip()
    vt_compact = re.sub(r'[\s.,!?;:\'"()\[\]-]+', '', vt)
    f3 = (finding.get('audio_observed') is True) and (len(vt_compact) >= 6)

    act_spans = [
        (int(a), int(b))
        for a, b in (finding.get('action_spans_01') or finding.get('source_spans_01') or [])
        if int(b) > int(a)
    ]
    edge_tol_f = max(2, int(round(0.15 * fps)))
    invades_cue = False
    for ca, cb in (cues_01 or []):
        for sa, sb in act_spans:
            ov = min(cb, sb) - max(ca, sa)
            if ov > edge_tol_f:
                invades_cue = True
                break
        if invades_cue:
            break
    invades_prot = False
    for pa, pb in (protected_spans_01 or []):
        for sa, sb in act_spans:
            ov = min(pb, sb) - max(pa, sa)
            if ov > edge_tol_f:
                invades_prot = True
                break
        if invades_prot:
            break
    f4 = (finding.get('overlaps_with_retained_speech') is False) and bool(act_spans) and (not invades_cue) and (not invades_prot)

    act_dur_s = sum(b - a for a, b in act_spans) / float(max(1.0, fps))
    prev_tail_txt = ' '.join(
        str(c.get('text') if isinstance(c, dict) else c) for c in prev_cues[-1:]
    )
    is_short_lecturer_prompted = bool(act_dur_s <= 5.0 and _LECTURER_PROMPT_TRANSLATE_RE.search(prev_tail_txt))
    f5 = (
        (finding.get('boundary_clear') is True)
        and (act_dur_s >= min_auto_delete_s)
        and (not is_short_lecturer_prompted)
    )

    factors = {
        'f1_repeated_source_turn': f1,
        'f2_interpreter_role_and_lang': f2,
        'f3_semantic_and_verbatim_evidence': f3,
        'f4_no_overlap_with_retained': f4,
        'f5_clear_boundaries_and_non_borderline': f5,
    }
    failed = [k for k, ok in factors.items() if not ok]
    if is_short_lecturer_prompted:
        failed.append('lecturer_prompted_borderline_guard')
    if invades_cue:
        failed.append('action_span_invades_subtitled_cue')
    if invades_prot:
        failed.append('action_span_invades_protected_span')

    if not failed:
        route = 'auto_propose_delete'
    elif not (finding.get('audio_observed') is True) or (finding.get('boundary_clear') is not True):
        route = 'evidence_missing'
    else:
        route = 'human_review_borderline'
    return {
        'eligible': (route == 'auto_propose_delete'),
        'route': route,
        'action_duration_s': round(act_dur_s, 3),
        'factors': factors,
        'failed_factors': failed,
    }
