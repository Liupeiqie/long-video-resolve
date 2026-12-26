"""Headless speech-based silence classification and auditable ripple planning."""
from fractions import Fraction
import math
from pathlib import Path
import subprocess
import wave

import numpy as np

from fine_runtime import require, bound_file, fingerprint, load, media_subprocess_env, obs, resolve_media_binary
from fine_media import true_ranges
from fine_silence import predict
from fine_timeline import rate_of
from fine_audio_rules import PADDING_MS

LEGACY_POLICY = 'headless-caption-empty-tail6-v1'
POLICY = 'headless-rough-cue-audio-v8'
REVIEW_POLICIES = (POLICY, 'headless-caption-empty-tail6-v7', 'headless-caption-empty-tail6-v6', 'headless-caption-empty-tail6-v5',
                   'headless-caption-empty-tail6-v4', 'headless-caption-empty-tail6-v3',
                   'headless-caption-empty-tail6-v2', LEGACY_POLICY)
EVENT_KINDS = {'laughter', 'applause', 'interaction', 'chanting', 'insert'}
POST_INSERT_SILENCE_KINDS = {'chanting', 'insert'}
SPEECH_CACHE_VALIDATION = 1
RIPPLE_MARKER_POLICY = 'remove-processed-blue-v1'
VAD_RATE = 16000
VAD_OPTIONS = dict(threshold=.55, min_speech_duration_ms=80,
                   min_silence_duration_ms=100, speech_pad_ms=0)
DEAD_SILENCE_MAX_RMS_DBFS = -50.0
DEAD_SILENCE_EDGE_MIN_MS = 300
DEAD_SILENCE_ISOLATED_MAX_MS = 200


def frame_rms_dbfs(pcm_path, rate, frame_count):
    """Measure per-frame stereo-safe RMS in dBFS across a 16-bit or 32-bit PCM WAV."""
    rate = Fraction(rate)
    require(type(frame_count) is int and frame_count > 0 and rate > 0, '帧数或帧率无效')
    with wave.open(str(pcm_path), 'rb') as wav:
        sr = wav.getframerate()
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        n = wav.getnframes()
        require(wav.getcomptype() == 'NONE' and width in (2, 4) and channels >= 1,
                '死静音检测仅支持无压缩 16-bit/32-bit PCM WAV')
        raw = wav.readframes(n)
    dtype = '<i2' if width == 2 else '<i4'
    fullscale = float(1 << (8 * width - 1))
    pcm = np.frombuffer(raw, dtype=dtype).reshape(-1, channels).astype(np.float64) / fullscale
    edges = np.rint(np.arange(frame_count + 1) * float(Fraction(sr, rate))).astype(int)
    edges = np.clip(edges, 0, len(pcm))
    counts = np.diff(edges)
    # Per-channel mean square avoids phase-cancelling opposite-phase stereo signals.
    power = np.square(pcm).mean(axis=1)
    prefix = np.empty(len(power) + 1, dtype=np.float64)
    prefix[0] = 0.0
    np.cumsum(power, out=prefix[1:])
    sums = prefix[edges[1:]] - prefix[edges[:-1]]
    mean_power = np.where(counts > 0, sums / np.maximum(counts, 1), 0.0)
    rms = np.sqrt(np.maximum(mean_power, 0.0))
    return 20.0 * np.log10(np.maximum(rms, 1e-6))


def _bridge_isolated_non_vad_spikes(dead_mask, vad_mask, max_spike_frames, *, min_flank_frames=None):
    """Bridge short non-VAD noise/click spikes (<= max_spike_frames) flanked on BOTH sides by >= min_flank_frames dead silence."""
    result = dead_mask.copy()
    n = len(result)
    if max_spike_frames <= 0 or n < 3:
        return result
    flank = max_spike_frames if min_flank_frames is None else max(1, int(min_flank_frames))
    i = 0
    while i < n:
        if result[i]:
            i += 1
            continue
        j = i
        while j < n and not result[j]:
            j += 1
        if (j - i) <= max_spike_frames and i >= flank and (n - j) >= flank:
            if result[i - flank:i].all() and result[j:j + flank].all():
                if vad_mask is None or not vad_mask[i:j].any():
                    result[i:j] = True
        i = j
    return result


