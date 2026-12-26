#!/usr/bin/env python3
"""Bind anchor coverage and every user feedback item to a current Resolve snapshot."""
import argparse
import hashlib
import json
from pathlib import Path

from course_plan import load, require, publish, sha


DIALOGUE_MODES = {'lecture', 'joke'}


def dialogue_transitions(snapshot, review, *, require_markers=True):
    """Use reviewed speech and picture context, never guess dialogue mode from gestures."""
    transitions = review.get('dialogue_transitions', [])
    require(isinstance(transitions,list), '玩笑与正式讲法切换须逐个登记')
    seen=set()
    for row in transitions:
        require(isinstance(row,dict), '玩笑切换记录须为对象')
        frame=row.get('frame')
        require(type(frame) is int and snapshot['start']<=frame<snapshot['end'] and frame not in seen,
                '玩笑切换帧无效或重复')
        modes=(row.get('mode_before'),row.get('mode_after'))
        require(all(isinstance(mode,str) for mode in modes) and set(modes)==DIALOGUE_MODES
                and all(isinstance(row.get(k),str) and row[k].strip()
                        for k in ('speech_evidence','visual_evidence','evidence_ref')),
                f'帧 {frame} 须核定玩笑与正式讲法双向切换，提供实际原声和画面语境')
        if require_markers:
            require(str(frame) in snapshot['markers'], f'帧 {frame} 的玩笑切换锚点未在当前二号轴回读')
        seen.add(frame)
    return transitions

def validate(snapshot_path, review_path):
    from rough_feedback import region_spans, require_subtitle_free
    from resolve_safety import REGION

    snapshot, review = load(snapshot_path), load(review_path)
    if snapshot.get('content_route'):
        from content_contract import require_matching_route, require_observation_policy
        require_matching_route(snapshot, review)
        if not review.get('anchors') and review.get('zero_anchor_reason'):
            proof = review.get('zero_anchor_evidence') or {}
            require(proof.get('policy_digest') == snapshot['content_route']['policy_digest']
                    and proof.get('output_frames') == [snapshot['start'], snapshot['end']]
                    and proof.get('observation_path')
                    and sha(proof['observation_path']) == proof.get('observation_sha256'),
                    'Zero-anchor evidence policy, observation window or hash mismatch')
            observation = load(proof['observation_path'])
            require_observation_policy(snapshot, observation)
            from course_plan import merge_ranges
            spans = []
            for media in observation.get('media_files') or []:
                require(sha(media['path']) == media.get('sha256'), 'Zero-anchor media changed')
                if media.get('output_frames'):
                    spans.append(media['output_frames'])
            require(merge_ranges(spans) == [[snapshot['start'], snapshot['end']]], 'Zero-anchor observation window is incomplete')
    require(review["snapshot_sha256"] == sha(snapshot_path), "锚点审查与当前时间线版本不符")
    require(review["timeline_id"] == snapshot["timeline_id"], "锚点审查属于其他时间线")
    coverage = review["coverage"]
    require(coverage["frames"] == [snapshot["start"], snapshot["end"]]
            and coverage["speakers"] and coverage["interaction_resume"]
            and coverage["display_and_specific_gestures"], "未完成锚点全片覆盖审查")
    feedback = review["feedback"]
    ids = [int(row["marker_frame"]) for row in feedback]
    require(len(ids) == len(set(ids)), "反馈项重复")
    feedback_source = load(review["feedback_snapshot"]) if review.get("feedback_snapshot") else snapshot
    if review.get("feedback_snapshot"):
        require(review.get("feedback_snapshot_sha256") == sha(review["feedback_snapshot"]), "原反馈轴快照已变化")
        require(review.get("feedback_timeline_id") == feedback_source["timeline_id"], "反馈来自另一条时间线")
    require(set(ids) == set(map(int, feedback_source["markers"])), "用户反馈没有逐项登记")
    require(all(row["status"] in ("resolved", "accepted")
                and row["evidence"].strip() for row in feedback), "有用户反馈尚待处理")
    anchors = review["anchors"]
    seen = set()
    for row in anchors:
        f = str(row["frame"])
        require(f not in seen and f in snapshot["markers"], "锚点重复或未在实际时间线出现")
        seen.add(f)
        require(row["purpose"] in ("user_requested", "speaker_boundary", "interaction_resume",
                                  "display", "specific_gesture", "no_subtitle_interaction", "no_dub_gap", "insert_boundary", "dialogue_mode_boundary")
                and row["evidence"].strip(),
                "锚点缺少同步用途及证据")
        require(snapshot["start"] <= row["frame"] < snapshot["end"], "锚点越界")
        require(snapshot["markers"][f] == row["marker"], "锚点实际属性与回执不一致")
        require((row["purpose"] in ("no_subtitle_interaction","no_dub_gap")) ==
                str(row["marker"].get("customData", "")).startswith(REGION), "区域锚点用途与标记不一致")
    require(seen or review.get("zero_anchor_reason", "").strip(), "锚点缺失且没有全片审查后的零锚点理由")
    required = {str(x) for x in review["required_user_anchor_frames"]}
    require(required <= seen, "遗漏用户明确指定锚点")
    regions = region_spans(snapshot["markers"])
    require(set(a for a, _ in regions) <= set(map(int, seen)), "遗漏无字幕互动区域")
    if regions:
        require_subtitle_free([(c["start"], c["end"]) for c in snapshot["tracks"]["subtitle"]],
                              regions, snapshot["end"])
    dialogue = dialogue_transitions(snapshot,review)
    return {"dialogue_boundary_frames":sorted(r["frame"] for r in dialogue),
            "dialogue_mode_coverage_verified":coverage.get("dialogue_mode_transitions") is True,
            "timeline_id": snapshot["timeline_id"], "snapshot_sha256": sha(snapshot_path),
            "review_sha256": sha(review_path), "anchors_verified": True,
            "anchor_frames": sorted(map(int, seen)), "feedback_resolved": len(feedback)}


def collect_snapshot():
    from resolve_course import sdk, all_items, markers
    resolve = sdk()
    project = resolve.GetProjectManager().GetCurrentProject()
    require(project, "没有当前工程")
    timeline = project.GetCurrentTimeline()
    require(timeline, "没有当前时间线")
    data = {"project_id": project.GetUniqueId(), "timeline_id": timeline.GetUniqueId(),
            "start": timeline.GetStartFrame(), "end": timeline.GetEndFrame(),
            "markers": {str(round(float(f))): row for f, row in markers(timeline).items()},
            "tracks": {}}
    for kind in ("video", "audio", "subtitle"):
        rows = []
        for n, item in all_items(timeline, kind):
            media = item.GetMediaPoolItem()
            rows.append({"track": n, "start": item.GetStart(), "end": item.GetEnd(),
                         "source_start": item.GetLeftOffset(), "name": item.GetName(),
                         "source": media.GetClipProperty("File Path") if media else None})
        data["tracks"][kind] = rows
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("snapshot", "check"))
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--review", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "snapshot":
        publish(args.output, collect_snapshot())
    else:
        publish(args.output, validate(args.snapshot, args.review))
