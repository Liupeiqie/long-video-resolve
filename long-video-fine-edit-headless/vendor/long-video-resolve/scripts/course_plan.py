#!/usr/bin/env python3
"""Prepare a course manifest and turn verified source evidence into a frame edit plan."""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from dataclasses import replace
from datetime import date
import errno
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import scene_detection as scene
from frame_rates import require_supported_cfr, resolve_timeline_rate_setting
from subtitles import parse, serialize


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    with Path(path).open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


HARDLINK_UNSUPPORTED_ERRNOS = frozenset({
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.EXDEV,
    errno.EPERM,
    errno.EACCES,
    errno.EINVAL,
    errno.ENOSYS,
})
HARDLINK_UNSUPPORTED_WINERRORS = frozenset({1, 17, 50})


def is_hidden_metadata_file(path) -> bool:
    """Return True for macOS AppleDouble (._*) or Finder (.DS_Store) sidecar files on exFAT/FAT32."""
    name = Path(path).name
    return name.startswith("._") or name == ".DS_Store"


def iter_json_files(directory, pattern="*.json", *, recursive=False):
    """Sorted iterator of JSON files skipping macOS AppleDouble (._*) metadata files."""
    base = Path(directory)
    if not base.is_dir():
        return []
    it = base.rglob(pattern) if recursive else base.glob(pattern)
    return sorted(p for p in it if p.is_file() and not is_hidden_metadata_file(p))


def safe_replace(src, dst):
    """Atomically replace dst with src, falling back to same-dir copy + replace on cross-volume EXDEV."""
    src = Path(src)
    dst = Path(dst)
    try:
        os.replace(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_copy = None
    try:
        with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".replace-", delete=False) as handle:
            tmp_copy = Path(handle.name)
        shutil.copyfile(src, tmp_copy)
        os.replace(tmp_copy, dst)
        tmp_copy = None
        src.unlink(missing_ok=True)
    finally:
        if tmp_copy is not None:
            tmp_copy.unlink(missing_ok=True)


def safe_link_or_copy(src, dst, *, move=False):
    """Hardlink src -> dst without overwriting; fall back cleanly on exFAT/FAT32/network volumes."""
    src = Path(src)
    dst = Path(dst)
    try:
        os.link(src, dst)
        if move:
            src.unlink(missing_ok=True)
        return
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno not in HARDLINK_UNSUPPORTED_ERRNOS and getattr(exc, "winerror", None) not in HARDLINK_UNSUPPORTED_WINERRORS:
            raise
    # Atomically reserve destination so concurrent writers never overwrite existing files.
    fd = os.open(str(dst), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    os.close(fd)
    replaced = False
    tmp_copy = None
    try:
        if move:
            try:
                os.replace(src, dst)
                replaced = True
                return
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
        with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".stage-", delete=False) as handle:
            tmp_copy = Path(handle.name)
        shutil.copyfile(src, tmp_copy)
        os.replace(tmp_copy, dst)
        replaced = True
        tmp_copy = None
        if move:
            src.unlink(missing_ok=True)
    finally:
        if tmp_copy is not None:
            tmp_copy.unlink(missing_ok=True)
        if not replaced:
            dst.unlink(missing_ok=True)


def publish(path, data):
    path = Path(path)
    if not isinstance(data, bytes):
        data = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    if path.exists():
        require(path.read_bytes() == data, f"输出已存在但版本不同：{path}")
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(data)
    try:
        try:
            safe_link_or_copy(tmp, path, move=True)
        except FileExistsError:
            require(path.read_bytes() == data, f"并发输出版本不同：{path}")
    finally:
        tmp.unlink(missing_ok=True)


def safe(text):
    require(text and text == text.strip() and not re.search(r'[<>:"/\\|?*\x00-\x1f]', text),
            f"名称为空或含路径禁用字符：{text!r}")
    return text


def language_label(language):
    """Canonical filename label; API language codes remain separate."""
    aliases = {'mn':'蒙语', '蒙古语':'蒙语', 'Mongolian':'蒙语', 'zh':'中文',
               'fr':'法语', 'id':'印尼语', 'de':'德语', 'it':'意大利语',
               'he':'希伯来语', 'my':'缅甸语', 'ta':'泰米尔语', 'uk':'乌克兰语',
               'tr':'土耳其语', 'mg':'马尔加什语'}
    return safe(aliases.get(language, language))


def delivery_name(manifest, *, ordinal=None, language=None, asset=None, extension=''):
    """One naming policy for export plans, return parking and auxiliary media."""
    stem = safe(manifest['course']) + safe(manifest['content'])
    if ordinal is not None:
        require(type(ordinal) is int and ordinal > 0, '视频段号须为正整数')
        stem += f'-{ordinal:02d}'
    if asset:
        require(ordinal is None and re.fullmatch(r'(中插|观众|念咒)\d{3,}', asset), '素材编号无效')
        stem += '-' + asset
        require(language in (None, '原声'), '共用素材不得绑定目标语种')
        language = '原声'
    if language:
        stem += '_' + language_label(language)
    require(extension in ('', '.mov', '.mp4', '.srt'), '交付文件扩展名无效')
    return safe(stem) + extension


def source_captions(manifest):
    srt = manifest["srt"]
    require(sha(srt) == manifest["srt_sha256"], "原中文字幕已变化")
    return parse(Path(srt).read_bytes()).cues


def check_source(manifest):
    source = manifest["source"]
    require(scene.same_identity(scene.identity(Path(source["path"])), source["identity"]), "源视频已变化")
    return source_captions(manifest)


def frame_cues(cues, rate, duration):
    rows = [(round(Fraction(c.start, 1000) * rate), round(Fraction(c.end, 1000) * rate), c)
            for c in cues]
    require(all(0 <= a < b <= duration for a, b, _ in rows), "SRT 的帧边界超出原片或字幕短于一帧")
    return rows


