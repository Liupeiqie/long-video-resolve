"""Check merged bilingual SRT Chinese against the original Chinese cues."""
from __future__ import annotations

import argparse
from itertools import zip_longest
import json
from pathlib import Path
import sys

from subtitles import json_bytes, parse, partition, publish, require, sha


def first_difference(expected, actual):
    for source, merged in zip_longest(expected, actual):
        if source is None or merged is None or source["text"] != merged["text"]:
            return {"expected": source, "actual": merged}
    return None


def indexed_lines(cue, lines):
    return [
        {"cue_id": cue.id, "line": number, "text": line}
        for number, line in enumerate(lines, 1)
    ]


def verify(original, bilingual, target=None, merge_report=None):
    require((target is None) != (merge_report is None), "须提供纯目标语 SRT 或合并报告")
    source_doc = parse(original, allow_overlap=True)
    merged_doc = parse(bilingual)
    source_by_id = {cue.id: cue for cue in source_doc.cues}
    result = {
        "source_cues": len(source_doc.cues),
        "merged_groups": len(merged_doc.cues),
        "compared_group_mapping": merge_report is not None,
    }
    expected = [row for cue in source_doc.cues for row in indexed_lines(cue, cue.lines)]
    actual = []
    if merge_report is not None:
        require(isinstance(merge_report, dict), "合并报告须为 JSON 对象")
        layout = merge_report["layout"]
        require(
            isinstance(layout, dict) and layout.get("mode") == "bilingual"
            and isinstance(layout.get("target_line_counts", {}), dict),
            "合并报告须有显式双语布局",
        )
        groups = merge_report["groups"]
        require(isinstance(groups, list) and len(groups) == len(merged_doc.cues), "合并报告与双语组数不同")
        require(
            all(isinstance(group, dict) and isinstance(group.get("cue_ids"), list) and group["cue_ids"]
                for group in groups),
            "合并报告中每组须有原字幕编号",
        )
        group_ids = [group["cue_ids"] for group in groups]
        require(
            [cue_id for ids in group_ids for cue_id in ids] == list(source_by_id),
            "合并分组必须按原顺序覆盖每个原字幕编号一次",
        )
        for cue, ids in zip(merged_doc.cues, group_ids):
            _, chinese = partition(cue, layout)
            source_group = [
                row for cue_id in ids for row in indexed_lines(source_by_id[cue_id], source_by_id[cue_id].lines)
            ]
            merged_group = indexed_lines(cue, chinese)
            diff = first_difference(source_group, merged_group)
            if diff:
                return {**result, "status": "fail", "group": cue.id, "first_difference": diff}
            actual.extend(merged_group)
    else:
        target_doc = parse(target)
        require(len(target_doc.cues) == len(merged_doc.cues), "纯目标语和双语组数不同")
        source_boundaries, source_line_total = set(), 0
        for cue in source_doc.cues:
            source_line_total += len(cue.lines)
            source_boundaries.add(source_line_total)
        for cue, translated in zip(merged_doc.cues, target_doc.cues):
            require(
                (cue.id, cue.start, cue.end) == (translated.id, translated.start, translated.end),
                f"第 {cue.id} 组与纯目标语字幕的编号或时码不同",
            )
            count = len(translated.lines)
            require(cue.lines[:count] == translated.lines, f"第 {cue.id} 组目标语前缀不匹配")
            actual.extend(indexed_lines(cue, cue.lines[count:]))
            if len(cue.lines) == count or len(actual) not in source_boundaries:
                result.setdefault("invalid_cue_boundary", cue.id)
    diff = first_difference(expected, actual)
    if diff is not None or "invalid_cue_boundary" in result:
        return {**result, "status": "fail", "first_difference": diff}
    return {**result, "status": "pass", "chinese_lines": len(expected)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "bilingual", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    guide = parser.add_mutually_exclusive_group(required=True)
    guide.add_argument("--target", type=Path)
    guide.add_argument("--merge-report", type=Path)
    args = parser.parse_args(argv)
    paths = {name: path for name, path in (
        ("source", args.source), ("bilingual", args.bilingual),
        ("target", args.target), ("merge_report", args.merge_report),
    ) if path is not None}
    report = {"operation": "check_merged_chinese"}
    try:
        data = {name: path.read_bytes() for name, path in paths.items()}
        report["sha256"] = {name: sha(content) for name, content in data.items()}
        if "merge_report" in data:
            data["merge_report"] = json.loads(data["merge_report"].decode("utf-8-sig"))
        report.update(verify(data.pop("source"), **data))
    except (ValueError, KeyError, TypeError, OSError) as error:
        report.update(status="fail", error=str(error))
    try:
        publish({args.report: json_bytes(report)}, paths.values())
    except (ValueError, OSError) as error:
        print(f"报告写入失败 {error}", file=sys.stderr)
        return 2
    print(json.dumps({"status": report["status"], "report": str(args.report)}, ensure_ascii=False))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
