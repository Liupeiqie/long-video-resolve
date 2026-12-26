"""Map rough-cut handoff rate-review items (>1.25x) and protected audio events onto fine-edit snapshots.

Consumes fields produced by rough-cut `heygen_return.py`:
- `fine_edit_rate_review_items` / `rate_adjustments` (zero-black Chocolate >1.25x speedup blocks)
- `protected_audio_events` + `inserts[*].protected_audio_kind` (applause / laughter / chanting / mantra)

All functions degrade gracefully to empty lists on legacy handoffs that omit these fields.
"""
from __future__ import annotations

from fractions import Fraction
import html
import json
from pathlib import Path

from fine_runtime import obs
from fine_timeline import rate_of


def _fmt_frames(frame: int, rate: Fraction) -> str:
    ms = round(Fraction(max(0, int(frame)) * 1000, rate))
    s, rem = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f'{h:02d}:{m:02d}:{s:02d}.{rem:03d}'


def _map_segment_span_to_timeline(snapshot: dict, handoff: dict, ordinal: int, src_a: int, src_b: int) -> list[int] | None:
    """Map a segment-local source frame interval [src_a, src_b) onto the current V1 fine-edit timeline."""
    seg_by_ord = {int(s['ordinal']): s for s in (handoff.get('segments') or [])}
    seg = seg_by_ord.get(int(ordinal))
    if not seg:
        return None
    try:
        seg_path = Path(seg['video']['path']).resolve()
    except (KeyError, OSError, TypeError):
        return None

    hits = []
    for clip in (snapshot.get('tracks') or {}).get('video') or []:
        if clip.get('track') != 1 or not clip.get('path'):
            continue
        try:
            cpath = Path(clip['path']).resolve()
        except OSError:
            continue
        if cpath != seg_path:
            continue
        c_src0 = int(clip.get('src', 0))
        c_len = int(clip['end']) - int(clip['start'])
        c_src1 = c_src0 + c_len
        lo = max(int(src_a), c_src0)
        hi = min(int(src_b), c_src1)
        if hi > lo:
            offset = int(clip['start']) - c_src0
            hits.append((lo + offset, hi + offset))
    if not hits:
        return None
    return [min(a for a, _ in hits), max(b for _, b in hits)]


def _ms_to_frames(ms: int | float, rate: Fraction) -> int:
    return round(Fraction(int(round(ms)), 1000) * rate)


