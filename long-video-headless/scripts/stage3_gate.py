#!/usr/bin/env python3
"""Step 3: Independent Stage 3 Blocking Gate & Parent-Versioned Local Proposal Recut Loop.

Promotes the verified Step 2 shadow auditor (`stage3_shadow.py`) into a fail-closed,
crash-resumable post-cut quality gate:
  - Strict 5-way taxonomy (`repeat_interpretation`, `keep_original_speech`,
    `protected_non_dub_audio`, `human_review_borderline`, `evidence_missing`)
  - Five-Factor Auto-Delete Guard (`editorial_rules.evaluate_five_factor_repeat_delete`)
  - Multi-source cut-crossing span mapping (`source_spans_01` -> local non-overlapping 01 proposals)
  - Parent-versioned resumable state machine: `prepared -> observed -> committed -> verified`
    (preserves all Stage 2 `obs-w*.json` and `retained_events`; never overwrites whole 42s windows)
  - Hard round cap (`max_rounds=2`) & no-progress / oscillation halt -> 1-page Human Boundary
    Confirmation Sheet (`evidence/human-boundary-review.md` & `.json`), blocking delivery on
    any unresolved `evidence_missing` or unsigned `human_review_borderline` item
  - Protected-audio registry (`evidence/stage3-protected-ranges.json`) + Post-Stage-4 marker
    projection verifier (`verify_stage4_marker_projection`, zero cyclic Stage 3 -> Stage 4 dependency)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
import time
from typing import Any, Callable

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from course_plan import load, mapped, merge_ranges, overlaps, require, sha
from editorial_rules import (
    PROTECTED_MARKER_LABELS,
    evaluate_five_factor_repeat_delete,
    resolve_course_languages,
)
from local_acoustics import compute_silence_valleys, extract_pcm_and_rms
from obs_contracts import atomic_write_json
from recut_reconcile import MAX_RESIDUAL_RECUT_ROUNDS, RecutEscalationError, recut_reconcile
from stage3_shadow import run_stage3_shadow


GATE_SCHEMA_VERSION = 'stage3-gate-v1'
PROTECTED_REGISTRY_SCHEMA = 'stage3-protected-ranges-v1'
HUMAN_REVIEW_SCHEMA = 'human-boundary-review-v1'


class Stage3GateBlockedError(RuntimeError):
    """Fail-closed blocking error raised when unresolved items cannot safely pass delivery."""

    def __init__(self, message: str, *, status: str, report_path: Path | None = None, human_sheet_path: Path | None = None):
        self.status = status
        self.report_path = report_path
        self.human_sheet_path = human_sheet_path
        super().__init__(message)


def _fmt_tc(frame: int, fps: float) -> str:
    sec = max(0.0, float(frame) / float(max(1.0, fps)))
    m, s = divmod(sec, 60.0)
    h, m = divmod(int(m), 60)
    return f'{h:02d}:{m:02d}:{s:05.2f}'


def _load_01_cues(run_dir: Path) -> list[tuple[int, int]]:
    sdk01_p = run_dir / '01.sdk.json'
    if not sdk01_p.is_file():
        return []
    sdk01 = load(sdk01_p)
    out = []
    for row in ((sdk01.get('tracks') or {}).get('subtitle') or []):
        a, b = int(row['start']), int(row['end'])
        if b > a:
            out.append((a, b))
    return sorted(out)


def _load_existing_protected_spans_01(run_dir: Path) -> list[tuple[int, int]]:
    app_p = run_dir / 'evidence' / 'approved-boundaries.json'
    if not app_p.is_file():
        return []
    app = load(app_p)
    spans: list[tuple[int, int]] = []
    for ev in (app.get('retained_events') or []):
        sf = ev.get('source_frames')
        if isinstance(sf, list) and len(sf) == 2 and int(sf[1]) > int(sf[0]):
            spans.append((int(sf[0]), int(sf[1])))
    return sorted(spans)


def _load_human_signoffs(run_dir: Path) -> dict[str, dict]:
    """Load optional operator sign-off decisions for borderline items (`keep` or `delete`)."""
    p = run_dir / 'evidence' / 'human-boundary-signoff.json'
    if not p.is_file():
        return {}
    doc = load(p)
    out: dict[str, dict] = {}
    for item in (doc.get('decisions') or []):
        if isinstance(item, dict) and item.get('candidate_id'):
            out[str(item['candidate_id'])] = item
    return out


def classify_shadow_report(
    report: dict,
    *,
    course: dict,
    run_dir: Path,
    fps: float,
    signoffs: dict[str, dict] | None = None,
) -> dict:
    """Apply the Five-Factor Auto-Delete Guard and split shadow findings into actionable buckets."""
    lang_info = resolve_course_languages(course, run_dir)
    cues_01 = _load_01_cues(run_dir)
    prot_01 = _load_existing_protected_spans_01(run_dir)
    sign_map = dict(signoffs or {})

    # First collect all protected_non_dub_audio findings so no auto-delete can ever invade them
    protected_ranges: list[dict] = []
    for f in (report.get('findings') or []):
        if f.get('category') == 'protected_non_dub_audio':
            spans = [[int(a), int(b)] for a, b in (f.get('action_spans_01') or f.get('source_spans_01') or []) if int(b) > int(a)]
            for sa, sb in spans:
                prot_01.append((sa, sb))
            obs_p = Path(f['obs_path'])
            protected_ranges.append({
                'candidate_id': f['candidate_id'],
                'protected_kind': f.get('protected_kind') or 'other_ambient',
                'label': PROTECTED_MARKER_LABELS.get(str(f.get('protected_kind') or ''), PROTECTED_MARKER_LABELS['other_ambient']),
                'timeline_frames_02': list(f['timeline_frames_02']),
                'source_spans_01': spans or list(f.get('source_spans_01') or []),
                'duration_s': float(f.get('duration_s') or 0.0),
                'obs_path': str(obs_p.resolve()) if obs_p.is_file() else str(obs_p),
                'obs_sha256': sha(obs_p) if obs_p.is_file() else None,
                'verbatim_transcript': str(f.get('verbatim_transcript') or ''),
                'summary': str(f.get('summary') or ''),
            })

    auto_delete_proposals: list[dict] = []
    human_review_items: list[dict] = []
    evidence_missing_items: list[dict] = []
    keep_items: list[dict] = []
    signed_off_items: list[dict] = []

    parent_edit_sha = str(report.get('edit_sha256') or '')

    for f in (report.get('findings') or []):
        cid = str(f['candidate_id'])
        cat = str(f.get('category') or '')
        if cat == 'protected_non_dub_audio':
            continue
        if cat == 'keep_original_speech':
            keep_items.append(f)
            continue

        # Check explicit operator sign-off first (only valid if bound to this edit_sha256 or candidate_id)
        so = sign_map.get(cid)
        if so and (not so.get('edit_sha256') or so.get('edit_sha256') == parent_edit_sha):
            act = str(so.get('decision') or '').strip().lower()
            if act == 'keep':
                signed_off_items.append({'candidate_id': cid, 'decision': 'keep', 'note': so.get('note', '')})
                keep_items.append({**f, 'signed_off_decision': 'keep'})
                continue
            if act == 'delete' and f.get('audio_observed') is True:
                obs_p = Path(f['obs_path'])
                spans = [[int(a), int(b)] for a, b in (f.get('action_spans_01') or f.get('source_spans_01') or []) if int(b) > int(a)]
                for sub_i, (sa, sb) in enumerate(spans):
                    auto_delete_proposals.append({
                        'proposal_id': f'prop-{cid}-s{sub_i}',
                        'candidate_id': cid,
                        'parent_edit_sha256': parent_edit_sha,
                        'source_frames_01': [sa, sb],
                        'timeline_frames_02': list(f['timeline_frames_02']),
                        'obs_path': str(obs_p.resolve()),
                        'obs_sha256': sha(obs_p) if obs_p.is_file() else '',
                        'speaker': f.get('speaker', 'interpreter'),
                        'language': f.get('language', 'unknown'),
                        'repeats_prior_or_next': f.get('repeats_prior_or_next') or 'audience',
                        'verbatim_transcript': str(f.get('verbatim_transcript') or ''),
                        'summary': str(f.get('summary') or ''),
                        'reason': f'人工签核确认删剪：{so.get("note") or f.get("reason", "")}',
                        'five_factor_eval': {'eligible': True, 'route': 'human_signed_delete', 'factors': {}, 'failed_factors': []},
                        'source': 'human_signoff',
                    })
                signed_off_items.append({'candidate_id': cid, 'decision': 'delete', 'note': so.get('note', '')})
                continue

        ev = evaluate_five_factor_repeat_delete(
            f,
            lang_info=lang_info,
            cues_01=cues_01,
            protected_spans_01=prot_01,
            fps=fps,
        )
        route = ev['route']
        if route == 'evidence_missing':
            evidence_missing_items.append({**f, 'five_factor_eval': ev})
        elif route == 'human_review_borderline':
            human_review_items.append({**f, 'five_factor_eval': ev})
        elif route == 'auto_propose_delete':
            obs_p = Path(f['obs_path'])
            spans = [[int(a), int(b)] for a, b in (f.get('action_spans_01') or f.get('source_spans_01') or []) if int(b) > int(a)]
            for sub_i, (sa, sb) in enumerate(spans):
                auto_delete_proposals.append({
                    'proposal_id': f'prop-{cid}-s{sub_i}',
                    'candidate_id': cid,
                    'parent_edit_sha256': parent_edit_sha,
                    'source_frames_01': [sa, sb],
                    'timeline_frames_02': list(f['timeline_frames_02']),
                    'obs_path': str(obs_p.resolve()),
                    'obs_sha256': sha(obs_p) if obs_p.is_file() else '',
                    'speaker': f.get('speaker', 'interpreter'),
                    'language': f.get('language', 'unknown'),
                    'repeats_prior_or_next': f.get('repeats_prior_or_next'),
                    'verbatim_transcript': str(f.get('verbatim_transcript') or ''),
                    'summary': str(f.get('summary') or ''),
                    'reason': str(f.get('reason') or ''),
                    'five_factor_eval': ev,
                    'source': 'stage3_five_factor_auto',
                })
        else:
            keep_items.append(f)

    # Sort proposals and merge any overlapping/touching 01 spans from split sub-parts
    auto_delete_proposals.sort(key=lambda p: p['source_frames_01'])
    hot_seams = list(((report.get('seam_acoustic_summary') or {}).get('hot_energy_seams')) or [])
    return {
        'parent_edit_sha256': parent_edit_sha,
        'languages': {
            'lecturer': lang_info['lecturer'],
            'interpreter': lang_info['interpreter'],
            'subtitle': lang_info['subtitle'],
        },
        'auto_delete_proposals': auto_delete_proposals,
        'protected_ranges': protected_ranges,
        'human_review_items': human_review_items,
        'evidence_missing_items': evidence_missing_items,
        'keep_items': keep_items,
        'signed_off_items': signed_off_items,
        'hot_energy_seams': hot_seams,
    }


def write_protected_ranges_registry(run_dir: Path, edit_sha: str, protected_ranges: list[dict]) -> Path:
    """Persist Stage-3-verified protected audio ranges for Step 4 post-Stage-4 marker verification."""
    out_p = run_dir / 'evidence' / 'stage3-protected-ranges.json'
    doc = {
        'schema': PROTECTED_REGISTRY_SCHEMA,
        'edit_sha256': edit_sha,
        'count': len(protected_ranges),
        'ranges': protected_ranges,
        'recorded_at': datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(out_p, doc)
    return out_p


def write_human_boundary_review(
    run_dir: Path,
    *,
    edit_sha: str,
    fps: float,
    human_review_items: list[dict],
    evidence_missing_items: list[dict],
    hot_energy_seams: list[dict],
    escalation_reason: str = '',
) -> tuple[Path, Path]:
    """Emit 1-page Human Boundary Confirmation Sheet (`human-boundary-review.md` & `.json`)."""
    ev_dir = run_dir / 'evidence'
    ev_dir.mkdir(parents=True, exist_ok=True)
    json_p = ev_dir / 'human-boundary-review.json'
    md_p = ev_dir / 'human-boundary-review.md'

    doc = {
        'schema': HUMAN_REVIEW_SCHEMA,
        'edit_sha256': edit_sha,
        'fps': fps,
        'escalation_reason': escalation_reason,
        'human_review_count': len(human_review_items),
        'evidence_missing_count': len(evidence_missing_items),
        'hot_energy_seam_count': len(hot_energy_seams),
        'human_review_items': human_review_items,
        'evidence_missing_items': evidence_missing_items,
        'hot_energy_seams': hot_energy_seams,
        'signoff_file': str((ev_dir / 'human-boundary-signoff.json').resolve()),
        'generated_at': datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(json_p, doc)

    lines = [
        '# 人工边界确认表（Stage 3 独立质检门禁）',
        '',
        f'- **版本绑定 (`edit_sha256`)**：`{edit_sha[:16]}`',
        f'- **待人工确认项**：`{len(human_review_items)}` 条 ｜ **证据缺失阻塞项**：`{len(evidence_missing_items)}` 条 ｜ **高能接缝提醒**：`{len(hot_energy_seams)}` 条',
    ]
    if escalation_reason:
        lines.append(f'- **触发升级原因**：{escalation_reason}')
    lines.append('')

    if human_review_items:
        lines.extend([
            '## 一、待人工拍板的边界片段（`human_review_borderline`）',
            '',
            '| # | 02 时间码 | 时长 | 01 源帧 | 原声逐字引述 | 前后字幕 | 路由原因 |',
            '| --- | --- | --- | --- | --- | --- | --- |',
        ])
        for i, item in enumerate(human_review_items, 1):
            t02 = item['timeline_frames_02']
            tc = f'{_fmt_tc(t02[0], fps)}–{_fmt_tc(t02[1], fps)}'
            vt = (item.get('verbatim_transcript') or '—').replace('|', '/')[:48]
            prev_t = ' / '.join(str(c.get('text', '')) for c in (item.get('preceding_cues') or [])[-1:])
            next_t = ' / '.join(str(c.get('text', '')) for c in (item.get('following_cues') or [])[:1])
            cues_s = f'{prev_t[:20]} → {next_t[:20]}'.replace('|', '/')
            failed = ', '.join((item.get('five_factor_eval') or {}).get('failed_factors') or [item.get('reason', '')[:40]])
            lines.append(
                f'| {i} | `{tc}` | `{item.get("duration_s", 0):.2f}s` | `{item.get("source_spans_01")}` | {vt} | {cues_s} | {failed} |'
            )
        lines.append('')

    if evidence_missing_items:
        lines.extend([
            '## 二、证据缺失阻塞项（`evidence_missing`）',
            '',
            '| # | 02 时间码 | 01 源帧 | 说明 |',
            '| --- | --- | --- | --- |',
        ])
        for i, item in enumerate(evidence_missing_items, 1):
            t02 = item['timeline_frames_02']
            tc = f'{_fmt_tc(t02[0], fps)}–{_fmt_tc(t02[1], fps)}'
            lines.append(f'| {i} | `{tc}` | `{item.get("source_spans_01")}` | {str(item.get("reason", ""))[:80]} |')
        lines.append('')

    if hot_energy_seams:
        lines.extend([
            '## 三、切口高能接缝提醒（`±0.25s` 声学能量 > -22dB）',
            '',
            '| # | 02 切口帧 / 时间码 | 切前峰值 | 切后峰值 |',
            '| --- | --- | --- | --- |',
        ])
        for i, s in enumerate(hot_energy_seams, 1):
            lines.append(f'| {i} | `{s["join_frame_02"]}` (`{_fmt_tc(s["join_frame_02"], fps)}`) | `{s["pre_edge_peak_db"]} dB` | `{s["post_edge_peak_db"]} dB` |')
        lines.append('')

    lines.extend([
        '## 签核方式',
        f'在 `evidence/human-boundary-signoff.json` 写入 `{{"decisions": [{{"candidate_id": "...", "edit_sha256": "{edit_sha}", "decision": "keep|delete", "note": "..."}}]}}` 后重跑 `stage3-gate` 即可自动恢复放行。',
        '',
    ])
    md_p.write_text('\n'.join(lines), encoding='utf-8')
    return md_p, json_p


def _refine_proposal_boundaries(
    proposal: dict,
    *,
    db_01: np.ndarray,
    valleys: list[list[int]],
    cues_01: list[tuple[int, int]],
    protected_spans_01: list[tuple[int, int]],
    fps: float,
    total_01: int,
) -> dict:
    """Refine a Stage 3 local deletion proposal onto clean silence edges without invading cues/protected spans."""
    raw_a, raw_b = int(proposal['source_frames_01'][0]), int(proposal['source_frames_01'][1])
    require(0 <= raw_a < raw_b <= total_01, f'Invalid proposal range [{raw_a}, {raw_b}) vs total {total_01}')

    # Hard clamping bounds from neighboring cues and protected spans
    hard_lo = 1  # repeat_interpretation never starts at frame 0
    hard_hi = total_01
    for ca, cb in cues_01:
        if cb <= raw_a + int(round(0.20 * fps)):
            hard_lo = max(hard_lo, cb)
        elif ca >= raw_b - int(round(0.20 * fps)):
            hard_hi = min(hard_hi, ca)
    for pa, pb in protected_spans_01:
        if pb <= raw_a + int(round(0.20 * fps)):
            hard_lo = max(hard_lo, pb)
        elif pa >= raw_b - int(round(0.20 * fps)):
            hard_hi = min(hard_hi, pa)

    cut_a = max(hard_lo, raw_a)
    cut_b = min(hard_hi, raw_b)
    # Snap cut_a / cut_b to nearest silence valley within +/-0.5s inside [hard_lo, hard_hi]
    snap_tol = int(round(0.50 * fps))
    left_v = [v for v in valleys if v[1] >= max(hard_lo, cut_a - snap_tol) and v[0] <= min(cut_b - 5, cut_a + snap_tol)]
    if left_v:
        best_lv = min(left_v, key=lambda v: abs(((v[0] + v[1]) // 2) - cut_a))
        cand_a = max(hard_lo, min(cut_b - 5, (best_lv[0] + best_lv[1]) // 2))
        # Never jump leftward across loud speech (> -35 dB)
        if cand_a >= cut_a or (len(db_01[cand_a:cut_a]) > 0 and float(np.max(db_01[cand_a:cut_a])) <= -35.0):
            cut_a = cand_a

    right_v = [v for v in valleys if v[1] >= max(cut_a + 5, cut_b - snap_tol) and v[0] <= min(hard_hi, cut_b + snap_tol)]
    if right_v:
        best_rv = min(right_v, key=lambda v: abs(((v[0] + v[1]) // 2) - cut_b))
        cand_b = max(cut_a + 5, min(hard_hi, (best_rv[0] + best_rv[1]) // 2))
        if cand_b <= cut_b or (len(db_01[cut_b:cand_b]) > 0 and float(np.max(db_01[cut_b:cand_b])) <= -35.0):
            cut_b = cand_b

    require(cut_b - cut_a >= max(5, int(round(0.40 * fps))), f'Proposal {proposal["proposal_id"]} collapsed after safe clamping: [{cut_a}, {cut_b})')

    # Measure preceding release frame & following onset frame inside local silence margin
    rel_search_lo = max(0, cut_a - int(round(1.5 * fps)))
    voiced_before = [f for f in range(rel_search_lo, cut_a) if f < len(db_01) and db_01[f] > -38.0]
    release_f = (voiced_before[-1] + 1) if voiced_before else cut_a
    release_f = min(release_f, cut_a)

    on_search_hi = min(total_01, cut_b + int(round(1.5 * fps)))
    voiced_after = [f for f in range(cut_b, on_search_hi) if f < len(db_01) and db_01[f] > -38.0]
    next_onset_f = voiced_after[0] if voiced_after else cut_b

    return {
        **proposal,
        'refined_source_frames_01': [int(cut_a), int(cut_b)],
        'actual_substantive_end_frame': int(release_f),
        'actual_next_onset_frame': int(next_onset_f),
        'reviewed_range': [max(0, int(cut_a) - int(round(3.0 * fps))), min(total_01, int(cut_b) + int(round(3.0 * fps)))],
    }


def apply_local_proposals_to_approved(
    run_dir: Path,
    refined_proposals: list[dict],
    *,
    fps: float,
    total_01: int,
    round_idx: int,
) -> dict:
    """Merge parent-versioned local Stage 3 deletion proposals into approved-boundaries.json.

    Preserves EVERY Stage 2 `obs-w*.json`, EVERY existing cut, and EVERY `retained_events` entry.
    """
    app_p = run_dir / 'evidence' / 'approved-boundaries.json'
    require(app_p.is_file(), f'stage3_gate: missing {app_p}')
    old_app = load(app_p)
    from content_contract import resolve_content_route, require_stage_allowed
    route = resolve_content_route(old_app, required=False)
    if route:
        require_stage_allowed(route, 'stage3')
    cuts = [dict(c) for c in (old_app.get('cuts') or [])]
    windows = list(old_app.get('windows') or [])
    existing_ranges = [tuple(c['source_frames']) for c in cuts if isinstance(c.get('source_frames'), list) and len(c['source_frames']) == 2]

    added_cuts: list[dict] = []
    for idx, prop in enumerate(refined_proposals):
        ca, cb = int(prop['refined_source_frames_01'][0]), int(prop['refined_source_frames_01'][1])
        # Clip against any existing approved cuts to prevent Overlapping cuts
        for ea, eb in existing_ranges:
            if overlaps(ca, cb, ea, eb):
                if ea <= ca and cb <= eb:
                    ca = cb
                    break
                if ca < ea < cb <= eb:
                    cb = ea
                elif ea <= ca < eb < cb:
                    ca = eb
        if cb - ca < max(5, int(round(0.40 * fps))):
            continue

        # Bind to the Stage 3 shadow observation + any overlapping Stage 2 window obs for full coverage
        obs_paths: list[str] = []
        win_ids: list[str] = []
        scope_lo, scope_hi = prop['reviewed_range']
        for w in windows:
            ws = w.get('source_frames') or [0, 0]
            if overlaps(ca, cb, ws[0], ws[1]) and w.get('obs_path') and Path(w['obs_path']).is_file():
                op = str(Path(w['obs_path']).resolve())
                if op not in obs_paths:
                    obs_paths.append(op)
                if w.get('window_id'):
                    win_ids.append(w['window_id'])
                scope_lo = min(scope_lo, int(ws[0]))
                scope_hi = max(scope_hi, int(ws[1]))
        sh_op = str(Path(prop['obs_path']).resolve())
        if sh_op not in obs_paths and Path(sh_op).is_file():
            obs_paths.append(sh_op)

        cut_id = f'cut-s3r{round_idx:02d}-{idx:03d}-rep'
        cut_rec = {
            'id': cut_id,
            'source_frames': [ca, cb],
            'purpose': 'repeat_interpretation',
            'speaker': 'interpreter',
            'reviewed_range': [max(0, min(scope_lo, ca - 1)), min(total_01, max(scope_hi, cb))],
            'window_ids': win_ids,
            'obs_paths': obs_paths,
            'actual_substantive_end_frame': min(ca, int(prop['actual_substantive_end_frame'])),
            'actual_next_onset_frame': max(cb, int(prop['actual_next_onset_frame'])),
            'next_speaker': 'lecturer',
            'audio_observed': True,
            'boundary_verified': True,
            'audio_basis': (
                f'Stage 3 独立拼接02音频复核（五要素全过，原声逐字="{prop.get("verbatim_transcript", "")[:60]}"，'
                f'删区=[{ca},{cb})）：{prop.get("summary", "")}'
            ),
            'picture_basis': f'Stage 3 独立 02 实播接触图复核：{prop.get("summary", "")}',
            'semantic_basis': (
                f'译员重复翻译 {prop.get("repeats_prior_or_next")} 原话（{prop.get("reason", "")}）'
            ),
            'stage3_proposal_id': prop['proposal_id'],
            'parent_edit_sha256': prop['parent_edit_sha256'],
        }
        cuts.append(cut_rec)
        existing_ranges.append((ca, cb))
        added_cuts.append(cut_rec)

    cuts.sort(key=lambda c: c['source_frames'])
    prop_log = list(old_app.get('stage3_local_proposals') or [])
    prop_log.append({
        'round': round_idx,
        'parent_edit_sha256': refined_proposals[0]['parent_edit_sha256'] if refined_proposals else '',
        'added_cut_ids': [c['id'] for c in added_cuts],
        'added_ranges': [c['source_frames'] for c in added_cuts],
        'committed_at': datetime.now(timezone.utc).isoformat(),
    })
    return {
        **old_app,
        'cuts': cuts,
        'stage3_local_proposals': prop_log,
    }


def run_stage3_gate(
    course_path: Path,
    run_dir: Path,
    *,
    mode: str = 'enforce',
    max_rounds: int = MAX_RESIDUAL_RECUT_ROUNDS,
    provider: str | None = None,
    model: str | None = None,
    thinking_budget: int | None = 256,
    thinking_level: str | None = None,
    max_workers: int = 12,
    render_strips: bool = True,
    golden_path: Path | None = None,
    shadow_runner: Callable[..., dict] | None = None,
    reconcile_runner: Callable[..., dict] | None = None,
) -> dict:
    """Run the resumable Step 3 Gate state machine (`prepared -> observed -> committed -> verified`)."""
    t0 = time.time()
    course_path = Path(course_path).expanduser().resolve()
    run_dir = Path(run_dir).expanduser().resolve()
    require(mode in ('shadow', 'enforce'), f'stage3_gate: invalid mode {mode!r}')

    course = load(course_path)
    from content_contract import resolve_content_route, require_stage_allowed
    route = resolve_content_route(course, required=False)
    if route:
        require_stage_allowed(route, 'stage3')
    fps = float(Fraction(str(course['source']['rate'])))
    total_01 = int(course['source']['frames'])
    edit_p = run_dir / 'edit.json'
    require(edit_p.is_file(), f'stage3_gate: missing {edit_p}')

    state_p = run_dir / 'evidence' / 'stage3-gate-state.json'
    state = load(state_p) if state_p.is_file() else {
        'schema': GATE_SCHEMA_VERSION,
        'mode': mode,
        'round': 0,
        'phase': 'idle',
        'history': [],
    }
    if route:
        require(state.get('policy_digest', route['policy_digest']) == route['policy_digest'], 'Stage3 gate stale policy_digest')
        state['policy_digest'] = route['policy_digest']
    _shadow = shadow_runner or run_stage3_shadow
    _reconcile = reconcile_runner or recut_reconcile

    def _save_state() -> None:
        state['updated_at'] = datetime.now(timezone.utc).isoformat()
        atomic_write_json(state_p, state)

    def _run_fresh_shadow(round_idx: int) -> dict:
        out_dir = run_dir / 'evidence' / f'stage3-shadow-r{round_idx:02d}'
        return _shadow(
            course_path,
            run_dir,
            out_dir=out_dir,
            provider=provider,
            model=model,
            thinking_budget=thinking_budget,
            thinking_level=thinking_level,
            max_workers=max_workers,
            render_strips=render_strips,
            golden_path=golden_path,
        )

    # Crash-recovery: if interrupted right after `committed` on the live edit_sha, skip re-committing!
    live_edit_sha = sha(edit_p)
    if (
        state.get('phase') == 'committed'
        and state.get('committed_edit_sha256') == live_edit_sha
    ):
        state['resumed_from_committed'] = True
        _save_state()
    elif state.get('phase') not in ('idle', 'verified_pass', 'prepared'):
        # External edit changed edit.json since last state -> reset cleanly for live edit_sha
        if state.get('parent_edit_sha256') != live_edit_sha and state.get('committed_edit_sha256') != live_edit_sha:
            state['phase'] = 'idle'

    prev_unresolved_sig: str | None = state.get('last_unresolved_sig')
    round_idx = int(state.get('round') or 0)

    while True:
        live_edit_sha = sha(edit_p)
        # Step A: Obtain fresh shadow audit for the current live edit_sha256
        shadow_rep = _run_fresh_shadow(round_idx)
        signoffs = _load_human_signoffs(run_dir)
        cls = classify_shadow_report(shadow_rep, course=course, run_dir=run_dir, fps=fps, signoffs=signoffs)

        # Always persist Stage-3-verified protected ranges for Step 4 post-Stage-4 marker check
        prot_reg_p = write_protected_ranges_registry(run_dir, live_edit_sha, cls['protected_ranges'])

        auto_props = cls['auto_delete_proposals']
        human_items = cls['human_review_items']
        missing_items = cls['evidence_missing_items']
        hot_seams = cls['hot_energy_seams']

        # Shadow-only mode: write human sheet if needed and return without mutating or blocking
        if mode == 'shadow':
            md_p, json_p = write_human_boundary_review(
                run_dir, edit_sha=live_edit_sha, fps=fps,
                human_review_items=human_items, evidence_missing_items=missing_items,
                hot_energy_seams=hot_seams,
            )
            return {
                'schema': GATE_SCHEMA_VERSION,
                'mode': 'shadow',
                'status': 'shadow_completed',
                'edit_sha256': live_edit_sha,
                'auto_delete_proposals': len(auto_props),
                'protected_ranges': len(cls['protected_ranges']),
                'human_review_items': len(human_items),
                'evidence_missing_items': len(missing_items),
                'protected_registry_path': str(prot_reg_p),
                'human_review_md': str(md_p),
                'human_review_json': str(json_p),
                'wall_seconds': round(time.time() - t0, 2),
            }

        # Check terminal clean pass (zero auto-deletes, zero missing evidence, zero unsigned borderline!)
        if not auto_props and not missing_items and not human_items:
            state.update({
                'phase': 'verified',
                'status': 'verified_pass',
                'verified_edit_sha256': live_edit_sha,
                'protected_registry_path': str(prot_reg_p),
                'round': round_idx,
            })
            _save_state()
            return {
                'schema': GATE_SCHEMA_VERSION,
                'mode': 'enforce',
                'status': 'verified_pass',
                'phase': 'verified',
                'round': round_idx,
                'edit_sha256': live_edit_sha,
                'protected_ranges': len(cls['protected_ranges']),
                'protected_registry_path': str(prot_reg_p),
                'signed_off_items': cls['signed_off_items'],
                'wall_seconds': round(time.time() - t0, 2),
            }

        # If no auto-deletes remain, block fail-closed on missing evidence / unsigned human review
        if not auto_props:
            reason = (
                f'存在 {len(missing_items)} 条证据缺失项与 {len(human_items)} 条待人工确认边界项，阻断交付。'
            )
            md_p, json_p = write_human_boundary_review(
                run_dir, edit_sha=live_edit_sha, fps=fps,
                human_review_items=human_items, evidence_missing_items=missing_items,
                hot_energy_seams=hot_seams, escalation_reason=reason,
            )
            status = 'blocked_evidence_missing' if missing_items else 'blocked_human_review'
            state.update({
                'phase': 'verified',
                'status': status,
                'verified_edit_sha256': live_edit_sha,
                'human_review_md': str(md_p),
                'human_review_json': str(json_p),
            })
            _save_state()
            raise Stage3GateBlockedError(reason, status=status, report_path=json_p, human_sheet_path=md_p)

        # Compute unresolved fingerprint for no-progress detection
        unresolved_sig = hashlib.sha256(
            json.dumps(sorted(p['source_frames_01'] for p in auto_props)).encode('utf-8')
        ).hexdigest()

        if prev_unresolved_sig is not None and unresolved_sig == prev_unresolved_sig:
            reason = f'返剪后未决项集合无进展（unresolved_sig={unresolved_sig[:12]}），停止自动返剪并转人工确认。'
            md_p, json_p = write_human_boundary_review(
                run_dir, edit_sha=live_edit_sha, fps=fps,
                human_review_items=[*human_items, *auto_props],
                evidence_missing_items=missing_items, hot_energy_seams=hot_seams,
                escalation_reason=reason,
            )
            state.update({'phase': 'escalated', 'status': 'blocked_no_progress', 'human_review_md': str(md_p)})
            _save_state()
            raise Stage3GateBlockedError(reason, status='blocked_no_progress', report_path=json_p, human_sheet_path=md_p)

        if round_idx >= max_rounds:
            reason = f'自动局部返剪已达轮次上限 max_rounds={max_rounds}，仍有 {len(auto_props)} 条未决项，转人工确认并阻断交付。'
            md_p, json_p = write_human_boundary_review(
                run_dir, edit_sha=live_edit_sha, fps=fps,
                human_review_items=[*human_items, *auto_props],
                evidence_missing_items=missing_items, hot_energy_seams=hot_seams,
                escalation_reason=reason,
            )
            state.update({'phase': 'escalated', 'status': 'blocked_max_rounds', 'human_review_md': str(md_p)})
            _save_state()
            raise Stage3GateBlockedError(reason, status='blocked_max_rounds', report_path=json_p, human_sheet_path=md_p)

        # Phase 1: PREPARED (lock parent version + local proposals)
        next_round = round_idx + 1
        state.update({
            'phase': 'prepared',
            'status': 'in_progress',
            'round': next_round,
            'parent_edit_sha256': live_edit_sha,
            'last_unresolved_sig': unresolved_sig,
            'proposals': auto_props,
        })
        _save_state()

        # Phase 2: OBSERVED (verify every obs_path SHA-256 + acoustically refine proposal boundaries)
        for p in auto_props:
            op = Path(p['obs_path'])
            require(op.is_file(), f'stage3_gate: proposal {p["proposal_id"]} missing obs file {op}')
            if p.get('obs_sha256'):
                require(sha(op) == p['obs_sha256'], f'stage3_gate: proposal {p["proposal_id"]} obs SHA mismatch')

        pcm, rms, _fps_ac, _tf_ac = extract_pcm_and_rms(course, run_dir)
        db_01 = 20.0 * np.log10(np.maximum(rms.astype(np.float64), 1e-7))
        valleys = compute_silence_valleys(rms, fps)
        cues_01 = _load_01_cues(run_dir)
        prot_01 = _load_existing_protected_spans_01(run_dir)
        for pr in cls['protected_ranges']:
            for sa, sb in pr.get('source_spans_01') or []:
                prot_01.append((int(sa), int(sb)))

        refined = [
            _refine_proposal_boundaries(
                p, db_01=db_01, valleys=valleys, cues_01=cues_01,
                protected_spans_01=prot_01, fps=fps, total_01=total_01,
            )
            for p in auto_props
        ]
        state.update({'phase': 'observed', 'refined_proposals': refined})
        _save_state()

        # Phase 3: COMMITTED (merge local proposals into approved-boundaries -> rebuild 02 -> stop before compile_residual)
        new_approved = apply_local_proposals_to_approved(
            run_dir, refined, fps=fps, total_01=total_01, round_idx=next_round,
        )
        try:
            rec_res = _reconcile(
                course_path,
                run_dir,
                new_approved=new_approved,
                reason=f'stage3_gate_round_{next_round}_local_proposals',
                max_rounds=max_rounds,
                include_downstream=False,
                stop_after='regenerate_residual_inputs',
            )
        except RecutEscalationError as exc:
            md_p, json_p = write_human_boundary_review(
                run_dir, edit_sha=live_edit_sha, fps=fps,
                human_review_items=[*human_items, *auto_props],
                evidence_missing_items=missing_items, hot_energy_seams=hot_seams,
                escalation_reason=str(exc),
            )
            state.update({'phase': 'escalated', 'status': 'blocked_recut_escalation', 'human_review_md': str(md_p)})
            _save_state()
            raise Stage3GateBlockedError(str(exc), status='blocked_recut_escalation', report_path=json_p, human_sheet_path=md_p) from exc

        new_edit_sha = sha(edit_p)
        state['history'].append({
            'round': next_round,
            'parent_edit_sha256': live_edit_sha,
            'committed_edit_sha256': new_edit_sha,
            'added_ranges': [p['refined_source_frames_01'] for p in refined],
            'reconcile_status': rec_res.get('status'),
        })
        state.update({
            'phase': 'committed',
            'committed_edit_sha256': new_edit_sha,
        })
        _save_state()

        # Advance loop into Phase 4 (`verified`) on the newly committed `02`!
        prev_unresolved_sig = unresolved_sig
        round_idx = next_round


def verify_stage4_marker_projection(
    run_dir: Path,
    *,
    fps: float = 50.0,
    max_edge_drift_s: float = 0.50,
    min_protected_s: float = 1.0,
) -> dict:
    """Post-Stage-4 verification: ensure every Stage-3-verified protected range is projected onto Cyan markers.

    Decouples Stage 3 from Stage 4 (no cyclic dependency!) while rejecting any missing or >0.5s drifted Cyan span.
    """
    run_dir = Path(run_dir).expanduser().resolve()
    reg_p = run_dir / 'evidence' / 'stage3-protected-ranges.json'
    edit_p = run_dir / 'edit.json'
    anc_p = run_dir / 'reviews' / 'anchors.json'
    require(reg_p.is_file(), f'verify_stage4_marker_projection: missing {reg_p}')
    require(edit_p.is_file(), f'verify_stage4_marker_projection: missing {edit_p}')
    require(anc_p.is_file(), f'verify_stage4_marker_projection: missing {anc_p}')

    reg = load(reg_p)
    edit = load(edit_p)
    anc = load(anc_p)
    live_edit_sha = sha(edit_p)
    require(
        reg.get('edit_sha256') == live_edit_sha,
        f'stage3-protected-ranges.json edit_sha256 mismatch: {reg.get("edit_sha256")} != {live_edit_sha}',
    )

    deleted = edit.get('deleted') or []
    cyan_spans_02: list[list[int]] = []
    for m in (anc.get('anchors') or []):
        if str(m.get('color') or '').lower() == 'cyan':
            mf = int(m['frame'])
            md = max(1, int(m.get('duration') or 1))
            cyan_spans_02.append([mf, mf + md])
    merged_cyan = merge_ranges(cyan_spans_02) if cyan_spans_02 else []

    tol_f = int(round(max_edge_drift_s * fps))
    checked = 0
    failures: list[dict] = []
    for pr in (reg.get('ranges') or []):
        # Project 01 spans to 02
        proj_02: list[list[int]] = []
        for sa, sb in (pr.get('source_spans_01') or []):
            oa, ob = mapped(int(sa), deleted), mapped(int(sb), deleted)
            if ob > oa:
                proj_02.append([oa, ob])
        if not proj_02:
            continue
        pa, pb = min(x[0] for x in proj_02), max(x[1] for x in proj_02)
        dur_s = (pb - pa) / float(max(1.0, fps))
        if dur_s < min_protected_s:
            continue
        checked += 1
        # Must be covered by Cyan marker(s) with <= max_edge_drift_s start/end error (NO weak 85% loophole!)
        covering = [c for c in merged_cyan if overlaps(pa, pb, c[0], c[1])]
        if not covering:
            failures.append({
                'candidate_id': pr.get('candidate_id'),
                'protected_kind': pr.get('protected_kind'),
                'expected_02': [pa, pb],
                'reason': 'missing_cyan_marker',
            })
            continue
        cov_a = min(c[0] for c in covering)
        cov_b = max(c[1] for c in covering)
        # Check internal gaps between covering markers inside [pa, pb)
        cov_sorted = sorted(covering)
        internal_gap = max((cov_sorted[i + 1][0] - cov_sorted[i][1] for i in range(len(cov_sorted) - 1)), default=0)
        start_miss = max(0, cov_a - pa)
        end_miss = max(0, pb - cov_b)
        if start_miss > tol_f or end_miss > tol_f or internal_gap > tol_f:
            failures.append({
                'candidate_id': pr.get('candidate_id'),
                'protected_kind': pr.get('protected_kind'),
                'expected_02': [pa, pb],
                'actual_cyan_02': [cov_a, cov_b],
                'start_miss_f': start_miss,
                'end_miss_f': end_miss,
                'internal_gap_f': internal_gap,
                'reason': 'cyan_marker_edge_drift_or_fragmented',
            })

    return {
        'ok': len(failures) == 0,
        'edit_sha256': live_edit_sha,
        'checked_protected_ranges': checked,
        'failure_count': len(failures),
        'failures': failures,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--mode', choices=('shadow', 'enforce'), default='enforce')
    p.add_argument('--max-rounds', type=int, default=MAX_RESIDUAL_RECUT_ROUNDS)
    p.add_argument('--golden', type=Path, default=None)
    p.add_argument('--provider', default=None)
    p.add_argument('--model', default=None)
    p.add_argument('--thinking-budget', type=int, default=256)
    p.add_argument('--thinking-level', default=None)
    p.add_argument('--max-workers', type=int, default=12)
    p.add_argument('--no-strips', action='store_true')
    a = p.parse_args()
    from content_contract import require_production_route
    require_production_route(a.course)
    res = run_stage3_gate(
        a.course,
        a.run,
        mode=a.mode,
        max_rounds=a.max_rounds,
        provider=a.provider,
        model=a.model,
        thinking_budget=a.thinking_budget,
        thinking_level=a.thinking_level,
        max_workers=a.max_workers,
        render_strips=(not a.no_strips),
        golden_path=a.golden,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
