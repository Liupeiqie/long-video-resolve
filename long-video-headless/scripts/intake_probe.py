#!/usr/bin/env python3
"""Fast (<5s) intake profiler extracted from legacy review_packager."""
from __future__ import annotations

import argparse
from fractions import Fraction
from frame_rates import supported_cfr_rate
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import wave

from course_plan import frame_cues, merge_ranges
from scene_packager import _write_compact_json

try:
    from ffmpeg_env import ffmpeg_bin as _ffmpeg_bin, ffprobe_bin as _ffprobe_bin, ffmpeg_subprocess_env as _ffmpeg_sub_env
except ImportError:
    _ffmpeg_bin = lambda: 'ffmpeg'
    _ffprobe_bin = lambda: 'ffprobe'
    _ffmpeg_sub_env = None

AUDIO_RATE = 16000


def _read_wav_mono_float32(wav_path):
    """Read RIFF/WAVE (PCM 16-bit tag=1 or IEEE float 32-bit tag=3) into (sample_rate, mono float32 ndarray)."""
    import numpy as np

    with Path(wav_path).open('rb') as f:
        hdr = f.read(12)
        if len(hdr) < 12 or hdr[:4] != b'RIFF' or hdr[8:12] != b'WAVE':
            raise ValueError(f'Invalid WAV header: {wav_path}')
        fmt = None
        data = None
        while True:
            ch = f.read(8)
            if len(ch) < 8:
                break
            cid = ch[:4]
            csize = struct.unpack('<I', ch[4:8])[0]
            if cid == b'fmt ':
                body = f.read(csize)
                audio_fmt, channels, sample_rate, _, _, bits = struct.unpack('<HHIIHH', body[:16])
                fmt = (audio_fmt, channels, sample_rate, bits)
                if csize & 1:
                    f.seek(1, os.SEEK_CUR)
            elif cid == b'data':
                data = f.read(csize)
                if csize & 1:
                    f.seek(1, os.SEEK_CUR)
            else:
                f.seek(csize + (csize & 1), os.SEEK_CUR)
            if fmt is not None and data is not None:
                break
    if fmt is None or not data:
        return 16000, np.zeros(0, dtype='float32')
    audio_fmt, channels, sample_rate, bits = fmt
    if audio_fmt == 3 and bits == 32:
        pcm = np.frombuffer(data, dtype='<f4').astype('float32', copy=False)
    elif audio_fmt == 1 and bits == 16:
        pcm = np.frombuffer(data, dtype='<i2').astype('float32') / 32768.0
    else:
        with wave.open(str(wav_path), 'rb') as wf:
            sample_rate = wf.getframerate()
            channels = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
        pcm = np.frombuffer(raw, dtype='<i2').astype('float32') / 32768.0
    if channels > 1 and len(pcm) >= channels:
        pcm = pcm[: (len(pcm) // channels) * channels].reshape(-1, channels).mean(axis=1)
    return sample_rate, pcm


def _audio_rms_summary(wav_path, a, b, fps, *, silence_thresh_db=-45.0):
    import numpy as np

    sr, pcm = _read_wav_mono_float32(wav_path)
    if pcm.size == 0:
        return {'duration_s': round(float(Fraction(b - a, fps)), 2), 'peak_dbfs': None,
                'first_active_frame': None, 'last_active_frame': None, 'silence_valleys_frames': []}

    peak = float(np.max(np.abs(pcm))) if len(pcm) else 0.0
    peak_db = round(float(20.0 * np.log10(peak)), 1) if peak > 1e-9 else None

    bucket = max(1, int(sr * 0.1))
    n_buckets = max(1, len(pcm) // bucket)
    trimmed = pcm[:n_buckets * bucket].reshape(n_buckets, bucket)
    rms = np.sqrt(np.mean(trimmed * trimmed, axis=1) + 1e-12)
    dbs = 20.0 * np.log10(rms)

    def bucket_to_frame(idx):
        return max(a, min(b, a + round(float(Fraction(idx * bucket, sr) * fps))))

    active = [i for i, db in enumerate(dbs) if db > silence_thresh_db]
    first_active = bucket_to_frame(active[0]) if active else None
    last_active = bucket_to_frame(active[-1] + 1) if active else None

    valleys = []
    i = 0
    while i < len(dbs):
        if dbs[i] <= silence_thresh_db:
            j = i
            while j < len(dbs) and dbs[j] <= silence_thresh_db:
                j += 1
            if j - i >= 2:
                vx, vy = bucket_to_frame(i), bucket_to_frame(j)
                if vy > vx:
                    valleys.append([vx, vy])
            i = j
        else:
            i += 1
    if len(valleys) > 6:
        valleys = sorted(sorted(valleys, key=lambda r: r[1] - r[0], reverse=True)[:6])
    return {
        'duration_s': round(float(Fraction(b - a, fps)), 2),
        'peak_dbfs': peak_db,
        'first_active_frame': first_active,
        'last_active_frame': last_active,
        'silence_valleys_frames': valleys,
    }


def _extract_video_frame_jpg(video_path, rel_sec, dest_jpg):
    ff = _ffmpeg_bin()
    sub_env = _ffmpeg_sub_env(bin_path=ff) if callable(_ffmpeg_sub_env) else None
    subprocess.run([
        ff, '-nostdin', '-v', 'error', '-y', '-threads', '1',
        '-ss', f'{max(0.0, float(rel_sec)):.6f}', '-i', str(video_path),
        '-an', '-sn', '-frames:v', '1', '-vf', 'scale=320:-2', str(dest_jpg),
    ], check=True, capture_output=True, timeout=30, **({'env': sub_env} if sub_env is not None else {}))
    return dest_jpg.is_file() and dest_jpg.stat().st_size > 0


def interpretation_evidence(samples, detected_langs, body_cov, internal_gaps, internal_gap_total_s):
    """Reuse existing samples/SRT scan. Missing ASR can never establish absence."""
    valid = [r for r in samples if isinstance(r.get('asr_hint'), dict)
             and r['asr_hint'].get('text') and (r['asr_hint'].get('language_probability') or 0) >= .6
             and r.get('first_active_frame') is not None and (r.get('duration_s') or 0) >= 3]
    gaps_present = len(internal_gaps) >= 5 and internal_gap_total_s >= 30.0
    if len(valid) >= 2 and (len(detected_langs) >= 2 or gaps_present):
        state = 'present'
    elif len(valid) >= 3 and body_cov >= .85 and len(internal_gaps) <= 2 and len(detected_langs) == 1:
        state = 'absent'
    else:
        state = 'unknown'
    return {'state': state, 'likely_interpretation': {'present': True, 'absent': False}.get(state),
            'languages': sorted(detected_langs), 'valid_asr_samples': len(valid),
            'body_coverage_ratio': body_cov, 'large_gap_evidence': gaps_present,
            'source_windows': [{'source_frames': r.get('source_frames'), 'start_s': r.get('start_s'),
                                'duration_s': r.get('duration_s')} for r in samples]}


def probe_intake(video, srt, out_dir, *, asr_model='auto', sample_seconds=10.0):
    """Fast (<5s) intake profiler: video/SRT geometry, gap scan, 3-4 short WAV samples, offline ASR hints, and intake.json template."""
    video = Path(video).resolve(strict=True)
    srt = Path(srt).resolve(strict=True)
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    import scene_detection as scene
    from subtitles import parse
    from interpretation_review import caption_gaps

    src = scene.probe(video)
    fps = Fraction(src['rate'])
    total_frames = int(src['frames'])
    dur_s = float(Fraction(total_frames, fps))

    fp = _ffprobe_bin()
    fp_env = _ffmpeg_sub_env(bin_path=fp) if callable(_ffmpeg_sub_env) else None
    ffp = json.loads(subprocess.check_output(
        [fp, '-v', 'error', '-show_streams', '-of', 'json', str(video)], timeout=30,
        **({'env': fp_env} if fp_env is not None else {}),
    ))
    v_streams = [s for s in ffp.get('streams', []) if s.get('codec_type') == 'video']
    a_streams = [s for s in ffp.get('streams', []) if s.get('codec_type') == 'audio']
    stereo_ok = (len(a_streams) == 1 and int(a_streams[0].get('channels', 0)) == 2)
    resolution = [int(v_streams[0]['width']), int(v_streams[0]['height'])] if v_streams else None

    cues_parsed = parse(srt.read_bytes()).cues
    cues_framed = frame_cues(cues_parsed, fps, total_frames)
    cues = [{'cue_id': str(c.id).strip(), 'start': a, 'end': b,
             'start_s': round(float(Fraction(a, fps)), 2), 'end_s': round(float(Fraction(b, fps)), 2),
             'text': ' '.join(c.lines).strip()} for a, b, c in cues_framed]
    gaps = caption_gaps([(c['start'], c['end']) for c in cues], total_frames)

    cue_covered_frames = sum(b - a for a, b in merge_ranges([[c['start'], c['end']] for c in cues]))
    first_cue_start = cues[0]['start'] if cues else 0
    last_cue_end = cues[-1]['end'] if cues else total_frames
    opening_gap_s = round(float(Fraction(first_cue_start, fps)), 2)
    closing_gap_s = round(float(Fraction(max(0, total_frames - last_cue_end), fps)), 2)

    internal_gaps = []
    for ga, gb in gaps:
        if ga >= first_cue_start and gb <= last_cue_end and gb > ga:
            gs = round(float(Fraction(gb - ga, fps)), 2)
            if gs >= 3.0:
                internal_gaps.append({'source_frames': [ga, gb], 'start_s': round(float(Fraction(ga, fps)), 2),
                                      'end_s': round(float(Fraction(gb, fps)), 2), 'duration_s': gs})
    internal_gaps_sorted = sorted(internal_gaps, key=lambda r: r['duration_s'], reverse=True)
    internal_gap_total_s = round(sum(r['duration_s'] for r in internal_gaps), 2)

    samples_dir = out_dir / 'intake-samples'
    samples_dir.mkdir(parents=True, exist_ok=True)
    win_f = max(10, min(total_frames, math.ceil(fps * Fraction(str(min(sample_seconds, 20.0))))))
    plan = []
    plan.append(('opening_speech', first_cue_start, min(total_frames, first_cue_start + win_f)))
    mid_start = max(first_cue_start, min(max(0, total_frames - win_f), (first_cue_start + last_cue_end) // 2))
    plan.append(('mid_lecture', mid_start, min(total_frames, mid_start + win_f)))
    end_start = max(first_cue_start, min(max(0, total_frames - win_f), last_cue_end - math.ceil(fps * 20)))
    if abs(end_start - mid_start) > win_f // 2:
        plan.append(('near_end', end_start, min(total_frames, end_start + win_f)))
    if internal_gaps_sorted:
        g0 = internal_gaps_sorted[0]
        ga, gb = g0['source_frames']
        plan.append(('largest_internal_gap', ga, min(total_frames, max(gb, ga + win_f), ga + math.ceil(fps * 15))))

    resolved_model = None
    if asr_model and str(asr_model) != 'none':
        if str(asr_model) == 'auto':
            from asr_evidence import find_local_whisper_model
            resolved_model = find_local_whisper_model()
        else:
            p = Path(asr_model).resolve()
            if p.is_dir() and (p / 'model.bin').exists():
                resolved_model = p

    samples = []
    detected_langs = set()
    ff = _ffmpeg_bin()
    ff_env = _ffmpeg_sub_env(bin_path=ff) if callable(_ffmpeg_sub_env) else None
    for idx, (label, sa, sb) in enumerate(plan, start=1):
        if sb <= sa:
            continue
        wav_path = samples_dir / f'sample_{idx:02d}_{label}.wav'
        subprocess.run([
            ff, '-v', 'error', '-nostdin', '-y',
            '-ss', f'{float(Fraction(sa, fps)):.6f}', '-i', str(video),
            '-t', f'{float(Fraction(sb - sa, fps)):.6f}',
            '-map', '0:a:0', '-vn', '-sn', '-ac', '2', '-ar', str(AUDIO_RATE),
            '-c:a', 'pcm_s16le', str(wav_path),
        ], check=True, capture_output=True, timeout=60, **({'env': ff_env} if ff_env is not None else {}))
        rms = _audio_rms_summary(wav_path, sa, sb, fps)
        row = {
            'sample_id': f'intake_aud_{idx:02d}',
            'label': label,
            'path': str(wav_path.resolve()),
            'source_frames': [sa, sb],
            'start_s': round(float(Fraction(sa, fps)), 2),
            **rms,
        }
        if resolved_model is not None:
            try:
                from asr_evidence import transcribe_audio
                ares = transcribe_audio(wav_path, resolved_model)
                row['asr_hint'] = {
                    'language': ares['language'],
                    'language_probability': ares['language_probability'],
                    'text': ' '.join(s['text'] for s in ares['segments'] if s['text'])[:240],
                }
                if ares.get('language') and (ares.get('language_probability') or 0) >= 0.6:
                    detected_langs.add(ares['language'])
            except Exception as exc:
                row['asr_error'] = f'{type(exc).__name__}: {exc}'
        samples.append(row)

    body_frames = max(1, last_cue_end - first_cue_start)
    body_cov = round(cue_covered_frames / body_frames, 4)
    interp_hint = interpretation_evidence(samples, detected_langs, body_cov, internal_gaps, internal_gap_total_s)
    from category_router import recommend_profile_from_probe
    prof_rec = recommend_profile_from_probe(video, srt, cues=cues,
                                            has_interpretation_hint=interp_hint['likely_interpretation'])
    if interp_hint['large_gap_evidence'] and prof_rec['recommended_category'] == 'course' and interp_hint['state'] == 'unknown':
        prof_rec['conflicts'].append({'kind': 'course_with_large_untranslated_gaps',
                                      'options': ['present', 'absent'], 'note': '字幕长空档待听音，不能在缺 ASR 时确认口译状态'})
        prof_rec['needs_confirmation'] = True
    for conflict in prof_rec['conflicts']:
        conflict['source_windows'] = interp_hint['source_windows']
        conflict['subtitle_gaps'] = internal_gaps_sorted[:5]

    report = {
        'schema': 'intake-probe-v1',
        'video': {
            'path': str(video), 'frames': total_frames, 'fps': str(fps),
            'integer_cfr_ok': fps.denominator == 1, 'supported_cfr_ok': supported_cfr_rate(fps), 'duration_s': round(dur_s, 2),
            'resolution': resolution, 'single_stereo_ok': stereo_ok,
        },
        'subtitles': {
            'path': str(srt), 'cue_count': len(cues),
            'first_cue_start_frame': first_cue_start, 'opening_gap_s': opening_gap_s,
            'last_cue_end_frame': last_cue_end, 'closing_gap_s': closing_gap_s,
            'body_coverage_ratio': body_cov,
            'internal_gaps_ge_3s_count': len(internal_gaps),
            'internal_gaps_ge_3s_total_s': internal_gap_total_s,
            'largest_internal_gaps': internal_gaps_sorted[:5],
            'first_cues': cues[:3],
            'last_cues': cues[-2:],
        },
        'local_asr_model': str(resolved_model) if resolved_model else None,
        'audio_samples': samples,
        'advisory_interpretation_hint': interp_hint,
        'profile_recommendation': prof_rec,
        'conflicts': prof_rec['conflicts'],
        'needs_confirmation': prof_rec['needs_confirmation'],
        'intake_template': {
            'root': '<writable_project_parent_dir>',
            'clips': [{
                'video': str(video),
                'srt': str(srt),
                'date': 'YYYY-MM-DD',
                'date_reference': '<date source e.g. user/workbook>',
                'place': '<city/country>',
                'institution': '<institution>',
                'title': '<course_title>',
                'content': '演讲|问答|课程',
                'video_category': prof_rec['recommended_category'],
                'video_subprofile': prof_rec['recommended_subprofile'],
                'needs_confirmation': prof_rec['needs_confirmation'],
                'conflicts': prof_rec['conflicts'],
                'language': '中文',
                'interpretation': 'absent|present',
                'source_languages': {
                    'lecturer': {'code': 'zh', 'confirmed': False, 'evidence': '待听音核实'},
                    'subtitle': {'code': 'zh', 'confirmed': False, 'evidence': '待核对字幕语言'},
                },
            }],
        },
    }
    report_path = out_dir / 'intake-probe.json'
    _write_compact_json(report_path, report)
    return {'report': str(report_path), **report}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--video', type=Path, required=True)
    p.add_argument('--srt', type=Path, required=True)
    p.add_argument('--out-dir', type=Path, required=True)
    p.add_argument('--asr-model', default='auto')
    p.add_argument('--sample-seconds', type=float, default=10.0)
    p.add_argument('--full', action='store_true', help='Print full JSON report to stdout instead of compact summary')
    p.add_argument('--compact', action='store_true', help='Compatibility alias for default compact stdout')
    a = p.parse_args(argv)
    res = probe_intake(a.video, a.srt, a.out_dir, asr_model=a.asr_model, sample_seconds=a.sample_seconds)
    is_full = bool(a.full) and not bool(a.compact)
    if is_full:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        vid = res.get('video') or {}
        compact = {
            'report': res.get('report'),
            'schema': res.get('schema'),
            'needs_confirmation': res.get('needs_confirmation'),
            'conflicts': res.get('conflicts') or [],
            'profile_recommendation': res.get('profile_recommendation'),
            'video': {k: vid[k] for k in ('frames', 'fps', 'duration_s') if k in vid},
            'audio_samples_count': len(res.get('audio_samples') or []),
        }
        print(json.dumps(compact, ensure_ascii=False, separators=(',', ':')))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'intake_probe.py')
