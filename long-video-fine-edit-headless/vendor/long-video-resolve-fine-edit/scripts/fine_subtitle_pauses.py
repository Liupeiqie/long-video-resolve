"""Same-audio pause evidence for subtitle display, never for deleting media."""
from decimal import Decimal
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import wave

from course_plan import load, require, sha
from course_runner import run_lock
from delivery_plan import adopt, bound_file

DETECTOR = {'tool':'ffmpeg silencedetect','noise_db':-38,'minimum_silence_ms':350,
            'interval_unit':'wav-samples','timestamp_rounding':'nearest-sample'}
SCHEMA = 2


def validate_intervals(intervals, duration):
    require(isinstance(intervals,list), '缺少同版音频静音区间证据，不能自动衔接字幕')
    previous = 0
    for row in intervals:
        require(isinstance(row,list) and len(row)==2 and all(type(x) is int for x in row)
                and previous <= row[0] < row[1] <= duration, '静音证据区间无效或重叠')
        previous = row[1]
    return intervals


def sample_intervals(evidence, duration_ms):
    rate = evidence.get('sample_rate')
    frames = evidence.get('audio_frames')
    require(evidence.get('schema') == SCHEMA and evidence.get('detector') == DETECTOR
            and type(rate) is int and rate > 0 and type(frames) is int and frames > 0
            and frames*1000//rate == duration_ms == evidence.get('audio_duration_ms'),
            '字幕停顿采样证据无效或音频时长不同')
    return validate_intervals(evidence.get('silence_intervals_samples'), frames), rate


def _ffmpeg_bin():
    try:
        from fine_runtime import resolve_media_binary
        return resolve_media_binary('ffmpeg')
    except Exception:
        return 'ffmpeg'


def detect_pauses(audio, log_path):
    """Run the source thread's detector on the exact WAV given to the aligner."""
    with wave.open(str(audio),'rb') as pcm:
        frames, rate = pcm.getnframes(), pcm.getframerate()
    duration_ms = frames*1000//rate
    require(duration_ms > 0, '同版音频时长无效')
    command = [_ffmpeg_bin(),'-hide_banner','-nostdin','-i',str(audio),'-af',
               'silencedetect=noise=-38dB:d=0.35','-f','null','-']
    try:
        with log_path.open('wb') as log:
            subprocess.run(command,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                           check=True,timeout=max(60,(duration_ms+999)//1000*2))
    except (OSError,subprocess.SubprocessError) as exc:
        raise ValueError(f'字幕停顿检测失败：{type(exc).__name__}；日志 {log_path}') from None
    text = log_path.read_text(errors='replace')
    require('Output #0' in text and 'audio:' in text, '字幕停顿检测未产生完整日志')
    intervals = []
    start = None
    previous_end = Decimal(0)
    for kind,value in re.findall(r'\b(silence_start|silence_end):\s*(\S+)',text):
        raw = Decimal(value)
        require(raw.is_finite(), '静音证据时间无效')
        point = min(frames, round(raw*rate))
        if kind=='silence_start':
            require(start is None, '静音日志有未闭合的重复起点')
            require(raw >= previous_end, '静音证据区间无效或重叠')
            start = point
            raw_start = raw
        else:
            require(start is not None, '静音日志缺起点')
            require(raw >= raw_start, '静音证据区间无效或重叠')
            if point > start:
                intervals.append([start,point])
            previous_end = raw
            start = None
    if start is not None and start < frames:
        intervals.append([start,frames])
    return {'schema':SCHEMA,'detector':DETECTOR,'audio_sha256':sha(audio),
            'audio_duration_ms':duration_ms,'audio_frames':frames,'sample_rate':rate,
            'silence_intervals_samples':validate_intervals(intervals,frames)}


def prepare_pause_evidence(directory, media_record, acoustic_evidence):
    """Backfill only pause measurements for old receipts; never rerun CTC."""
    media = bound_file(media_record)
    audio_sha = acoustic_evidence.get('audio_sha256')
    duration_ms = acoustic_evidence.get('audio_duration_ms')
    require(isinstance(audio_sha,str) and re.fullmatch('[0-9a-f]{64}',audio_sha)
            and type(duration_ms) is int and duration_ms > 0,
            '原声学回执缺同版 WAV 哈希或音频时长，须补齐来源证据，不能把显示版再次留缝')
    directory.mkdir(parents=True,exist_ok=True)
    stem = f"subtitle-pauses-v{SCHEMA}-{media_record['sha256'][:16]}-{audio_sha[:16]}"
    path = directory/f'{stem}.json'
    with run_lock(directory/'.subtitle-pauses.lock',wait=False):
        if not path.exists():
            with TemporaryDirectory(dir=directory) as tmp:
                audio = Path(tmp)/'return.wav'
                from fine_edit import run_alignment_tool
                run_alignment_tool([_ffmpeg_bin(),'-nostdin','-v','error','-i',str(media),'-map','0:a:0',
                                    '-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(audio)],
                                   directory/f'{stem}-decode.log','字幕停顿证据音频解码',
                                   max(60,(duration_ms+999)//1000*2))
                require(sha(audio)==audio_sha, '停顿检测 WAV 与原声学对齐 WAV 哈希不同，禁止跨版套规则')
                evidence = detect_pauses(audio,directory/f'{stem}.log')
                require(evidence['audio_duration_ms']==duration_ms, '停顿检测与声学回执音频时长不同')
                evidence['media'] = media_record
                adopt(path,evidence)
        evidence = load(path)
        require(evidence.get('media')==media_record and evidence.get('audio_sha256')==audio_sha,
                '字幕停顿证据串版或检测参数不同')
        sample_intervals(evidence,duration_ms)
    return path,evidence
