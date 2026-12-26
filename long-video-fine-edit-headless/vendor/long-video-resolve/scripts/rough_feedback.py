"""Apply a source-bound rough-cut cleanup to a new timeline without rendering."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from fractions import Fraction
import os
from pathlib import Path
import subprocess
import sys

from course_plan import frame_cues, load, publish, require, sha
from resolve_revision import (caption_check, collect, expected_media, fingerprint,
                              hit, mapped, media_signature, ranges)
from resolve_safety import REGION, user_marker
from subtitles import parse, serialize

try:
    from ffmpeg_env import ffmpeg_bin as _ffmpeg_bin, record_hw_fallback as _record_hw_fallback
except ImportError:
    def _ffmpeg_bin() -> str:
        return (os.environ.get("LV_FFMPEG_BIN") or "").strip() or "ffmpeg"

    def _record_hw_fallback(kind: str, reason: str, *, emit_stderr: bool = True) -> None:
        if emit_stderr:
            print(f"[rough_feedback] hw_fallback kind={kind} reason={reason}", file=sys.stderr)

def short_audience(snapshot):
    fps = Fraction(snapshot["settings"]["timelineFrameRate"])
    return [[v["start"], v["end"]] for v in snapshot["tracks"]["video"]
            if v["track"] == 2 and 0 < v["end"] - v["start"] < 3 * fps]


def bright_entry(luma, fps):
    """Find the first stable bright frame of a verified black-to-scene fade."""
    plateau = max(4, round(fps / 8))
    if len(luma) < 3 * plateau:
        return None
    bright = sorted(luma[-2 * plateau:])[plateau]
    if bright < 32 or luma[0] > min(24, bright / 4):
        return None
    for i in range(plateau, len(luma) - plateau + 1):
        if (min(luma[i:i + plateau]) >= bright * .96
                and all(a <= b + bright * .04 for a, b in zip(luma[:i], luma[1:i + 1]))):
            return i
    return None


def inspect_timeline(snapshot, workers=6, previous=None):
    import numpy as np
    from resolve_revision import digest

    fps = Fraction(snapshot["settings"]["timelineFrameRate"])
    cached = (previous or {}).get("entry_evidence", {})

    use_vt = (sys.platform == "darwin" and os.environ.get("LV_DISABLE_HW_DECODE") != "1")

    def _decode_gray(v, count, *, hwaccel=None, threads=2):
        cmd = [_ffmpeg_bin(), "-nostdin", "-v", "error"]
        if hwaccel:
            cmd += ["-hwaccel", hwaccel]
        elif threads is not None:
            cmd += ["-threads", str(threads)]
        cmd += ["-ss", f"{float(Fraction(v['src'], fps)):.9f}", "-i", v["path"],
                "-map", "0:v:0", "-an", "-sn", "-frames:v", str(count),
                "-vf", "scale=128:72,format=gray", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
        return subprocess.run(cmd, capture_output=True, check=True, timeout=30).stdout

    def inspect(v):
        count = min(round(fps * Fraction(11, 10)), v["end"] - v["start"])
        key = digest([snapshot["sources"][v["path"]], v["src"], count, str(fps)])
        if key in cached:
            return v, key, cached[key]
        if count < max(4, round(fps / 8)) * 3:
            return v, key, None
        media = None
        if use_vt:
            try:
                cand = _decode_gray(v, count, hwaccel="videotoolbox")
                if len(cand) == count * 128 * 72:
                    media = cand
            except (subprocess.SubprocessError, OSError) as exc:
                _record_hw_fallback("vt_decode_rough_feedback", f"{type(exc).__name__}: {exc}")
                media = None
        if media is None:
            media = _decode_gray(v, count, threads=2)
        require(len(media) == count * 128 * 72, "渐黑扫描源帧不完整")
        luma = np.frombuffer(media, dtype=np.uint8).reshape(count, -1).mean(axis=1)
        entry = bright_entry(luma, fps)
        if entry is not None:
            return v, key, {"entry":entry, "luma":np.round(luma, 2).tolist()}
        return v, key, None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        evidence = list(pool.map(inspect, snapshot["tracks"]["video"]))
    fades = [{"range":[v["start"], v["start"]+entry["entry"]],
              "first_bright_source_frame":v["src"]+entry["entry"], "luma":entry["luma"]}
             for v, _, entry in evidence if entry is not None]
    return {"timeline_id": snapshot["timeline_id"], "fingerprint": snapshot["fingerprint"],
            "video_items_scanned": len(snapshot["tracks"]["video"]),
            "short_audience": short_audience(snapshot), "dark_entries": fades,
            "entry_evidence": {key: entry for _, key, entry in evidence},
            "no_subtitle_regions": region_spans(snapshot["markers"])}


def region_spans(markers):
    return sorted([int(frame), int(frame) + int(mark["duration"])]
                  for frame, mark in markers.items()
                  if str(mark.get("customData", "")).startswith(REGION))


def require_subtitle_free(windows, regions, frames):
    for a, b in regions:
        require(0 <= a < b <= frames, f"无字幕区域越界：{a}-{b}")
        require(not any(hit(a, b, c, d) for c, d in windows),
                f"字幕跨进无字幕区域：{a}-{b}")


def compile_cleanup(before, plan, caption_bytes):
    require(before["provenance"] in ("resolve-sdk-live", "headless-otio-readback")
            and before["fingerprint"] == fingerprint(before) == plan["baseline_fingerprint"],
            "批注底稿指纹不一致")
    require(before["start"] == 0 and len(before["sources"]) == 1
            and len(before["track_meta"]["subtitle"]) == 1
            and len(before["track_meta"]["audio"]) == 1
            and all(t["track"] == 1 for t in before["tracks"]["audio"]),
            "修订入口需要零起点、单源、单字幕轨及单立体声音轨")
    require(media_signature(expected_media(before["tracks"]["audio"], [])) ==
            sorted((row["start"], row["end"], row["src"], 1, row["path"]) for row in before["tracks"]["video"]),
            "原音画已独立编辑，不适用共同波纹重建")
    frames = before["end"]
    rate = Fraction(before["settings"]["timelineFrameRate"])
    edits = plan["edits"]
    require(all(x["reason"].strip() and x["evidence"].strip() for x in edits), "删区缺原因或证据")
    deleted = ranges([x["range"] for x in edits], 0, frames, "cleanup")
    regions = ranges(plan.get("no_subtitle_regions", []) + region_spans(before["markers"]), 0, frames, "protected")
    require(not any(hit(a, b, c, d) for a, b in deleted for c, d in regions), "删区侵入无字幕互动")
    archive = {str(f) for f in plan.get("archive_feedback_frames", [])}
    require(archive <= set(before["markers"]), "有批注位置不在原时间线")
    markers = {}
    for f, mark in before["markers"].items():
        if f in archive:
            require(mark["color"] != "Cream" and not user_marker(mark),
                    "不得用批注归档移除受保护标记")
            continue
        a, b = int(f), int(f) + int(mark["duration"])
        require(not any(hit(a, b, x, y) for x, y in deleted), f"删区覆盖未登记锚点：{f}")
        markers[str(mapped(a, deleted))] = mark
    for row in plan.get("add_markers", []):
        origin = row["frame"]
        require(type(origin) is int and 0 <= origin < frames
                and not any(x <= origin < y for x, y in deleted), f"新增标记源帧无效：{origin}")
        f = str(mapped(origin, deleted))
        require(f not in markers, f"新增标记冲突：{f}")
        markers[f] = row["marker"]
    result_frames = mapped(frames, deleted)
    require(result_frames > 0, "不能剪空时间线")
    cues = parse(caption_bytes).cues
    original_positions = frame_cues(cues, rate, frames)
    old = before["tracks"]["subtitle"]
    require(len(cues) == len(old) and all(
        (a, b, " ".join(" ".join(c.lines).split())) ==
        (row["start"], row["end"], " ".join(row["name"].split()))
        for (a, b, c), row in zip(original_positions, old)), "逐条源中文与批注轴不属于同一版")
    mapped_cues = []
    for a, b, cue in original_positions:
        overlap = [x for x in edits if hit(a, b, *x["range"])]
        require(not overlap or all(str(cue.id) in x.get("trim_cue_ids", []) for x in overlap),
                f"删区与字幕重叠但未核定缩时：{cue.id}")
        x, y = mapped(a, deleted), mapped(b, deleted)
        require(x < y, f"缩时不能删光字幕：{cue.id}")
        mapped_cues.append(replace(cue, start=round(x * 1000 / rate), end=round(y * 1000 / rate)))
    final_regions = [[mapped(a, deleted), mapped(b, deleted)] for a, b in regions]
    require(final_regions == region_spans(markers), "无字幕区域须有一一对应的时间线区域锚点")
    require_subtitle_free([(a, b) for a, b, _ in frame_cues(mapped_cues, rate, result_frames)],
                          final_regions, result_frames)
    return {
        "deleted": deleted, "frames": result_frames, "new_markers": markers,
        "no_subtitle_regions": final_regions, "subtitles": mapped_cues, "rate": rate,
        "video": expected_media(before["tracks"]["video"], deleted),
    }


def verify_cleanup(before, after, result):
    require(after["timeline_id"] != before["timeline_id"] and after["project_id"] == before["project_id"],
            "修订必须在同一项目的独立副本")
    require(after["start"] == 0 and after["end"] == result["frames"]
            and after["settings"] == before["settings"] and after["track_meta"] == before["track_meta"]
            and after["sources"] == before["sources"], "轨道、素材或时长回读不一致")
    require(media_signature(after["tracks"]["video"]) == media_signature(result["video"])
            and media_signature(after["tracks"]["audio"]) ==
            media_signature(expected_media(before["tracks"]["audio"], result["deleted"])), "源帧映射回读不一致")
    require(all(v["audio_links"] == [[v["start"], v["end"]]] for v in after["tracks"]["video"]),
            "音画链接回读不一致")
    require(all(a["channel_mapping"] == before["tracks"]["audio"][0]["channel_mapping"]
                for a in after["tracks"]["audio"]), "原始 L/R 路由回读不一致")
    caption_check(before, after, {}, result["deleted"])
    require(after["markers"] == result["new_markers"], "锚点属性或位置回读不一致")
    require_subtitle_free([(s["start"], s["end"]) for s in after["tracks"]["subtitle"]],
                          result["no_subtitle_regions"], result["frames"])


def apply(args):
    from resolve_course import (add_marker, all_items, append, box, captions_in,
                                get_media, get_timeline, require_writable, save_current,
                                sdk, sdk_lock, versioned_caption)
    before, plan = load(args.baseline), load(args.plan)
    require(plan["baseline_sha256"] == sha(args.baseline) and plan["subtitle_sha256"] == sha(args.caption),
            "修订计划输入版本已变化")
    result = compile_cleanup(before, plan, args.caption.read_bytes())
    publish(args.output_caption, serialize(result["subtitles"]))
    with sdk_lock():
        manager = sdk().GetProjectManager()
        project = manager.GetCurrentProject()
        require(project and project.GetUniqueId() == before["project_id"], "当前工程已变化")
        require_writable(project)
        baseline = get_timeline(project, before["name"])
        require(baseline and collect(project, baseline)["fingerprint"] == before["fingerprint"],
                "批注或时间线状态已变化")
        target = get_timeline(project, plan["timeline"])
        if target is None:
            pending_name = plan["timeline"] + "（写入中）"
            require(not get_timeline(project, pending_name), "发现中断副本，先回读处置")
            save_current(manager,project)
            pool = project.GetMediaPool()
            folder = box(pool, pool.GetRootFolder(), "粗剪修订素材")
            require(pool.SetCurrentFolder(folder), "无法选中粗剪修订素材箱")
            source = next(iter(before["sources"]))
            media = get_media(pool, folder, source)
            srt_path = versioned_caption(args.output_caption,args.output_caption.parent/"resolve-caption-cache")
            srt = get_media(pool, folder, srt_path)
            target = baseline.DuplicateTimeline(pending_name)
            require(target and project.SetCurrentTimeline(target), "无法建立修订工作副本")
            for f in before["markers"]:
                require(target.DeleteMarkerAtFrame(int(f)), f"无法重建副本标记：{f}")
            items = [i for kind in ("subtitle", "video", "audio") for _, i in all_items(target, kind)]
            require(target.DeleteClips(items, False), "无法重建副本轨道")
            spans = [[v["src"], v["src"] + v["end"] - v["start"], v["start"], v["track"]]
                     for v in result["video"]]
            append(target, pool, media, spans)
            captions_in(target, pool, srt, result["subtitles"], result["rate"], result["frames"])
            for f, row in result["new_markers"].items():
                add_marker(target, int(f), row)
            verify_cleanup(before, collect(project, target), result)
            require(target.SetName(plan["timeline"]), "无法保存修订轴名称")
        require(project.SetCurrentTimeline(target), "无法选择修订轴")
        save_current(manager,project)
        after = collect(project, target)
        verify_cleanup(before, after, result)
        require(collect(project, baseline)["fingerprint"] == before["fingerprint"], "批注底稿发生变化")
        if args.snapshot.exists():
            require(load(args.snapshot)["fingerprint"] == after["fingerprint"], "现场回执已存在且指纹不同")
        else:
            publish(args.snapshot, after)
        publish(args.receipt, {
            "status": "revision-verified", "timeline_id": after["timeline_id"],
            "baseline_fingerprint": before["fingerprint"], "candidate_fingerprint": after["fingerprint"],
            "project_id": after["project_id"], "plan_sha256": sha(args.plan), "frames": result["frames"],
            "deleted": result["deleted"], "no_subtitle_regions": result["no_subtitle_regions"],
            "remaining_short_audience": short_audience(after), "video_exported": False,
        })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect", action="store_true", help="只读复扫短观众镜头、渐黑和区域锚点")
    for name in ("baseline", "plan", "caption", "output-caption", "snapshot", "receipt"):
        parser.add_argument("--" + name, type=Path, required=name in ("baseline", "receipt"))
    args = parser.parse_args()
    if args.inspect:
        before = load(args.baseline)
        require(before["fingerprint"] == fingerprint(before), "无效的 SDK 快照指纹")
        publish(args.receipt, inspect_timeline(before))
        return
    for key in ("plan", "caption", "output_caption", "snapshot"):
        if getattr(args, key) is None:
            parser.error(f"--{key.replace('_', '-')} is required for apply")
    apply(args)


if __name__ == "__main__":
    main()
