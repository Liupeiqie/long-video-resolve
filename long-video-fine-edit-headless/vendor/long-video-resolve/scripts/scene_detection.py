#!/usr/bin/env python3
"""Detect native-frame cuts and validate FCP7 XML before publishing it for Resolve."""

import argparse
import errno
import gzip
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from fractions import Fraction
from frame_rates import require_supported_cfr
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

try:
    from ffmpeg_env import (
        ffmpeg_bin as _ffmpeg_bin,
        ffprobe_bin as _ffprobe_bin,
        record_hw_fallback as _record_hw_fallback,
    )
except ImportError:
    def _ffmpeg_bin() -> str:
        return (os.environ.get("LV_FFMPEG_BIN") or "").strip() or "ffmpeg"

    def _ffprobe_bin() -> str:
        return (os.environ.get("LV_FFPROBE_BIN") or "").strip() or "ffprobe"

    def _record_hw_fallback(kind: str, reason: str, *, emit_stderr: bool = True) -> None:
        if emit_stderr:
            print(f"[scene_detection] hw_fallback kind={kind} reason={reason}", file=sys.stderr)

PROFILE = "native-pts-scdet-mafd-v1"
SCENE_SCORE = 7.5
ADJACENT_CHANGE = 12.0
LUMA_SCORE = 10.5
WIDTH, HEIGHT = 160, 90
FRAME = re.compile(r"^frame:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:[^\n]+\n"
                   r"lavfi\.scd\.mafd=([^\n]+)\n"
                   r"lavfi\.scd\.score=([^\n]+)$", re.M)
SHOW = re.compile(rb"\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:")


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    read_start: int
    read_end: int


def run(command, timeout):
    result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip().splitlines()[-6:])
    return result


def identity(path):
    stat = path.stat()
    # Omit volatile st_dev so remounting external volumes never invalidates verified caches.
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "inode": stat.st_ino}


def same_identity(observed, recorded):
    """Compare file identities while remaining compatible with legacy records containing st_dev."""
    if observed == recorded:
        return True
    if not isinstance(observed, dict) or not isinstance(recorded, dict):
        return False
    return all(
        k in observed and k in recorded and observed[k] == recorded[k]
        for k in ("size", "mtime_ns", "inode")
    )


def probe(path):
    result = run([_ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries",
                  "stream=avg_frame_rate,r_frame_rate,time_base,start_pts,nb_frames", "-of", "json", str(path)], 30)
    stream, = json.loads(result.stdout)["streams"]
    rate = require_supported_cfr(stream["avg_frame_rate"])
    if Fraction(stream["r_frame_rate"]) != rate:
        raise ValueError("拒绝变帧率 VFR：平均帧率与标称帧率不符")
    stride = 1 / (rate * Fraction(stream["time_base"]))
    if stride.denominator != 1 or not stream.get("nb_frames", "").isdigit():
        raise ValueError("欠缺可逐帧回读的恒定帧率时间网格或源视频总帧数")
    frames = int(stream["nb_frames"])
    if frames < 2:
        raise ValueError("源视频帧数不足")
    return {"path": str(path), "identity": identity(path), "rate": str(rate), "frames": frames,
            "pts_start": int(stream["start_pts"]), "pts_stride": int(stride)}


def blocks_for(frames, rate, seconds):
    size, pad = max(1, round(rate * seconds)), max(2, round(rate * 2))
    return [Block(start, min(start + size, frames), max(0, start - pad),
                  min(start + size + pad, frames)) for start in range(0, frames, size)]


def _use_videotoolbox(source):
    return (sys.platform == "darwin"
            and os.environ.get("LV_DISABLE_HW_DECODE") != "1"
            and int(source.get("frames", 0) or 0) >= 1500)