def course_location(args):
    day = date.fromisoformat(args.date)
    require(args.date == day.isoformat(), "日期使用 YYYY-MM-DD")
    require(args.date_reference.strip(), "需要日期来源，例如工作簿、工作表和行号")
    course = f"{safe(args.place)} {safe(args.institution)}【{safe(args.title)}】"
    language = safe(args.language)
    kind = safe(args.content)
    require(not re.search(r'\d$', kind), "内容类型与分段编号请分开填写")
    if args.part is not None:
        require(args.part >= 1, "分段编号从 1 开始")
        kind += str(args.part)
    project = f"{day:%Y.%m.%d.} {course}-{language}"
    return args.root.resolve() / project, kind, project, course


PROJECT_DIRECTORIES = ("xx资料", "xx视频素材", "xx音频素材", "xx模版文件", "xx经堂场景", "临时")


def course_project_path(manifest, *parts):
    """A sanctioned writable course path. Original media inputs may reside elsewhere."""
    configured = Path(manifest["root"])
    require(configured.is_absolute() and not configured.is_symlink(), "项目根须为实际绝对路径")
    path = configured.resolve()
    for part in parts:
        require(isinstance(part, str) and part not in (".", ".."), "项目路径必须使用独立目录名")
        path = path / safe(part)
        require(not path.is_symlink(), f"拒绝项目目录中的符号链接：{path}")
    return path


def course_temporary_path(manifest, *parts):
    return course_project_path(manifest, "临时", *parts)


def course_run_directory(manifest):
    return course_temporary_path(manifest, manifest["content"], "rough-cut")


def require_course_run_directory(manifest, run):
    expected = course_run_directory(manifest)
    require(Path(run).resolve() == expected, f"粗剪过程文件必须写入课程运行目录：{expected}")
    return expected


def require_no_symlinks(directory):
    directory = Path(directory)
    require(not directory.is_symlink(), f"拒绝写入符号链接：{directory}")
    for parent, dirs, files in os.walk(directory):
        for name in dirs + files:
            path = Path(parent) / name
            require(not path.is_symlink(), f"过程文件不得使用符号链接：{path}")


def to_course_relpath(path, course_dir) -> str:
    """Return POSIX relative path when path is inside course_dir, else resolved string."""
    p = Path(path).expanduser().resolve()
    base = Path(course_dir).expanduser().resolve()
    try:
        return p.relative_to(base).as_posix()
    except ValueError:
        return str(p)


def resolve_course_path(raw_path, course_dir) -> Path:
    """Resolve an absolute or course-relative path deterministically against course_dir."""
    p = Path(raw_path)
    if p.is_absolute():
        return p
    return (Path(course_dir).expanduser().resolve() / p).resolve()


def _ffprobe_bin():
    try:
        from ffmpeg_env import ffprobe_bin
        return ffprobe_bin()
    except ImportError:
        return (os.environ.get("LV_FFPROBE_BIN") or "").strip() or "ffprobe"


def initialize(args, *, report=True):
    root, kind, project, course = course_location(args)
    video, srt = (p.resolve(strict=True) for p in (args.video, args.srt))
    source = scene.probe(video)
    rate = require_supported_cfr(source["rate"])
    probe = subprocess.run([_ffprobe_bin(), "-v", "error", "-show_streams", "-of", "json", str(video)],
                           capture_output=True, check=True, timeout=30)
    streams = json.loads(probe.stdout)["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    a = [s for s in streams if s["codec_type"] == "audio"]
    require(len(a) == 1 and a[0]["channels"] == 2 and a[0].get("channel_layout", "stereo") == "stereo",
            "当前自动方案需要单路立体声源。多音轨项目须先确定源声道映射")
    frame_cues(parse(srt.read_bytes()).cues, rate, source["frames"])
    require(not root.is_symlink(), "拒绝使用符号链接作为新课程根")
    root.mkdir(parents=True, exist_ok=True)
    location = {"root": str(root)}
    legacy = course_project_path(location, "资料")
    for sub in PROJECT_DIRECTORIES:
        if sub == "xx资料" and legacy.is_dir() and not (root / sub).exists():
            continue
        course_project_path(location, sub).mkdir(exist_ok=True)
    course_temporary_path(location, "字幕").mkdir(exist_ok=True)
    binding = course_project_path(location, f"{kind}.course.json")
    names = {"01": f"【场景编辑检测·{kind}】{course}",
             "02": f"【粗剪·{kind}】{course}_{args.language}",
             "03": f"【观众及中插·{kind}】{course}"}
    manifest = {"schema": 1, "project": project, "course": course, "date": args.date,
                "date_reference": args.date_reference, "content": kind, "language": args.language,
                "root": str(root), "source": source, "source_video_sha256": sha(video),
                "srt": str(srt), "srt_sha256": sha(srt),
                "relative_paths": {"course_file": f"{kind}.course.json", "run_dir": f"临时/{kind}/rough-cut"},
                "resolution": [v["width"], v["height"]], "timelines": names}
    languages=getattr(args,'source_languages',None) or {role:getattr(args,role+'_language',None)
                                                      for role in ('lecturer','interpreter','subtitle')}
    if any(languages.values()):manifest['source_languages']={k:v for k,v in languages.items() if v}
    if getattr(args, 'video_category', None):
        manifest['video_category'] = str(args.video_category).strip()
    if getattr(args, 'video_subprofile', None):
        manifest['video_subprofile'] = str(args.video_subprofile).strip()
    from content_contract import resolve_content_route
    route = resolve_content_route(manifest, interpretation=getattr(args, 'interpretation', None))
    manifest.update({k: route[k] for k in ('video_category', 'video_subprofile', 'interpretation')}, content_route=route)
    if binding.is_file():
        previous = load(binding)
        prior_route = resolve_content_route(previous)
        require(prior_route == route, 'Existing course content_route is already locked; reclassification requires new timed evidence')
    publish(binding, manifest)
    if report:
        print(binding)
    return binding


def scene_plan(args):
    manifest = load(args.course)
    check_source(manifest)
    source, cuts = scene.resolve(args.scan, args.review)
    require(source == manifest["source"], "扫描结果与课程原片不同")
    classes = load(args.classes)
    require(classes["scan_sha256"] == sha(args.scan), "画面分类引用了其他版本的扫描结果")
    points = [0, *cuts, source["frames"]]
    rows = classes["shots"]
    require([(r["start"], r["end"]) for r in rows] == list(zip(points, points[1:])),
            "画面分类必须逐一覆盖已核定镜头")
    for r in rows:
        require(r["class"] in {"audience", "insert", "lecturer", "other"} and r["evidence"].strip(),
                "镜头缺分类证据")
    from content_contract import scene_source_binding
    plan = {"scene_source_binding": scene_source_binding(manifest), "course_sha256": sha(args.course), "scan_sha256": sha(args.scan), "shots": rows}
    if classes.get("interpretation_hints"):
        plan["interpretation_hints"] = classes["interpretation_hints"]
    publish(args.output, plan)


def overlaps(a, b, c, d):
    return a < d and c < b


def merge_ranges(spans):
    merged = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])
    return merged


