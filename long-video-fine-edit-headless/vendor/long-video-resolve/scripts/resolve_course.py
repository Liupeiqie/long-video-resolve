#!/usr/bin/env python3
"""Apply source-bound edit plans through the DaVinci Resolve Studio SDK."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from fractions import Fraction
from frame_rates import resolve_rate, resolve_timeline_rate_setting
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from course_plan import (check_source, course_project_path, course_run_directory, course_temporary_path,
                         frame_cues, load, mapped, publish, require, require_no_symlinks, sha)
from subtitles import parse
from resolve_safety import sdk_list, track_indices, sdk_markers, check_color, USER_PREFIX, REGION, check_marker_delete


SDK_PAUSED_EXIT = 75
SDK_RETRY_EXIT = 77
PRE_TRANSLATION_BIN = "口型翻译前（可删）"
WORK_DEPENDENCIES_BIN = "粗剪工作依赖"
AUX_AUDIO_POLICY = "original-stereo-linked-v1"
UNSUBTITLED_CHANTING_KINDS = frozenset((
    "mantra",
    "tibetan_recitation",
    "tibetan-in-chinese-lecture",
    "unsubtitled_chanting",
    "protected_audio",
))


def sdk_uncertainty_path():
    uid = os.getuid() if hasattr(os, 'getuid') else os.getlogin()
    return Path(tempfile.gettempdir()) / f"long-video-resolve-{uid}.uncertain.json"


_sdk_phase = ("stage-readback", False)


def sdk_phase(operation, mutates=False, *, remember=True):
    """Signal which SDK call a supervised worker is about to make."""
    global _sdk_phase
    if remember:
        _sdk_phase = (operation,mutates)
    path = os.environ.get("LV_RESOLVE_PROGRESS")
    if path:
        path = Path(path)
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False,mode="w",encoding="utf-8") as stream:
            json.dump({"operation":operation,"mutates":mutates,
                       "stage_mutates":_sdk_phase[1],"started":time.monotonic()},stream)
            temporary = Path(stream.name)
        os.replace(temporary,path)


def sdk_call(operation, call, *args, mutates=False):
    sdk_phase(operation,mutates,remember=False)
    try:
        return call(*args)
    finally:
        sdk_phase(*_sdk_phase,remember=False)


@contextmanager
def sdk_lock(*, wait=False):
    # A single desktop instance has one active timeline. Serialize SDK mutations.
    import tempfile
    path = Path(tempfile.gettempdir()) / f"long-video-resolve-{os.getuid() if hasattr(os, 'getuid') else os.getlogin()}.lock"
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.write(b"\0")
            stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def sdk():
    try:
        import DaVinciResolveScript as dvr
    except ImportError as exc:
        raise RuntimeError("请按安装说明将 Resolve Scripting/Modules 加入 PYTHONPATH") from exc
    resolve = sdk_call("connect",dvr.scriptapp,"Resolve")
    if not resolve:
        raise ResolveWritePaused("本机 Resolve SDK 会话暂不可用。恢复后从检查点续跑",retryable=True)
    return resolve


def sdk_manager():
    api = sdk()
    manager = sdk_call("probe",api.GetProjectManager) if sdk_call("probe",api.GetVersion) else None
    if not manager:
        raise ResolveWritePaused("本机 Resolve SDK 会话暂不可读。恢复后从检查点回读",retryable=True)
    return manager


def box(pool, parent, name):
    found = [x for x in sdk_list(parent.GetSubFolderList(), "media_subfolders") if x.GetName() == name]
    require(len(found) <= 1, f"素材箱重名：{name}")
    result = found[0] if found else pool.AddSubFolder(parent, name)
    require(result, f"无法创建素材箱：{name}")
    return result


def get_media(pool, folder, path):
    path = Path(path).resolve(strict=True)
    found = [c for c in sdk_list(folder.GetClipList(), "media_clips") if c.GetClipProperty("File Path")
             and Path(c.GetClipProperty("File Path")).resolve() == path]
    require(len(found) <= 1, f"素材条目重复：{path.name}")
    clips = found or pool.ImportMedia([str(path)])
    require(clips and len(clips) == 1, f"无法导入：{path.name}")
    return clips[0]


def versioned_caption(path, cache, expected_hash=None):
    data = Path(path).read_bytes()
    checksum = hashlib.sha256(data).hexdigest()
    require(expected_hash is None or checksum == expected_hash, "待导入字幕版本已变化")
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"edited-{checksum}.srt"
    publish(target, data)
    return target


def get_timeline(project, name):
    matches = []
    for i in range(1, project.GetTimelineCount() + 1):
        t = project.GetTimelineByIndex(i)
        if t.GetName() == name:
            matches.append(t)
    require(len(matches) <= 1, f"时间线重名：{name}")
    return matches[0] if matches else None


def all_items(t, kind):
    return [(track, item) for track in track_indices(t, kind)
            for item in sdk_list(t.GetItemListInTrack(kind, track), f"track_items:{kind}:{track}")]


def media_rows(t, kind):
    return sorted((round(i.GetStart()), round(i.GetEnd()), int(i.GetLeftOffset()), k,
                   str(Path(i.GetMediaPoolItem().GetClipProperty("File Path")).resolve()))
                  for k, i in all_items(t, kind))


def caption_rows(t):
    return sorted((round(i.GetStart()), round(i.GetEnd()), " ".join(i.GetName().split()))
                  for _, i in all_items(t, "subtitle"))


def verify(t, spans, source, captions, rate, audio=True, duration=None, *, snapshot=None):
    if snapshot is not None:
        def rows(kind):
            return sorted((r['start'],r['end'],r['src'],r['track'],r['path']) for r in snapshot['tracks'][kind])
        want=sorted((out,out+b-a,a,track,source) for a,b,out,track in spans)
        require(rows('video')==want,'视频轨、源入点或范围回读不符')
        require(rows('audio')==(sorted((out,out+b-a,a,1,source) for a,b,out,_ in spans) if audio else []),'音频回读不符')
        if audio:
            require(len(snapshot['track_meta']['audio'])==1 and snapshot['track_meta']['audio'][0]['subtype']=='stereo','需要单条立体声音轨')
            for r in snapshot['tracks']['audio']:
                entry=r['channel_mapping']['track_mapping']['1']
                require(entry['channel_idx']==[1,2] and entry['mute'] is False,'L/R 路由错误')
            require(all(r['audio_links']==[[r['start'],r['end']]] for r in snapshot['tracks']['video']),'音画链接不符')
        require(duration is None or snapshot['start']==0 and snapshot['end']==duration,'时间线实际长度不符')
        expected=[(a,b,' '.join(' '.join(c.lines).split())) for a,b,c in frame_cues(captions,rate,snapshot['end'])]
        observed=sorted((r['start'],r['end'],' '.join(r['name'].split())) for r in snapshot['tracks']['subtitle'])
        require(observed==expected,'字幕缺失、正文或时间错位')
        return
    want = sorted((out, out+b-a, a, track, source) for a, b, out, track in spans)
    require(media_rows(t, "video") == want, "视频轨、源入点或范围回读不符")
    want_audio = sorted((out, out+b-a, a, 1, source) for a, b, out, _ in spans) if audio else []
    require(media_rows(t, "audio") == want_audio, "音频回读不符")
    if audio:
        require(t.GetTrackCount("audio") == 1 and t.GetTrackSubType("audio", 1) == "stereo",
                "需要单条立体声音轨")
        for _, item in all_items(t, "audio"):
            entry = json.loads(item.GetSourceAudioChannelMapping())["track_mapping"]["1"]
            require(entry["channel_idx"] == [1, 2] and entry["mute"] is False, "L/R 路由错误")
        for _, item in all_items(t, "video"):
            links = [other for other in item.GetLinkedItems() or []
                     if other.GetTrackTypeAndIndex()[0] == "audio"]
            require(len(links) == 1 and links[0].GetStart() == item.GetStart()
                    and links[0].GetEnd() == item.GetEnd(), "音画链接不符")
    if duration is not None:
        require(t.GetStartFrame() == 0 and t.GetEndFrame() == duration, "时间线实际长度不符")
    end = t.GetEndFrame()
    expected = [(a, b, " ".join(" ".join(cue.lines).split()))
                for a, b, cue in frame_cues(captions, rate, end)]
    require(caption_rows(t) == expected, "字幕缺失、正文或时间错位")


def verify_display(t, manifest):
    width, height = manifest["resolution"]
    for key, value in (("timelineFrameRate", manifest["source"]["rate"]),
                       ("timelineResolutionWidth", width), ("timelineResolutionHeight", height)):
        require((resolve_rate(t.GetSetting(key)) == Fraction(value) if key == 'timelineFrameRate'
                 else float(t.GetSetting(key)) == float(value)), f"时间线生效参数不符：{key}")


def append(t, pool, media, spans, audio=True):
    for kind, code in (("video", 1), ("audio", 2)):
        if kind == "audio" and not audio:
            continue
        clip_infos = [{"mediaPoolItem": media, "mediaType": code, "trackIndex": track if code == 1 else 1,
                       "startFrame": a, "endFrame": b, "recordFrame": out}
                      for a, b, out, track in spans]
        clips = pool.AppendToTimeline(clip_infos)
        require(len(clips or []) == len(spans), f"{kind} 写入条目数不符")
    if audio:
        by_start = {item.GetStart(): item for _, item in all_items(t, "audio")}
        for _, clip in all_items(t, "video"):
            require(t.SetClipsLinked([clip, by_start[clip.GetStart()]], True), "无法链接音画")


def captions_in(t, pool, caption_media, captions, rate, duration):
    if t.GetTrackCount("subtitle") == 0:
        require(t.AddTrack("subtitle"), "无法建立字幕轨")
    require(pool.AppendToTimeline([{"mediaPoolItem": caption_media, "trackIndex": 1}]), "无法导入 SRT")
    items = [i for _, i in all_items(t, "subtitle")]
    first = frame_cues(captions, rate, duration)[0][0]
    require(len(items) == len(captions), "导入字幕条数不符")
    require(t.MoveItems(items, {"trackType": "subtitle", "trackIndex": 1, "startFrame": first}, False),
            "无法定位原字幕起始偏移")


def add_marker(t, frame, row):
    check_color(row["color"])
    require(t.AddMarker(frame, row["color"], row["name"], row["note"], row["duration"],
                        row.get("customData") or ""), f"无法写入标记：{frame}")


def markers(t):
    return {round(float(frame)): info for frame, info in sdk_markers(t).items()}


def export_project(manager, project, root, records, kind):
    save_current(manager, project)
    temporary = records / f"{kind}-{time.time_ns()}.drp"
    require(manager.ExportProject(project.GetName(), str(temporary), withStillsAndLUTs=False)
            and temporary.stat().st_size > 0, "DRP 导出失败")
    final = root / (project.GetName() + ".drp")
    if final.exists():
        os.replace(final, records / f"备份-{time.time_ns()}.drp")
    os.replace(temporary, final)
    return final


def project_identity_path(manifest):
    current = course_temporary_path(manifest, "工程身份.json")
    legacy = course_project_path(manifest, "制作记录", "工程身份.json")
    if legacy.exists():
        if not current.exists():
            return legacy
        require(load(legacy) == load(current), "新旧工程身份记录不一致")
    return current


class ResolveWritePaused(RuntimeError):
    """A temporary condition that prevents saving, switching or writing."""

    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def require_idle(project):
    active_file = os.environ.get("LV_RESOLVE_USER_ACTIVE_FILE")
    if os.environ.get("LV_RESOLVE_USER_ACTIVE") == "1" or active_file and Path(active_file).exists():
        raise ResolveWritePaused("当前明确有人在操作 Resolve")
    if project and sdk_call("probe",project.IsRenderingInProgress) is not False:
        raise ResolveWritePaused("当前正在渲染，或无法确认渲染状态",retryable=True)


def require_writable(project):
    fence = sdk_uncertainty_path()
    if fence.is_file():
        pending = load(fence)
        raise ResolveWritePaused(f"Resolve 尚待核对上一次 {pending['operation']} 的结果：{pending['run']}")
    require_idle(project)


def save_current(manager, expected, *, switching=False):
    current = sdk_call("probe",manager.GetCurrentProject)
    if not current or sdk_call("probe",current.GetUniqueId) != sdk_call("probe",expected.GetUniqueId):
        raise ResolveWritePaused("保存前当前工程已切换")
    require_writable(current)
    require_named_project(current)
    label = "switch-save" if switching else "save-project"
    if not sdk_call(label,manager.SaveProject,mutates=True):
        raise ResolveWritePaused("当前工程保存失败，保持当前工程")
    after = sdk_call("probe",manager.GetCurrentProject)
    if not after or sdk_call("probe",after.GetUniqueId) != sdk_call("probe",expected.GetUniqueId):
        raise ResolveWritePaused("保存期间当前工程已切换")


def require_named_project(project):
    if project:
        name = sdk_call("probe",project.GetName)
        if not name or name.strip().casefold() in ("untitled project", "未命名项目", "未命名工程"):
            raise ResolveWritePaused("Resolve 当前是未命名工程，保存可能弹出命名窗口；请先在达芬奇保留并命名该工程")


def select_project(manager, name, expected_id=None, *, create=False):
    current = sdk_call("probe",manager.GetCurrentProject)
    if current and sdk_call("probe",current.GetName) == name:
        project = current
    else:
        require_writable(current)
        if current:
            save_current(manager, current,switching=True)
        project = sdk_call("load-project",manager.LoadProject,name,mutates=True)
        if not project and create:
            project = sdk_call("create-project",manager.CreateProject,name,mutates=True)
    active = sdk_call("probe",manager.GetCurrentProject)
    actual_id = sdk_call("probe",project.GetUniqueId) if project else None
    require(project and active and sdk_call("probe",project.GetName) == name
            and sdk_call("probe",active.GetUniqueId) == actual_id
            and (expected_id is None or expected_id == actual_id),
            f"Resolve 目标工程身份不符：{name}，预期 ID {expected_id or '未登记'}，实际 ID {actual_id or '未载入'}")
    return project


def setup(manager, m):
    binding = project_identity_path(m)
    expected = load(binding) if binding.exists() else None
    require(not expected or expected["project_name"] == m["project"], "工程身份文件与清单不符")
    project = select_project(manager, m["project"], expected["project_id"] if expected else None,
                             create=expected is None)
    require_writable(project)
    identity = {"project_name": m["project"], "project_id": project.GetUniqueId()}
    if not binding.exists():
        require(project.GetTimelineCount() == 0, "同名工程已有内容，缺少身份记录")
        binding.parent.mkdir(parents=True, exist_ok=True)
    publish(binding, identity)
    sdk_phase("stage-write",True)
    width, height = m["resolution"]
    for key, value in (("timelineFrameRate", m["source"]["rate"]),
                       ("timelineResolutionWidth", width), ("timelineResolutionHeight", height)):
        matches = (resolve_rate(project.GetSetting(key)) == Fraction(value) if key == 'timelineFrameRate'
                   else float(project.GetSetting(key)) == float(value))
        if not matches:
            value = resolve_timeline_rate_setting(value) if key == 'timelineFrameRate' else str(value)
            require(project.GetTimelineCount() == 0 and project.SetSetting(key, str(value)),
                    f"工程现有设置不匹配：{key}")
    pool = project.GetMediaPool()
    course_bin = box(pool, pool.GetRootFolder(), m["course"])
    folder = box(pool, course_bin, PRE_TRANSLATION_BIN)
    require(pool.SetCurrentFolder(folder), "无法选择素材箱")
    return project, pool, folder


def anchor_marker(row, duration):
    frame = row["frame"]
    require(type(frame) is int and 0 <= frame < duration, "锚点超出粗剪")
    kind = row["kind"]
    require(kind in ("display", "specific_gesture", "interaction_resume", "user_requested",
                     "speaker_boundary", "no_subtitle_interaction", "no_dub_gap", "insert_boundary", "dialogue_mode_boundary")
            and all(row[k].strip() for k in ("evidence", "event_id", "name")), "锚点缺少已确认的同步用途")
    prefix = USER_PREFIX if kind == "user_requested" else REGION if kind in (
        "no_subtitle_interaction", "no_dub_gap") else "long-video-resolve:anchor:"
    length = row.get("duration", 1)
    require(type(length) is int and 0 < length <= duration-frame and
            (kind == "no_dub_gap" or (length > 1 if kind == "no_subtitle_interaction" else length == 1)), "锚点时长无效")
    return {"color": "Cream" if kind == "user_requested" else "Blue", "name": row["name"],
            "note": row["evidence"], "duration": length, "customData": prefix + row["event_id"]}


def work_dependencies(pool, pre_translation):
    return box(pool, pre_translation, WORK_DEPENDENCIES_BIN)


def _subtract_ranges(interval, blockers):
    a, b = interval
    if a >= b:
        return []
    out = []
    cur = a
    for x, y in blockers:
        if y <= cur or x >= b:
            continue
        if x > cur:
            out.append((cur, min(x, b)))
        if y > cur:
            cur = min(y, b)
        if cur >= b:
            break
    if cur < b:
        out.append((cur, b))
    return out


def _unblocked_kept_spans(sa, sb, deleted):
    spans = _subtract_ranges((sa, sb), sorted((int(x), int(y)) for x, y in (deleted or ()) if int(x) < int(y)))
    return spans


PROTECTED_AUDIO_SCHEMA = "protected-audio-plan-v2"


def retained_pieces(edit, a, b, *, axis="source"):
    """Intersect a range with retained runs; merge only source AND output continuity."""
    pieces = []
    for x, y, out, *_ in edit.get("retained", []):
        lo, hi = (max(a, x), min(b, y)) if axis == "source" else (max(a, out), min(b, out+y-x))
        if hi <= lo:
            continue
        sa, sb, start = (lo, hi, out+lo-x) if axis == "source" else (x+lo-out, x+hi-out, lo)
        if pieces and pieces[-1][1] == sa and pieces[-1][2]+pieces[-1][1]-pieces[-1][0] == start:
            pieces[-1] = (pieces[-1][0], sb, pieces[-1][2])
        else:
            pieces.append((sa, sb, start))
    return pieces


def protected_audio_plan(scenes, edit, actions):
    from resolve_revision import digest
    ranges = [list(r) for r in auxiliary_scene_ranges(scenes, edit, protected_actions=actions)]
    return {"schema": PROTECTED_AUDIO_SCHEMA, "ranges03": ranges, "sha256": digest(ranges)}


def validate_protected_audio_plan(run, scenes, edit, actions):
    path = Path(run)/"anchors.json"
    frozen = load(path) if path.is_file() else {}
    if frozen.get("protected_audio_plan") is not None:
        require(frozen["protected_audio_plan"] == protected_audio_plan(scenes, edit, actions),
                "冻结念咒计划 ranges03 或摘要变化")


def load_protected_chanting_actions(run_dir, *, mode="frozen", request=None, edit=None, snapshot=None):
    """Only review input may create actions; downstream consumers read a bound frozen plan."""
    if not run_dir:
        return []
    run = Path(run_dir)
    require(mode in ("review", "frozen"), "Unknown protected audio mode")
    if mode == "frozen" and not (run/"anchors.json").is_file():
        return []
    edit = edit if edit is not None else load(run/"edit.json")
    if mode == "frozen":
        path = run/"anchors.json"
        if not path.is_file():
            return []
        doc = load(path)
        raw = json.dumps(doc, ensure_ascii=False)
        has = any(doc.get(k) for k in ("protected_audio_actions", "protected_audio_plan", "protected_audio_schema"))
        has = has or any(r.get("protected_audio_kind") in UNSUBTITLED_CHANTING_KINDS or r.get("kind") in UNSUBTITLED_CHANTING_KINDS or r.get("unsubtitled_chanting")
                         for key in ("anchors", "insert_catalog", "insert_boundaries") for r in doc.get(key, []))
        require("rough-cut:unsubtitled-chanting" not in raw, "冻结念咒含伪证")
        if not has:
            return []
        require(doc.get("protected_audio_schema") == PROTECTED_AUDIO_SCHEMA
                and doc.get("edit_sha256") == sha(run/"edit.json"), "冻结念咒计划版本不符")
        review = run/"reviews/anchors.json"
        require(not review.is_file() or doc.get("review_sha256") == sha(review), "冻结念咒审核摘要不符")
        request = doc
    else:
        require(isinstance(request, dict), "念咒 review 须传入同版审核")
    snapshot = snapshot if snapshot is not None else load(run/"02.sdk.json") if (run/"02.sdk.json").is_file() else {}
    sub_spans = sorted((int(r["start"]), int(r["end"])) for r in snapshot.get("tracks", {}).get("subtitle", []))
    actions = []
    for row in request.get("protected_audio_actions", []):
        require(isinstance(row, dict), "念咒动作须为对象")
        kind = row.get("protected_audio_kind") or row.get("kind")
        if kind not in UNSUBTITLED_CHANTING_KINDS and not row.get("unsubtitled_chanting"):
            continue
        if row.get("confirmed") is False or row.get("mode") == "delete" or row.get("has_subtitle") is True:
            continue
        sf = row.get("source_frames")
        require(isinstance(sf, (list, tuple)) and len(sf) == 2 and sf[0] < sf[1], "念咒缺源帧")
        ref = row.get("evidence_ref")
        require(isinstance(ref, str) and ref.strip() and not ref.startswith("rough-cut:"), "念咒缺真实取证")
        pieces = retained_pieces(edit, *sf)
        if not edit.get("retained"):
            pieces = [(a,b,mapped(a, edit.get("deleted", []))) for a,b in _unblocked_kept_spans(*sf, edit.get("deleted", []))]
        target = row.get("axis02_frames") or row.get("timeline_frames") or row.get("timeline_range")
        if target:
            require(target[0] < target[1], "念咒二号范围无效")
            pieces = [(a+max(0,target[0]-out), b-max(0,out+b-a-target[1]), max(out,target[0]))
                      for a,b,out in pieces if out < target[1] and target[0] < out+b-a]
            require(sum(b-a for a,b,_ in pieces) == target[1]-target[0], "念咒二号范围超出保留源帧")
        for idx, (a,b,out) in enumerate(pieces, 1):
            if row.get("has_subtitle") is None and row.get("restore_mode") != "restore_av_no_dub" and any(out<y and x<out+b-a for x,y in sub_spans):
                continue
            base = str(row.get("event_id") or f"protected-audio-{sf[0]}-{sf[1]}")
            item = {**row, "event_id": base if len(pieces)==1 else f"{base}-k{idx:02d}",
                    "kind": kind, "protected_audio_kind": kind, "source_frames":[a,b],
                    "axis02_frames":[out,out+b-a], "timeline_frames":[out,out+b-a],
                    "has_subtitle":False, "restore_mode":"restore_av_no_dub", "mode":"replace",
                    "confirmed":True, "components":["video","audio"], "evidence_ref":ref}
            if len(pieces)>1:
                item["parent_event_id"] = base
            overlaps = [q for q in actions if max(q["axis02_frames"][0],out)<min(q["axis02_frames"][1],out+b-a)]
            if overlaps:
                require(all(all(q.get(k)==item.get(k) for k in ("source_frames","axis02_frames","protected_audio_kind","restore_mode","evidence_ref","components"))
                            for q in overlaps), "念咒 P1 审核动作重叠冲突")
                continue
            require(not any(q["event_id"] == item["event_id"] for q in actions), "念咒 event_id 重复")
            actions.append(item)
    from course_plan import merge_ranges
    for row in request.get("anchors", []):
        require(isinstance(row, dict), "念咒锚点须为对象")
        kind = row.get("protected_audio_kind") or row.get("kind")
        if kind not in UNSUBTITLED_CHANTING_KINDS and not row.get("unsubtitled_chanting"):
            continue
        if row.get("confirmed") is False or row.get("mode") == "delete" or row.get("has_subtitle") is True:
            continue
        ref = row.get("evidence_ref")
        require(isinstance(ref, str) and ref.strip() and not ref.startswith("rough-cut:"), "念咒缺真实取证")
        eid = row.get("event_id")
        matched = [a for a in actions if eid and (a["event_id"] == eid or a.get("parent_event_id") == eid)]
        require(bool(matched), "念咒锚点缺对应 protected_audio_actions")
        require(all(a["protected_audio_kind"] == kind and a["evidence_ref"] == ref for a in matched),
                "念咒锚点与保护动作不一致")
        if row.get("frame") is not None and row.get("duration") is not None:
            f0, dur = int(row["frame"]), int(row["duration"])
            require(dur > 0 and merge_ranges([a["axis02_frames"] for a in matched]) == [[f0, f0+dur]],
                    "念咒锚点与保护动作区间不一致")
        if row.get("source_frames") is not None:
            sf = row["source_frames"]
            require(isinstance(sf, (list,tuple)) and len(sf)==2 and all(type(v) is int for v in sf)
                    and 0 <= sf[0] < sf[1], "念咒锚点源帧无效")
            expected = sorted((a,b) for a,b,_ in retained_pieces(edit,*sf))
            require(expected == sorted(tuple(a["source_frames"]) for a in matched),
                    "念咒锚点与保护动作源帧不一致")
    return sorted(actions, key=lambda r: tuple(r["source_frames"]))


def chanting_coverage_gaps(run_dir, approved_actions, *, edit, snapshot, request):
    """Subtract P1 AND subtitles before deciding whether any real uncaptioned audio remains."""
    from course_plan import merge_ranges
    run = Path(run_dir)
    subs = merge_ranges([[int(c["start"]),int(c["end"])] for c in snapshot.get("tracks",{}).get("subtitle",[])])
    scopes = []
    turns = load(run/"scope.json").get("turns",[]) if (run/"scope.json").is_file() else []
    for turn in turns:
        if turn.get("action") == "delete" or turn.get("has_subtitle") is True or turn.get("restore_mode") == "replace_av_keep_subtitle":
            continue
        if not (any(turn.get(k) in UNSUBTITLED_CHANTING_KINDS for k in ("protected_audio_kind","kind","purpose"))
                or bool(turn.get("unsubtitled_chanting"))):
            continue
        for a,b,out in retained_pieces(edit, int(turn["start"]), int(turn["end"])):
            scopes.append([out,out+b-a])
    merged = []
    fps = float(resolve_rate(snapshot.get("settings",{}).get("timelineFrameRate","50")))
    for a,b in merge_ranges(scopes):
        if merged and a-merged[-1][1] <= round(2.5*fps) and not any(merged[-1][1]<y and x<a for x,y in subs):
            merged[-1][1] = b
        else:
            merged.append([a,b])
    blockers = merge_ranges([r["axis02_frames"] for r in approved_actions]+subs)
    gaps = []
    for scope in merged:
        for a,b in _subtract_ranges(scope, blockers):
            if b-a <= 1:
                continue
            for sa,sb,out in retained_pieces(edit,a,b,axis="output"):
                if sb-sa>1:
                    gaps.append({"kind":"protected_audio","source_frames":[sa,sb],
                                 "timeline_frames":[out,out+sb-sa],"reason":"保留无字幕念咒缺同版 P1 保护动作"})
    for raw in request.get("protected_audio_rejections", []):
        row = raw if isinstance(raw, dict) else {}
        span = row.get("axis02_frames")
        valid_span = (isinstance(span,(list,tuple)) and len(span)==2
                      and all(type(v) is int for v in span) and span[0] < span[1])
        valid = (isinstance(raw,dict) and row.get("reason_code") in ("subtitle_overlap_full","duration_too_short")
                 and row.get("edit_sha256")==sha(run/"edit.json")
                 and row.get("baseline_fingerprint")==snapshot.get("fingerprint") and valid_span
                 and all(y-x<=1 for x,y in _subtract_ranges(tuple(span),subs)))
        if valid:
            continue
        reason = "protected_audio_rejections 绑定/原因或无字幕残余复核不通过"
        pieces = retained_pieces(edit,*span,axis="output") if valid_span else []
        if pieces:
            gaps.extend({"kind":"protected_audio","source_frames":[sa,sb],
                         "timeline_frames":[out,out+sb-sa],"reason":reason} for sa,sb,out in pieces)
        else:
            gaps.append({"kind":"protected_audio","source_frames":row.get("source_frames"),
                         "timeline_frames":span,"axis02_frames":span,"reason":reason})
    return gaps


def auxiliary_scene_ranges(scenes, edit=None, *, protected_actions=None):
    """Intersect scene boundaries with audio-confirmed interpretation, in source frames."""
    require(edit is not None and "confirmed_interpretation_ranges" in edit,
            "三号须使用本版已编译的实际口译范围；旧计划须重新编译")
    from content_contract import resolve_content_route, validate_edit_contract
    # edit.srt_sha256 binds edited.srt. The locked route independently binds
    # the original input subtitle and must be interpreted in that namespace.
    validate_edit_contract(resolve_content_route({'content_route': edit.get('content_route')}, required=False), edit)
    ranges = edit["confirmed_interpretation_ranges"]
    require(all(len(r) == 2 and all(type(f) is int for f in r) and 0 <= r[0] < r[1]
                for r in ranges), "实际口译范围无效")
    result = []
    for row in scenes["shots"]:
        a, b = row["start"], row["end"]
        if row["class"] == "insert":
            result.append((a, b, 1))
        elif row["class"] == "audience":
            from course_plan import merge_ranges
            result.extend((max(a, x), min(b, y), 2) for x, y in merge_ranges(ranges)
                          if a < y and x < b)
    if protected_actions:
        from course_plan import merge_ranges
        covered = merge_ranges([[a, b] for a, b, track in result if track == 1])
        raw_chanting = []
        for act in protected_actions:
            if not isinstance(act, dict) or act.get("has_subtitle") is True or act.get("mode") == "delete":
                continue
            sf = act.get("source_frames")
            if isinstance(sf, (list, tuple)) and len(sf) == 2 and int(sf[0]) < int(sf[1]):
                raw_chanting.append([int(sf[0]), int(sf[1])])
        for pa, pb in merge_ranges(raw_chanting):
            for ua, ub in _subtract_ranges((pa, pb), covered):
                result.append((ua, ub, 3))
    return result


def auxiliary_layout(ranges):
    """Compact 03, retaining source intervals only as internal provenance."""
    output = 0
    counters = {1:0, 2:0, 3:0}
    rows = []
    for a,b,track in sorted(ranges):
        counters[track] += 1
        if track == 2:
            kind, label, prefix = 'audience', f'观众{counters[track]:03d}', 'audience'
        elif track == 3:
            kind, label, prefix = 'protected_audio', f'念咒{counters[track]:03d}', 'protected-audio'
        else:
            kind, label, prefix = 'insert', f'中插{counters[track]:03d}', 'scene-insert'
        rows.append({'event_id':f'{prefix}-{a}-{b}',
                     'asset_id':label,'kind':kind,'source_frames':[a,b],
                     'axis03_frames':[output,output+b-a],'track':track})
        output += b-a
    return rows


def auxiliary_spans(ranges):
    return [[*r['source_frames'],r['axis03_frames'][0],r['track']] for r in auxiliary_layout(ranges)]


def auxiliary_markers(ranges, catalog=()):
    result={}
    for row in auxiliary_layout(ranges):
        matched=[r for r in catalog if r.get('asset_id')==row['asset_id']
                 or r.get('asset_source_frames',r.get('source_frames'))==row['source_frames']
                 or r['event_id']==row['event_id']]
        original=matched[0] if matched else {}
        fields=('event_id','source_frames','asset_frames','timeline_range','timeline_ranges',
                'before','after','mode','protected_audio_kind','restore_mode','has_subtitle')
        note={k:original[k] for k in fields if k in original}
        uses=[use for entry in matched for use in entry.get('usages',[entry])]
        if uses:
            note['usages']=[{k:use[k] for k in fields if k in use} for use in uses]
            note['timeline_ranges']=sorted({tuple(pair) for use in uses
                for pair in (use.get('timeline_ranges') or [use.get('timeline_range') or use.get('axis02_frames')])
                if pair})
        note.update(asset_id=row['asset_id'],event_id=row['event_id'],axis03_frames=row['axis03_frames'])
        if row['kind']=='audience':note['usage']='backup'
        elif row['kind']=='protected_audio':note['usage']='replace-original-audio'
        result[row['axis03_frames'][0]]={'color':'Cyan' if row['kind']=='protected_audio' else 'Blue','name':row['asset_id'],
            'note':json.dumps(note,ensure_ascii=False),
            'duration':row['axis03_frames'][1]-row['axis03_frames'][0],
            'customData':'long-video-resolve:asset:'+row['event_id']}
    return result


def auxiliary_discard(timeline, spans):
    keep = {(a, b) for a, b, _, _ in spans}
    return ([item for kind in ("video", "audio") for _, item in all_items(timeline, kind)
             if (round(item.GetStart()), round(item.GetEnd())) not in keep] +
            [item for _, item in all_items(timeline, "subtitle")])


def apply(args, *, lock_held=False):
    m, scenes = load(args.course), load(args.scenes)
    from content_contract import resolve_content_route, validate_edit_contract
    route = resolve_content_route(m, required=False)
    if getattr(args, 'edit', None):
        validate_edit_contract(route, load(args.edit))
    cues = check_source(m)
    require(scenes["course_sha256"] == sha(args.course), "镜头计划版本不匹配")
    rate = Fraction(m["source"]["rate"])
    source, frames = m["source"]["path"], m["source"]["frames"]
    original = [[r["start"], r["end"], r["start"], 1]
                for r in scenes["shots"]]
    require(original and original[0][0] == 0 and original[-1][1] == frames
            and all(a < b for a, b, _, _ in original)
            and all(left[1] == right[0] for left, right in zip(original, original[1:])), "镜头覆盖不连续")
    stage = args.stage
    root = Path(m["root"])
    if stage == "03":
        require(args.edit, "三号需要同版粗剪计划")
        edit = load(args.edit)
        require(edit["course_sha256"] == sha(args.course) and edit["scenes_sha256"] == sha(args.scenes),
                "三号口译范围与课程或镜头版本不符")
        auxiliary = auxiliary_scene_ranges(
            scenes, edit,
            protected_actions=load_protected_chanting_actions(Path(args.edit).parent),
        )
        if not auxiliary:
            return {"status": "no-audience-or-inserts"}
    if stage in ("02", "anchors"):
        require(args.edit and args.caption, "02 需要 --edit 和 --caption")
        edit = load(args.edit)
        require(edit["course_sha256"] == sha(args.course) and edit["scenes_sha256"] == sha(args.scenes)
                and edit["srt_sha256"] == sha(args.caption), "粗剪计划或字幕版本不匹配")
        new_captions = parse(args.caption.read_bytes()).cues
    if stage == "anchors":
        require(args.anchors, "锚点写入需要 --anchors")
        anchor_plan = load(args.anchors)
        require(anchor_plan["edit_sha256"] == sha(args.edit), "锚点不属于这版粗剪")

    save_only = getattr(args, "save_only", False)
    with nullcontext() if lock_held else sdk_lock():
        records = course_run_directory(m)
        require_no_symlinks(records)
        if not save_only:
            records.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        manager = sdk_manager()
        require_writable(manager.GetCurrentProject())
        if stage in ("02", "anchors"):
            require(args.snapshot and args.revision_plan, "删口译/锚点写入须绑定最新现场快照及定点计划")
            from resolve_revision import preflight, assert_latest, collect, read_live
            revision_before, revision_plan = load(args.snapshot), load(args.revision_plan)
            gate = preflight(args.snapshot, args.revision_plan)
            require(gate["ready_for_live_edit"], "本轮定点计划未通过")
            if stage == "02":
                require(revision_plan.get("deleted_ranges") == edit["deleted"]
                        and edit.get("baseline_snapshot_sha256") == sha(args.snapshot), "实际删剪与现场定点计划不一致")
            else:
                require(revision_plan.get("operation") == "anchors" and revision_plan.get("deleted_ranges") == [],
                        "锚点计划不能夹带删剪")
            current_project = manager.GetCurrentProject()
            require(current_project and current_project.GetUniqueId() == revision_before["project_id"]
                    and current_project.GetName() == m["project"], "现场工程身份或清单名称变化")
            if save_only:
                save_current(manager, current_project)
            else:
                export_project(manager, current_project, root, records, m["content"] + "-before-revision")
            assert_latest(revision_before, revision_plan, read_live(revision_before["project_id"], revision_before["timeline_id"]))
        project, pool, folder = setup(manager, m)
        media = get_media(pool, folder, source)
        baseline = get_timeline(project, m["timelines"]["01"])
        title = m["timelines"]["02" if stage == "anchors" else stage]
        target = get_timeline(project, title)
        if stage in ("02", "anchors") and target:
            require(target.GetUniqueId() not in revision_plan.get("excluded_timeline_ids", []), "目标属于本轮排除的已完成分段")
        if stage != "01":
            require(baseline, "缺少一号时间线")
            if stage == "02":
                require(baseline.GetUniqueId() == revision_before["timeline_id"], "编译底稿不是本条01轴")
            verify_display(baseline, m)
            verify(baseline, original, source, cues, rate, duration=frames)
        if stage == "anchors":
            require(target, "缺少已完成删剪的二号时间线")
            require(target.GetUniqueId() == revision_before["timeline_id"], "锚点底稿不是当前02轴")
            verify(target, edit["retained"], source, new_captions, rate, duration=edit["frames"])
            current = markers(target)
            changes = {}
            for row in anchor_plan["anchors"]:
                frame = row["frame"]
                new = anchor_marker(row, edit["frames"])
                custom = new["customData"]
                require(frame not in changes and all(v["customData"] != custom for v in changes.values()),
                        "同一事件或帧出现多个新增锚点")
                match = [f for f, info in current.items() if info.get("customData") == custom]
                require(not match or match == [frame], "该事件已有不同位置的锚点")
                require(frame not in current or current[frame] == new, "同帧已有标记")
                changes[frame] = new
            declared = {r["frame"]: r["marker"] for r in revision_plan.get("anchors", [])}
            require(declared == changes, "实际锚点属性与预检定点计划不同")
            assert_latest(revision_before, revision_plan, collect(project, target))
            for frame, change in changes.items():
                if frame not in current:
                    add_marker(target, frame, change)
            require(markers(target) == {**current, **changes}, "锚点回读不符")
            from resolve_revision import validate
            post = collect(project,target)
            gate = validate(revision_before, post, revision_plan, live_before=revision_before, live_after=post)
            require(gate["mechanical_structure_pass"], "锚点写入后的定点保护未通过")
            save_current(manager, project)
            result = {"status": "anchors-verified", "timeline": target.GetUniqueId(),
                      "confirmed_anchors": sorted(changes), "snapshot": post}
            if save_only:
                return result
            publish(records / f"锚点定点回读-{time.time_ns()}.json", gate)
            export_project(manager, project, root, records, m["content"] + "-anchors")
            print(json.dumps({k: v for k, v in result.items() if k != "snapshot"}, ensure_ascii=False))
            return result
        expected_markers = {}
        if stage == "01":
            wanted, subtitles, duration, audio = original, cues, frames, True
        elif stage == "02":
            wanted, subtitles, duration, audio = edit["retained"], new_captions, edit["frames"], True
            for frame, row in markers(baseline).items():
                if any(a < frame+row["duration"] and frame < b for a, b in edit["deleted"]):
                    check_marker_delete(frame, row, revision_plan)
                    continue
                expected_markers[mapped(frame, edit["deleted"])] = row
        else:
            wanted = auxiliary_spans(auxiliary)
            subtitles, duration, audio = [], sum(b-a for a,b,_ in auxiliary), True
            catalog_path=records/'anchors.json'
            catalog=load(catalog_path).get('insert_catalog',[]) if catalog_path.is_file() else []
            expected_markers = auxiliary_markers(auxiliary,catalog)
        pending_media = None
        rewrite_before = getattr(args, "rewrite_before", None)
        if rewrite_before:
            require(stage == "02" and target and target.GetUniqueId() == rewrite_before["timeline_id"],
                    "只可补剪已登记的二号工作轴")
            live_target = collect(project,target)
            require(live_target["fingerprint"] == rewrite_before["fingerprint"] and
                    project.SetCurrentTimeline(target), "二号现场变化，暂停自动补剪")
        if target is None or rewrite_before:
            created = target is None
            staged_02 = created and stage == "02"
            pending_title = title + "（写入中）"
            require(not get_timeline(project, pending_title), "存在中断的工作轴，请核对后移走该工作轴再重跑")
            if stage == "02":
                assert_latest(revision_before, revision_plan, collect(project, baseline))
                dependencies = work_dependencies(pool, folder)
            if staged_02:
                require(pool.SetCurrentFolder(dependencies), "无法选择二号工作依赖箱")
            if created:
                target = pool.CreateEmptyTimeline(pending_title) if stage == "01" else baseline.DuplicateTimeline(pending_title)
                require(target and project.SetCurrentTimeline(target), "无法建立或激活目标时间线")
            if staged_02:
                pending_media = target.GetMediaPoolItem()
                require(pending_media, "无法定位二号工作轴的媒体池条目")
                pending_id = pending_media.GetUniqueId()
                in_dependencies = any(item.GetUniqueId() == pending_id for item in
                                      sdk_list(dependencies.GetClipList(), "media_clips"))
                require(in_dependencies or pool.MoveClips([pending_media], dependencies),
                        "无法隔离二号工作轴")
            if stage == "01":
                require(target.SetStartTimecode("00:00:00:00"), "无法设为零起帧")
                require(target.AddTrack("video"), "无法建立 V2")
                require(target.GetTrackCount("video") == 2, "预期恰好两轨")
                require(target.SetTrackName("video", 1, "原片基础画面")
                        and target.SetTrackName("video", 2, "观众"), "无法重命名视频轨")
                if target.GetTrackCount("audio") == 0:
                    require(target.AddTrack("audio", "stereo"), "无法建立立体声音轨")
            else:
                if created:
                    verify(target, original, source, cues, rate, duration=frames)
                for frame in markers(target):
                    require(target.DeleteMarkerAtFrame(frame), f"无法修改复制轴的标记：{frame}")
                # 03 still duplicates 01. Rebuild selected source references so boundaries
                # inside a scene are exact, retaining the same media and synchronous audio.
                discard = [i for kind in ("subtitle", "video", "audio") for _, i in all_items(target, kind)]
                if discard:
                    require(target.DeleteClips(discard, False), "无法清理副本片段")
            if stage=='03':
                require(target.SetTrackName('video',1,'中插') and target.SetTrackName('video',2,'观众'),'三号轨名写入失败')
                if any(track == 3 for _, _, track in auxiliary):
                    while int(target.GetTrackCount('video') or 0) < 3:
                        require(target.AddTrack('video'), '无法建立三号 V3 念咒保护轨')
                    require(target.SetTrackName('video', 3, '念咒保护'), '三号 V3 轨名写入失败')
            append(target, pool, media, wanted)
            if stage != "03":
                if stage == "01":
                    cap = get_media(pool,folder,m["srt"])
                else:
                    caption_path = versioned_caption(args.caption, records/"resolve-caption-cache",
                                                     edit["srt_sha256"])
                    require(pool.SetCurrentFolder(dependencies), "无法选择字幕依赖箱")
                    try:
                        cap = get_media(pool,dependencies,caption_path)
                    finally:
                        require(pool.SetCurrentFolder(folder), "无法恢复前期媒体箱")
                captions_in(target, pool, cap, subtitles, rate, duration)
                for frame, row in expected_markers.items():
                    add_marker(target, frame, row)
            else:
                for frame, row in expected_markers.items():
                    add_marker(target, frame, row)
            verify_display(target, m)
            if stage != "01":
                verify(baseline, original, source, cues, rate, duration=frames)
            if created and not staged_02:
                require(target.SetName(title), "无法切换为正式时间线名称")
        verify_display(target, m)
        from resolve_revision import collect
        post = collect(project,target)
        verify(target, wanted, source, subtitles, rate, audio, duration, snapshot=post)
        if stage == '03':
            require(markers(target) == expected_markers, '三号素材编号或区间标记不符')
        if stage == "02":
            actual_markers = markers(target)
            require(all(actual_markers.get(frame) == row for frame, row in expected_markers.items()),
                    "原人工标记的内容或映射回读不符")
        if stage == "02":
            from resolve_revision import fingerprint, validate
            gate = validate(revision_before, post, revision_plan,
                            live_before=collect(project, baseline), live_after=post)
            require(gate["mechanical_structure_pass"] and gate["safe_deletions_verified"],
                    "写入后源帧/字幕/角色证据与定点保护未通过：" + json.dumps(gate["errors"], ensure_ascii=False))
            if pending_media is not None:
                require(pool.MoveClips([pending_media], folder), "无法归位通过结构回读的二号")
                require(target.SetName(title) and target.GetName() == title, "无法切换为正式时间线名称")
                post = {**post, "name": title}
                post["fingerprint"] = fingerprint(post)
            if not save_only:
                if pending_media is not None:
                    gate = validate(revision_before, post, revision_plan,
                                    live_before=collect(project, baseline), live_after=collect(project, target))
                publish(records / f"删口译定点回读-{time.time_ns()}.json", gate)
        if save_only:
            from resolve_revision import collect
            save_current(manager, project)
            return {"status": "structural-pass", "snapshot": post}
        drp = export_project(manager, project, root, records, m["content"] + stage)
        receipt = {"timeline": title, "id": target.GetUniqueId(),
                   "project_id": project.GetUniqueId(),
                   "source_timeline_id": None if stage == "01" else baseline.GetUniqueId(),
                   "status": "pending-review" if stage == "02" and edit["pending"] else "structural-pass",
                   "frames": target.GetEndFrame() - target.GetStartFrame(), "source_frames": frames,
                   "drp": str(drp), "wall_seconds": round(time.monotonic() - started, 2)}
        rec = records / f"{m['content']}_{stage}-{time.time_ns()}.json"
        publish(rec, receipt)
        print(rec)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("01", "02", "03", "anchors"))
    for key in ("course", "scenes", "edit", "caption", "anchors", "snapshot", "revision-plan"):
        parser.add_argument("--" + key, type=Path, required=key in ("course", "scenes"))
    result = apply(parser.parse_args())
    if result and result["status"] == "no-audience-or-inserts":
        print(json.dumps(result))


if __name__ == "__main__":
    main()