def trim_dead_silence_edges(start, end, rms_dbfs, rate, *, vad_core=None,
                            min_edge_silence_ms=DEAD_SILENCE_EDGE_MIN_MS,
                            max_rms_dbfs=DEAD_SILENCE_MAX_RMS_DBFS,
                            isolated_max_ms=DEAD_SILENCE_ISOLATED_MAX_MS,
                            pad_start_frames=None, pad_end_frames=6):
    """Retract leading/trailing dead silence from a cue or span without clipping speech."""
    rate = Fraction(rate)
    require(0 <= start < end <= len(rms_dbfs), '静音回缩范围越界')
    if pad_start_frames is None:
        pad_start_frames = math.ceil(rate * Fraction(PADDING_MS, 1000))
    min_edge_frames = math.ceil(rate * Fraction(min_edge_silence_ms, 1000))
    max_spike_frames = math.ceil(rate * Fraction(isolated_max_ms, 1000))
    seg_rms = rms_dbfs[start:end]
    seg_vad = vad_core[start:end] if vad_core is not None else None
    dead = seg_rms <= max_rms_dbfs
    if seg_vad is not None:
        dead = dead & (~seg_vad)
    dead = _bridge_isolated_non_vad_spikes(dead, seg_vad, max_spike_frames)
    active = np.flatnonzero(~dead)
    if len(active) == 0:
        return start, end, {
            'all_silent': True, 'trimmed_start': False, 'trimmed_end': False,
            'removed_head_frames': 0, 'removed_tail_frames': 0,
        }
    first_active = int(active[0])
    last_active = int(active[-1])
    new_start, new_end = start, end
    if first_active >= min_edge_frames:
        new_start = max(start, start + first_active - pad_start_frames)
    tail_silent = (end - start) - 1 - last_active
    if tail_silent >= min_edge_frames:
        new_end = min(end, start + last_active + 1 + pad_end_frames)
    if new_start >= new_end:
        new_start, new_end = start, end
    return new_start, new_end, {
        'all_silent': False,
        'trimmed_start': new_start > start,
        'trimmed_end': new_end < end,
        'removed_head_frames': new_start - start,
        'removed_tail_frames': end - new_end,
    }