class DeletedFrameMap:
    """Precomputed O(log D) prefix-sum mapper for merged, sorted deleted intervals."""

    __slots__ = ('starts', 'ends', 'prefix')

    def __init__(self, deleted):
        if not deleted:
            self.starts: tuple[int, ...] = ()
            self.ends: tuple[int, ...] = ()
            self.prefix: tuple[int, ...] = (0,)
            return
        # Accept already merged/sorted intervals or normalize safely if unsorted/overlapping.
        is_sorted_disjoint = True
        prev_b = -10**18
        for a, b in deleted:
            if a > b or a < prev_b:
                is_sorted_disjoint = False
                break
            prev_b = b
        norm = deleted if is_sorted_disjoint else merge_ranges(deleted)
        starts = []
        ends = []
        prefix = [0]
        for a, b in norm:
            starts.append(a)
            ends.append(b)
            prefix.append(prefix[-1] + (b - a))
        self.starts = tuple(starts)
        self.ends = tuple(ends)
        self.prefix = tuple(prefix)

    def map(self, frame: int) -> int:
        if not self.starts:
            return frame
        idx = bisect_right(self.starts, frame)
        if idx == 0:
            return frame
        removed = self.prefix[idx - 1]
        a = self.starts[idx - 1]
        b = self.ends[idx - 1]
        if frame < b:
            removed += frame - a
        else:
            removed += b - a
        return frame - removed

    def overlaps_any(self, s: int, e: int) -> bool:
        if not self.starts or s >= e:
            return False
        idx = bisect_right(self.ends, s)
        return idx < len(self.starts) and self.starts[idx] < e

    def covers_span(self, s: int, e: int) -> bool:
        if not self.starts or s >= e:
            return False
        idx = bisect_right(self.starts, s) - 1
        return idx >= 0 and self.ends[idx] >= e


def mapped(frame, deleted):
    if not deleted:
        return frame
    if isinstance(deleted, DeletedFrameMap):
        return deleted.map(frame)
    # Fast linear for tiny lists, bisect-ready via DeletedFrameMap for larger lists
    if len(deleted) <= 16:
        return frame - sum(max(0, min(b, frame) - a) for a, b in deleted)
    return DeletedFrameMap(deleted).map(frame)


def safe_delete(turn):
    e = turn.get("evidence", {})
    return (turn["speaker"] == "interpreter" and turn["purpose"] == "repeat_interpretation"
            and turn.get("overlap") is False and turn.get("protected") is False
            and all(isinstance(e.get(k), str) and e[k].strip()
                    for k in ("subtitle", "audio", "role_match", "picture", "repeats"))
            and turn.get("role_confirmed") is True
            and turn.get("actual_speakers") == ["interpreter"])


def verified_caption_overhang(turn, bundle, captions):
    """A prior cue can cover the next speaker without belonging to that speaker."""
    ref = turn.get("caption_overhang_ref")
    if not ref:
        return set()
    from speech_junctions import artifact
    proof = artifact(bundle, ref, "subtitle_audio_alignment")
    start, end = turn["start"], turn["end"]
    require(safe_delete(turn) and proof.get("confirmed") is True and proof.get("evidence_ref")
            and proof.get("subtitle_audio_matched") is True
            and proof.get("delete_range") == [start,end]
            and proof.get("preserve_source_subtitle_text") is True
            and len(proof.get("reviewed_range",[])) == 2
            and proof["reviewed_range"][0] < start < end <= proof["reviewed_range"][1],
            "字幕拖长覆盖口译须有已核实的原声与文字归属")
    matched = []
    for row in proof["cues"]:
        matches = [cue for cue in captions if cue.get("id") == row["cue_id"]]
        require(len(matches) == 1, "拖长字幕 ID 不唯一或不存在")
        cue = matches[0]
        a,b = cue["start"],cue["end"]
        release = row.get("measured_caption_speech_end_frame")
        require(row.get("baseline_range") == [a,b] and a < start < b <= end
                and type(release) is int and a <= release <= start
                and row.get("text_belongs_to_preceding_retained_speech") is True,
                "只有核实归属上句、且删区仅覆盖尾部的字幕可缩时保留")
        matched.append(str(cue["id"]))
    require(matched and len(matched)==len(set(matched)), "字幕拖长证据为空或重复")
    return set(matched)


