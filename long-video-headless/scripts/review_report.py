#!/usr/bin/env python3
"""Human-friendly Resolve Review Marker Layer & 1-Page Rough-Cut Review Report Generator.

Keeps underlying `02.otio` / `anchored.sdk.json` 100% untouched for downstream multilingual
contracts (`delivery_plan.py`), while transforming the DaVinci Resolve human review copy
(`02.resolve-review.otio` + Resolve import) into a clean 5-color visual hierarchy:
  - Yellow (span) : Level-1 Q&A Sections (1 questioner = 1 framed section, plus Opening / Closing)
  - Blue   (point): Level-2 denoised internal speaker switches inside each section
  - Cyan   (span) : Non-dub protected original audio (Tibetan recitation/mantra, applause, laughter)
  - Purple (point): High-bar physical object display / PPT / ritual action ONLY (routine gestures filtered)
  - Red    (point): Stage-3-flagged borderline items needing human sign-off
  - Pink   (hidden in Resolve review copy by default; preserved in underlying `02.otio`)

Also generates a 1-page prioritized Rough-Cut Review Summary Report (`.md`, `.html`, `.json`)
so reviewers immediately know what to inspect first without scrubbing the entire timeline.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from frame_rates import resolve_rate
import html
import json
from pathlib import Path
import re
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from course_plan import load, mapped, require


_SALUTATION_RE = re.compile(
    r'(顶礼上师|顶礼佛法僧|感恩上师|上师您好|上师好|堪布您好|堪布好|法师您好|法师好|仁波切好|师父您好|师父好|'
    r'我的问题是|在下有一个问题|我有一个问题|我有个问题|(?:^|[，。！？\s])我是.{0,12}(?:学生|同学|来自|从)|'
    r'我跟刚刚|你是问问题吗|请问上师|请问堪布|my\s+question|hello\s+khenpo|thank\s+you\s+khenpo)',
    re.IGNORECASE,
)
_FOLLOWUP_RE = re.compile(
    r'^(第二个问题|还有|刚才|那就是说|就是相续|还是他们|我想问|那如果|可是|但是|所以|可能|因为|其实|然后|而且|另外)',
    re.IGNORECASE,
)
_GESTURE_NOISE_RE = re.compile(
    r'(手势比简短|手势比数字|手势比划|比数字|比简短|竖起食指强调|食指强调|自然手势强调|挥手|点头|微笑致意|双手合十|抬手|举手致意|扶麦|话筒|调整姿势)',
    re.IGNORECASE,
)
_DARK_RETAINED_RE = re.compile(
    r'(black|dark|fade|黑屏|黑场|纯黑|渐亮|渐黑|淡入|淡出|暗场|补镜)',
    re.IGNORECASE,
)
_RANGE_BRACKET_RE = re.compile(r'\[\s*(\d+)\s*,\s*(\d+)\s*\]')
_MEDIA_RANGE_RE = re.compile(r'_(\d+)_(\d+)\.(?:wav|png)$', re.IGNORECASE)
_QA_TO_SPEECH_BLUE_MAP = {
    '回答结束·观众发言': '现场观众插话/互动',
    '堪布开始回答': '堪布继续演讲',
    '回答结束·主持人发言': '主持人发言',
    '提问结束·主持人发言': '观众发言结束·主持人发言',
    '观众开始提问': '现场观众发言',
}
_QA_TO_COURSE_BLUE_MAP = {
    **_QA_TO_SPEECH_BLUE_MAP,
    '堪布开始回答': '堪布继续讲课',
}


def course_manifest_paths(run_dir: Path) -> list[Path]:
    """Shared manifest lookup for classification and original subtitle identity."""
    rd = Path(run_dir).expanduser().resolve()
    paths = []
    for meta in (rd / 'state.json', rd / 'evidence' / 'approved-boundaries.json'):
        if meta.is_file():
            doc = load(meta)
            raw = doc.get('course_path') or doc.get('course')
            if isinstance(raw, str):
                cp = Path(raw).expanduser()
                paths.append(cp if cp.is_absolute() else meta.parent / cp)
    paths.extend([rd / 'course.json', rd.parent / 'course.json'])
    if len(rd.parts) >= 4 and rd.parts[-3] == '临时':
        paths.extend([rd.parents[2] / f'{rd.parent.name}.course.json', rd.parents[2] / 'course.json'])
    return list(dict.fromkeys(p.resolve() for p in paths))


def detect_course_category(
    run_dir: Path | None = None,
    *,
    course_doc: dict | None = None,
    project_name: str = '',
    timeline_name: str = '',
) -> str | None:
    """Resolve canonical video category ('speech' | 'qa' | 'course' | None) from course manifest / run_dir."""
    from content_contract import canonical_category, classify_filename_category, resolve_content_route

    def _from_doc(doc: dict | None) -> str | None:
        if not isinstance(doc, dict):
            return None
        if doc.get('content_route'):
            return resolve_content_route(doc)['video_category']
        sp = str(doc.get('video_subprofile') or doc.get('subprofile') or '').strip()
        if sp and '.' in sp:
            cat = canonical_category(sp.split('.', 1)[0])
            if cat:
                return cat
        for key in ('video_category', 'content', 'course'):
            cat = canonical_category(doc.get(key))
            if cat:
                return cat
        return None

    cat = _from_doc(course_doc)
    if cat:
        return cat

    if run_dir is not None:
        rd = Path(run_dir).expanduser().resolve()
        # Current course manifests take precedence over cached run classifications.
        for cp in course_manifest_paths(rd):
            if cp.is_file():
                cat = _from_doc(load(cp))
                if cat:
                    return cat
        for meta in (rd / 'state.json', rd / 'evidence' / 'approved-boundaries.json'):
            if meta.is_file():
                cat = _from_doc(load(meta))
                if cat:
                    return cat
        # 4. Content folder name (e.g. 临时/演讲/rough-cut -> 'speech', 临时/问答/rough-cut -> 'qa')
        cat = canonical_category(rd.parent.name)
        if cat:
            return cat

    for hint in (timeline_name, project_name):
        cat = classify_filename_category(hint)
        if cat in ('qa', 'speech'):
            return cat
    return None


def detect_content_route(run_dir):
    from content_contract import resolve_content_route
    rd = Path(run_dir)
    for p in [*course_manifest_paths(rd), rd / 'state.json', rd / 'anchored.sdk.json']:
        if p.is_file():
            doc = load(p)
            if doc.get('content_route'):
                return resolve_content_route(doc)
    return None


def should_build_qa_hierarchy(
    build_qa_hierarchy: bool | None,
    run_dir: Path | None = None,
    *,
    course_doc: dict | None = None,
    project_name: str = '',
    timeline_name: str = '',
) -> bool:
    """Auto-resolve whether to build Yellow Q&A sections: disabled for speech/course, enabled for qa/unknown."""
    if build_qa_hierarchy is False:
        return False
    cat = detect_course_category(
        run_dir,
        course_doc=course_doc,
        project_name=project_name,
        timeline_name=timeline_name,
    )
    return cat == 'qa' or (cat is None and build_qa_hierarchy is True)
_PHYSICAL_DISPLAY_RE = re.compile(
    r'(展示|举起|手持|捧|呈上|献上|僧衣|哈达|供养物|供品|法器|书|卡片|黑板|白板|ppt|幻灯片|屏幕|图表|照片|佛像|念珠展示|道具|引文|叠印|屏幕文字|字幕卡|display|object|book|slide|offering|robe|quote|overlay)',
    re.IGNORECASE,
)
_PROTECTED_CYAN_RE = re.compile(r'(笑声|掌声|鼓掌|藏文|念诵|念咒|唱诵|诵经|原声|互动|法器|音乐)', re.IGNORECASE)
_HIGH_PRIORITY_CYAN_RE = re.compile(r'(藏文|念诵|念咒|唱诵|诵经|法器|mantra|tibetan|chant)', re.IGNORECASE)
_AMBIENT_APPLAUSE_RE = re.compile(r'(掌声|鼓掌|笑声|applause|laughter)', re.IGNORECASE)


def fmt_tc(frame: int, fps: float) -> str:
    centiseconds = max(0, round(frame * 100 / fps))
    seconds, cs = divmod(centiseconds, 100)
    minutes, s = divmod(seconds, 60)
    h, m = divmod(minutes, 60)
    return f'{h:02d}:{m:02d}:{s:02d}.{cs:02d}'


def _short_topic(subs: list[dict], lo: int, hi: int, max_chars: int = 18) -> str:
    """Extract a clean, concise Chinese topic snippet from subtitles inside [lo, hi)."""
    texts: list[str] = []
    for s in subs:
        sa, sb = int(s['start']), int(s['end'])
        if sb <= lo or sa >= hi:
            continue
        # Skip tail overlap from a previous speaker's sentence whose majority sits before `lo`
        if sa < lo and (sb - lo) < (lo - sa):
            continue
        t = str(s.get('name') or s.get('text') or '').strip()
        if not t:
            continue
        texts.append(t)
        if len(texts) >= 6:
            break
    if not texts:
        return ''
    # Prefer the first substantive line after greeting salutations ("顶礼上师", "感恩上师", "谢谢")
    greeting_only = re.compile(
        r'^(顶礼上师.*|顶礼佛法僧.*|感恩上师.*|上师好|堪布您好|谢谢上师|嗯|好|OK|抱歉.*紧张|我有点紧张)[。，、\s]*$'
    )
    picked = next((t for t in texts if len(t) >= 4 and not greeting_only.match(t)), texts[0])
    # Strip leading polite filler if followed by actual content
    cleaned = re.sub(
        r'^(顶礼上师三宝|顶礼佛法僧三宝以及各位同修|顶礼上师|感恩上师三宝的加持|感恩上师慈悲|感恩上师|上师好|堪布您好)[，、\s]+',
        '', picked,
    ).strip()
    final = cleaned or picked
    return final[:max_chars] + ('…' if len(final) > max_chars else '')


def is_high_bar_purple_marker(marker: dict) -> bool:
    """Return True for verified physical display / on-screen quote overlay / content-critical specific gestures.

    Routine speaking hand gestures (counting, pointing index finger, polite nods/hand clasps) are still filtered.
    """
    name = str(marker.get('name') or '')
    note = str(marker.get('note') or '')
    blob = f'{name} {note}'.strip()
    cd = str(marker.get('customData') or '').lower()
    structured = any(k in cd for k in ('visual-display', 'specific_gesture', 'visual-vis-', 'anchor:vis-'))
    if re.search(r'未展示|没有展示|无道具|非展示', blob):
        return False
    demonstration = re.search(r'模拟|演示|示范|转经轮|高楼|楼房高度|高度|佛塔|礼拜|仪轨|动作演示', blob)
    if structured and demonstration:
        return True
    if re.search(r'手势比简短|手势比数字|举起手指强调|竖起食指强调|食指强调|自然手势强调', blob):
        return False
    if _PHYSICAL_DISPLAY_RE.search(blob):
        return True
    if _GESTURE_NOISE_RE.search(blob):
        return False
    if structured:
        return True
    return False


def is_technical_pink_marker(marker: dict) -> bool:
    """Return True for internal program-facing Pink markers (e.g. '堪布开口' paired with no_dub_gap)."""
    color = str(marker.get('color') or '').lower()
    if color != 'pink':
        return False
    cd = str(marker.get('customData') or '')
    name = str(marker.get('name') or '')
    return ('no-dub-' in cd) or ('开口' in name)


def build_qa_sections(
    markers: dict[str, dict],
    subs_02: list[dict],
    total_frames: int,
    fps: float,
    *, video_category=None, video_subprofile=None,
) -> dict:
    """Group a Q&A timeline into clean Level-1 Yellow Sections (1 per questioner) + Level-2 denoised Blue switches."""
    subs = sorted(
        [{'start': int(s['start']), 'end': int(s['end']), 'name': str(s.get('name') or s.get('text') or '').strip()} for s in subs_02],
        key=lambda x: (x['start'], x['end']),
    )
    all_m = sorted(((int(f), dict(m)) for f, m in markers.items()), key=lambda x: x[0])

    # Identify applause/laughter Cyan spans (strong separators between consecutive Q&A questioners)
    applause_spans: list[tuple[int, int]] = []
    for f, m in all_m:
        if str(m.get('color') or '').lower() == 'cyan':
            name = str(m.get('name') or '')
            dur = max(1, int(m.get('duration') or 1))
            if ('掌声' in name or '鼓掌' in name or 'applause' in name.lower()) and dur >= int(round(1.5 * fps)):
                applause_spans.append((f, f + dur))

    # 1. Denoise raw Blue markers: collapse bursts within <= 2.5s, drop consecutive duplicate roles within <= 8s,
    #    and suppress tiny < 3.5s flip-flops inside the same speaker's ongoing utterance.
    raw_blues = [(f, m) for f, m in all_m if str(m.get('color') or '').lower() == 'blue']

    def _blue_role(name: str) -> str:
        if '语言切换' in name:
            return 'lang_switch'
        if '主持' in name:
            return 'host'
        if '观众' in name:
            return 'audience'
        if '开场' in name:
            return 'opening'
        return 'lecturer'

    denoised_blues: list[tuple[int, dict]] = []
    burst_tol = int(round(2.5 * fps))
    dup_role_tol = int(round(18.0 * fps))
    def _has_applause_between(f_prev: int, f_cur: int) -> bool:
        return any(f_prev < ab <= f_cur + int(round(1.5 * fps)) for _aa, ab in applause_spans)

    for f, m in raw_blues:
        name = str(m.get('name') or '')
        role = _blue_role(name)
        if denoised_blues and role != 'lang_switch':
            pf, pm = denoised_blues[-1]
            prole = _blue_role(str(pm.get('name') or ''))
            if f - pf <= burst_tol:
                if role == 'audience' and prole != 'audience':
                    denoised_blues[-1] = (f, m)
                continue
            if role == prole and (f - pf) <= dup_role_tol and not _has_applause_between(pf, f):
                continue
        denoised_blues.append((f, m))

    # Suppress tiny <3.5s flip-flop pairs (e.g. A -> B for 2s -> A inside A's ongoing speech)
    if len(denoised_blues) >= 3:
        pruned: list[tuple[int, dict]] = []
        i = 0
        flip_tol = int(round(3.5 * fps))
        while i < len(denoised_blues):
            f0, m0 = denoised_blues[i]
            r0 = _blue_role(str(m0.get('name') or ''))
            if (
                pruned
                and i + 1 < len(denoised_blues)
                and r0 != 'lang_switch'
                and (denoised_blues[i + 1][0] - f0) <= flip_tol
                and _blue_role(str(pruned[-1][1].get('name') or '')) == _blue_role(str(denoised_blues[i + 1][1].get('name') or ''))
                and r0 != _blue_role(str(pruned[-1][1].get('name') or ''))
            ):
                i += 2  # drop both the 2s blip and the redundant return marker
                continue
            pruned.append((f0, m0))
            i += 1
        denoised_blues = pruned

    # Final pass: remove any consecutive same-role Blue markers exposed after flip-flop pruning (within 18s & no applause)
    deduped_blues: list[tuple[int, dict]] = []
    for f, m in denoised_blues:
        r = _blue_role(str(m.get('name') or ''))
        if (
            deduped_blues
            and r != 'lang_switch'
            and r == _blue_role(str(deduped_blues[-1][1].get('name') or ''))
            and (f - deduped_blues[-1][0]) <= dup_role_tol
            and not _has_applause_between(deduped_blues[-1][0], f)
        ):
            continue
        deduped_blues.append((f, m))
    denoised_blues = deduped_blues

    # 2. Detect Level-1 Q&A Section starts (1 section per distinct questioner + optional Opening & Closing)
    aud_turns = [(f, m) for f, m in denoised_blues if _blue_role(str(m.get('name') or '')) == 'audience']
    host_turns = [(f, m) for f, m in denoised_blues if _blue_role(str(m.get('name') or '')) == 'host']

    # Recovery for Questioner #1 when Stage 4 omitted an audience Blue marker on the very first questioner
    # (e.g. opening Pink onset mislabelled as lecturer right before "上师您好 我有个问题就是")
    if aud_turns and subs:
        first_aud_f = aud_turns[0][0]
        early_q = next(
            (
                s for s in subs
                if s['start'] < first_aud_f - int(round(5.0 * fps))
                and _SALUTATION_RE.search(s['name'])
            ),
            None,
        )
        if early_q is not None:
            aud_turns = [(int(early_q['start']), {'name': '观众开始提问', 'color': 'Blue', 'duration': 1})] + aud_turns

    # Locked QA supports one question and a single speaker reading cards.
    locked_qa = video_category == 'qa' or video_subprofile == 'qa.card_reading'
    if video_subprofile == 'qa.card_reading':
        card_turns = [(f, m) for f, m in raw_blues
                      if re.search(r'念题|读题|念纸条|代读|读取问题|读问题|念问题|第.*题', str(m.get('name') or ''))]
        if card_turns:
            aud_turns = card_turns
    if locked_qa and not aud_turns:
        # A first question is sufficient; never synthesize more questions from ordinary speech.
        first_q = next((s for s in subs if re.search(r'问题|请问|问：|问:|[？?]', s['name'])), None)
        if first_q:
            aud_turns = [(first_q['start'], {'name': '念题/提问', 'color': 'Blue', 'duration': 1})]
    if len(aud_turns) < (1 if locked_qa else 2):
        return {
            'is_qa_format': False,
            'sections': [],
            'denoised_blues': denoised_blues,
        }

    section_starts: list[dict] = []
    last_q_start: int | None = None

    # Track lecturer turns to measure whether lecturer already gave a full answer before next audience turn
    lec_frames = [f for f, m in denoised_blues if _blue_role(str(m.get('name') or '')) == 'lecturer']

    for idx_a, (af, am) in enumerate(aud_turns):
        # Gather first 2 subtitles overlapping or starting right after af (within 10s)
        near_subs = [s['name'] for s in subs if s['end'] > af and s['start'] <= af + int(round(10.0 * fps))][:3]
        lead_text = ' '.join(near_subs[:2])
        first_text = near_subs[0] if near_subs else ''

        # Signal 1: Preceded by an applause span ending within 12s before af
        after_applause = any(
            (af - int(round(12.0 * fps))) <= ab <= (af + int(round(1.5 * fps)))
            for _aa, ab in applause_spans
        )
        # Signal 2: Clear new-questioner salutation ("顶礼上师", "感恩上师", "上师您好", "我的问题是"...)
        has_salutation = bool(_SALUTATION_RE.search(lead_text))
        # Signal 3: Explicit follow-up / mid-sentence continuation (never starts a new questioner without applause/salutation)
        mid_cue = any(s['start'] < af - int(round(0.4 * fps)) and s['end'] > af + int(round(0.2 * fps)) for s in subs)
        is_explicit_followup = (bool(_FOLLOWUP_RE.search(first_text)) or mid_cue) and not has_salutation and not after_applause

        # Signal 4: How long since the previous Q start & whether lecturer spoke substantially in between
        has_substantial_answer = False
        if last_q_start is not None:
            inter_lecs = [lf for lf in lec_frames if last_q_start < lf < af]
            if inter_lecs and (af - inter_lecs[0]) >= int(round(20.0 * fps)):
                has_substantial_answer = True

        # Signal 5: Require applause, a substantial lecturer answer, or >= 30s elapsed before splitting on salutation
        # (prevents splitting Q01 when the same questioner says "感恩上师" right after a 10s quick banter!)
        is_new_questioner = False
        if last_q_start is None:
            is_new_questioner = True
        elif after_applause and not is_explicit_followup:
            is_new_questioner = True
        elif has_salutation and (has_substantial_answer or (af - last_q_start) >= int(round(30.0 * fps))):
            is_new_questioner = True
        elif has_substantial_answer and not is_explicit_followup and (af - last_q_start) >= int(round(35.0 * fps)):
            is_new_questioner = True

        if video_subprofile == 'qa.card_reading':
            is_new_questioner = True
        if is_new_questioner:
            section_starts.append({'kind': 'qa', 'start': af, 'marker': am})
            last_q_start = af

    # Optional Opening section if Q1 starts >= 8s into the video
    sections_raw: list[dict] = []
    if section_starts and section_starts[0]['start'] >= int(round(8.0 * fps)):
        sections_raw.append({'kind': 'opening', 'start': 0, 'label_prefix': '开场'})
    for q_idx, st in enumerate(section_starts, 1):
        sections_raw.append({'kind': 'qa', 'q_num': q_idx, 'start': st['start'], 'label_prefix': f'Q{q_idx:02d}'})

    # Optional Closing host section if a host turn appears after the last Q start near EOF (last 60s)
    if host_turns and sections_raw:
        last_hf, _hm = host_turns[-1]
        if last_hf > sections_raw[-1]['start'] + int(round(10.0 * fps)) and (total_frames - last_hf) <= int(round(60.0 * fps)):
            sections_raw.append({'kind': 'closing', 'start': last_hf, 'label_prefix': '结语'})

    # Compute clean end frame for each section (stop right before trailing inter-section applause Cyan!)
    sections: list[dict] = []
    for i, sec in enumerate(sections_raw):
        sa = int(sec['start'])
        next_sa = int(sections_raw[i + 1]['start']) if i + 1 < len(sections_raw) else total_frames
        sb = next_sa
        # Trim end to stop cleanly right before closing applause that bridges into next section
        for aa, ab in applause_spans:
            if sa + int(round(5.0 * fps)) < aa < next_sa and (next_sa - ab) <= int(round(12.0 * fps)):
                sb = min(sb, aa)
        if sb <= sa + 5:
            sb = max(sa + 5, next_sa)
        topic = _short_topic(subs, sa, sb, max_chars=16)
        if sec['kind'] == 'opening':
            name = f'【开场】{topic}' if topic else '【开场】问答导入'
        elif sec['kind'] == 'closing':
            name = f'【结语】{topic}' if topic else '【结语】主持人致谢'
        else:
            qn = sec['q_num']
            name = f'【Q{qn:02d}】{topic}' if topic else f'【Q{qn:02d}】观众提问与回答'
        # Count internal denoised Blue switches strictly inside (sa + 1s, sb)
        internal_blues = [
            (bf, bm) for bf, bm in denoised_blues
            if sa + int(round(1.0 * fps)) < bf < sb
        ]
        sections.append({
            'id': sec['label_prefix'],
            'kind': sec['kind'],
            'q_num': sec.get('q_num'),
            'start_frame': sa,
            'end_frame': sb,
            'duration_frames': sb - sa,
            'duration_s': round((sb - sa) / fps, 2),
            'start_tc': fmt_tc(sa, fps),
            'end_tc': fmt_tc(sb, fps),
            'name': name,
            'topic': topic,
            'internal_switches': len(internal_blues),
        })

    # Secondary Blue markers: drop any Blue sitting within <=1.0s of a Yellow section start
    # (the Yellow section already marks that boundary cleanly!)
    sec_start_frames = [s['start_frame'] for s in sections]
    sec_tol = int(round(1.0 * fps))
    clean_internal_blues = [
        (bf, bm) for bf, bm in denoised_blues
        if not any(abs(bf - sf) <= sec_tol for sf in sec_start_frames)
        or '语言切换' in str(bm.get('name') or '')
    ]
    return {
        'is_qa_format': True,
        'sections': sections,
        'denoised_blues': clean_internal_blues,
    }


def transform_markers_for_resolve_review(
    markers: dict[str, dict],
    subs_02: list[dict],
    total_frames: int,
    fps: float,
    *,
    min_review_gap_seconds: float = 0.5,
    hide_technical_pink: bool = True,
    hide_technical_gaps: bool = True,
    hide_ambient_applause_cyan: bool = False,
    yellow_section_as_point: bool = True,
    strict_purple_display_only: bool = True,
    build_qa_hierarchy: bool | None = None,
    borderline_items: list[dict] | None = None,
    video_category: str | None = None,
    video_subprofile: str | None = None,
    content_route: dict | None = None,
) -> dict:
    """Transform raw `02` markers into the ultra-clean 5-color Resolve human review layer.

    Design principles (learned directly from DaVinci Resolve ruler visual ergonomics):
      - Hide ALL machine-only pairs (`Pink: 堪布开口` and `Cyan: 开口前空档`) on the human review ruler
        while keeping `02.otio` / `anchored.sdk.json` 100% untouched for downstream multilingual dubbing.
      - Yellow Level-1 Q&A sections default to crisp 1-frame section-start flags (`duration=1`) so Resolve
        never renders murky full-ruler brown bars or half-yellow/half-cyan split glitch icons.
      - Cyan spans on the Resolve ruler default to high-priority original audio ONLY (Tibetan chanting / mantra /
        recitation), keeping routine applause/laughter documented in the 1-page review report instead of cluttering the ruler.
    """
    if content_route:
        from content_contract import resolve_content_route
        content_route = resolve_content_route({'content_route': content_route})
        video_category = content_route['video_category']
        video_subprofile = content_route['video_subprofile']
    if build_qa_hierarchy is None:
        build_qa_hierarchy = video_category == 'qa'
    min_gap_f = max(0, int(round(float(min_review_gap_seconds) * fps)))
    if video_category in ('speech', 'course'):
        build_qa_hierarchy = False
    hidden_pink = 0
    hidden_short_gap = 0
    hidden_ambient_cyan = 0
    hidden_gesture_purple = 0

    kept_cyan: list[tuple[int, dict]] = []
    all_report_cyan: list[tuple[int, dict]] = []
    kept_purple: list[tuple[int, dict]] = []
    kept_other: list[tuple[int, dict]] = []

    for raw_f, m in sorted(((int(f), dict(v)) for f, v in markers.items()), key=lambda x: x[0]):
        color = str(m.get('color') or '').lower()
        name = str(m.get('name') or '')
        cd = str(m.get('customData') or '')
        dur = max(1, int(m.get('duration') or 1))

        if video_category in ('speech', 'course') and 'review:qa-section-' in cd:
            continue

        if hide_technical_pink and is_technical_pink_marker(m):
            hidden_pink += 1
            continue
        if color == 'cyan':
            is_high_prot = bool(_HIGH_PRIORITY_CYAN_RE.search(name)) or ('protected-' in cd)
            is_ambient = bool(_AMBIENT_APPLAUSE_RE.search(name)) and not is_high_prot
            is_gap = (('no-dub-' in cd) or ('开口前空档' in name)) and not is_high_prot and not is_ambient
            if is_gap and (hide_technical_gaps or (min_gap_f > 0 and dur < min_gap_f)):
                hidden_short_gap += 1
                continue
            all_report_cyan.append((raw_f, m))
            if hide_ambient_applause_cyan and is_ambient:
                hidden_ambient_cyan += 1
                continue
            kept_cyan.append((raw_f, m))
        elif color == 'purple':
            if strict_purple_display_only and not is_high_bar_purple_marker(m):
                hidden_gesture_purple += 1
                continue
            kept_purple.append((raw_f, m))
        elif color == 'blue':
            continue  # handled via build_qa_sections below
        else:
            kept_other.append((raw_f, m))

    qa_info = build_qa_sections(markers, subs_02, total_frames, fps, video_category=video_category, video_subprofile=video_subprofile) if build_qa_hierarchy else {
        'is_qa_format': False,
        'sections': [],
        'denoised_blues': sorted(((int(f), dict(v)) for f, v in markers.items() if str(v.get('color') or '').lower() == 'blue'), key=lambda x: x[0]),
    }

    # Assemble final non-colliding frame map (Resolve allows 1 marker per exact start frame)
    # Priority for exact start frame: Cyan protected > Red borderline > Purple display > Yellow section > Blue switch
    out_ordered: list[tuple[int, dict]] = []
    used_frames: set[int] = set()

    def _place(pref_f: int, row: dict, *, allow_nudge: bool = True) -> int | None:
        f = max(0, min(total_frames - 1, int(pref_f)))
        if f not in used_frames:
            used_frames.add(f)
            out_ordered.append((f, row))
            return f
        if not allow_nudge:
            return None
        for delta in (-1, 1, -2, 2, 3, -3):
            cf = f + delta
            if 0 <= cf < total_frames and cf not in used_frames:
                used_frames.add(cf)
                out_ordered.append((cf, row))
                return cf
        return None

    # 1. Yellow Q&A Sections (clean 1-frame flags by default so Resolve never renders muddy brown bars!)
    yellow_placed = []
    for sec in qa_info['sections']:
        sf = sec['start_frame']
        dur = 1 if yellow_section_as_point else max(1, sec['duration_frames'])
        # If a Cyan protected marker starts on the exact same frame, nudge Yellow by -1f so Cyan keeps exact start
        cyan_starts = {cf for cf, _ in kept_cyan}
        pref = (sf - 1) if (sf in cyan_starts and sf > 0) else sf
        placed_f = _place(pref, {
            'name': sec['name'],
            'color': 'Yellow',
            'duration': dur,
            'note': f'一级问答段落 {sec["id"]}（{sec["start_tc"]}–{sec["end_tc"]}，共 {sec["duration_s"]}s，段内切换 {sec["internal_switches"]} 次）',
            'customData': f'long-video-resolve:review:qa-section-{sec["id"]}',
        })
        if placed_f is not None:
            yellow_placed.append({**sec, 'placed_frame': placed_f})

    # 2. Cyan protected original audio (always exact frame priority)
    for cf, cm in kept_cyan:
        _place(cf, cm)

    # 3. Red borderline human-review alerts (from Stage 3 shadow/gate if present)
    red_placed = []
    for b_idx, item in enumerate(borderline_items or [], 1):
        t02 = item.get('timeline_frames_02')
        if not (isinstance(t02, list) and len(t02) == 2):
            continue
        bf = int(t02[0])
        vt = str(item.get('verbatim_transcript') or item.get('summary') or '')[:26]
        r_name = f'⚠️ 待确认#{b_idx}：{vt}' if vt else f'⚠️ 待确认边界#{b_idx}'
        r_note = (
            f'Stage 3 边界提醒（{fmt_tc(t02[0], fps)}–{fmt_tc(t02[1], fps)}，{item.get("duration_s", 0):.2f}s）：'
            f'{item.get("summary") or item.get("reason") or ""}'
        )
        pf = _place(bf, {
            'name': r_name,
            'color': 'Red',
            'duration': 1,
            'note': r_note,
            'customData': f'long-video-resolve:review:borderline-{b_idx}',
        })
        if pf is not None:
            red_placed.append({'index': b_idx, 'frame': pf, 'name': r_name, 'item': item})

    # 4. Purple high-bar object display markers
    for pf, pm in kept_purple:
        _place(pf, pm)

    # 5. Blue denoised Level-2 internal speaker switches (concise labels for Q&A; preserve full labels for speeches)
    # Drop raw frame-0 opening blue when Q01 starts within first 8s (prevents stray blue at 00:00:00 before Q01)
    first_q_start = yellow_placed[0]['start_frame'] if yellow_placed else 0
    is_qa_fmt = bool(qa_info.get('is_qa_format'))
    non_qa_blue_map = (
        _QA_TO_SPEECH_BLUE_MAP if video_category == 'speech'
        else _QA_TO_COURSE_BLUE_MAP if video_category == 'course'
        else None
    )
    for bf, bm in qa_info['denoised_blues']:
        old_n = str(bm.get('name') or '')
        if is_qa_fmt and bf < first_q_start and first_q_start <= int(round(8.0 * fps)) and '语言切换' not in old_n:
            continue
        if is_qa_fmt:
            short_n = (
                old_n if '语言切换' in old_n
                else '↳ 堪布回答' if '堪布' in old_n
                else '↳ 观众追问/发言' if '观众' in old_n
                else '↳ 主持人' if '主持' in old_n
                else old_n
            )
        else:
            short_n = non_qa_blue_map.get(old_n, old_n) if non_qa_blue_map else old_n
        note = str(bm.get('note') or '')
        if non_qa_blue_map:
            for old_label, new_label in non_qa_blue_map.items():
                if note.startswith(old_label):
                    note = new_label + note[len(old_label):]
                    break
        _place(bf, {**bm, 'name': short_n, 'note': note})

    # 6. Any other non-standard markers
    for of, om in kept_other:
        _place(of, om)

    # Preserve Yellow-first insertion order for Resolve rendering, also expose sorted dict for OTIO
    final_map = {str(f): row for f, row in out_ordered}
    return {
        'markers': final_map,
        'ordered_markers': out_ordered,
        'all_report_cyan': all_report_cyan,
        'qa_sections': yellow_placed,
        'red_borderline_markers': red_placed,
        'stats': {
            'input_markers': len(markers),
            'output_markers': len(final_map),
            'yellow_sections': len(yellow_placed),
            'blue_internal': sum(1 for _, m in out_ordered if str(m.get('color') or '').lower() == 'blue'),
            'cyan_protected': sum(1 for _, m in out_ordered if str(m.get('color') or '').lower() == 'cyan'),
            'purple_display': sum(1 for _, m in out_ordered if str(m.get('color') or '').lower() == 'purple'),
            'red_borderline': len(red_placed),
            'hidden_technical_pink': hidden_pink,
            'hidden_technical_gaps': hidden_short_gap,
            'hidden_short_gaps': hidden_short_gap,
            'hidden_ambient_cyan': hidden_ambient_cyan,
            'hidden_gesture_purple': hidden_gesture_purple,
            'raw_blue_before_denoise': sum(1 for m in markers.values() if str(m.get('color') or '').lower() == 'blue'),
        },
    }


def _load_borderline_items(run_dir: Path, shadow_report_path: Path | None = None) -> list[dict]:
    """Load Stage 3 borderline / evidence_missing items from gate review or shadow report."""
    # 1. Explicit human-boundary-review.json from Step 3 gate
    hbr_p = run_dir / 'evidence' / 'human-boundary-review.json'
    if hbr_p.is_file():
        doc = load(hbr_p)
        return list(doc.get('human_review_items') or []) + list(doc.get('evidence_missing_items') or [])

    # 2. Explicit shadow report path or default run_dir/evidence/stage3-shadow/stage3-shadow-report.json
    cand_paths = []
    if shadow_report_path and Path(shadow_report_path).is_file():
        cand_paths.append(Path(shadow_report_path))
    default_sh = run_dir / 'evidence' / 'stage3-shadow' / 'stage3-shadow-report.json'
    if default_sh.is_file():
        cand_paths.append(default_sh)
    if not cand_paths:
        return []
    rep = load(cand_paths[0])
    out: list[dict] = []
    for f in (rep.get('findings') or []):
        cat = str(f.get('category') or '')
        if cat in ('human_review_borderline', 'evidence_missing', 'repeat_interpretation'):
            out.append(f)
    return out


def _retained_parts(sa: int, sb: int, deleted: list[list[int]]) -> list[list[int]]:
    parts = [[sa, sb]]
    for da, db in deleted:
        parts = [r for a, b in parts for r in ([a, min(b, da)], [max(a, db), b]) if r[0] < r[1]]
    return parts


def _load_retained_dark_alerts(run_dir: Path, deleted: list[list[int]], fps: float) -> list[dict]:
    """Surface retained mid-clip dark/black-fade packaging observations as V2 cutaway patch alerts."""
    plan_tasks: dict[str, dict] = {}
    plan_p = run_dir / 'evidence' / 'perception' / 'plan.json'
    if plan_p.is_file():
        try:
            plan_doc = load(plan_p)
            for pt in (plan_doc.get('packaging_tasks') or []):
                tid = str(pt.get('task_id') or '')
                if tid:
                    plan_tasks[tid] = pt
        except Exception:
            pass

    cand_dirs = [run_dir / 'evidence' / 'perception', run_dir / 'evidence']
    obs_files: list[Path] = []
    seen_names: set[str] = set()
    for d in cand_dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob('obs-pkg-*.json')):
            if p.name.startswith('._'):
                continue
            if p.name.startswith('._') or p.name in seen_names:
                continue
            seen_names.add(p.name)
            obs_files.append(p)

    alerts: list[dict] = []
    for p in obs_files:
        try:
            doc = load(p)
        except Exception:
            continue
        res = doc.get('result') if isinstance(doc.get('result'), dict) else doc
        if str(res.get('decision') or '').strip().lower() not in ('retain', 'keep'):
            continue
        tid = str(doc.get('task_id') or p.stem.replace('obs-', ''))
        pt = plan_tasks.get(tid) or {}
        summary = ' / '.join(str(res.get(k) or '').strip() for k in ('summary', 'picture_summary', 'reason') if res.get(k))
        kind_blob = f'{pt.get("kind") or ""} {summary}'
        negative = bool(re.search(r'no\s+black|no\s+dark|not\s+dark|无黑场|无黑屏|非黑屏|画面正常亮', summary, re.I))
        lumas = []
        for row in (pt.get('luma_head') or []) + (pt.get('luma_tail') or []):
            val = row.get('mean_luma') if isinstance(row, dict) else row
            if isinstance(val, (int, float)):
                lumas.append(float(val))
        if isinstance(pt.get('min_luma'), (int, float)):
            lumas.append(float(pt['min_luma']))
        is_dark = min(lumas) <= 18 if lumas else bool(_DARK_RETAINED_RE.search(kind_blob))
        if negative or not is_dark:
            continue

        rng = pt.get('candidate_range') or pt.get('source_frames')
        sa = sb = None
        if isinstance(rng, list) and len(rng) == 2:
            sa, sb = int(rng[0]), int(rng[1])
        else:
            m = _RANGE_BRACKET_RE.search(summary)
            if m:
                sa, sb = int(m.group(1)), int(m.group(2))
            else:
                for mf in (doc.get('media_files') or []):
                    mm = _MEDIA_RANGE_RE.search(str(mf.get('path') or ''))
                    if mm:
                        sa, sb = int(mm.group(1)), int(mm.group(2))
                        break
        if sa is None or sb is None or sb <= sa:
            continue
        retained = _retained_parts(sa, sb, deleted)
        if not retained:
            continue
        sa, sb = retained[0][0], retained[-1][1]
        t0 = mapped(sa, deleted)
        t1 = mapped(sb, deleted)
        alerts.append({
            'index': len(alerts) + 1,
            'task_id': tid,
            'source_frames_01': [sa, sb],
            'retained_source_ranges': retained,
            'source_tc': f'{fmt_tc(sa, fps)}–{fmt_tc(sb, fps)}',
            'timeline_frames_02': [t0, t1],
            'tc': fmt_tc(t0, fps),
            'end_tc': fmt_tc(t1, fps),
            'duration_s': round(max(0, t1 - t0) / max(1.0, fps), 2),
            'summary': summary,
            'suggestion': '音频因正文连续已保留，画面存在黑场/渐暗，建议在达芬奇 V2 轨补切观众或主讲镜头覆盖。',
        })
    return alerts


def _opening_fade_alerts(cuts: list[dict], deleted: list[list[int]], fps: float) -> list[dict]:
    alerts = []
    for c in cuts:
        if c.get('purpose') != 'source_fade':
            continue
        a, b = c['source_frames']
        first = c.get('first_required_audio_frame')
        if not (c.get('crosses_first_required_audio') or c.get('crosses_first_subtitle')
                or (first is not None and b > first)):
            continue
        join = mapped(a, deleted)
        alerts.append({**c, 'source_frames_01': [a, b], 'join_02_frame': join,
                       'join_02_tc': fmt_tc(join, fps),
                       'source_tc': f'{fmt_tc(a, fps)}–{fmt_tc(b, fps)}',
                       'needs_human_review': c.get('allow_audio_clip_confirmed') is not True,
                       'summary': 'RC18 视觉优先片头渐亮截及开场首音/第 1 条字幕；必看并核对是否接受截音。'})
    return alerts


def generate_review_report(
    run_dir: Path,
    *,
    project_name: str = '',
    timeline_name: str = '02',
    output_dir: Path | None = None,
    shadow_report_path: Path | None = None,
    transform_result: dict | None = None,
    build_qa_hierarchy: bool | None = None,
) -> dict:
    """Generate a 1-page prioritized Rough-Cut Review Summary Report (.md, .html, .json)."""
    run_dir = Path(run_dir).expanduser().resolve()
    anc_p = run_dir / 'anchored.sdk.json'
    edit_p = run_dir / 'edit.json'
    sdk01_p = run_dir / '01.sdk.json'
    require(anc_p.is_file() and edit_p.is_file(), f'generate_review_report: missing anchored.sdk.json or edit.json in {run_dir}')

    anc = load(anc_p)
    edit = load(edit_p)
    sdk01 = load(sdk01_p) if sdk01_p.is_file() else {}
    fps = float(resolve_rate((anc.get('settings') or {}).get('timelineFrameRate', '50')))
    total_02 = int(anc.get('end') or edit.get('frames') or 0)
    total_01 = int(sdk01.get('end') or 0)
    subs_02 = list((anc.get('tracks') or {}).get('subtitle') or [])

    course_cat = detect_course_category(
        run_dir,
        project_name=project_name or str(anc.get('project_name') or ''),
        timeline_name=timeline_name,
    )
    resolved_qa_hierarchy = should_build_qa_hierarchy(
        build_qa_hierarchy,
        run_dir,
        project_name=project_name or str(anc.get('project_name') or ''),
        timeline_name=timeline_name,
    )

    borderline_items = _load_borderline_items(run_dir, shadow_report_path)
    tr = transform_result or transform_markers_for_resolve_review(
        anc.get('markers') or {},
        subs_02,
        total_02,
        fps,
        build_qa_hierarchy=resolved_qa_hierarchy,
        borderline_items=borderline_items,
        video_category=course_cat,
        content_route=detect_content_route(run_dir),
    )

    # Extract categorized markers for the report (include all protected Cyan spans from report list even when ambient applause is hidden on Resolve ruler)
    cyan_rows = []
    purple_rows = []
    report_cyan_src = tr.get('all_report_cyan')
    if report_cyan_src is None:
        report_cyan_src = [(f_i, m) for f_i, m in tr['ordered_markers'] if str(m.get('color') or '').lower() == 'cyan']
    for f_i, m in report_cyan_src:
        dur = max(1, int(m.get('duration') or 1))
        name = str(m.get('name') or '')
        cd = str(m.get('customData') or '')
        priority = 0 if (bool(_HIGH_PRIORITY_CYAN_RE.search(name)) or ('protected-' in cd)) else 1
        cyan_rows.append({
            'priority': priority,
            'on_resolve_ruler': priority == 0 or not bool(tr['stats'].get('hidden_ambient_cyan')),
            'frame': f_i,
            'end_frame': f_i + dur,
            'start_tc': fmt_tc(f_i, fps),
            'end_tc': fmt_tc(f_i + dur, fps),
            'duration_s': round(dur / fps, 2),
            'name': name,
            'note': str(m.get('note') or ''),
        })
    blue_rows = []
    for f_i, m in tr['ordered_markers']:
        col_l = str(m.get('color') or '').lower()
        if col_l == 'purple':
            purple_rows.append({
                'frame': f_i,
                'tc': fmt_tc(f_i, fps),
                'name': str(m.get('name') or ''),
                'note': str(m.get('note') or ''),
            })
        elif col_l == 'blue':
            blue_rows.append({
                'frame': f_i,
                'tc': fmt_tc(f_i, fps),
                'name': str(m.get('name') or ''),
                'note': str(m.get('note') or ''),
            })
    blue_rows.sort(key=lambda r: r['frame'])
    cyan_rows.sort(key=lambda r: (r['priority'], r['frame']))

    # Deleted cuts summary (mapped to 02 join timecode so reviewer can jump right to every cut seam!)
    deleted = edit.get('deleted') or []
    app_p = run_dir / 'evidence' / 'approved-boundaries.json'
    approved = load(app_p) if app_p.is_file() else {}
    app_cuts = approved.get('cuts') or []
    stage2_windows = approved.get('windows') or []
    stage2_audio_count = sum(w.get('media_mode') == 'audio_only' for w in stage2_windows)
    stage2_review_note = (
        f'Stage 2 已核定 {len(stage2_windows)} 个正片窗口，其中 {stage2_audio_count} 个仅听原声。'
        '这些窗口的画面依据是 Stage 1 镜头分类，动作与展示在 Stage 4 核查。'
        if stage2_audio_count else ''
    )
    cut_rows = []
    for idx_d, (da, db) in enumerate(deleted, 1):
        da, db = int(da), int(db)
        join_02 = mapped(da, deleted)
        match_c = next((c for c in app_cuts if c.get('source_frames') == [da, db]), None)
        purpose = (match_c or {}).get('purpose') or ('packaged_intro' if da == 0 else 'repeat_interpretation')
        basis = str((match_c or {}).get('semantic_basis') or (match_c or {}).get('audio_basis') or '')[:60]
        cut_rows.append({
            'index': idx_d,
            'source_frames_01': [da, db],
            'source_tc': f'{fmt_tc(da, fps)}–{fmt_tc(db, fps)}',
            'join_02_frame': join_02,
            'join_02_tc': fmt_tc(join_02, fps),
            'duration_s': round((db - da) / fps, 2),
            'purpose': purpose,
            'basis': basis,
        })

    cut_total_s = round(sum(r['duration_s'] for r in cut_rows), 2)
    src_dur_s = round(total_01 / fps, 2) if total_01 else round((total_02 / fps) + cut_total_s, 2)
    out_dur_s = round(total_02 / fps, 2)
    title = project_name or str(anc.get('project_name') or run_dir.parent.name)

    dark_retained_alerts = _load_retained_dark_alerts(run_dir, deleted, fps)
    opening_fade_alerts = _opening_fade_alerts(app_cuts, deleted, fps)
    is_non_qa_cat = not resolved_qa_hierarchy and not tr['qa_sections']
    required_review_count = len(borderline_items) + sum(a['needs_human_review'] for a in opening_fade_alerts)
    cat_zh = {'speech': '演讲', 'course': '课程', 'qa': '问答'}.get(course_cat or '', '通用/未定类（请补分类）')

    report_doc = {
        'schema': 'rough-cut-review-report-v1',
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'project_name': title,
        'timeline_name': timeline_name,
        'video_category': course_cat,
        'content_route': detect_content_route(run_dir),
        'classification_status': 'locked' if detect_content_route(run_dir) else 'legacy-explicit' if course_cat else 'unclassified',
        'fps': fps,
        'source_duration_tc': fmt_tc(total_01, fps) if total_01 else fmt_tc(int(round(src_dur_s * fps)), fps),
        'rough_cut_duration_tc': fmt_tc(total_02, fps),
        'cut_total_seconds': cut_total_s,
        'cut_count': len(cut_rows),
        'subtitle_count': len(subs_02),
        'stage2_windows': {'total': len(stage2_windows), 'audio_only': stage2_audio_count,
                           'with_picture_strip': sum(bool(w.get('strip_path')) for w in stage2_windows)},
        'marker_stats': tr['stats'],
        'priority_1_borderline': [
            {
                'index': idx,
                'tc': fmt_tc(int(it['timeline_frames_02'][0]), fps),
                'end_tc': fmt_tc(int(it['timeline_frames_02'][1]), fps),
                'duration_s': round(float(it.get('duration_s') or 0.0), 2),
                'category': it.get('category'),
                'verbatim_transcript': str(it.get('verbatim_transcript') or ''),
                'summary': str(it.get('summary') or it.get('reason') or ''),
                'preceding_cue': ' / '.join(str(c.get('text', '')) for c in (it.get('preceding_cues') or [])[-1:]),
                'following_cue': ' / '.join(str(c.get('text', '')) for c in (it.get('following_cues') or [])[:1]),
            }
            for idx, it in enumerate(borderline_items, 1)
            if isinstance(it.get('timeline_frames_02'), list) and len(it['timeline_frames_02']) == 2
        ],
        'priority_1_dark_retained_alerts': dark_retained_alerts,
        'priority_1_opening_fade_alerts': opening_fade_alerts,
        'priority_2_protected_cyan': cyan_rows,
        'priority_3_qa_sections': tr['qa_sections'],
        'priority_3_blue_speakers': blue_rows,
        'priority_3_purple_displays': purple_rows,
        'priority_4_deleted_cuts': cut_rows,
    }

    # --- Build Markdown report ---
    yellow_legend_md = (
        f'- 🟡 **黄色旗标（{tr["stats"]["yellow_sections"]}）**：仅问答模式自动分节（当前为{cat_zh}模式，不套用问答标签）'
        if is_non_qa_cat
        else f'- 🟡 **黄色旗标（{tr["stats"]["yellow_sections"]}）**：一级问答段首（每换一位提问者插 1 面纯黄旗标，无底色遮罩）'
    )
    blue_legend_md = (
        f'- 🔵 **蓝色点标（{tr["stats"]["blue_internal"]}）**：说话人切换锚点（已保留原语境名称）'
        if is_non_qa_cat
        else f'- 🔵 **蓝色点标（{tr["stats"]["blue_internal"]}）**：二级段内切换（已由原 {tr["stats"]["raw_blue_before_denoise"]} 条去重精简）'
    )
    md_lines = [
        f'# 粗剪审片速览报告 · {title}',
        '',
        f'> **类别**：`{cat_zh}` ｜ **时间线**：`{timeline_name}` ｜ **原片 → 粗剪**：`{report_doc["source_duration_tc"]}` → `{report_doc["rough_cut_duration_tc"]}`（共删 `{len(cut_rows)}` 处 / `{cut_total_s:.1f}s`）｜ **字幕**：`{len(subs_02)}` 条（0 帧偏移）',
        *(['', stage2_review_note] if stage2_review_note else []),
        '',
        '### 达芬奇时间线 5 色清爽审片标记（已隐藏程序粉标与开口前空档，标尺零重叠）',
        yellow_legend_md,
        blue_legend_md,
        f'- 🩵 **青色长条（{tr["stats"]["cyan_protected"]}）**：不配音原声保护区（藏文念诵/念咒、现场掌声、现场笑声）',
        f'- 🟣 **紫色点标（{tr["stats"]["purple_display"]}）**：高门槛实物展示 / 关键示范手势 / PPT（已滤除 {tr["stats"]["hidden_gesture_purple"]} 条普通手势）',
        f'- 🔴 **红色点标（{tr["stats"]["red_borderline"]}）**：Stage 3 标出的待人工确认灰色边界',
        '',
        '---',
        '',
        '## 🔴 一、必看：待人工拍板的灰色边界（在达芬奇按 `Cmd+G` 输入时间码直达）',
        '',
    ]
    if report_doc['priority_1_borderline']:
        md_lines.extend([
            '| # | 02 时间码 | 时长 | 原声内容 | 前后字幕 | 审片说明 |',
            '| --- | --- | --- | --- | --- | --- |',
        ])
        for b in report_doc['priority_1_borderline']:
            cues_txt = f'{b["preceding_cue"][:16]} → {b["following_cue"][:16]}'.strip(' →') or '—'
            md_lines.append(
                f'| {b["index"]} | `{b["tc"]}–{b["end_tc"]}` | `{b["duration_s"]:.2f}s` | {b["verbatim_transcript"][:42] or "—"} | {cues_txt} | {b["summary"][:64]} |'
            )
    elif not opening_fade_alerts:
        md_lines.append('✅ **本片无待人工拍板的灰色边界或证据缺失项。**')

    for alert in opening_fade_alerts:
        md_lines.extend(['', '<div style="border:2px solid #ef4444;padding:12px">',
                         '**🔴 一号必看：片头渐亮截音告警**', '',
                         f'02 切口 `{alert["join_02_tc"]}`；被截源帧 `{alert["source_frames_01"]}`（左闭右开），源时间 `{alert["source_tc"]}`。',
                         f'首音源帧 `{alert.get("first_required_audio_frame")}`；截音 `{alert.get("clipped_audio_frames", 0)}` 帧；人工复核 `{alert["needs_human_review"]}`。',
                         str(alert.get('overlapping_subtitles') or ''), alert['summary'], '</div>'])

    if dark_retained_alerts:
        md_lines.extend([
            '',
            '### 🎬 V2 补镜提醒：保留正文音频但画面存在黑场 / 渐暗片段',
            '',
            '| # | 任务 | 02 起止时间码 | 时长 | 画面说明 | 建议处理 |',
            '| --- | --- | --- | --- | --- | --- |',
        ])
        for da in dark_retained_alerts:
            md_lines.append(
                f'| {da["index"]} | `{da["task_id"]}` | `{da["tc"]}–{da["end_tc"]}` | `{da["duration_s"]:.2f}s` | {da["summary"][:80]} | {da["suggestion"]} |'
            )

    md_lines.extend([
        '',
        '## 🩵 二、重点核对：不配音原声保护区（青标）',
        '',
        '| # | 类别 | 02 起止时间码 | 时长 | 说明 |',
        '| --- | --- | --- | --- | --- |',
    ])
    for i, c in enumerate(cyan_rows, 1):
        tag = '⭐ 藏文/念咒' if c['priority'] == 0 else '现场原声'
        md_lines.append(f'| {i} | {tag} | `{c["start_tc"]}–{c["end_tc"]}` | `{c["duration_s"]:.2f}s` | {c["name"]} |')

    md_lines.extend([
        '',
        '## 🟡 三、段落与说话人锚点（黄标 / 蓝标）及画面展示（紫标）',
        '',
    ])
    if tr['qa_sections']:
        md_lines.extend([
            '| 段落 | 02 起止时间码 | 时长 | 主题摘要 | 段内蓝标 |',
            '| --- | --- | --- | --- | --- |',
        ])
        for s in tr['qa_sections']:
            md_lines.append(f'| **{s["id"]}** | `{s["start_tc"]}–{s["end_tc"]}` | `{s["duration_s"]:.1f}s` | {s["name"]} | {s["internal_switches"]} |')
    if blue_rows:
        md_lines.extend([
            '',
            '**🔵 说话人切换锚点（蓝标）**：',
            '',
            '| # | 02 时间码 | 标记名称 | 说明 |',
            '| --- | --- | --- | --- |',
        ])
        for i_b, b_row in enumerate(blue_rows, 1):
            md_lines.append(f'| {i_b} | `{b_row["tc"]}` | **{b_row["name"]}** | {b_row["note"][:90] or "—"} |')
    if purple_rows:
        md_lines.extend(['', '**🟣 实物展示 / 关键手势（紫标）**：'])
        for p in purple_rows:
            md_lines.append(f'- `{p["tc"]}` **{p["name"]}**')

    md_lines.extend([
        '',
        '## ✂️ 四、备查：已删除片段清单（可切至 `01` 三轨对照时间线核对）',
        '',
        '| # | 02 切口时间码 | 源片起止时间码 | 删减时长 | 类型 |',
        '| --- | --- | --- | --- | --- |',
    ])
    for d in cut_rows:
        p_zh = '片头包装' if d['purpose'] == 'packaged_intro' else '重复口译'
        md_lines.append(f'| {d["index"]} | `{d["join_02_tc"]}` | `{d["source_tc"]}` | `{d["duration_s"]:.2f}s` | {p_zh} |')
    md_lines.append('')
    md_text = '\n'.join(md_lines)

    # --- Build clean standalone HTML report (1-click readable in browser) ---
    def _esc(v: Any) -> str:
        return html.escape(str(v or ''))

    border_html = (
        '<p class="ok-banner">✅ 本片无待人工拍板的灰色边界或证据缺失项。</p>'
        if not report_doc['priority_1_borderline'] and not opening_fade_alerts
        else ''
        if not report_doc['priority_1_borderline']
        else '<table><thead><tr><th>#</th><th>02 时间码</th><th>时长</th><th>原声逐字引述</th><th>前后字幕</th><th>说明</th></tr></thead><tbody>'
        + ''.join(
            f'<tr><td>{b["index"]}</td><td class="tc">{_esc(b["tc"])}–{_esc(b["end_tc"])}</td>'
            f'<td>{b["duration_s"]:.2f}s</td><td>{_esc(b["verbatim_transcript"][:60])}</td>'
            f'<td>{_esc(b["preceding_cue"][:18])} → {_esc(b["following_cue"][:18])}</td>'
            f'<td>{_esc(b["summary"][:80])}</td></tr>'
            for b in report_doc['priority_1_borderline']
        )
        + '</tbody></table>'
    )
    opening_fade_html = ''.join(
        '<div class="opening-fade-alert" style="border:2px solid #ef4444;padding:12px;margin:12px 0">'
        '<strong>🔴 一号必看：片头渐亮截音告警</strong>'
        f'<p>02 切口 <code>{_esc(a["join_02_tc"])}</code>；被截源帧 <code>{_esc(str(a["source_frames_01"]))}</code>（左闭右开）；源时间 {_esc(a["source_tc"])}。</p>'
        f'<p>首音源帧 {_esc(str(a.get("first_required_audio_frame")))}；截音 {a.get("clipped_audio_frames", 0)} 帧；人工复核 {a["needs_human_review"]}。</p>'
        f'<p>{_esc(str(a.get("overlapping_subtitles") or ""))}</p><p>{_esc(a["summary"])}</p></div>'
        for a in opening_fade_alerts
    )
    cyan_html = (
        '<table><thead><tr><th>#</th><th>重要度</th><th>02 起止时间码</th><th>时长</th><th>标记名称</th></tr></thead><tbody>'
        + ''.join(
            f'<tr class="{"hl-tib" if c["priority"] == 0 else ""}"><td>{i}</td>'
            f'<td>{"<span class=badge-tib>⭐ 藏文/念咒</span>" if c["priority"] == 0 else "现场原声"}</td>'
            f'<td class="tc">{_esc(c["start_tc"])}–{_esc(c["end_tc"])}</td>'
            f'<td>{c["duration_s"]:.2f}s</td><td>{_esc(c["name"])}</td></tr>'
            for i, c in enumerate(cyan_rows, 1)
        )
        + '</tbody></table>'
    )
    dark_alert_html = (
        '<div style="margin-top:12px"><strong>🎬 V2 补镜提醒（保留正文音频但画面存在黑场 / 渐暗）：</strong>'
        '<table><thead><tr><th>#</th><th>任务</th><th>02 起止时间码</th><th>时长</th><th>画面说明</th><th>建议处理</th></tr></thead><tbody>'
        + ''.join(
            f'<tr><td>{da["index"]}</td><td><code>{_esc(da["task_id"])}</code></td>'
            f'<td class="tc">{_esc(da["tc"])}–{_esc(da["end_tc"])}</td><td>{da["duration_s"]:.2f}s</td>'
            f'<td>{_esc(da["summary"][:100])}</td><td>{_esc(da["suggestion"])}</td></tr>'
            for da in dark_retained_alerts
        )
        + '</tbody></table></div>'
    ) if dark_retained_alerts else ''
    qa_html = (
        '<table><thead><tr><th>段落</th><th>02 起止时间码</th><th>时长</th><th>段落名称与主题</th><th>段内蓝标</th></tr></thead><tbody>'
        + ''.join(
            f'<tr><td><span class="badge-y">{_esc(s["id"])}</span></td>'
            f'<td class="tc">{_esc(s["start_tc"])}–{_esc(s["end_tc"])}</td>'
            f'<td>{s["duration_s"]:.1f}s</td><td>{_esc(s["name"])}</td><td>{s["internal_switches"]}</td></tr>'
            for s in tr['qa_sections']
        )
        + '</tbody></table>'
    ) if tr['qa_sections'] else (
        f'<p class="muted">（{cat_zh}模式，按说话人锚点审片，不套用问答分节）</p>'
        if is_non_qa_cat
        else '<p class="muted">（非问答结构或无多提问者段落）</p>'
    )

    blue_html = (
        '<table><thead><tr><th>#</th><th>02 时间码</th><th>标记名称</th><th>说明</th></tr></thead><tbody>'
        + ''.join(
            f'<tr><td>{i_b}</td><td class="tc">{_esc(b_row["tc"])}</td>'
            f'<td><strong>{_esc(b_row["name"])}</strong></td><td>{_esc(b_row["note"][:100])}</td></tr>'
            for i_b, b_row in enumerate(blue_rows, 1)
        )
        + '</tbody></table>'
    ) if blue_rows else '<p class="muted">无蓝色说话人切换标记</p>'
    purple_html = (
        '<ul>' + ''.join(f'<li><span class="tc">{_esc(p["tc"])}</span> <strong>{_esc(p["name"])}</strong></li>' for p in purple_rows) + '</ul>'
        if purple_rows else '<p class="muted">无实物展示/关键手势紫标</p>'
    )
    cuts_html = (
        '<details><summary>展开查看全部 ' + str(len(cut_rows)) + f' 处删减明细（共删 {cut_total_s:.1f}s）</summary>'
        '<table><thead><tr><th>#</th><th>02 切口时间码</th><th>源片起止</th><th>删减时长</th><th>类型</th></tr></thead><tbody>'
        + ''.join(
            f'<tr><td>{d["index"]}</td><td class="tc">{_esc(d["join_02_tc"])}</td>'
            f'<td class="tc">{_esc(d["source_tc"])}</td><td>{d["duration_s"]:.2f}s</td>'
            f'<td>{"片头包装" if d["purpose"] == "packaged_intro" else "重复口译"}</td></tr>'
            for d in cut_rows
        )
        + '</tbody></table></details>'
    )

    html_text = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>粗剪审片速览报告 · {_esc(title)}</title>
<style>
  :root {{ --bg:#0f172a; --card:#1e293b; --fg:#f1f5f9; --muted:#94a3b8; --border:#334155; }}
  body {{ margin:0; padding:24px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif; line-height:1.55; }}
  .wrap {{ max-width:1040px; margin:0 auto; }}
  h1 {{ font-size:22px; margin:0 0 8px; }}
  h2 {{ font-size:16px; margin:24px 0 10px; border-left:4px solid #38bdf8; padding-left:10px; }}
  h2.red {{ border-color:#ef4444; }}
  h2.cyan {{ border-color:#06b6d4; }}
  h2.yellow {{ border-color:#eab308; }}
  .kpi {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin:16px 0; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }}
  .card .lbl {{ color:var(--muted); font-size:12px; }}
  .card .val {{ font-size:18px; font-weight:700; margin-top:4px; }}
  .legend {{ display:flex; flex-wrap:wrap; gap:8px; margin:12px 0 4px; font-size:13px; }}
  .pill {{ padding:4px 10px; border-radius:999px; background:var(--card); border:1px solid var(--border); }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border-radius:10px; overflow:hidden; font-size:13px; }}
  th, td {{ padding:8px 10px; border-bottom:1px solid var(--border); text-align:left; vertical-align:top; }}
  th {{ background:#0b1220; color:#cbd5e1; font-weight:600; }}
  .tc {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; white-space:nowrap; color:#7dd3fc; }}
  .hl-tib {{ background:rgba(6,182,212,0.12); }}
  .badge-tib {{ background:#0e7490; color:#ecfeff; padding:2px 7px; border-radius:6px; font-size:12px; white-space:nowrap; }}
  .badge-y {{ background:#854d0e; color:#fef9c3; padding:2px 8px; border-radius:6px; font-weight:600; font-size:12px; }}
  .ok-banner {{ background:rgba(16,185,129,0.14); border:1px solid #10b981; padding:10px 14px; border-radius:8px; }}
  .muted {{ color:var(--muted); font-size:13px; }}
  details {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:10px 14px; }}
  summary {{ cursor:pointer; font-weight:600; }}
</style></head><body><div class="wrap">
  <h1>粗剪审片速览报告 · {_esc(title)}</h1>
  <div class="muted">时间线：<code>{_esc(timeline_name)}</code> ｜ {fps:g}fps ｜ 达芬奇跳转快捷键：<code>Cmd+G</code> 输入时间码</div>
  {f'<div class="muted">{_esc(stage2_review_note)}</div>' if stage2_review_note else ''}
  <div class="kpi">
    <div class="card"><div class="lbl">原片 → 粗剪</div><div class="val">{_esc(report_doc["source_duration_tc"])} → {_esc(report_doc["rough_cut_duration_tc"])}</div></div>
    <div class="card"><div class="lbl">删减译文/包装</div><div class="val">{len(cut_rows)} 处 / {cut_total_s:.1f}s</div></div>
    <div class="card"><div class="lbl">待人工拍板边界</div><div class="val" style="color:{"#f87171" if required_review_count else "#34d399"}">{required_review_count} 处</div></div>
    <div class="card"><div class="lbl">{"说话人锚点 / 保护青标" if is_non_qa_cat else "问答大段落 / 保护青标"}</div><div class="val">{f"{len(blue_rows)} 处" if is_non_qa_cat else f"{len(tr['qa_sections'])} 段"} / {len(cyan_rows)} 条</div></div>
  </div>
  <div class="legend">
    <span class="pill">🟡 {"黄色旗标：仅问答模式分节（0）" if is_non_qa_cat else f"黄色旗标：一级问答段首（{tr['stats']['yellow_sections']}）"}</span>
    <span class="pill">🔵 {"蓝色点标：说话人切换锚点（" + str(tr["stats"]["blue_internal"]) + "）" if is_non_qa_cat else f"蓝色点标：二级段内切换（{tr['stats']['blue_internal']}，原 {tr['stats']['raw_blue_before_denoise']}）"}</span>
    <span class="pill">🩵 青色长条：不配音原声保护（藏文/掌声/笑声：{tr["stats"]["cyan_protected"]}）</span>
    <span class="pill">🟣 紫色点标：实物展示/关键手势（{tr["stats"]["purple_display"]}）</span>
    <span class="pill">🔴 红色点标：待确认边界（{tr["stats"]["red_borderline"]}）</span>
  </div>
  <h2 class="red">一、必看：待人工拍板的灰色边界</h2>
  {border_html}
  {opening_fade_html}
  {dark_alert_html}
  <h2 class="cyan">二、重点核对：不配音原声保护区（青标）</h2>
  {cyan_html}
  <h2 class="yellow">三、段落与说话人锚点（黄标 / 蓝标）及画面展示（紫标）</h2>
  {qa_html}
  <div style="margin-top:10px"><strong>🔵 说话人切换锚点（蓝标）：</strong>{blue_html}</div>
  <div style="margin-top:10px"><strong>🟣 实物展示 / 关键手势（紫标）：</strong>{purple_html}</div>
  <h2>四、备查：删减明细（对照 01 三轨时间线）</h2>
  {cuts_html}
</div></body></html>
"""

    dest_dirs = [run_dir]
    if output_dir is not None:
        od = Path(output_dir).expanduser().resolve()
        if od != run_dir:
            dest_dirs.append(od)
    saved: dict[str, str] = {}
    safe_stem = f'{title}·粗剪审片速览报告' if project_name else '粗剪审片速览报告'
    for idx_d, d in enumerate(dest_dirs):
        d.mkdir(parents=True, exist_ok=True)
        stem = safe_stem if idx_d > 0 else 'review-summary-report'
        md_p = d / f'{stem}.md'
        html_p = d / f'{stem}.html'
        json_p = d / f'{stem}.json'
        md_p.write_text(md_text, encoding='utf-8')
        html_p.write_text(html_text, encoding='utf-8')
        json_p.write_text(json.dumps(report_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if idx_d == len(dest_dirs) - 1:
            saved = {'md_path': str(md_p), 'html_path': str(html_p), 'json_path': str(json_p)}

    return {**report_doc, **saved}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--project', default='')
    p.add_argument('--timeline-name', default='02')
    p.add_argument('--out-dir', type=Path, default=None)
    p.add_argument('--shadow-report', type=Path, default=None)
    a = p.parse_args()
    res = generate_review_report(
        a.run,
        project_name=a.project,
        timeline_name=a.timeline_name,
        output_dir=a.out_dir,
        shadow_report_path=a.shadow_report,
    )
    print(json.dumps({k: v for k, v in res.items() if k not in ('priority_4_deleted_cuts',)}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
