#!/usr/bin/env python3
"""Export a completed RC19 headless fine-edit run to a native Kdenlive (.kdenlive) MLT XML project.

Built for comfortable multi-window review in Kdenlive (Apple Silicon / Windows / Linux):
  - A1: 100% bit-exact post-5.3 peak-capped & post-5.6 silence-spliced A1.wav (tall track height
        for clear giant waveform + real dB/LUFS audio mixer meters!)
  - V1: main return video clips
  - V2: audience cutaways
  - V3: 1920x1080 RGBA transparent flyer PNGs (5/1/2-min cadence via qtblend)
  - Native libass bilingual subtitles via MLT `avfilter.subtitles` pointing to staged burned.ass + fonts
    (plus sidecar final .srt copied alongside the project)
  - Colored timeline Guides (`kdenlive:docproperties.guides`) for every Green/Yellow/Pink/Red marker
"""
from argparse import ArgumentParser
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid
import wave
import xml.etree.ElementTree as ET


GUIDE_CATEGORY = {
    'Green': 3,   # green
    'Yellow': 2,  # yellow
    'Pink': 8,    # pink/magenta
    'Sky': 4,     # sky/cyan
    'Red': 6,     # red
    'Blue': 1,    # blue
}


def _frames_to_tc(frames, fps=50.0):
    secs = max(0.0, frames / float(fps))
    h = int(secs // 3600)
    rem = secs - h * 3600
    m = int(rem // 60)
    s = rem - m * 60
    return f'{h:02d}:{m:02d}:{s:06.3f}'


def _probe_frames(path, fps=50.0, ffprobe='ffprobe'):
    run_env = None
    if ffprobe == 'ffprobe':
        try:
            from fine_runtime import media_subprocess_env, resolve_media_binary
            ffprobe = resolve_media_binary('ffprobe')
            run_env = media_subprocess_env(bin_path=ffprobe)
        except Exception:
            pass
    out = subprocess.check_output([
        ffprobe, '-v', 'error',
        '-show_entries', 'format=duration:stream=codec_type,duration',
        '-of', 'json', str(path),
    ], timeout=30, env=run_env)
    info = json.loads(out.decode('utf-8', errors='replace'))
    dur = float((info.get('format') or {}).get('duration') or 0.0)
    if dur <= 0:
        for s in info.get('streams') or []:
            if s.get('duration'):
                dur = max(dur, float(s['duration']))
    return max(1, int(round(dur * fps)))


def _build_exact_final_a1_wav(state, snap, fps, out_wav):
    """Splice the exact post-5.3 peak-capped A1.wav by the 5.5/5.6 ripple cuts in ~0.4s."""
    out_wav = Path(out_wav).resolve()
    vol_res = (state.get('stages', {}).get('5.3_volume') or {}).get('result') or {}
    sil_res = (state.get('stages', {}).get('5.5_5.6_silence') or {}).get('result') or {}
    rest_res = (state.get('stages', {}).get('5.7_restore') or {}).get('result') or {}
    a1_ref = (vol_res.get('tracks') or {}).get('A1')
    bp_ref = sil_res.get('blue_plan')
    if not a1_ref or not bp_ref or rest_res.get('entries'):
        return None
    src_wav = Path(a1_ref['path'])
    bp = json.loads(Path(bp_ref['path']).read_text(encoding='utf-8'))
    if not src_wav.is_file():
        return None

    remove_frames = sorted(bp.get('remove_frames') or [])
    expected_frames = int(snap['main_frames'])

    with wave.open(str(src_wav), 'rb') as rf:
        nch = rf.getnchannels()
        sw = rf.getsampwidth()
        sr = rf.getframerate()
        total_samples = rf.getnframes()
        frame_bytes = nch * sw
        spf = Fraction(sr, int(round(fps)))
        pre_frames = int(round(total_samples / float(spf)))

        # Compute kept frame spans
        kept = []
        cur = 0
        for a, b in remove_frames:
            if a > cur:
                kept.append((cur, a))
            cur = max(cur, b)
        if pre_frames > cur:
            kept.append((cur, pre_frames))

        if out_wav.is_file():
            try:
                with wave.open(str(out_wav), 'rb') as ef:
                    if ef.getnframes() == int(round(expected_frames * float(spf))):
                        return out_wav
            except Exception:
                pass

        tmp_wav = out_wav.with_suffix('.tmp.wav')
        with wave.open(str(tmp_wav), 'wb') as wf:
            wf.setparams((nch, sw, sr, 0, 'NONE', 'not compressed'))
            written = 0
            for a, b in kept:
                s0 = int(round(a * float(spf)))
                s1 = min(total_samples, int(round(b * float(spf))))
                if s1 <= s0:
                    continue
                rf.setpos(s0)
                rem = s1 - s0
                while rem > 0:
                    chunk = min(rem, sr * 4)
                    wf.writeframesraw(rf.readframes(chunk))
                    written += chunk
                    rem -= chunk
            target_samples = int(round(expected_frames * float(spf)))
            if written < target_samples:
                wf.writeframesraw(b'\0' * ((target_samples - written) * frame_bytes))
        os.replace(tmp_wav, out_wav)
    return out_wav


def _prop(parent, name, value):
    el = ET.SubElement(parent, 'property', {'name': name})
    el.text = str(value)
    return el


def _srt_tc_to_ass(tc_str):
    """Convert SRT timestamp 'HH:MM:SS,mmm' to ASS 'H:MM:SS.cc'."""
    hms, ms = tc_str.strip().replace('.', ',').split(',')
    h, m, s = [int(x) for x in hms.split(':')]
    total_cs = int(round(((h * 3600 + m * 60 + s) * 1000 + int(ms)) / 10.0))
    ah = total_cs // 360000
    rem = total_cs % 360000
    am = rem // 6000
    rem %= 6000
    asec = rem // 100
    acs = rem % 100
    return f'{ah}:{am:02d}:{asec:02d}.{acs:02d}'


def _has_cjk(text):
    return any('\u4e00' <= ch <= '\u9fff' for ch in text)


def _has_tamil(text):
    return any('\u0b80' <= ch <= '\u0bff' for ch in text)


def _write_kdenlive_ass(final_srt, out_ass, *, width=1920, height=1080):
    """Generate Kdenlive 26.08 native `<project>.kdenlive.ass` bilingual subtitle track."""
    raw = Path(final_srt).read_text(encoding='utf-8-sig')
    blocks = [b.strip() for b in raw.replace('\r\n', '\n').split('\n\n') if b.strip()]
    events = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.split('\n') if ln.strip()]
        if len(lines) < 3 or '-->' not in lines[1]:
            continue
        t0, t1 = [x.strip() for x in lines[1].split('-->', 1)]
        start_ass = _srt_tc_to_ass(t0)
        end_ass = _srt_tc_to_ass(t1)
        body_lines = lines[2:]
        styled = []
        for idx, ln in enumerate(body_lines):
            safe = ln.replace('{', '｛').replace('}', '｝')
            if _has_cjk(safe) and idx == len(body_lines) - 1 and len(body_lines) >= 2:
                styled.append(r'{\fnHiragino Sans GB\fs40}' + safe)
            elif _has_tamil(safe):
                styled.append(r'{\fnTamil Sangam MN\fs42}' + safe)
            elif _has_cjk(safe):
                styled.append(r'{\fnHiragino Sans GB\fs42}' + safe)
            else:
                styled.append(r'{\fnHelvetica Neue\fs46}' + safe)
        text = r'\N'.join(styled)
        events.append(f'Dialogue: 0,{start_ass},{end_ass},Default,,0,0,0,,{text}')

    ass_content = '\n'.join([
        '[Script Info]',
        '; Script generated by Kdenlive 26.08.3',
        f'LayoutResX: {width}',
        f'LayoutResY: {height}',
        f'PlayResX: {width}',
        f'PlayResY: {height}',
        'ScaledBorderAndShadow: yes',
        'ScriptType: v4.00+',
        'WrapStyle: 0',
        'YCbCr Matrix: None',
        '',
        '[Kdenlive Extradata]',
        'MaxLayer: 0',
        'DefaultStyles: Default',
        '',
        '[V4+ Styles]',
        'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding',
        'Style: Default,Helvetica Neue,46.00,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100.00,100.00,0.00,0.00,1,2.50,1.50,2,60,60,36,1',
        '',
        '[Events]',
        'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text',
        *events,
        '',
    ])
    Path(out_ass).write_text(ass_content, encoding='utf-8')
    return len(events)


def export_run_to_kdenlive(run_dir, output_kdenlive, *, ffprobe='ffprobe'):
    run_dir = Path(run_dir).resolve()
    output_kdenlive = Path(output_kdenlive).resolve()
    output_kdenlive.parent.mkdir(parents=True, exist_ok=True)

    state = json.loads((run_dir / 'state.json').read_text(encoding='utf-8'))
    ov = (state.get('stages', {}).get('5.11_5.12_overlays') or {}).get('result')
    if not ov:
        raise ValueError(f'Run {run_dir} has no completed 5.11_5.12_overlays stage')

    snap = json.loads(Path(ov['snapshot']['path']).read_text(encoding='utf-8'))
    plan = json.loads(Path(ov['plan']['path']).read_text(encoding='utf-8'))
    burned_ass = Path(ov['burned']['path']).resolve()
    final_srt = Path(ov['subtitle']['path']).resolve()

    rate_fr = Fraction(str((snap.get('settings') or {}).get('timelineFrameRate') or '50'))
    fps = float(rate_fr)
    width = int((snap.get('settings') or {}).get('timelineResolutionWidth') or 1920)
    height = int((snap.get('settings') or {}).get('timelineResolutionHeight') or 1080)
    total_frames = int(snap['main_frames'])
    total_out = _frames_to_tc(max(0, total_frames - 1), fps)

    # 1) Build exact post-5.3/5.6 peak-capped A1.wav + stage fonts + sidecar ASS/SRT
    assets_dir = output_kdenlive.parent / (output_kdenlive.stem + '-assets')
    assets_dir.mkdir(parents=True, exist_ok=True)
    exact_a1 = _build_exact_final_a1_wav(state, snap, fps, assets_dir / 'A1-exact.wav')

    fonts_dir = assets_dir / 'fonts'
    fonts_dir.mkdir(exist_ok=True)
    for fp in plan.get('fonts') or []:
        src = Path(fp)
        if src.is_file():
            dst = fonts_dir / src.name
            if not dst.exists():
                try:
                    os.symlink(src, dst)
                except OSError:
                    shutil.copy2(src, dst)

    staged_ass = assets_dir / 'subtitles.ass'
    shutil.copy2(burned_ass, staged_ass)
    sidecar_srt = output_kdenlive.with_suffix('.kdenlive.srt')
    sidecar_ass = output_kdenlive.with_suffix('.kdenlive.ass')
    subtitle_cues = 0
    if final_srt.is_file():
        shutil.copy2(final_srt, sidecar_srt)
        subtitle_cues = _write_kdenlive_ass(final_srt, sidecar_ass, width=width, height=height)

    # 2) Build MLT XML tree
    mlt = ET.Element('mlt', {
        'LC_NUMERIC': 'C',
        'producer': 'main_bin',
        'version': '7.43.0',
        'root': str(output_kdenlive.parent),
    })
    ET.SubElement(mlt, 'profile', {
        'description': f'HD {height}p {int(round(fps))} fps',
        'width': str(width),
        'height': str(height),
        'progressive': '1',
        'sample_aspect_num': '1',
        'sample_aspect_den': '1',
        'display_aspect_num': '16',
        'display_aspect_den': '9',
        'frame_rate_num': str(rate_fr.numerator),
        'frame_rate_den': str(rate_fr.denominator),
        'colorspace': '709',
    })

    # Reserve kdenlive:id=3 for the main sequence tractor (matching Kdenlive 1.1 convention)
    seq_uuid = '{' + str(uuid.uuid4()) + '}'
    bin_producers = []
    bin_id_by_path = {}
    media_frames_cache = {}
    next_kid = 4

    def register_bin(path, *, is_image=False, clip_type=0, length_frames=None):
        nonlocal next_kid
        p = str(Path(path).resolve())
        if p in bin_id_by_path:
            return bin_id_by_path[p]
        kid = str(next_kid)
        next_kid += 1
        pid = f'producer_bin_{kid}'
        if is_image:
            lf = max(total_frames, int(length_frames or 25000))
        else:
            if p not in media_frames_cache:
                media_frames_cache[p] = _probe_frames(p, fps=fps, ffprobe=ffprobe)
            lf = max(media_frames_cache[p], int(length_frames or 0))
        bin_id_by_path[p] = (pid, kid, lf, is_image, clip_type)
        bin_producers.append((pid, kid, p, lf, is_image, clip_type))
        return bin_id_by_path[p]

    # Collect media from V1, active V3 (cutaways within main program), flyers, and A1
    v1_clips = sorted([c for c in snap['tracks']['video'] if c['track'] == 1], key=lambda c: c['start'])
    v3_clips = sorted([c for c in snap['tracks']['video'] if c['track'] == 3 and c['start'] < total_frames], key=lambda c: c['start'])
    for c in v1_clips + v3_clips:
        register_bin(c['path'], is_image=False, clip_type=0)

    role_images = plan.get('role_images') or {}
    flyer_clips = []
    for tclip in plan.get('clips') or []:
        kind = tclip.get('kind')
        img_ref = role_images.get(kind)
        img_path = img_ref.get('path') if isinstance(img_ref, dict) else img_ref
        if img_path and Path(img_path).is_file():
            a_f, b_f = tclip['frames']
            if b_f > a_f:
                register_bin(img_path, is_image=True, clip_type=5, length_frames=max(total_frames, b_f - a_f + 50))
                flyer_clips.append((a_f, b_f, str(Path(img_path).resolve())))

    if exact_a1 and exact_a1.is_file():
        register_bin(exact_a1, is_image=False, clip_type=1, length_frames=total_frames)

    def emit_producer(pid, kid, path, lf, is_image, clip_type, *, audio_only=False, video_only=False):
        pr = ET.SubElement(mlt, 'producer', {
            'id': pid,
            'in': '00:00:00.000',
            'out': _frames_to_tc(max(0, lf - 1), fps),
        })
        _prop(pr, 'length', lf)
        _prop(pr, 'eof', 'pause')
        _prop(pr, 'resource', path)
        if is_image:
            _prop(pr, 'ttl', 1)
            _prop(pr, 'aspect_ratio', 1)
            _prop(pr, 'mlt_service', 'qimage')
            _prop(pr, 'kdenlive:duration', _frames_to_tc(lf, fps))
        else:
            _prop(pr, 'mlt_service', 'avformat')
        _prop(pr, 'kdenlive:clip_type', clip_type)
        _prop(pr, 'kdenlive:folderid', -1)
        _prop(pr, 'kdenlive:id', kid)
        if audio_only:
            _prop(pr, 'xml', 'was here')
            _prop(pr, 'set.test_audio', 0)
            _prop(pr, 'set.test_image', 1)
        elif video_only:
            _prop(pr, 'xml', 'was here')
            _prop(pr, 'set.test_audio', 1)
            _prop(pr, 'set.test_image', 0)
        return pr

    # Emit Bin producers
    for pid, kid, path, lf, is_image, clip_type in bin_producers:
        emit_producer(pid, kid, path, lf, is_image, clip_type)

    # Build Guides JSON for Kdenlive 1.1 sequence ruler markers
    guides = []
    for frame_str, m in sorted((snap.get('markers') or {}).items(), key=lambda kv: int(kv[0])):
        color = m.get('color', '')
        note = m.get('note') or m.get('name') or color or 'Marker'
        dur_f = int(m.get('duration') or 1)
        guides.append({
            'comment': f'{note} ({dur_f}f)' if dur_f > 1 else str(note),
            'pos': int(frame_str),
            'type': GUIDE_CATEGORY.get(color, 0),
        })

    # black_track producer (Kdenlive 1.1 requires kdenlive:playlistid=black_track)
    bt = ET.SubElement(mlt, 'producer', {'id': 'black_track', 'in': '00:00:00.000', 'out': total_out})
    _prop(bt, 'length', 2147483647)
    _prop(bt, 'eof', 'continue')
    _prop(bt, 'resource', 'black')
    _prop(bt, 'aspect_ratio', 1)
    _prop(bt, 'mlt_service', 'color')
    _prop(bt, 'kdenlive:playlistid', 'black_track')
    _prop(bt, 'mlt_image_format', 'rgba')
    _prop(bt, 'set.test_audio', 0)

    # Helper to emit a timeline track (pair of playlists + tractor)
    track_tractors = []
    filter_counter = [0]

    def next_fid():
        fid = f'filter{filter_counter[0]}'
        filter_counter[0] += 1
        return fid

    def populate_playlist(pl, entries, *, is_audio=False):
        if is_audio:
            _prop(pl, 'kdenlive:audio_track', 1)
        cursor = 0
        for start_f, end_f, prod_id, kid, src_in_f in entries:
            if end_f <= start_f:
                continue
            if start_f > cursor:
                ET.SubElement(pl, 'blank', {'length': _frames_to_tc(start_f - cursor, fps)})
                cursor = start_f
            dur_f = end_f - start_f
            entry = ET.SubElement(pl, 'entry', {
                'producer': prod_id,
                'in': _frames_to_tc(src_in_f, fps),
                'out': _frames_to_tc(src_in_f + dur_f - 1, fps),
            })
            _prop(entry, 'kdenlive:id', kid)
            cursor = end_f

    def add_track(idx, name, entries, *, is_audio=False, height_px=75):
        pl_a = ET.SubElement(mlt, 'playlist', {'id': f'playlist{idx * 2}'})
        populate_playlist(pl_a, entries, is_audio=is_audio)
        pl_b = ET.SubElement(mlt, 'playlist', {'id': f'playlist{idx * 2 + 1}'})
        if is_audio:
            _prop(pl_b, 'kdenlive:audio_track', 1)
        tr = ET.SubElement(mlt, 'tractor', {'id': f'tractor{idx}', 'in': '00:00:00.000', 'out': total_out})
        if is_audio:
            _prop(tr, 'kdenlive:audio_track', 1)
        _prop(tr, 'kdenlive:track_name', name)
        _prop(tr, 'kdenlive:trackheight', height_px)
        _prop(tr, 'kdenlive:timeline_active', 1)
        _prop(tr, 'kdenlive:collapsed', 0)
        hide = 'video' if is_audio else 'audio'
        ET.SubElement(tr, 'track', {'hide': hide, 'producer': f'playlist{idx * 2}'})
        ET.SubElement(tr, 'track', {'hide': hide, 'producer': f'playlist{idx * 2 + 1}'})
        if is_audio:
            f_vol = ET.SubElement(tr, 'filter', {'id': next_fid()})
            _prop(f_vol, 'window', 75); _prop(f_vol, 'max_gain', '20dB')
            _prop(f_vol, 'mlt_service', 'volume'); _prop(f_vol, 'internal_added', 237); _prop(f_vol, 'disable', 1)
            f_pan = ET.SubElement(tr, 'filter', {'id': next_fid()})
            _prop(f_pan, 'channel', -1); _prop(f_pan, 'mlt_service', 'panner')
            _prop(f_pan, 'internal_added', 237); _prop(f_pan, 'start', '0.5'); _prop(f_pan, 'disable', 1)
            f_lvl = ET.SubElement(tr, 'filter', {'id': next_fid()})
            _prop(f_lvl, 'iec_scale', 0); _prop(f_lvl, 'mlt_service', 'audiolevel')
            _prop(f_lvl, 'peak', 1); _prop(f_lvl, 'disable', 1)
        track_tractors.append((f'tractor{idx}', is_audio))

    # Track 0: A1 (100% EXACT peak-capped WAV, tall 120px track height for giant clear waveform!)
    a1_entries = []
    if exact_a1 and exact_a1.is_file():
        _, kid, lf, is_img, ctype = bin_id_by_path[str(exact_a1)]
        a1_prod = f'producer_a1_{kid}'
        emit_producer(a1_prod, kid, str(exact_a1), lf, is_img, ctype, audio_only=True)
        a1_entries.append((0, total_frames, a1_prod, kid, 0))
    add_track(0, 'A1-精准音量', a1_entries, is_audio=True, height_px=120)

    # Track 1: V1 (Main return video)
    v1_prods = {}
    v1_entries = []
    for c in v1_clips:
        p = str(Path(c['path']).resolve())
        _, kid, lf, is_img, ctype = bin_id_by_path[p]
        if p not in v1_prods:
            pid = f'producer_v1_{kid}'
            emit_producer(pid, kid, p, lf, is_img, ctype, video_only=True)
            v1_prods[p] = pid
        v1_entries.append((c['start'], c['end'], v1_prods[p], kid, max(0, int(c.get('src', 0)))))
    add_track(1, 'V1-主画面', v1_entries, is_audio=False, height_px=75)

    # Track 2: V2 (Audience cutaways)
    v2_prods = {}
    v2_entries = []
    for c in v3_clips:
        p = str(Path(c['path']).resolve())
        _, kid, lf, is_img, ctype = bin_id_by_path[p]
        if p not in v2_prods:
            pid = f'producer_v2_{kid}'
            emit_producer(pid, kid, p, lf, is_img, ctype, video_only=True)
            v2_prods[p] = pid
        v2_entries.append((c['start'], c['end'], v2_prods[p], kid, max(0, int(c.get('src', 0)))))
    add_track(2, 'V2-观众补镜', v2_entries, is_audio=False, height_px=65)

    # Track 3: V3 (Transparent 1920x1080 RGBA flyers)
    v3_prods = {}
    v3_entries = []
    for a_f, b_f, p in flyer_clips:
        _, kid, lf, is_img, ctype = bin_id_by_path[p]
        if p not in v3_prods:
            pid = f'producer_v3_{kid}'
            emit_producer(pid, kid, p, lf, is_img, ctype, video_only=True)
            v3_prods[p] = pid
        v3_entries.append((a_f, b_f, v3_prods[p], kid, 0))
    add_track(3, 'V3-飞标', v3_entries, is_audio=False, height_px=55)

    # Kdenlive 1.1 Sequence tractor combining black_track + A1 + V1 + V2 + V3 + libass bilingual subtitles
    master = ET.SubElement(mlt, 'tractor', {'id': seq_uuid, 'in': '00:00:00.000', 'out': total_out})
    _prop(master, 'kdenlive:uuid', seq_uuid)
    _prop(master, 'kdenlive:clipname', output_kdenlive.stem)
    _prop(master, 'kdenlive:sequenceproperties.hasAudio', 1)
    _prop(master, 'kdenlive:sequenceproperties.hasVideo', 1)
    _prop(master, 'kdenlive:sequenceproperties.activeTrack', 1)
    _prop(master, 'kdenlive:sequenceproperties.tracksCount', len(track_tractors))
    _prop(master, 'kdenlive:sequenceproperties.tracks', len(track_tractors))
    _prop(master, 'kdenlive:sequenceproperties.documentuuid', seq_uuid)
    _prop(master, 'kdenlive:duration', _frames_to_tc(total_frames, fps))
    _prop(master, 'kdenlive:maxduration', total_frames)
    _prop(master, 'kdenlive:producer_type', 17)
    _prop(master, 'kdenlive:id', 3)
    _prop(master, 'kdenlive:clip_type', 0)
    _prop(master, 'kdenlive:folderid', -1)
    _prop(master, 'kdenlive:markers', '[]')
    _prop(master, 'kdenlive:sequenceproperties.audioTarget', 0)
    _prop(master, 'kdenlive:sequenceproperties.videoTarget', 1)
    _prop(master, 'kdenlive:sequenceproperties.verticalzoom', 1)
    _prop(master, 'kdenlive:sequenceproperties.zonein', 0)
    _prop(master, 'kdenlive:sequenceproperties.zoneout', min(75, total_frames))
    _prop(master, 'kdenlive:sequenceproperties.zoom', 7)
    _prop(master, 'kdenlive:sequenceproperties.groups', '[]')
    _prop(master, 'kdenlive:sequenceproperties.guides', json.dumps(guides, ensure_ascii=False))
    _prop(master, 'kdenlive:sequenceproperties.subtitlesList', json.dumps(
        [{'file': str(sidecar_ass), 'id': 0, 'name': '双语字幕'}], ensure_ascii=False
    ))
    _prop(master, 'kdenlive:sequenceproperties.activeSubtitleIndex', 0)
    _prop(master, 'kdenlive:sequenceproperties.globalSubtitleStyles', '[]')
    _prop(master, 'kdenlive:sequenceproperties.hasAudio', 1)
    _prop(master, 'kdenlive:sequenceproperties.hasVideo', 1)
    _prop(master, 'kdenlive:sequenceproperties.position', 0)
    _prop(master, 'kdenlive:sequenceproperties.scrollPos', 0)
    _prop(master, 'kdenlive:sequenceproperties.disablepreview', 0)
    _prop(master, 'kdenlive:monitorPosition', 0)

    ET.SubElement(master, 'track', {'producer': 'black_track'})
    for tid, _ in track_tractors:
        ET.SubElement(master, 'track', {'producer': tid})

    for idx, (_, is_audio) in enumerate(track_tractors, 1):
        tr = ET.SubElement(master, 'transition', {'id': f'transition{idx - 1}'})
        _prop(tr, 'a_track', 0)
        _prop(tr, 'b_track', idx)
        if is_audio:
            _prop(tr, 'mlt_service', 'mix')
            _prop(tr, 'kdenlive_id', 'mix')
            _prop(tr, 'internal_added', 237)
            _prop(tr, 'always_active', 1)
            _prop(tr, 'accepts_blanks', 1)
            _prop(tr, 'sum', 1)
        else:
            _prop(tr, 'compositing', 0)
            _prop(tr, 'distort', 0)
            _prop(tr, 'rotate_center', 0)
            _prop(tr, 'mlt_service', 'qtblend')
            _prop(tr, 'kdenlive_id', 'qtblend')
            _prop(tr, 'internal_added', 237)
            _prop(tr, 'always_active', 1)

    # Native Kdenlive 26.08 bilingual subtitle filter pointing to `<project>.kdenlive.ass`
    f_sub = ET.SubElement(master, 'filter', {'id': next_fid()})
    _prop(f_sub, 'mlt_service', 'avfilter.subtitles')
    _prop(f_sub, 'av.filename', str(sidecar_ass))
    _prop(f_sub, 'av.alpha', 1)
    _prop(f_sub, 'internal_added', 237)

    # Master audio mixer controls & level meter
    f_mv = ET.SubElement(master, 'filter', {'id': next_fid()})
    _prop(f_mv, 'window', 75); _prop(f_mv, 'max_gain', '20dB')
    _prop(f_mv, 'mlt_service', 'volume'); _prop(f_mv, 'internal_added', 237); _prop(f_mv, 'disable', 1)
    f_mp = ET.SubElement(master, 'filter', {'id': next_fid()})
    _prop(f_mp, 'channel', -1); _prop(f_mp, 'mlt_service', 'panner')
    _prop(f_mp, 'internal_added', 237); _prop(f_mp, 'start', '0.5'); _prop(f_mp, 'disable', 1)
    f_ml = ET.SubElement(master, 'filter', {'id': next_fid()})
    _prop(f_ml, 'iec_scale', 0); _prop(f_ml, 'mlt_service', 'audiolevel')
    _prop(f_ml, 'dbpeak', 1); _prop(f_ml, 'disable', 1)

    # main_bin playlist (Kdenlive 1.1 format — placed after sequence tractor!)
    guide_cats = [
        {'color': '#9b59b6', 'comment': 'Other', 'index': 0},
        {'color': '#3daee9', 'comment': 'Blue', 'index': 1},
        {'color': '#fdbc4b', 'comment': 'Yellow Jump-Cut', 'index': 2},
        {'color': '#1cdc9a', 'comment': 'Green Applause', 'index': 3},
        {'color': '#c9ce3b', 'comment': 'Category 5', 'index': 4},
        {'color': '#f39c1f', 'comment': 'Category 6', 'index': 5},
        {'color': '#da4453', 'comment': 'Red Pending', 'index': 6},
        {'color': '#f47750', 'comment': 'Category 8', 'index': 7},
        {'color': '#e84393', 'comment': 'Pink Flash-Cut', 'index': 8},
    ]
    main_bin = ET.SubElement(mlt, 'playlist', {'id': 'main_bin'})
    _prop(main_bin, 'kdenlive:docproperties.audioChannels', 2)
    _prop(main_bin, 'kdenlive:docproperties.documentid', str(int(uuid.uuid4().int % 10**13)))
    _prop(main_bin, 'kdenlive:docproperties.enableproxy', 0)
    _prop(main_bin, 'kdenlive:docproperties.guidesCategories', json.dumps(guide_cats, ensure_ascii=False))
    _prop(main_bin, 'kdenlive:docproperties.kdenliveversion', '26.08.3')
    _prop(main_bin, 'kdenlive:docproperties.profile', f'atsc_{height}p_{int(round(fps))}')
    _prop(main_bin, 'kdenlive:docproperties.seekOffset', 30000)
    _prop(main_bin, 'kdenlive:docproperties.uuid', seq_uuid)
    _prop(main_bin, 'kdenlive:docproperties.version', '1.1')
    _prop(main_bin, 'kdenlive:expandedFolders', '')
    _prop(main_bin, 'kdenlive:binZoom', 4)
    _prop(main_bin, 'kdenlive:documentnotes', '')
    _prop(main_bin, 'kdenlive:docproperties.opensequences', seq_uuid)
    _prop(main_bin, 'kdenlive:docproperties.activetimeline', seq_uuid)
    _prop(main_bin, 'xml_retain', 1)
    for pid, _, _, lf, _, _ in bin_producers:
        ET.SubElement(main_bin, 'entry', {
            'producer': pid, 'in': '00:00:00.000', 'out': _frames_to_tc(max(0, lf - 1), fps),
        })
    ET.SubElement(main_bin, 'entry', {'producer': seq_uuid, 'in': '00:00:00.000', 'out': total_out})

    # Outer project tractor (required by Kdenlive 1.1)
    proj_tr = ET.SubElement(mlt, 'tractor', {'id': 'tractor_project', 'in': '00:00:00.000', 'out': total_out})
    _prop(proj_tr, 'kdenlive:projectTractor', 1)
    ET.SubElement(proj_tr, 'track', {'producer': seq_uuid, 'in': '00:00:00.000', 'out': total_out})

    ET.indent(mlt, space=' ')
    xml_text = "<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(mlt, encoding='unicode') + '\n'
    output_kdenlive.write_text(xml_text, encoding='utf-8')
    return {
        'kdenlive': str(output_kdenlive),
        'sidecar_ass': str(sidecar_ass),
        'sidecar_srt': str(sidecar_srt),
        'subtitle_cues': subtitle_cues,
        'exact_a1_wav': str(exact_a1) if exact_a1 else None,
        'fps': fps,
        'duration_minutes': round((total_frames / fps) / 60.0, 2),
        'v1_clips': len(v1_entries),
        'v2_cutaways': len(v2_entries),
        'v3_flyers': len(v3_entries),
        'guides': len(guides),
    }


def main():
    p = ArgumentParser(description=__doc__)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--ffprobe', default='ffprobe')
    args = p.parse_args()
    print(json.dumps(export_run_to_kdenlive(args.run, args.output, ffprobe=args.ffprobe), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