def ffmpeg(source, start, end, filters, threads, output):
    rate = Fraction(source["rate"])
    micros = int(start * 1_000_000 / rate)
    seek = f"{micros // 1_000_000}.{micros % 1_000_000:06d}"
    seconds = (end - start) / rate
    timeout = max(60, math.ceil(seconds * 2 + 30))
    tail = ["-copyts", "-ss", seek, "-i", source["path"],
            "-map", "0:v:0", "-an", "-sn", "-vf", f"trim=end_frame={end-start},{filters}",
            "-fps_mode", "passthrough", "-frames:v", str(end-start), *output]
    if _use_videotoolbox(source):
        try:
            return run([_ffmpeg_bin(), "-hide_banner", "-nostdin", "-nostats", "-xerror", "-filter_threads", "1",
                        "-hwaccel", "videotoolbox", *tail], timeout)
        except (ValueError, subprocess.SubprocessError, OSError) as exc:
            _record_hw_fallback("vt_decode_scene_detection", f"{type(exc).__name__}: {exc}")
    return run([_ffmpeg_bin(), "-hide_banner", "-nostdin", "-nostats", "-xerror", "-filter_threads", "1",
                "-threads", str(threads), *tail], timeout)


def check_pts(source, start, end, pairs):
    if len(pairs) != end - start:
        raise ValueError(f"源帧区间 [{start}, {end}) 预期 {end-start} 帧，实读 {len(pairs)} 帧")
    for index, (number, pts) in enumerate(pairs):
        expected = source["pts_start"] + (start + index) * source["pts_stride"]
        if (int(number), int(pts)) != (index, expected):
            raise ValueError(f"源帧 {start+index} 的帧号或 PTS 不连续，预期 PTS {expected}，实读 {pts}")


def scan_block(source, block):
    filters = (f"scale={WIDTH}:{HEIGHT}:flags=fast_bilinear,scdet=threshold={SCENE_SCORE},"
               r"metadata=mode=print:file='pipe\:1'")
    data = ffmpeg(source, block.read_start, block.read_end, filters, 4, ["-f", "null", "-"])
    rows = FRAME.findall(data.stdout.decode())
    check_pts(source, block.read_start, block.read_end, [(n, pts) for n, pts, _, _ in rows])
    metrics = [(float(mafd), float(score)) for _, _, mafd, score in rows]
    return dict(asdict(block), decoded=len(rows)), metrics


def worker_budget(environment=None):
    """Process budget, distinct from FFmpeg decoder threads and file-stage slots."""
    environment=environment or {}
    limits=[4,os.cpu_count() or 1]
    for name in ('scene_scan_budget','scene_scan_max_workers'):
        if name in environment:
            value=environment[name]
            if type(value) is not int or value<1:raise ValueError(name+' must be a positive integer')
            limits.append(value)
    return min(limits)


