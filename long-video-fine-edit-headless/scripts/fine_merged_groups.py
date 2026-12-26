#!/usr/bin/env python3
"""Load or extract rough-cut merged subtitle groups for per-sentence local-intake handoffs.

Supported inputs:
1. Direct JSON mapping: {"1": {"1": ["1", "2", ...], ...}, "2": {...}}
2. Rough-cut segments receipt JSON: {"segments": [{"ordinal": 1, "source_ids_by_cue"|"merged_groups": {...}}, ...]}
3. Rough-cut source_merge receipt JSON: {"groups": [{"cue_ids": ["1", "2", ...]}, ...]}
4. DaVinci Resolve .drp archive containing the merged subtitle timeline (ST1 Chinese master blocks).
"""
from __future__ import annotations

from argparse import ArgumentParser
from html import unescape
import json
from pathlib import Path
import re
import sys
from zipfile import ZipFile

from fine_runtime import bound_file, load, obs, require
from fine_headless_integrity import require_merged_cue_protection
from subtitles import parse, partition


def _norm_zh(text: str) -> str:
    text = unescape(text or '')
    text = re.sub(r'<br\s*/?>', ' ', text)
    return re.sub(r'\s+', '', text)


def _segment_id_sets(handoff: dict) -> dict[int, tuple[list[str], dict[str, str]]]:
    result = {}
    for seg in handoff.get('segments') or ():
        ordinal = int(seg['ordinal'])
        source_map = seg.get('source_ids_by_cue') or {}
        counts = seg.get('target_line_counts') or {}
        if source_map:
            input_ids = [str(k) for k in source_map]
        else:
            input_ids = [str(k) for k in counts]
        src_to_input = {}
        for cid, sids in source_map.items():
            if isinstance(sids, list) and len(sids) == 1:
                src_to_input.setdefault(str(sids[0]), str(cid))
        result[ordinal] = (input_ids, src_to_input)
    return result


def _normalize_group_map(raw_map: dict, input_ids: list[str], src_to_input: dict[str, str], ordinal: int) -> dict[str, list[str]]:
    expected = set(input_ids)
    out = {}
    for gid, members in raw_map.items():
        require(isinstance(members, list) and members, f'第 {ordinal} 段合并组 {gid!r} 不能为空')
        mapped = []
        for m in members:
            mid = str(m).strip()
            if expected and mid not in expected and mid in src_to_input:
                mid = src_to_input[mid]
            if not expected or mid in expected:
                mapped.append(mid)
        if mapped:
            out[str(gid)] = mapped
    return out


def _extract_from_groups_list(groups_list: list, handoff: dict) -> dict[int, dict[str, list[str]]]:
    seg_info = _segment_id_sets(handoff)
    by_ordinal: dict[int, dict[str, list[str]]] = {ordinal: {} for ordinal in seg_info}
    for idx, entry in enumerate(groups_list, 1):
        require(isinstance(entry, dict) and isinstance(entry.get('cue_ids'), list),
                f'合并回执第 {idx} 组缺少 cue_ids 列表')
        gid = str(entry.get('id') or entry.get('group_id') or idx)
        raw_ids = [str(x).strip() for x in entry['cue_ids'] if str(x).strip()]
        for ordinal, (input_ids, src_to_input) in seg_info.items():
            expected = set(input_ids)
            members = []
            for raw in raw_ids:
                mid = raw if raw in expected else src_to_input.get(raw)
                if mid and mid in expected:
                    members.append(mid)
            if members:
                by_ordinal[ordinal][gid] = members
    return by_ordinal


def extract_drp_merged_chinese_blocks(drp_path: Path) -> list[str]:
    """Read ST1 merged Chinese subtitle blocks from a Resolve .drp archive."""
    candidates = []
    with ZipFile(drp_path) as archive:
        seq_files = sorted(n for n in archive.namelist() if n.startswith('SeqContainer/') and n.endswith('.xml'))
        for name in seq_files:
            txt = archive.read(name).decode('utf-8', errors='replace')
            sub_vec = re.search(r'<SubtitleTrackVec>(.*?)</SubtitleTrackVec>', txt, re.S)
            if not sub_vec:
                continue
            tracks = re.findall(r'<Sm2TiTrack\b[^>]*>(.*?)</Sm2TiTrack>', sub_vec.group(1), re.S)
            if not tracks:
                continue
            for idx, tr in enumerate(tracks):
                uname_m = re.search(r'<UserDefinedName>([^<]*)</UserDefinedName>', tr)
                uname = unescape(uname_m.group(1)) if uname_m else ''
                gens = re.findall(r'<Sm2TiGenerator\b[^>]*>(.*?)</Sm2TiGenerator>', tr, re.S)
                rows = []
                for g in gens:
                    st = re.search(r'<Start>(-?\d+)</Start>', g)
                    nm = re.search(r'<Name>([^<]*)</Name>', g)
                    if st and nm:
                        rows.append((int(st.group(1)), unescape(nm.group(1))))
                if not rows:
                    continue
                rows.sort(key=lambda r: r[0])
                avg_len = sum(len(_norm_zh(t)) for _, t in rows) / len(rows)
                is_master = ('合并' in uname and '中文' in uname) or (len(tracks) >= 2 and idx == 0 and avg_len >= 40)
                if is_master:
                    score = (2 if ('中文合并源稿' in uname or ('合并' in uname and '中文' in uname)) else 1, len(tracks), avg_len)
                    candidates.append((score, [t for _, t in rows]))
    require(candidates, f'未在 {drp_path.name} 中找到包含中文合并源稿的合并字幕时间线')
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def extract_merged_groups_from_drp(drp_path: Path, handoff: dict) -> dict[int, dict[str, list[str]]]:
    """Map each handoff segment's per-sentence Chinese lines sequentially onto .drp merged ST1 blocks."""
    raw_blocks = extract_drp_merged_chinese_blocks(drp_path)
    blocks = [_norm_zh(b) for b in raw_blocks]
    by_ordinal: dict[int, dict[str, list[str]]] = {}
    block_idx = 0
    cursor = 0
    for seg in handoff.get('segments') or ():
        ordinal = int(seg['ordinal'])
        srt_path = bound_file(seg['srt'])
        cues = parse(srt_path.read_bytes()).cues
        layout = {'mode': 'bilingual', 'target_line_counts': seg['target_line_counts']}
        groups: dict[str, list[str]] = {}
        for cue in cues:
            _, chinese = partition(cue, layout)
            needle = _norm_zh(''.join(chinese))
            require(needle, f'第 {ordinal} 段字幕 {cue.id} 缺少中文正文，无法匹配合并字幕块')
            found = False
            # First search in the remainder of the current merged block
            pos = blocks[block_idx].find(needle, cursor) if block_idx < len(blocks) else -1
            if pos != -1:
                cursor = pos + len(needle)
                found = True
            else:
                # Advance forward to the next merged block containing this sentence
                for nxt in range(block_idx + 1, len(blocks)):
                    pos = blocks[nxt].find(needle)
                    if pos != -1:
                        block_idx = nxt
                        cursor = pos + len(needle)
                        found = True
                        break
            require(found,
                    f'第 {ordinal} 段字幕 {cue.id}（{"".join(chinese)!r}）未能在 {drp_path.name} 合并字幕块中顺序匹配')
            gid = str(block_idx + 1)
            groups.setdefault(gid, []).append(str(cue.id))
        by_ordinal[ordinal] = groups
    return by_ordinal