def speech_scan(runtime, snapshot, a1):
    """Use the same full A1 scan for silence cuts and the tail check."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    import importlib.metadata

    rate = rate_of(snapshot)
    # The legacy cache key still describes the same A1 scan and VAD settings.
    basis = {'policy': LEGACY_POLICY, 'candidate_fingerprint': snapshot['fingerprint'], 'A1': a1,
             'frames': [0, snapshot['main_frames']], 'sample_rate': VAD_RATE,
             'vad_options': VAD_OPTIONS, 'faster_whisper': importlib.metadata.version('faster-whisper')}
    path = runtime.run / 'silence' / f'a1-speech-{obs.digest(basis)}.json'
    cached = obs.load(path)
    if isinstance(cached, dict) and cached.get('basis') == basis:
        speech = cached.get('speech')
        if cached.get('digest') == obs.digest(speech):
            try:
                speech_intervals(snapshot, speech)
            except ValueError:
                pass
            else:
                return path, speech

    ffmpeg = resolve_media_binary('ffmpeg')
    data = subprocess.check_output([ffmpeg, '-nostdin', '-v', 'error', '-i', str(bound_file(a1)),
                                    '-map', '0:a:0', '-ac', '1', '-ar', str(VAD_RATE),
                                    '-f', 's16le', '-'],
                                   env=media_subprocess_env(bin_path=ffmpeg))
    signal = np.frombuffer(data, dtype='<i2').astype(np.float32) / 32768
    expected = round(Fraction(snapshot['main_frames'] * VAD_RATE, rate))
    require(abs(len(signal) - expected) <= 1, 'A1 VAD PCM does not span the current main timeline')
    speech = get_speech_timestamps(signal, VadOptions(**VAD_OPTIONS))
    speech_intervals(snapshot, speech)
    obs.atomic(path, {'basis': basis, 'speech': speech, 'digest': obs.digest(speech)})
    return path, speech


def speech_intervals(snapshot, speech):
    require(isinstance(speech, list) and all(isinstance(row, dict) for row in speech),
            'Invalid A1 VAD sample intervals')
    rows = [(row.get('start'), row.get('end')) for row in speech]
    limit = math.ceil(Fraction(snapshot['main_frames'] * VAD_RATE, rate_of(snapshot))) + 1
    require(all(type(a) is int and type(b) is int and 0 <= a < b <= limit
                for a, b in rows) and all(b <= c for (_, b), (c, _) in zip(rows, rows[1:])),
            'Invalid A1 VAD sample intervals')
    return rows


def speech_frames(snapshot, speech):
    rate = rate_of(snapshot)
    extent = snapshot['main_frames']
    rows = speech_intervals(snapshot, speech)
    # The local review uses 160 ms and 200 ms to identify short isolated sounds.
    # A brief detection near verified speech remains part of the speech range.
    core, isolated = [], []
    for index, (a, b) in enumerate(rows):
        previous = rows[index - 1][1] if index else a - 3200
        following = rows[index + 1][0] if index + 1 < len(rows) else b + 3200
        if b - a <= 2560 and min(a - previous, following - b) >= 3200:
            isolated.append([a, b])
            continue
        start = math.floor(Fraction(a, VAD_RATE) * rate)
        end = min(extent, math.ceil(Fraction(b, VAD_RATE) * rate))
        if start < end:
            core.append([start, end])
    return core, isolated


def silence_boundaries(snapshot, speech, rough_groups, *, excluded_spans=()):
    extent = snapshot['main_frames']
    padding = math.ceil(rate_of(snapshot) * Fraction(PADDING_MS, 1000))
    core, isolated = speech_frames(snapshot, speech)
    excl = [(int(a), int(b)) for a, b in (excluded_spans or ()) if int(a) < int(b)]

    def _in_excl(a, b):
        return any(ea < b and a < eb for ea, eb in excl)

    blocked = np.zeros(extent, dtype=bool)
    for group in rough_groups:
        start, end = group['frames']
        require(0 <= start < end <= extent, '粗剪字幕音频保护范围越界')
        blocked[start:end] = True
    for start, end in core:
        pieces = [(start, end)]
        for ea, eb in excl:
            nxt = []
            for pa, pb in pieces:
                if eb <= pa or pb <= ea:
                    nxt.append((pa, pb))
                else:
                    if pa < ea:
                        nxt.append((pa, ea))
                    if eb < pb:
                        nxt.append((eb, pb))
            pieces = nxt
        for pa, pb in pieces:
            blocked[max(0, pa-padding):min(extent, pb+6)] = True
    for row in snapshot['tracks']['subtitle']:
        if _in_excl(row['start'], row['end']):
            continue
        blocked[row['start']:min(extent, row['end']+6)] = True
    for ea, eb in excl:
        blocked[max(0, ea):min(extent, eb)] = False
    return core, isolated, blocked


def return_events(snapshot, handoff, reference):
    paths = {Path(s['video']['path']).resolve(): s['ordinal'] for s in handoff['segments']}
    events = []
    for event in reference['events']:
        if not event['return_preserved'] or event['kind'] not in EVENT_KINDS:
            continue
        a, b = event['return_frames']
        for clip in snapshot['tracks']['video']:
            if clip['track'] != 1 or not clip.get('path') or paths.get(Path(clip['path']).resolve()) != event['ordinal']:
                continue
            left = max(a, clip['src'])
            right = min(b, clip['src'] + clip['end'] - clip['start'])
            if left < right:
                base = clip['start'] - clip['src']
                events.append({'frames': [left + base, right + base], 'event_id': event['event_id'],
                               'reason': event['kind'], 'evidence': event['evidence']})
    return events


def review_ranges(rows, extent):
    require(isinstance(rows, list), 'Reviewed ranges must be a list')
    for row in rows:
        a, b = row['frames']
        require(type(a) is int and type(b) is int and 0 <= a < b <= extent
                and row.get('reason') and row.get('evidence'), 'Invalid reviewed range or missing evidence')
        yield a, b, row['reason']


def continuous_sound_frames(path, rate, lo, hi, start, end):
    """Measure the local A1 evidence on the timeline frame grid."""
    with wave.open(str(path), 'rb') as wav:
        require(wav.getsampwidth() == 4, '请使用局部取证生成的 32-bit PCM A1.wav')
        sample_rate = wav.getframerate()
        n = wav.getnframes()
        require(abs(n - round((hi - lo) * sample_rate / rate)) <= 1,
                'A1 局部取证的长度与帧范围不符')
        pcm = np.frombuffer(wav.readframes(n), dtype='<i4').reshape(-1, wav.getnchannels())
    edges = np.rint(np.arange(hi - lo + 1) * float(sample_rate / rate)).astype(int)
    edges[-1] = n
    require(np.all(np.diff(edges) > 0), 'A1 取证采样不足')
    # Per-channel energy avoids cancelling opposite-phase stereo signals.
    power = np.square(pcm.astype(np.float64)).mean(axis=1)
    levels = np.sqrt(np.add.reduceat(power, edges[:-1]) / np.diff(edges))
    outside = np.concatenate((levels[:start-lo], levels[end-lo:]))
    require(len(outside) >= 3, '请扩大 A1 试听范围，纳入至少三帧邻近底噪')
    threshold = max(1., 2 * np.percentile(outside, 20))
    for left, right in true_ranges(levels > threshold, 1):
        if (right - left) / rate > Fraction(160, 1000):
            a, b = max(start, lo + left), min(end, lo + right)
            if a < b:
                yield a, b


def silence_plan(snapshot, speech, review, events, *, rough_groups, restore_reservations=(), restored_spans=(),
                 content_deletions=()):
    extent = snapshot['main_frames']
    require(snapshot['tracks']['subtitle'], '缺当前字幕，不能判为空段')
    del_spans = [row['frames'] for row in (content_deletions or ()) if isinstance(row, dict) and row.get('frames')]
    core, isolated, blocked = silence_boundaries(snapshot, speech, rough_groups, excluded_spans=del_spans)
    raw_speech = np.zeros(extent, dtype=bool)
    for a, b in core:
        raw_speech[a:b] = True
    for da, db in del_spans:
        raw_speech[max(0, da):min(extent, db)] = False
    subtitle_mask = np.zeros(extent, dtype=bool)
    for row in snapshot['tracks']['subtitle']:
        if any(da < row['end'] and row['start'] < db for da, db in del_spans):
            continue
        subtitle_mask[row['start']:row['end']] = True
    last_subtitle = max((row['end'] for row in snapshot['tracks']['subtitle']), default=0)

    markers = {f: row for f, row in snapshot['markers'].items()
               if row['color'] not in ('Red', 'Green', 'Blue')}

    # Broad matched return windows are evidence to inspect, never protection.
    # Only the event boundaries explicitly adopted on the current A1 scan apply.
    green = np.zeros(extent, dtype=bool)
    for (a, b, kind), row in zip(review_ranges(review['protected'], extent), review['protected'], strict=True):
        require(any(event['event_id']==row.get('event_id') and event['reason']==kind
                    and event['frames'][0]<=a<b<=event['frames'][1] for event in events),
                f'绿标 {a}:{b} 缺同版真实现场事件映射')
        green[a:b] = True
    conflicts = [[row['start'], row['end']] for row in snapshot['tracks']['subtitle']
                 if not any(da < row['end'] and row['start'] < db for da, db in del_spans)
                 and not (raw_speech | green)[row['start']:row['end']].any()]
    require(not conflicts, f'blocked-content-conflict：回到 5.1 核对无人声字幕帧段 {conflicts}')
    pending_sounds = review.get('pending_sounds', [])
    frames_per_sample = rate_of(snapshot) / VAD_RATE
    isolated_frames = [(math.floor(a * frames_per_sample), math.ceil(b * frames_per_sample))
                       for a, b in isolated]
    red = np.zeros(extent, dtype=bool)
    reviewed_sounds = []
    evidence_files = []
    for (a, b, _), row in zip(review_ranges(pending_sounds, extent), pending_sounds, strict=True):
        if blocked[a:b].all() or row.get('continuous') is not True or any(lo <= a < b <= hi for lo, hi in isolated_frames):
            continue
        receipt = load(bound_file(row['a1_evidence']))
        source_snapshot = load(bound_file(receipt['source_snapshot']))
        lo, hi = receipt['timeline_frames']
        require(fingerprint(source_snapshot) == snapshot['fingerprint']
                and 0 <= lo <= a < b <= hi <= extent,
                f'红标 {a}:{b} 须提供包含实际声响的当前 A1 局部取证')
        wav_path = bound_file(receipt['A1'])
        evidence_files.extend([row['a1_evidence'], receipt['A1']])
        reviewed_sounds.append(row)
        for left, right in continuous_sound_frames(wav_path, rate_of(snapshot), lo, hi, a, b):
            red[left:right] = True
    red &= ~(blocked | green)

    for mask, color, name, rows in ((green, 'Green', '保护现场内容', review['protected']),
                                    (red, 'Red', '声音待复核', reviewed_sounds)):
        for a, b in true_ranges(mask, 1):
            reasons = dict.fromkeys(row['reason'] for row in rows
                                    if row['frames'][0] < b and a < row['frames'][1])
            require(str(a) not in markers, f'{color} marker overlaps an existing start frame {a}')
            markers[str(a)] = {'color': color, 'name': name, 'note': '；'.join(reasons),
                               'duration': b - a, 'customData': POLICY}

    for a, b in restore_reservations:
        require(0 <= a < b <= extent, '回接预留范围越过当前时间线')
        blocked[a:b] = True
    post_insert_anchors = []
    for item in restored_spans:
        a, b = item['frames']
        require(0 <= a < b <= extent, '已回接原声画中插范围越过当前时间线')
        blocked[a:b] = True
        if item.get('kind') in POST_INSERT_SILENCE_KINDS:
            post_insert_anchors.append((a, b, item.get('kind'), item.get('event_id')))
    for row in review.get('protected', []):
        if row.get('reason') in POST_INSERT_SILENCE_KINDS:
            a, b = row['frames']
            post_insert_anchors.append((a, b, row['reason'], row.get('event_id')))
    for event in events:
        if event.get('reason') in POST_INSERT_SILENCE_KINDS:
            a, b = event['frames']
            post_insert_anchors.append((a, b, event['reason'], event.get('event_id')))

    removable = ~(blocked | green | red)
    del_mask = np.zeros(extent, dtype=bool)
    for da, db in del_spans:
        del_mask[da:db] = True
    raw_cuts = [[int(a), int(b)] for a, b in true_ranges(removable, 1)]
    preserve_mask = np.zeros(extent, dtype=bool)
    preserved_post_insert = {}
    for c_start, c_end, kind, event_id in post_insert_anchors:
        tail_end = c_end
        for sa, sb in core:
            if sa < c_end < sb:
                tail_end = max(tail_end, sb)
        for a, b in raw_cuts:
            if a < c_end:
                continue
            if not raw_speech[tail_end:a].any() and not subtitle_mask[tail_end:a].any():
                # Explicit content deletions (e.g. human deletions or legacy tail outros)
                # must never be shielded as post-insert silence.
                non_del = true_ranges(~del_mask[a:b], 1)
                if non_del and non_del[0][0] == 0:
                    pa, pb = a, a + non_del[0][1]
                    preserve_mask[pa:pb] = True
                    preserved_post_insert.setdefault((pa, pb), {
                        'frames': [pa, pb], 'after_kind': kind, 'after_event_id': event_id,
                        'after_frames': [c_start, c_end],
                    })
            break
    cuts = [[int(a), int(b)] for a, b in true_ranges(removable & ~preserve_mask, 1)]
    tail_candidates = [[max(a, last_subtitle), b] for a, b in cuts if b > last_subtitle] if last_subtitle else []
    cut_markers = set()
    for a, b in cuts:
        if str(a) in markers:
            continue
        cut_markers.add(a)
        markers[str(a)] = {'color': 'Blue', 'name': '字幕空段且 A1 无讲话｜可删', 'note': '字幕、A1 VAD 和现场事件复核',
                           'duration': b - a, 'customData': POLICY}
    marked = {**snapshot, 'markers': markers}
    predicted = predict(marked, cuts, cut_markers, processed_color=None) if cuts else None
    return marked, {'policy': POLICY, 'ripple_marker_policy': RIPPLE_MARKER_POLICY,
                    'remove_frames': cuts, 'predicted': predicted,
                    'checks': {'isolated_samples': isolated, 'tail_candidates': tail_candidates,
                               'rough_cue_audio': rough_groups,
                               'preserved_post_insert_silence': list(preserved_post_insert.values()),
                               'pending_sound_evidence': evidence_files,
                               'last_subtitle_end': last_subtitle}}


def apply_approved_cuts(marked, plan, approved_cuts, excluded_cuts=()):
    """Rebuild 5.5 Blue markers and ripple prediction using only human-approved cuts."""
    approved = [list(pair) for pair in approved_cuts]
    markers = {f: row for f, row in marked['markers'].items() if row.get('color') != 'Blue'}
    cut_markers = set()
    for a, b in approved:
        if str(a) in markers:
            continue
        cut_markers.add(a)
        markers[str(a)] = {'color': 'Blue', 'name': '字幕空段且 A1 无讲话｜可删', 'note': '人工审阅刀口对照轴确认可删',
                           'duration': b - a, 'customData': POLICY}
    updated_marked = {**marked, 'markers': markers}
    predicted = predict(updated_marked, approved, cut_markers, processed_color=None) if approved else None
    updated_plan = {
        **plan,
        'proposed_remove_frames': [list(pair) for pair in plan['remove_frames']],
        'remove_frames': approved,
        'human_excluded_cuts': list(excluded_cuts),
        'predicted': predicted,
    }
    return updated_marked, updated_plan