def worker_allocations(count,budget):
    if count<1 or not 1<=budget<=4:raise ValueError('invalid scene process budget')
    active=min(2,count,budget)
    weights=[min(4,budget)] if count==1 else [budget//active+(i<budget%active) for i in range(active)]
    return [int(weights[i%active]) for i in range(count)]


def detect(source, workers, seconds, checkpoint_dir=None, *, timing=None):
    from scenedetect import FrameTimecode, StatsManager
    from scenedetect.detectors import ContentDetector
    import numpy as np

    rate = Fraction(source["rate"])
    blocks = blocks_for(source["frames"], rate, seconds)
    stats={'workers':workers,'initial_cache_hits':0,'initial_cache_misses':0,
           'refine_cache_hits':0,'refine_cache_misses':0};counter=threading.Lock()
    def count(key):
        with counter:stats[key]+=1
    if checkpoint_dir:
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        decoder = run([_ffmpeg_bin(), "-version"], 15).stdout.decode()

    def measure(block):
        if checkpoint_dir is None:
            count('initial_cache_misses')
            return scan_block(source, block)
        key = hashlib.sha256(json_bytes([source, asdict(block), decoder, PROFILE,
                                        WIDTH, HEIGHT, SCENE_SCORE])).hexdigest()
        path = checkpoint_dir / (key + ".json.gz")
        expected = dict(asdict(block), decoded=block.read_end-block.read_start)
        if path.is_file():
            record, metrics = json.loads(gzip.decompress(path.read_bytes()))
            if record != expected or len(metrics) != expected["decoded"]:
                raise ValueError(f"断点文件损坏：{path}")
            print(f"复用已核查源帧 [{block.start}, {block.end})", file=sys.stderr, flush=True)
            count('initial_cache_hits')
            return record, [tuple(pair) for pair in metrics]
        count('initial_cache_misses')
        record, metrics = scan_block(source, block)
        try:
            publish(path, gzip.compress(json_bytes([record, metrics]), mtime=0))
        except FileExistsError:
            if json.loads(gzip.decompress(path.read_bytes())) != json.loads(json_bytes([record, metrics])):
                raise ValueError(f"并发断点结果不同：{path}")
        return record, metrics

    measurements = []
    started=time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(measure, block) for block in blocks]
        previous = None
        evidence = []
        for block, job in zip(blocks, jobs):
            record, metrics = job.result()
            evidence.append(record)
            if previous:
                last, last_metrics = previous
                # The first two frames of a decoder window initialize the two-frame history.
                lo, hi = block.read_start + 2, min(last.read_end, block.read_end)
                if hi > lo and last_metrics[lo-last.read_start:hi-last.read_start] != metrics[lo-block.read_start:hi-block.read_start]:
                    raise ValueError(f"源帧 {block.start} 的相邻块重叠检测不一致")
            previous = block, metrics
            for frame in range(max(1, block.start), block.end):
                mafd, score = metrics[frame-block.read_start]
                if score >= SCENE_SCORE or mafd >= ADJACENT_CHANGE:
                    measurements.append((frame, mafd, score))
            print(f"已核对源帧 {block.end}/{source['frames']}", file=sys.stderr, flush=True)
    stats['initial_seconds']=time.monotonic()-started

    def refine(item):
        frame, mafd, score = item
        path=None
        if checkpoint_dir is not None:
            key=hashlib.sha256(json_bytes([source,decoder,PROFILE,'refine',item,WIDTH,HEIGHT,LUMA_SCORE,9.5])).hexdigest()
            path=checkpoint_dir/('refine-'+key+'.json')
            if path.is_file():
                cached=json.loads(path.read_bytes());row=cached['candidate'];raw_luma=cached['raw_luma']
                if (row.get('frame')!=frame or row.get('mafd')!=mafd or row.get('scene_score')!=score
                        or not isinstance(raw_luma,(int,float)) or row.get('luma')!=round(raw_luma,6) or row.get('status')!=
                        ('confirmed' if score>=SCENE_SCORE and raw_luma>=LUMA_SCORE else 'review')):
                    raise ValueError('切点复核缓存损坏：'+str(path))
                count('refine_cache_hits');return row
        count('refine_cache_misses')
        start, end = frame - 1, frame + 1
        filters = f"showinfo,scale={WIDTH}:{HEIGHT}:flags=fast_bilinear,format=bgr24"
        data = ffmpeg(source, start, end, filters, 2, ["-c:v", "rawvideo", "-f", "rawvideo", "-"])
        check_pts(source, start, end, SHOW.findall(data.stderr))
        frames = np.frombuffer(data.stdout, dtype=np.uint8).reshape(2, HEIGHT, WIDTH, 3)
        detector = ContentDetector(threshold=9.5, min_scene_len=1, luma_only=True)
        detector.stats_manager = StatsManager()
        for number, pixels in enumerate(frames, start):
            detector.process_frame(FrameTimecode(number, rate), pixels)
        (luma,) = detector.stats_manager.get_metrics(FrameTimecode(frame, rate), ["content_val"])
        row={"frame": frame, "mafd": mafd, "scene_score": score, "luma": round(luma, 6),
                "status": "confirmed" if score >= SCENE_SCORE and luma >= LUMA_SCORE else "review"}
        if path is not None:
            cached={'candidate':row,'raw_luma':float(luma)}
            try:publish(path,json_bytes(cached))
            except FileExistsError:
                if json.loads(path.read_bytes())!=cached:raise ValueError('并发切点复核结果不同')
        return row

    started=time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        candidates = list(pool.map(refine, measurements))
    stats['refine_seconds']=time.monotonic()-started
    if timing is not None:timing.update(stats)
    print(json.dumps({'scene_scan_timing':stats},ensure_ascii=False),file=sys.stderr,flush=True)
    return evidence, candidates