def extract_handoff_review_notes(handoff: dict, snapshot: dict) -> dict:
    """Return fine-edit-mapped rate review items (>1.25x) and protected audio hints from handoff.json."""
    rate = rate_of(snapshot)
    raw_rate_items = handoff.get('fine_edit_rate_review_items')
    if raw_rate_items is None:
        raw_rate_items = [
            r for r in (handoff.get('rate_adjustments') or [])
            if isinstance(r, dict) and r.get('needs_fine_edit_review')
        ]

    rate_items = []
    for item in raw_rate_items or []:
        if not isinstance(item, dict):
            continue
        ordinal = item.get('ordinal')
        seg_s_ms = item.get('segment_start_ms')
        seg_e_ms = item.get('segment_end_ms')
        tl_span = None
        if ordinal is not None and seg_s_ms is not None and seg_e_ms is not None:
            src_a = _ms_to_frames(seg_s_ms, rate)
            src_b = max(src_a + 1, _ms_to_frames(seg_e_ms, rate))
            tl_span = _map_segment_span_to_timeline(snapshot, handoff, int(ordinal), src_a, src_b)
        rate_items.append({
            'group': item.get('group'),
            'ordinal': ordinal,
            'tier': item.get('tier'),
            'speedup_ratio': round(float(item.get('actual_speedup_ratio', item.get('speedup_ratio', 1.0))), 3),
            'resolve_clip_color': item.get('resolve_clip_color') or 'Chocolate',
            'segment_start_ms': seg_s_ms,
            'segment_end_ms': seg_e_ms,
            'segment_timecode': item.get('segment_timecode'),
            'timeline_frames': tl_span,
            'timeline_timecode': _fmt_frames(tl_span[0], rate) if tl_span else None,
            'timeline_end_timecode': _fmt_frames(tl_span[1], rate) if tl_span else None,
            'reason': '粗剪零黑屏合并超速 >1.25x，精剪须重点核听配音语速与清晰度',
        })
    rate_items.sort(key=lambda r: (
        (r['timeline_frames'][0] if r['timeline_frames'] else 10**9),
        int(r.get('ordinal') or 0),
        int(r.get('group') or 0),
    ))

    green_spans = [
        (int(f), int(f) + max(1, int(m.get('duration') or 1)))
        for f, m in (snapshot.get('markers') or {}).items()
        if isinstance(m, dict) and m.get('color') == 'Green'
    ]

    protected_hints = []
    seen_ids = set()
    raw_events = list(handoff.get('protected_audio_events') or [])
    for ins in handoff.get('inserts') or []:
        pak = ins.get('protected_audio_kind')
        if pak in ('applause', 'laughter', 'tibetan-in-chinese-lecture', 'mantra'):
            eid = ins.get('event_id') or f'insert-{pak}-{ins.get("ordinal", 1)}'
            if not any(e.get('event_id') == eid for e in raw_events):
                fine_kind = 'chanting' if pak in ('tibetan-in-chinese-lecture', 'mantra') else pak
                off_ms = ins.get('bottom_plate_offset_ms')
                dur_f = None
                af = ins.get('asset_frames')
                if isinstance(af, list) and len(af) == 2:
                    dur_f = max(1, int(af[1]) - int(af[0]))
                seg_frames = None
                if off_ms is not None and dur_f is not None:
                    sf0 = _ms_to_frames(off_ms, rate)
                    seg_frames = [sf0, sf0 + dur_f]
                raw_events.append({
                    'event_id': eid,
                    'ordinal': ins.get('ordinal'),
                    'kind': fine_kind,
                    'protected_audio_kind': pak,
                    'segment_frames': seg_frames,
                    'source': 'handoff-insert',
                    'note': str(ins.get('reason') or ''),
                })

    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        eid = str(ev.get('event_id') or f'ev-{len(protected_hints)+1}')
        event_key = (eid, ev.get('ordinal'), tuple(ev.get('segment_frames') or []))
        if event_key in seen_ids:
            continue
        seen_ids.add(event_key)
        ordinal = ev.get('ordinal')
        sf = ev.get('segment_frames')
        tl_span = None
        if ordinal is not None and isinstance(sf, list) and len(sf) == 2:
            tl_span = _map_segment_span_to_timeline(snapshot, handoff, int(ordinal), int(sf[0]), int(sf[1]))
        covered_by_green = bool(
            tl_span and any(ga <= tl_span[0] and tl_span[1] <= gb for ga, gb in green_spans)
        )
        protected_hints.append({
            'event_id': eid,
            'ordinal': ordinal,
            'kind': ev.get('kind'),
            'protected_audio_kind': ev.get('protected_audio_kind'),
            'segment_frames': sf,
            'timeline_frames': tl_span,
            'timeline_timecode': _fmt_frames(tl_span[0], rate) if tl_span else None,
            'timeline_end_timecode': _fmt_frames(tl_span[1], rate) if tl_span else None,
            'covered_by_green_marker': covered_by_green,
            'source': ev.get('source'),
            'name': ev.get('name', ''),
            'note': ev.get('note', ''),
        })

    return {
        'timing_policy': handoff.get('timing_policy'),
        'rate_review_count': len(rate_items),
        'rate_review_items': rate_items,
        'protected_audio_count': len(protected_hints),
        'protected_audio_hints': protected_hints,
        'unprotected_audio_hints': [h for h in protected_hints if not h['covered_by_green_marker']],
    }