def verified_caption_head_overhang(turn, bundle, captions, rate=50):
    """Symmetric silent-head trim (W2): a following cue can start in dead silence before actual speech onset."""
    ref = turn.get("caption_head_overhang_ref")
    if not ref:
        return set()
    from speech_junctions import artifact
    from evidence_integrity import validate_obs_claim
    proof = artifact(bundle, ref, "subtitle_audio_alignment")
    start, end = turn["start"], turn["end"]
    max_trim = 2 * Fraction(rate)
    require(safe_delete(turn) and proof.get("confirmed") is True and proof.get("evidence_ref")
            and proof.get("subtitle_audio_matched") is True
            and proof.get("delete_range") == [start, end]
            and proof.get("preserve_source_subtitle_text") is True
            and len(proof.get("reviewed_range", [])) == 2
            and proof["reviewed_range"][0] < start < end <= proof["reviewed_range"][1],
            "字幕无声头部裁剪须有已核实的原声与文字归属")
    # W2 anti-blind-sign requirement: onset frame MUST bind concrete observation claim(s), never pure DSP!
    claims = []
    if isinstance(proof.get("obs_claim"), dict):
        claims.append(proof["obs_claim"])
    if isinstance(proof.get("obs_claims"), list):
        claims.extend(proof["obs_claims"])
    require(bool(claims), "字幕无声头部裁剪缺少具体局部观测绑定 obs_claim（禁止纯 DSP 盲签）")
    for cl in claims:
        validate_obs_claim(cl, context="verified_caption_head_overhang")
    matched = []
    for row in proof.get("cues") or []:
        matches = [cue for cue in captions if cue.get("id") == row["cue_id"]]
        require(len(matches) == 1, "头部裁剪字幕 ID 不唯一或不存在")
        cue = matches[0]
        a, b = cue["start"], cue["end"]
        onset = row.get("measured_caption_speech_start_frame")
        require(row.get("baseline_range") == [a, b]
                and start <= a < end < b
                and 0 < end - a <= max_trim
                and type(onset) is int and end <= onset < b
                and row.get("text_belongs_to_following_retained_speech") is True,
                "只有核实归属下句、且删区仅覆盖<=2秒无声头部的字幕可缩时保留")
        matched.append(str(cue["id"]))
    require(matched and len(matched) == len(set(matched)), "字幕无声头部裁剪证据为空或重复")
    return set(matched)


def packaged_intro(turn):
    return (turn.get('start') == 0 and turn.get('purpose') == 'packaged_intro'
            and turn.get('main_course_speech') is False and turn.get('packaging_confirmed') is True
            and turn.get('packaged_excerpt_or_music') is True and turn.get('protected') is False
            and not any(turn.get(k) for k in ('interaction','overlap','conflict'))
            and all(turn.get('evidence', {}).get(k) for k in ('audio','picture','semantic')))


def nonsemantic_trim(turn):
    return (turn.get('purpose') in ('empty_intro', 'chapter_card', 'nonsemantic_filler')
            and turn.get('user_authorized_trim') is True and turn.get('role_confirmed') is True
            and turn.get('actual_speakers') == ['none'] and turn.get('meaningful') is not True
            and all(turn.get(k) is False for k in ('protected','interaction','overlap','conflict'))
            and all(turn.get('evidence', {}).get(k) for k in ('audio','picture','semantic')))


def verified_source_fade(turn, bundle):
    if turn.get('purpose') != 'source_fade' or turn.get('action') != 'delete':
        return False
    from speech_junctions import artifact
    proof = artifact(bundle, turn.get('source_fade_ref'), 'source_fade_review')
    a, b = turn['start'], turn['end']
    scope = proof.get('reviewed_range', [])
    bright = proof.get('first_stable_bright_frame')
    audio_cut = (proof.get('audio_preserving_cut') is True
                 and proof.get('retained_audio_frame') == b
                 and isinstance(bright, int) and b < bright
                 and proof.get('clipped_audio_frames') == 0
                 and proof.get('crosses_first_subtitle') is False
                 and proof.get('crosses_first_required_audio') is False
                 and proof.get('boundary_verified') is True)
    require(turn.get('role_confirmed') is True and
            all(turn.get(k) is False for k in ('protected','interaction','overlap','conflict')) and
            proof.get('confirmed') is True and proof.get('evidence_ref') and
            proof.get('source_fade_range') == [a,b] and (bright == b or audio_cut) and
            proof.get('stable_picture_verified') is True and proof.get('frame_accurate') is True and
            len(scope) == 2 and 0 <= scope[0] <= a < b < scope[1], 'source_fade_boundaries_unverified')
    return True


def verified_insert_extraction(turn, bundle, subtitles):
    if turn.get("purpose") != "extract_insert" or turn.get("action") != "delete":
        return None
    from speech_junctions import artifact
    proof = artifact(bundle, turn.get("insert_ref"), "independent_insert_review")
    a, b = turn["start"], turn["end"]
    require(not any(overlaps(a, b, l, r) for l, r in subtitles)
            and turn["role_confirmed"] is True and turn["actual_speakers"] in (["none"], ["other"])
            and all(turn.get(k) is False for k in ("protected", "interaction", "overlap", "conflict"))
            and proof.get("confirmed") is True and proof.get("evidence_ref")
            and proof.get("source_frames") == [a, b]
            and proof.get("no_live_speech_or_interaction") is True and proof.get("restore_original_av") is True,
            "独立中插须有同版原声画证据，不能抽出现场发言、互动或相交字幕")
    return {"event_id": safe(turn["insert_id"]), "source_frames": [a, b],
            "evidence_ref": turn["insert_ref"], "evidence": proof["evidence_ref"]}