def publish(path, data, *, replace=False):
    # Only runner-owned reports opt into replacement.
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
            handle.close()
            if replace:
                os.replace(tmp, path)
            else:
                try:
                    os.link(tmp, path)
                except OSError as exc:
                    if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EPERM, errno.EACCES):
                        raise
                    # exFAT / FAT32 / network volumes without hardlink support:
                    # serialize with an exclusive sidecar lock so `path` never exists as a 0-byte file on crash.
                    lock_path = path.parent / f".{path.name}.exfat-lock"
                    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    try:
                        os.close(lock_fd)
                        if path.exists():
                            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(path))
                        os.replace(tmp, path)
                    finally:
                        lock_path.unlink(missing_ok=True)
        finally:
            tmp.unlink(missing_ok=True)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def scan(args):
    target = args.report.expanduser().resolve()
    replace = getattr(args, "replace_report", False)
    if target.exists() and not replace:
        raise ValueError(f"扫描报告已存在，请指定新路径: {target}")
    if min(args.workers, args.block_seconds) < 1:
        raise ValueError("并行数及分块秒数须为正整数")
    source = probe(args.video.expanduser().resolve(strict=True))
    timing={}
    evidence, candidates = detect(source, args.workers, args.block_seconds, args.checkpoint_dir,timing=timing)
    if not same_identity(identity(Path(source["path"])), source["identity"]):
        raise ValueError("检测期间原片发生变化")
    data = json_bytes({"profile": PROFILE, "source": source, "block_seconds": args.block_seconds,
                       "coverage": evidence, "candidates": candidates})
    publish(target, data, replace=replace)
    if getattr(args,'timings',None):publish(args.timings,json_bytes(timing),replace=True)
    pending = sum(item["status"] == "review" for item in candidates)
    print(f"源帧 {source['frames']}，候选 {len(candidates)}，待复核 {pending}，{target}")


def resolve(scan_path, review_path):
    raw = scan_path.expanduser().read_bytes()
    report = json.loads(raw)
    if report.get("profile") != PROFILE:
        raise ValueError("需要当前程序生成的原帧率覆盖报告")
    source = report["source"]
    if not same_identity(identity(Path(source["path"])), source["identity"]):
        raise ValueError("原片与检测时版本不一致")
    expected = blocks_for(source["frames"], Fraction(source["rate"]), report["block_seconds"])
    if report["coverage"] != [dict(asdict(b), decoded=b.read_end-b.read_start) for b in expected]:
        raise ValueError("分块原帧覆盖不完整")
    items = report["candidates"]
    ids = [item["frame"] for item in items]
    if ids != sorted(set(ids)) or any(type(i) is not int or not 0 < i < source["frames"] for i in ids):
        raise ValueError("候选帧重复、无序或越界")
    cuts = {item["frame"] for item in items if item["status"] == "confirmed"}
    pending = set(ids) - cuts
    if review_path is not None:
        review = json.loads(review_path.expanduser().read_bytes())
        if review.get("scan_sha256") != hashlib.sha256(raw).hexdigest():
            raise ValueError("复核文件与本轮原帧报告哈希不匹配")
        seen = set()
        for row in review["decisions"]:
            frame, action = row["frame"], row["action"]
            if (type(frame) is not int or not 0 < frame < source["frames"] or frame in seen
                    or action not in ("keep", "reject") or not row.get("reason", "").strip()):
                raise ValueError("每帧需要唯一决定及画面依据")
            seen.add(frame)
            if action == "keep":
                cuts.add(frame)
            else:
                cuts.discard(frame)
        pending -= seen
    if pending:
        raise ValueError(f"仍有 {len(pending)} 个候选待复核，源帧 {sorted(pending)[:20]}，正式 XML 不予发布")
    return source, sorted(cuts)