def write_fine_review_report(handoff: dict, snapshot: dict, notes: dict, out_dir: Path) -> dict:
    """Emit a 1-page pre-render fine-edit review summary (JSON + Markdown + HTML)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rate = rate_of(snapshot)
    title = f"{snapshot.get('name') or handoff.get('language', '精剪')} · 渲染前重点审片单"
    payload = {
        'schema': 1,
        'handoff_id': handoff.get('handoff_id'),
        'language': handoff.get('language'),
        'language_code': handoff.get('language_code'),
        'timeline_name': snapshot.get('name'),
        'timeline_revision': snapshot.get('fingerprint'),
        'main_frames': snapshot.get('main_frames'),
        'duration_timecode': _fmt_frames(int(snapshot.get('main_frames') or 0), rate),
        **notes,
    }
    json_path = out_dir / 'fine-review-summary.json'
    obs.atomic(json_path, payload)

    md_lines = [
        f'# {title}',
        '',
        f'- 语种：`{handoff.get("language")}` (`{handoff.get("language_code")}`)',
        f'- 正片总长：`{payload["duration_timecode"]}`（{payload["main_frames"]} 帧）',
        f'- 粗剪超速精剪必查块（>1.25x）：**{notes["rate_review_count"]} 处**',
        f'- 粗剪现场声保护提示（掌声/笑声/藏文念诵）：**{notes["protected_audio_count"]} 处**（未标绿提醒：{len(notes["unprotected_audio_hints"])} 处）',
        '',
        '## 一、粗剪超速段（>1.25x 必听查）',
        '',
    ]
    if notes['rate_review_items']:
        md_lines.append('| 块号 | 倍速 | 精剪轴时码 | 所在上传段 | 说明 |')
        md_lines.append('|---|---:|---|---|---|')
        for r in notes['rate_review_items']:
            tc = f'{r["timeline_timecode"]} ~ {r["timeline_end_timecode"]}' if r['timeline_timecode'] else f'段{r["ordinal"]} {r.get("segment_timecode") or "-"}'
            md_lines.append(f'| #{r["group"]} | **{r["speedup_ratio"]}x** | `{tc}` | 段 {r["ordinal"]} | {r["reason"]} |')
    else:
        md_lines.append('无 >1.25x 超速必查块。')

    md_lines.extend(['', '## 二、粗剪传递的现场声保护区（掌声 / 笑声 / 藏文念诵）', ''])
    if notes['protected_audio_hints']:
        md_lines.append('| 事件 ID | 分类 | 精剪轴时码 | 绿标覆盖 | 说明 |')
        md_lines.append('|---|---|---|---|---|')
        for h in notes['protected_audio_hints']:
            tc = f'{h["timeline_timecode"]} ~ {h["timeline_end_timecode"]}' if h['timeline_timecode'] else f'段 {h["ordinal"]}'
            cov = '✅ 已标绿' if h['covered_by_green_marker'] else '⚠️ 请核实是否需保声/恢复'
            md_lines.append(f'| `{h["event_id"]}` | `{h["protected_audio_kind"]}` | `{tc}` | {cov} | {h.get("name") or h.get("note") or "-"} |')
    else:
        md_lines.append('无粗剪传递的现场声保护提示。')

    md_path = out_dir / 'fine-review-summary.md'
    md_path.write_text('\n'.join(md_lines) + '\n', encoding='utf-8')

    rate_rows = ''.join(
        f'<tr><td>#{html.escape(str(r["group"]))}</td>'
        f'<td class="choc">{html.escape(str(r["speedup_ratio"]))}x</td>'
        f'<td><code>{html.escape(r["timeline_timecode"] or str(r.get("segment_timecode") or "-"))}</code></td>'
        f'<td>段 {html.escape(str(r["ordinal"]))}</td>'
        f'<td>{html.escape(str(r["reason"]))}</td></tr>'
        for r in notes['rate_review_items']
    ) or '<tr><td colspan="5">无 &gt;1.25x 超速必查块</td></tr>'
    audio_rows_list = []
    for h in notes['protected_audio_hints']:
        tc_val = h['timeline_timecode'] or ('段 ' + str(h.get('ordinal')))
        audio_rows_list.append(
            f'<tr><td><code>{html.escape(str(h["event_id"]))}</code></td>'
            f'<td>{html.escape(str(h["protected_audio_kind"]))}</td>'
            f'<td><code>{html.escape(tc_val)}</code></td>'
            f'<td>{"已标绿" if h["covered_by_green_marker"] else "待核实"}</td>'
            f'<td>{html.escape(str(h.get("name") or h.get("note") or "-"))}</td></tr>'
        )
    audio_rows = ''.join(audio_rows_list) or '<tr><td colspan="5">无粗剪传递的现场声保护提示</td></tr>'

    html_doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;max-width:980px;margin:24px auto;padding:0 16px;color:#1f2328}}
h1{{font-size:20px}}h2{{font-size:16px;margin-top:22px}}
.meta{{color:#57606a;font-size:13px;margin-bottom:16px}}
table{{width:100%;border-collapse:collapse;font-size:14px}}th,td{{border:1px solid #d0d7de;padding:7px 9px;text-align:left}}th{{background:#f6f8fa}}
.choc{{color:#a40e26;font-weight:700}}
</style></head><body>
<h1>{html.escape(title)}</h1>
<div class="meta">语种：{html.escape(str(handoff.get('language')))} ｜ 正片总长：{payload['duration_timecode']} ｜ 超速必查：{notes['rate_review_count']} 处 ｜ 现场声提示：{notes['protected_audio_count']} 处</div>
<h2>一、粗剪超速段（&gt;1.25x 精剪必听查）</h2>
<table><thead><tr><th>块号</th><th>倍速</th><th>精剪轴时码</th><th>上传段</th><th>说明</th></tr></thead><tbody>{rate_rows}</tbody></table>
<h2>二、粗剪现场声保护提示（掌声 / 笑声 / 藏文念诵）</h2>
<table><thead><tr><th>事件 ID</th><th>分类</th><th>精剪轴时码</th><th>绿标状态</th><th>说明</th></tr></thead><tbody>{audio_rows}</tbody></table>
</body></html>"""
    html_path = out_dir / 'fine-review-summary.html'
    html_path.write_text(html_doc, encoding='utf-8')
    return {'json': str(json_path), 'markdown': str(md_path), 'html': str(html_path)}