def load_merged_groups(source_path: Path, handoff: dict) -> dict[int, dict[str, list[str]]]:
    """Load merged_groups keyed by segment ordinal from JSON receipt or Resolve .drp."""
    source_path = Path(source_path).resolve()
    require(source_path.is_file(), f'找不到合并字幕分组来源文件：{source_path}')
    if source_path.suffix.lower() == '.drp':
        return extract_merged_groups_from_drp(source_path, handoff)

    raw = load(source_path)
    seg_info = _segment_id_sets(handoff)
    require(isinstance(raw, dict), f'合并字幕分组文件须为 JSON 对象：{source_path}')

    if isinstance(raw.get('groups'), list):
        return _extract_from_groups_list(raw['groups'], handoff)

    if isinstance(raw.get('segments'), list):
        by_ordinal: dict[int, dict[str, list[str]]] = {}
        for row in raw['segments']:
            ordinal = int(row['ordinal'])
            if ordinal not in seg_info:
                continue
            mapping = row.get('merged_groups') or row.get('source_ids_by_cue')
            require(isinstance(mapping, dict) and mapping,
                    f'合并分组文件第 {ordinal} 段缺少 merged_groups / source_ids_by_cue')
            input_ids, src_to_input = seg_info[ordinal]
            by_ordinal[ordinal] = _normalize_group_map(mapping, input_ids, src_to_input, ordinal)
        require(set(by_ordinal) == set(seg_info), '合并分组文件分段与 handoff 不一致')
        return by_ordinal

    # Direct ordinal-keyed dict: {"1": {"1": ["1", "2"]}, "2": {...}}
    by_ordinal = {}
    for ordinal, (input_ids, src_to_input) in seg_info.items():
        mapping = raw.get(str(ordinal))
        require(isinstance(mapping, dict) and mapping,
                f'合并分组文件缺少第 {ordinal} 段的分组映射')
        by_ordinal[ordinal] = _normalize_group_map(mapping, input_ids, src_to_input, ordinal)
    return by_ordinal


def attach_merged_groups(handoff: dict, source_path: Path) -> dict:
    """Attach validated merged_groups onto each handoff segment and return a shallow-copied handoff."""
    groups_by_ordinal = load_merged_groups(source_path, handoff)
    updated_segments = []
    for seg in handoff['segments']:
        ordinal = int(seg['ordinal'])
        require(ordinal in groups_by_ordinal, f'合并分组缺少第 {ordinal} 段')
        updated_segments.append({**seg, 'merged_groups': groups_by_ordinal[ordinal]})
    updated = {**handoff, 'segments': updated_segments}
    require_merged_cue_protection(updated)
    return updated


def main() -> int:
    p = ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, required=True,
                   help='Rough-cut merge/segments receipt JSON, direct merged-groups JSON, or Resolve .drp archive')
    p.add_argument('--handoff', type=Path, required=True,
                   help='Local-intake or fine-edit handoff.json whose segments define cue IDs and SRT paths')
    p.add_argument('--output', type=Path, required=True,
                   help='Output JSON path storing ordinal-keyed merged_groups for --local-intake --merged-groups')
    args = p.parse_args()
    handoff = load(args.handoff)
    groups = load_merged_groups(args.source, handoff)
    # Validate complete coverage against handoff before writing
    updated = {**handoff, 'segments': [{**s, 'merged_groups': groups[int(s['ordinal'])]} for s in handoff['segments']]}
    require_merged_cue_protection(updated)
    payload = {str(ordinal): mapping for ordinal, mapping in sorted(groups.items())}
    obs.atomic(args.output, payload)
    summary = {str(o): {'groups': len(m), 'cues': sum(len(v) for v in m.values())} for o, m in sorted(groups.items())}
    print(json.dumps({'status': 'ok', 'output': str(args.output), 'segments': summary}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