def check_xml(xml, source, cuts):
    root = ET.fromstring(xml)
    if root.tag != "xmeml":
        raise ValueError("需要 FCP7 XML")
    sequence, = root.findall(".//sequence")
    timebase = int(sequence.findtext("rate/timebase"))
    ntsc = sequence.findtext("rate/ntsc")
    rate = Fraction(timebase * 1000, 1001) if ntsc == "TRUE" else Fraction(timebase)
    if ntsc not in ("TRUE", "FALSE") or rate != Fraction(source["rate"]):
        raise ValueError("XML 序列时间基与原片不符")
    file_refs = {}
    for media in root.iter("file"):
        path = media.findtext("pathurl")
        if path is not None:
            uri = urlsplit(path)
            if (uri.scheme != "file" or uri.netloc not in ("", "localhost")
                    or Path(unquote(uri.path)).resolve() != Path(source["path"])):
                raise ValueError("XML 存在引用非原片的文件")
            file_refs[media.attrib["id"]] = path
    points = [0, *cuts, source["frames"]]
    expected = list(zip(points, points[1:]))
    for kind in ("video", "audio"):
        tracks = [t.findall("clipitem") for t in sequence.findall(f"media/{kind}/track")]
        tracks = [t for t in tracks if t]
        if not tracks:
            raise ValueError(f"XML 缺少 {kind} 片段")
        for items in tracks:
            spans = []
            for item in items:
                at = tuple(int(item.findtext(key)) for key in ("start", "end"))
                src = tuple(int(item.findtext(key)) for key in ("in", "out"))
                media = item.find("file")
                if at != src or media is None or media.get("id") not in file_refs:
                    raise ValueError(f"XML {kind} 源入出点或原片引用不符，序列区间 {at}")
                spans.append(at)
            if spans != expected:
                actual = {a for a, _ in spans}
                missing = [cut for cut in cuts if cut not in actual]
                raise ValueError(f"XML {kind} 切点或连续区间不符，缺失源帧 {missing[:20]}")


def output(args):
    source, cuts = resolve(args.scan_report, args.review)
    if args.command == "cuts":
        print(json.dumps({"source_frames": source["frames"], "frames": cuts}, ensure_ascii=False))
    else:
        draft = args.draft.expanduser().read_bytes()
        check_xml(draft, source, cuts)
        target = args.output.expanduser().resolve()
        publish(target, draft)
        print(f"已核对 {len(cuts)} 个刀口和 {len(cuts)+1} 个连续音视频片段，{target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("scan")
    p.add_argument("video", type=Path)
    p.add_argument("--report", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timings",type=Path,help="Runner-owned scheduling/cache/timing log; not scan evidence")
    p.add_argument("--block-seconds", type=int, default=600)
    p.add_argument("--checkpoint-dir", type=Path, help="Resume completed full-frame coarse scan chunks")
    p.add_argument("--replace-report", action="store_true", help="Update a runner-owned report after a successful scan")
    for name in ("cuts", "publish-xml"):
        p = commands.add_parser(name)
        p.add_argument("scan_report", type=Path)
        p.add_argument("--review", type=Path)
        if name == "publish-xml":
            p.add_argument("--draft", type=Path, required=True)
            p.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        (scan if args.command == "scan" else output)(args)
        return 0
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, ImportError, ET.ParseError, subprocess.SubprocessError) as exc:
        print(f"场景核验失败: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