def caption_frame_map(cues, deleted, fades, output_frames):
    """Map original cue frames; redistribute only groups displaced by a proven fade."""
    del_map = deleted if isinstance(deleted, DeletedFrameMap) else DeletedFrameMap(deleted)
    output = []
    for index, (a,b) in enumerate(cues):
        touched = [(x,y) for x,y in fades if overlaps(a,b,x,y)] if fades else []
        start, end = del_map.map(a), del_map.map(b)
        if touched:
            start = del_map.map(touched[-1][1])
            end = min(output_frames, end if end > start else start+b-a)
        if touched or start < end:
            require(start < end, 'No room to preserve the captions displaced by this fade')
            output.append([index, start, end, bool(touched)])
    i = 0
    while i < len(output):
        _, start, end, fade = output[i]
        j = i+1
        while j < len(output) and output[j][1] < end:
            end = max(end, output[j][2])
            fade = fade or output[j][3]
            j += 1
        if j > i+1:
            n = j-i
            require(fade and end-start >= n, 'Overlapping caption retiming without a valid fade window')
            for k in range(n):
                output[i+k][1:3] = [start+(end-start)*k//n, start+(end-start)*(k+1)//n]
        i = j
    return [(index, start, end) for index, start, end, _ in output]


def captions_outside_no_dub(mapping, gaps):
    for left,right in (row['timeline_frames'] for row in gaps):
        adjusted = []
        for i,a,b in mapping:
            if overlaps(a,b,left,right):
                if a < left and b <= right:
                    b = left
                elif left <= a and right < b:
                    a = right
                else:
                    require(False, '字幕跨过已确认的不配音区间，须先按实际发声分开')
            adjusted.append((i,a,b))
        mapping = adjusted
    return mapping


def mapped_caption(cue, start_frame, end_frame, rate):
    # Convert mapped frame endpoints once: avoids negative SRT after an intro cut.
    a=round(Fraction(start_frame,rate)*1000);b=round(Fraction(end_frame,rate)*1000)
    require(0 <= a < b, 'Mapped caption has negative/empty timing')
    return replace(cue, id=str(cue.id).strip(), start=a, end=b)


def verified_caption_padding(turn, bundle, caption_rows, rate=50):
    if turn.get('purpose') != 'subtitle_silent_tail':
        return False
    from speech_junctions import artifact
    a,b=turn['start'],turn['end']
    require(turn.get('actual_speakers')==['lecturer'] and turn.get('meaningful') is False
            and all(turn.get(k) is False for k in ('protected','overlap','conflict','interaction'))
            and 0 < b-a <= 2*Fraction(rate), 'subtitle_padding_scope_invalid')
    hit=[c for c in caption_rows if overlaps(a,b,c['start'],c['end'])]
    require(len(hit)==1 and hit[0]['start']<a and hit[0]['end']==b,
            'subtitle_padding_must_only_shorten_one_cue_tail')
    raw=artifact(bundle,turn.get('evidence',{}).get('audio'),'raw_audio_analysis')
    require(raw.get('confirmed') is True and raw.get('evidence_ref')
            and raw.get('caption_tail_trim')==[a,b]
            and type(raw.get('measured_audio_end_frame')) is int
            and raw['measured_audio_end_frame']>=0
            and raw['measured_audio_end_frame']<=a
            and raw.get('preserve_source_subtitle_text') is True,
            'subtitle_padding_audio_not_verified')
    return True


def make_edit(manifest, shots, decisions, cues, *, _prevalidated_cache=None):
    from content_contract import resolve_content_route, validate_edit_contract
    route = resolve_content_route(manifest, required=False)
    validate_edit_contract(route, decisions)
    duration = manifest["source"]["frames"]
    rate = Fraction(manifest["source"]["rate"])
    cue_rows = frame_cues(cues, rate, duration)
    rows = decisions["turns"]
    require(rows and rows[0]["start"] == 0 and rows[-1]["end"] == duration
            and all(type(r[k]) is int for r in rows for k in ("start", "end"))
            and all(r["start"] < r["end"] for r in rows)
            and all(x["end"] == y["start"] for x, y in zip(rows, rows[1:])),
            "发声/静默区间必须按原帧连续覆盖完整原片")
    from speech_junctions import TAIL, check as check_junctions, no_dub_gaps, verified_exchange
    from short_shots import allowed_trim
    from interpretation_review import verified_gap_cleanup
    removed, pending, retained, fades, inserts = [], [], [], [], []
    trimmed_cues, caption_overhangs, caption_head_overhangs = set(), set(), set()
    caption_index = [dict(start=a,end=b,id=str(c.id)) for a,b,c in cue_rows]
    cue_spans = [(s, e) for s, e, _ in cue_rows]
    # Sorted cue index for O(log C) overlap queries (cues from SRT are non-decreasing by start).
    cues_sorted = all(cue_spans[i][0] <= cue_spans[i + 1][0] for i in range(len(cue_spans) - 1))
    cue_starts = [s for s, _ in cue_spans] if cues_sorted else None
    cue_max_end = []
    if cues_sorted:
        running_max = -1
        for _, e in cue_spans:
            if e > running_max:
                running_max = e
            cue_max_end.append(running_max)
    insert_shot_ranges = None
    insert_ids_seen = set()

    def _hit_cues(a: int, b: int):
        if not cue_rows:
            return []
        if not cues_sorted:
            return [c for s, e, c in cue_rows if overlaps(a, b, s, e)]
        hi_i = bisect_left(cue_starts, b)
        lo_i = bisect_right(cue_max_end, a, 0, hi_i)
        return [cue_rows[i][2] for i in range(lo_i, hi_i) if cue_spans[i][1] > a]

    preval = _prevalidated_cache if isinstance(_prevalidated_cache, dict) else None
    for r in rows:
        a, b = r["start"], r["end"]
        action = r["action"]
        if preval is not None and id(r) in preval:
            entry = preval[id(r)]
            if entry["action"] == "review":
                pending.append([a, b])
                continue
            if entry["action"] == "delete":
                if entry["fade"]:
                    fades.append([a, b])
                if entry["trimmed"]:
                    trimmed_cues.update(entry["trimmed"])
                if entry["overhang"]:
                    caption_overhangs.update(entry["overhang"])
                if entry["head_overhang"]:
                    caption_head_overhangs.update(entry["head_overhang"])
                if entry["insert"] is not None:
                    require(entry["insert"]["event_id"] not in insert_ids_seen, "中插事件 ID 重复")
                    insert_ids_seen.add(entry["insert"]["event_id"])
                    inserts.append(entry["insert"])
                removed.append([a, b])
            continue
        hit = _hit_cues(a, b)
        require(action in ("keep", "delete", "review"), "未知取舍")
        require(r.get("speaker") in ("lecturer", "interpreter", "host", "audience", "multiple", "other", "none", "unknown"),
                "区间缺少实际发声角色")
        require(r.get("reason", "").strip(), "每个区间须记录决策依据")
        require(all(isinstance(r.get(k), list) and r[k] for k in
                    ("actual_speakers", "picture_subjects", "voice_tracks", "lip_sync_subjects")),
                "须分别登记实际发声者、入镜人物、配音声音轨和对嘴人物")
        require(r["speaker"] in r["actual_speakers"] or r["speaker"] in ("multiple", "none", "unknown"),
                "旧speaker字段与实际发声角色不一致")
        require(not r.get("conflict") or action == "review", "证据冲突须review，禁止自动删除")
        if action == "keep":
            require(r.get("speaker") != "unknown" and r.get("purpose") != "repeat_interpretation",
                    "未知角色或保留的重复口译须列待复核")
            if preval is not None:
                preval[id(r)] = {"action": "keep"}
        if action == "review":
            pending.append([a, b])
            if preval is not None:
                preval[id(r)] = {"action": "review"}
            continue
        if action == "delete":
            intro = (a == 0 and not hit and r.get("speaker") == "none"
                     and r.get("purpose") == "empty_intro" and r.get("protected") is False
                     and r.get("evidence", {}).get("audio") and r["evidence"].get("picture"))
            tail = (r.get("purpose") == TAIL and r.get("actual_speakers") in (["lecturer"],["none"]) and not hit)
            packaging = packaged_intro(r)
            if packaging:
                from edit_finish import intro_boundary
                intro_boundary(r,decisions)
            padding=verified_caption_padding(r,decisions,caption_index,rate)
            exchange = verified_exchange(r, decisions)
            fade = verified_source_fade(r, decisions)
            overhang = verified_caption_overhang(r,decisions,caption_index)
            head_overhang = verified_caption_head_overhang(r,decisions,caption_index,rate)
            require(not (overhang & head_overhang), "同一条字幕不能同时申报尾部拖长和头部无声裁剪")
            overhang_all = overhang | head_overhang
            turn_trimmed = set(overhang_all)
            trimmed_cues.update(overhang_all)
            caption_overhangs.update(overhang)
            caption_head_overhangs.update(head_overhang)
            if fade:
                fades.append([a,b])
            if padding or exchange or fade:
                hit_ids = {str(c.id) for c in hit}
                trimmed_cues.update(hit_ids)
                turn_trimmed.update(hit_ids)
            trim = (allowed_trim(r, decisions, cue_spans) or
                    verified_gap_cleanup(r, decisions, cue_spans) or
                    nonsemantic_trim(r) and (not hit or r["purpose"] == "chapter_card" and
                                            r.get("packaging_caption_only") is True))
            insert = verified_insert_extraction(r, decisions, cue_spans)
            if insert:
                if insert_shot_ranges is None:
                    insert_shot_ranges = merge_ranges([[s["start"], s["end"]] for s in shots if s["class"] == "insert"])
                require(any(x <= a < b <= y for x,y in insert_shot_ranges),
                    "抽出范围必须完整来自一号轴已核定的中插镜头")
                require(insert["event_id"] not in insert_ids_seen, "中插事件 ID 重复")
                insert_ids_seen.add(insert["event_id"])
                inserts.append(insert)
            require(intro or packaging or safe_delete(r) or tail or padding or exchange or trim or fade or insert,
                    f"删区 [{a},{b}) 缺少可删理由或相应证据")
            covered = r.get("interpreter_cue_ids", [])
            interpreter_ids = {str(x).strip() for x in covered} if isinstance(covered,list) else set()
            require((isinstance(covered, list) and not (interpreter_ids & overhang_all)
                     and (interpreter_ids | overhang_all) == {str(c.id).strip() for c in hit})
                    or packaging or trim or padding or exchange or fade,
                    f"删区 [{a},{b}) 存在未标明仅属口译的字幕")
            removed.append([a, b])
            if preval is not None:
                preval[id(r)] = {
                    "action": "delete",
                    "fade": bool(fade),
                    "trimmed": turn_trimmed,
                    "overhang": overhang,
                    "head_overhang": head_overhang,
                    "insert": insert,
                }
    deleted = merge_ranges(removed)
    del_map = DeletedFrameMap(deleted)
    junctions = check_junctions(cue_spans, rows, deleted, {**decisions,"source_frame_rate":str(rate)})
    for s, e, cue in cue_rows:
        if del_map.overlaps_any(s, e):
            cid_s = str(cue.id)
            if cid_s in trimmed_cues and not any(overlaps(s, e, a, b) for a,b in fades):
                require(del_map.map(s) < del_map.map(e), f"缩时会删空字幕 {cue.id}，先核查其真实文字归属")
            require(del_map.covers_span(s, e) or cid_s in trimmed_cues,
                    f"删区横跨字幕 {cue.id}，先核对并拆分句内角色，再提交")
    del_idx = 0
    n_del = len(deleted)
    for r in shots:
        start, end = r["start"], r["end"]
        cursor = start
        while del_idx < n_del and deleted[del_idx][1] <= start:
            del_idx += 1
        j = del_idx
        while j < n_del and deleted[j][0] < end:
            a, b = deleted[j]
            if cursor < a:
                retained.append([cursor, a, del_map.map(cursor), 1])
            cursor = max(cursor, b)
            j += 1
        if cursor < end:
            retained.append([cursor, end, del_map.map(cursor), 1])
    expected = duration - sum(b - a for a, b in deleted)
    require(expected > 0 and sum(b - a for a, b, _, _ in retained) == expected, "保留帧数错误")
    mapping = caption_frame_map(cue_spans, del_map, fades, expected)
    gaps = no_dub_gaps(rows,decisions,deleted)
    mapping = captions_outside_no_dub(mapping,gaps)
    caption_rows = [mapped_caption(cue_rows[i][2], a, b, rate) for i,a,b in mapping]
    kept_indices = {i for i, _, _ in mapping}
    boundaries = []
    for insert in inserts:
        left, right = [del_map.map(f) for f in insert["source_frames"]]
        previous = next((cue_rows[i][2].id for i,_,e in reversed(mapping) if e <= left), None)
        following = next((cue_rows[i][2].id for i,s,_ in mapping if right <= s), None)
        require(left == right and 0 < left < expected and previous and following
                and not any(s < left < e for _,s,e in mapping), "中插接缝须有两侧字幕关联，不能落在句内")
        boundaries.append({**insert, "before":{"frame":left, "cue_id":previous},
                           "after":{"frame":right, "cue_id":following}})
    return {**({"content_route": route} if route else {}), "deleted": deleted, "pending": pending, "retained": retained, "frames": expected,
            "speech_boundary_policy": decisions["speech_boundary_policy"], "speech_junctions_verified": junctions,
            "review_mode": decisions.get("review_mode", "human"), "human_review_pending": decisions.get("review_mode")=="machine",
            "archived_deleted_cues": [{"cue_id":str(c.id),"source_frames":[a,b],"lines":list(c.lines)}
                                      for i,(a,b,c) in enumerate(cue_rows) if i not in kept_indices],
            "source_fades": fades,
            "confirmed_interpretation_ranges": merge_ranges([
                [r["start"], r["end"]] for r in rows
                if r.get("role_confirmed") is True and r["action"] != "review"
                and not r.get("conflict") and "interpreter" in r["actual_speakers"]
                and all(r.get("evidence", {}).get(k) for k in ("audio", "role_match"))]),
            **({"no_dub_gaps": gaps} if gaps else {}),
            **({"caption_overhangs": sorted(caption_overhangs)} if caption_overhangs else {}),
            **({"caption_head_overhangs": sorted(caption_head_overhangs)} if caption_head_overhangs else {}),
            **({"insert_extractions": inserts, "insert_boundaries": boundaries} if inserts else {}),
            "finish_policy": "edit-finish-v1",
            "joins": [del_map.map(a) for a, _ in deleted if 0 < del_map.map(a) < expected]}, caption_rows


def compile_edit(args):
    manifest, classified, decisions = map(load, [args.course, args.scenes, args.decisions])
    decisions=getattr(args,'decision_bundle',None) or decisions
    cues = check_source(manifest)
    require(args.snapshot, "删剪编译必须绑定本轮 Resolve SDK 现场快照")
    from resolve_revision import fingerprint
    baseline = load(args.snapshot)
    require(baseline.get("provenance") in ("resolve-sdk-live", "headless-otio-readback") and baseline.get("fingerprint") == fingerprint(baseline)
            and decisions.get("baseline_snapshot_sha256") == sha(args.snapshot)
            and decisions.get("baseline_fingerprint") == baseline["fingerprint"], "删剪取证引用过期或缺失的现场底稿")
    require([(r["start"], r["end"], r["src"], r["track"]) for r in baseline["tracks"]["video"]] ==
            [(r["start"], r["end"], r["start"], 1) for r in classified["shots"]],
            "现场01与旧镜头计划不同，先按最新现场重建计划")
    # Resolve GetName folds subtitle whitespace (also accounted for by verify()).
    # Compare its display-name representation here; captions still serialize the
    # unmodified source lines, including their original whitespace and punctuation.
    require([(a, b, " ".join("\n".join(c.lines).split())) for a, b, c in frame_cues(cues, Fraction(manifest["source"]["rate"]), manifest["source"]["frames"])] ==
            [(r["start"], r["end"], " ".join(r["name"].split())) for r in baseline["tracks"]["subtitle"]],
            "现场字幕已有人工作改，先保留并导出当前字幕，不能用旧SRT覆盖")
    require(classified["course_sha256"] == sha(args.course)
            and decisions["scenes_sha256"] == sha(args.scenes), "删剪计划来源版本不符")
    preval_turns = {} if getattr(args, 'automatic_shorts', False) else None
    plan, captions = make_edit(manifest, classified["shots"], decisions, cues, _prevalidated_cache=preval_turns)
    if getattr(args, 'automatic_shorts', False):
        from short_shots import apply_trims, trim_plan
        trims = trim_plan(plan, classified['shots'], decisions['turns'],
                          [(r['start'],r['end']) for r in baseline['tracks']['subtitle']], baseline,
                          previous=getattr(args, 'previous_short_trims', ()),
                          authorized=decisions.get('authorized_ranges'), evidence=decisions,
                          protected=(decisions.get('protected_ranges', [])+decisions.get('protected_visual_ranges', [])
                                     +[r['source_frames'] for r in decisions.get('laughter_events', [])]))
        decisions = {**decisions, 'automatic_short_trims':trims,
                     'turns':apply_trims(decisions['turns'], trims)}
        if trims:
            plan, captions = make_edit(manifest, classified["shots"], decisions, cues, _prevalidated_cache=preval_turns)
        plan['automatic_short_trims'] = trims
    if decisions.get('local_boundary_policy'):
        from boundary_review import short_requests, BoundaryPending
        pending=short_requests(plan,classified,decisions,baseline)
        if pending:raise BoundaryPending(pending)
        plan['local_boundary_policy']=decisions['local_boundary_policy']
    from edit_finish import catalog
    plan["finish_catalog"] = catalog(plan,manifest["source"]["rate"])
    require(captions, "粗剪没有可用中文源字幕")
    data = serialize(captions)
    publish(args.caption, data)
    publish(args.output, {**plan, "course_sha256": sha(args.course), "scenes_sha256": sha(args.scenes),
                          "decisions_sha256": sha(args.decisions), "srt_sha256": hashlib.sha256(data).hexdigest(),
                          "baseline_snapshot_sha256": sha(args.snapshot), "baseline_fingerprint": baseline["fingerprint"]})
    return decisions


def accept_edit(args):
    require(args.revision_report, "缺少独立 Resolve 当前版本验收报告")
    from resolve_revision import verify_live_receipt
    revision = load(args.revision_report)
    verify_live_receipt(revision)
    edit = load(args.edit)
    review = load(args.review)
    require(review["edit_sha256"] == sha(args.edit), "验收不是本版粗剪")
    require(review["preview_sha256"] == sha(args.preview), "审看文件与回执不符")
    readback = subprocess.run(
        [_ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=nb_frames",
         "-of", "json", str(args.preview)], capture_output=True, check=True, timeout=30)
    stream, = json.loads(readback.stdout)["streams"]
    require(int(stream["nb_frames"]) == edit["frames"], "回看视频不覆盖本版粗剪总帧数")
    require(not edit["pending"], "仍有未解决的去口译区间")
    require(review["covered_output_frames"] == [0, edit["frames"]]
            and review["residual_interpretation"] == []
            and review["retained_speech_verified"] is True
            and bool(review["speech_review_evidence"].strip()), "需复扫全片剩余声音并核对保留对白")
    from anchor_review import validate
    anchor_result = validate(review["anchor_snapshot"], review["anchor_review"])
    joins = review["joins"]
    require([j["frame"] for j in joins] == edit["joins"], "逐个接头的验收范围不符")
    for j in joins:
        require(all(j[k] is True for k in ("speech_intact", "picture_pass", "av_subtitles_in_sync"))
                and j["evidence"].strip(), f"接头 {j['frame']} 未通过实际听看")
    publish(args.output, {"status": "review-record-validated", "edit_sha256": sha(args.edit),
                          "preview_sha256": review["preview_sha256"], "review_sha256": sha(args.review),
                          "frames": edit["frames"], "joins": len(joins), "anchor_verification": anchor_result,
                          "revision_verification": revision, "revision_report_sha256": sha(args.revision_report)})


def accept_machine(args):
    from resolve_revision import verify_machine_receipt
    from anchor_review import validate
    report=load(args.revision_report)
    edit=load(args.edit)
    require(edit.get('baseline_fingerprint')==report.get('baseline_fingerprint') and bool(edit.get('baseline_fingerprint')),
            'Machine acceptance/edit baseline differs')
    verify_machine_receipt(report)
    anchors=validate(args.anchor_snapshot,args.anchor_review)
    require(report['timeline_id']==anchors['timeline_id'], 'Machine/anchor timelines differ')
    publish(args.output, {'status':'machine-review-record-validated','edit_sha256':sha(args.edit),
        'anchor_verification':anchors,'revision_verification':report,'revision_report_sha256':sha(args.revision_report),
        'human_review_status':'pending','final_pass':False})


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    for key in ("date", "date-reference", "place", "institution", "title", "content", "language"):
        init.add_argument("--" + key, required=True)
    for key in ("root", "video", "srt"):
        init.add_argument("--" + key, type=Path, required=True)
    init.add_argument('--category', dest='video_category', choices=('speech', 'qa', 'course'))
    init.add_argument('--subprofile', dest='video_subprofile')
    init.add_argument('--interpretation', choices=('present', 'absent', 'unknown'), default='unknown')
    init.add_argument("--part", type=int)
    for role in ('lecturer','interpreter','subtitle'):
        init.add_argument('--'+role+'-language',help='Explicit source language; --language remains the target language')
    init.set_defaults(run=initialize)
    classify = sub.add_parser("scenes")
    for key in ("course", "scan", "classes", "output"):
        classify.add_argument("--" + key, required=True, type=Path)
    classify.add_argument("--review", type=Path)
    classify.set_defaults(run=scene_plan)
    edit = sub.add_parser("edit")
    for key in ("course", "scenes", "decisions", "caption", "output"):
        edit.add_argument("--" + key, required=True, type=Path)
    edit.add_argument("--snapshot", type=Path, required=True)
    edit.set_defaults(run=compile_edit)
    accept = sub.add_parser("accept")
    for key in ("edit", "review", "preview", "output"):
        accept.add_argument("--" + key, required=True, type=Path)
    accept.add_argument("--revision-report", type=Path, required=True)
    accept.set_defaults(run=accept_edit)
    machine = sub.add_parser("accept-machine")
    for key in ("edit", "revision-report", "anchor-snapshot", "anchor-review", "output"):
        machine.add_argument("--"+key, type=Path, required=True)
    machine.set_defaults(run=accept_machine)
    args = cli.parse_args()
    if args.command == 'edit':
        from content_contract import require_production_route
        require_production_route(args.course)
    args.run(args)


if __name__ == "__main__":
    main()
