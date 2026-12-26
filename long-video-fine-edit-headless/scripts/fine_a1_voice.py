"""A1-only voice evidence and comparisons at fixed timeline coordinates."""
from bisect import bisect_left, bisect_right
from fractions import Fraction
from statistics import median
import math
import subprocess

import numpy as np

from fine_a1_balance import REVIEW_LU, measure_clip_balance
from fine_a1_dynamics import speech_support
from fine_media import sample, true_ranges
from fine_runtime import bound_file, load, require
from fine_speech_silence import VAD_RATE, speech_intervals
from fine_timeline import rate_of

VOICE_POLICY = 'a1-local-voice-v4'
SHELF = 'biquad=b0=1.53512485958697:b1=-2.69169618940638:b2=1.19839281085285:a1=-1.69065929318241:a2=.73248077421585:precision=f64'
HIGHPASS = 'biquad=b0=1:b1=-2:b2=1:a1=-1.99004745483398:a2=.99007225036621:precision=f64'


def weighted_frames(pcm, frames, rate, ffmpeg='ffmpeg'):
    """BS.1770 K-weighted stereo energy, with continuous filter history."""
    energy = np.empty(frames)
    args = [ffmpeg, '-nostdin', '-v', 'error', '-i', str(pcm), '-map', '0:a:0',
            '-af', SHELF + ',' + HIGHPASS, '-f', 'f32le', '-']
    with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
        block = max(1, round(float(rate) * 15))
        for a in range(0, frames, block):
            b = min(frames, a + block)
            edges = np.array([sample(f, rate) for f in range(a, b + 1)])
            edges -= edges[0]
            raw = proc.stdout.read(int(edges[-1]) * 8)
            if len(raw) != edges[-1] * 8:
                raise ValueError('A1 PCM does not cover its stated frame range')
            x = np.frombuffer(raw, dtype='<f4').astype(np.float64).reshape(-1, 2)
            energy[a:b] = np.add.reduceat(np.square(x).sum(axis=1), edges[:-1]) / np.diff(edges)
        if proc.stdout.read(1):
            proc.kill()
            raise ValueError('A1 PCM extends beyond its stated frame range')
        require(proc.wait() == 0, 'Cannot read K-weighted A1 PCM')
    return energy


def normalize_detection_copy(signal):
    """Increase the sensitivity to quiet words without changing the measured PCM."""
    step = VAD_RATE // 50
    blocks = np.pad(signal, (0, -len(signal) % step)).reshape(-1, step)
    envelope = np.mean(blocks ** 2, axis=1)
    padded = np.pad(envelope, 6, mode='edge')
    local = np.lib.stride_tricks.sliding_window_view(padded, 13).max(axis=1)
    gain = np.clip(.085 / np.sqrt(np.maximum(local, 1e-10)), 1, 20)
    gain = np.convolve(np.pad(gain, 3, mode='edge'), np.ones(7) / 7, mode='valid')
    return np.asarray(signal * np.interp(np.arange(len(signal)), step*np.arange(len(gain)) + step / 2, gain),
                      dtype=np.float32)


def periodic_frames(signal, frames, rate):
    """Corroborate voiced portions inside a VAD island independently of level."""
    # 48 ms windows cover several periods of low speech, while the
    # correlation is normalized so a genuinely quiet vowel still counts.
    width = round(VAD_RATE*.048)
    padded = np.pad(signal, width//2)
    windows = np.lib.stride_tricks.sliding_window_view(padded, width)
    centers = np.minimum(np.rint((np.arange(frames)+.5)*VAD_RATE/rate).astype(int), len(signal))
    lags = slice(round(VAD_RATE/360), round(VAD_RATE/68)+1)
    voiced = np.zeros(frames, dtype=bool)
    for a in range(0, frames, 512):
        indexes = centers[a:a+512]
        block = windows[indexes]
        block = block-block.mean(axis=1, keepdims=True)
        spectrum = np.fft.rfft(block, n=2048, axis=1)
        correlation = np.fft.irfft(np.abs(spectrum)**2, n=2048, axis=1)
        origin = correlation[:,0]
        periodicity = correlation[:,lags].max(axis=1)/np.maximum(origin, np.finfo(float).tiny)
        voiced[a:a+len(indexes)] = (origin > 0) & (periodicity >= .48)
    return voiced


def review_context(snapshot, rate, excluded):
    frames = snapshot['main_frames']
    captions = np.zeros(frames, dtype=bool)
    labels = np.zeros(frames, dtype=np.int32)
    label_ids = {}
    for cue in snapshot['tracks'].get('subtitle', []):
        a, b = max(0, cue['start']), min(frames, cue['end'])
        captions[a:b] = True
        speaker = cue.get('speaker_id') or cue.get('speaker')
        if speaker is not None:
            labels[a:b] = label_ids.setdefault(str(speaker), len(label_ids) + 1)
    for row in snapshot.get('a1_speakers', []):
        a, b = row['frames']
        labels[max(0,a):min(frames,b)] = label_ids.setdefault(str(row['speaker']), len(label_ids) + 1)
    context = captions.copy()
    margin = max(1, round(rate * .65))
    edges = {v for row in snapshot['tracks']['audio'] if row['track'] == 1 for v in (row['start'], row['end'])}
    edges.update(v for row in excluded for v in row)
    for f in edges:
        context[max(0, f - margin):min(frames, f + margin)] = True
    for a, b in excluded:
        context[a:b] = False
    return captions, context, labels


def detect_extra_voice(snapshot, pcm, energy, nominal, context, ffmpeg):
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    rate = rate_of(snapshot)
    frames = len(energy)
    expected = round(Fraction(frames * VAD_RATE, rate))
    command = [ffmpeg, '-nostdin', '-v', 'error', '-i', str(pcm), '-map', '0:a:0',
               '-ac', '1', '-ar', str(VAD_RATE), '-f', 'f32le', '-']
    signal = np.frombuffer(subprocess.check_output(command), dtype='<f4')
    require(abs(len(signal) - expected) <= 1, 'A1 voice probe does not span the current timeline')
    options = VadOptions(threshold=.48, min_speech_duration_ms=80, min_silence_duration_ms=90, speech_pad_ms=0)
    detected = get_speech_timestamps(normalize_detection_copy(signal), options)
    found = np.zeros(frames, dtype=bool)
    periodic = periodic_frames(signal, frames, float(rate))
    for start, end in speech_intervals(snapshot, detected):
        a = max(0, math.floor(Fraction(start, VAD_RATE) * rate))
        b = min(frames, math.ceil(Fraction(end, VAD_RATE) * rate))
        if b <= a:
            continue
        # Trim background/decay relative to this detection's voiced energy.
        local = energy[a:b]
        floor = np.quantile(local, .8) * 10 ** (-20 / 10)
        voiced = local > max(floor, np.finfo(np.float64).tiny)
        additional = voiced & ~nominal[a:b]
        # A tiny boundary extension of already detected speech is not a
        # distinct recovered word. Keep substantial new voiced coverage.
        if additional.sum() >= .4 * voiced.sum() and periodic[a:b][additional].any():
            found[a:b] = additional
    # Keep corroborating detections outside the primary speech coverage. The
    # normalized copy never supplies a level or a new silence-cut decision.
    return found & context & ~nominal, periodic


def voice_level(energy, ranges):
    samples = [np.mean(energy[a:b]) for a, b in ranges if b > a]
    return round(float(-.691 + 10*np.log10(max(np.finfo(float).tiny, median(samples)))), 3) if samples else None


def _speaker(labels, a, b):
    known = labels[a:b]
    known = known[known != 0]
    if not len(known):
        return 0
    counts = np.bincount(known)
    return int(counts.argmax()) if np.count_nonzero(counts) == 1 else -1


def local_voice_candidates(energy, nominal, supplemental, captions, speakers, rate, periodic=None, *,
                           excluded=(), reference_lufs=None):
    """Compare sustained speech intervals with nearby earlier and later voice."""
    extent = len(energy)
    size = max(1, round(rate * .4))
    hop = max(1, round(rate * .08))
    active = nominal | supplemental
    if periodic is None:
        periodic = active
    speech = np.r_[0, np.cumsum(active)]
    energy_sum = np.r_[0, np.cumsum(energy)]
    voiced = periodic & active
    voiced_count = np.r_[0, np.cumsum(voiced)]
    voiced_energy = np.r_[0, np.cumsum(energy * voiced)]
    windows = []
    for a in range(0, max(0, extent - size + 1), hop):
        b = a + size
        if speech[b]-speech[a] >= .85*size:
            window_level = -.691 + 10*np.log10(max(np.finfo(float).tiny, (energy_sum[b]-energy_sum[a])/size))
            windows.append((a, b, float(window_level), _speaker(speakers, a, b)))
    starts = [row[0] for row in windows]
    candidates = []
    pad = max(1, round(rate * .06))
    near = round(rate * 1.8)
    far = round(rate * 4.0)

    def neighbors(a, b, speaker):
        def take(lo, hi, reverse=False):
            items = windows[bisect_left(starts, max(0, lo)):bisect_right(starts, hi)]
            usable = [w for w in items if w[3] != -1 and (speaker <= 0 or w[3] == speaker)]
            if speaker > 0 and not usable:
                usable = [w for w in items if not w[3]]
            return usable[-max(3, size//hop):] if reverse else usable[:max(3, size//hop)]
        bridge_left = sum(y-x for x,y in excluded if a-near<=y<=a)
        bridge_right = sum(y-x for x,y in excluded if b<=x<=b+near)
        left = (take(a-near, a-size-pad, reverse=True) or
                take(a-far-bridge_left, a-size-pad, reverse=True))
        right = take(b+pad, b+near-size) or take(b+pad, b+far+bridge_right-size)
        return [[w[:2] for w in left], [w[:2] for w in right]]

    def supported_level(ranges):
        samples = [(voiced_energy[b] - voiced_energy[a]) / (voiced_count[b] - voiced_count[a])
                   for a, b in ranges if voiced_count[b] - voiced_count[a] >= 2]
        return -.691 + 10 * np.log10(max(np.finfo(float).tiny, median(samples))) if samples else None

    def add(a, b, ranges, source):
        speaker = _speaker(speakers, a, b)
        before, after = neighbors(a, b, speaker)
        level = voice_level(energy, ranges)
        refs = [voice_level(energy, pair) for pair in (before, after)]
        gaps = [round(level_b - level, 3) if level_b is not None else None for level_b in refs]
        known = [n for n in gaps if n is not None]
        direction = 0
        if len(known) == 2:
            direction = 1 if min(known) > REVIEW_LU else -1 if max(known) < -REVIEW_LU else 0
        difference = max((abs(g) for g in known), default=0)
        # A lone short detection or a one-sided difference remains reviewable.
        if source != 'recovered' and not direction and (source == 'window' or difference <= REVIEW_LU):
            return
        anchor = bool(np.any(captions[a:b]))
        voice_share = float(periodic[a:b].mean())
        halves = [(a,(a+b)//2), ((a+b)//2,b)]
        corroborated = voice_share >= .32 and all(x<y and periodic[x:y].any() for x,y in halves)
        if source == 'window' and direction:
            strength = [voice_level(energy, [pair]) for pair in ranges]
            corroborated &= all((ref - part) * direction >= REVIEW_LU * .65
                                for ref in refs for part in strength)
        if direction < 0 and source != 'window':
            corroborated &= b - a >= size and anchor
        if reference_lufs is not None:
            corroborated &= (reference_lufs - level) * direction > REVIEW_LU
        voiced_level = supported_level(ranges)
        voiced_refs = [supported_level(part) for part in (before, after)]
        voiced_gaps = [round(float(r - voiced_level), 3) if r is not None and voiced_level is not None else None
                       for r in voiced_refs]
        corroborated &= all(g is not None and g * direction > REVIEW_LU for g in voiced_gaps)
        if source == 'recovered':
            corroborated &= b - a >= round(.16 * rate) and anchor
        # Lower certainty material remains a review candidate. Automatic gain
        # requires comparators on both sides and support across the actual voice.
        automatic = bool(direction and speaker != -1 and corroborated and (source != 'recovered' or anchor))
        candidates.append({'id': f'voice:{a}-{b}', 'reason': 'localized-voice-level',
                           'frames': [a, b], 'windows': [list(x) for x in ranges],
                           'previous_windows': [list(x) for x in before],
                           'following_windows': [list(x) for x in after],
                           'level_lufs': level, 'adjacent_lufs': refs, 'gaps_lu': gaps, 'voiced_gaps_lu': voiced_gaps,
                           'difference_lu': difference, 'evidence': source,
                           'caption_support': anchor, 'voiced_fraction': round(voice_share, 3),
                           'automatic': automatic})

    for a, b, _, _ in windows:
        if nominal[a:b].sum() < .85*size:
            continue
        # The upper half must also remain low, so the candidate describes a
        # stretch of voice rather than a long stop around one loud vowel.
        sub = [(a, a + size//2), (a + size//2, b)] if size > 1 else [(a, b)]
        add(a, b, sub, 'window')

    maximum = max(1, round(rate * 3.0))
    for a, b in true_ranges(nominal, 1):
        if b - a <= maximum:
            add(a, b, [(a, b)], 'utterance')
    # The detection may contain unvoiced consonants or alternating silent
    # frames. Join only very brief internal gaps within a supplemental span.
    spans = []
    for a, b in true_ranges(supplemental, 1):
        if spans and a - spans[-1][-1][1] <= max(1, round(rate*.06)):
            spans[-1].append((a,b))
        else:
            spans.append([(a,b)])
    for ranges in spans:
        a, b = ranges[0][0], ranges[-1][1]
        add(a, b, ranges, 'recovered')

    # Keep the strongest overlapping interval while preserving disjoint
    # evidence on the rest of the sentence and recovered speech records.
    def score(row):
        gaps = row['gaps_lu']
        return (row['evidence'] == 'recovered', row['automatic'],
                min(map(abs, gaps)) if None not in gaps else row['difference_lu'] / 2,
                row['frames'][1] - row['frames'][0])
    picked = []
    for item in sorted(candidates, key=score, reverse=True):
        a, b = item['frames']
        if any(min(y, b)-max(x, a) > .55*min(y-x, b-a)
               for old in picked for x,y in [old['frames']] if item['evidence'] == old['evidence']
               or 'recovered' not in (item['evidence'], old['evidence'])):
            continue
        picked.append(item)
    return sorted(picked, key=lambda row: row['frames'])


def measure_voice(rt, snapshot, pcm, frame_ranges, excluded, *, initial=None, speech_windows=()):
    frames = snapshot['main_frames']
    rate = rate_of(snapshot)
    ffmpeg = rt.render_environment['ffmpeg']['path']
    source = bound_file(pcm)
    energy = weighted_frames(source, frames, rate, ffmpeg)
    nominal = np.zeros(frames, dtype=bool)
    for a, b in frame_ranges:
        nominal[a:b] = True
    captions, context, speakers = review_context(snapshot, rate, excluded)
    extra, periodic = detect_extra_voice(snapshot, source, energy, nominal, context, ffmpeg)
    previous = load(bound_file(initial)) if initial is not None else {}
    balance = measure_clip_balance(snapshot, energy, nominal | extra, periodic, float(rate), excluded,
                                   speech_windows, previous)
    candidates = local_voice_candidates(energy, nominal, extra, captions, speakers, float(rate), periodic,
                                        excluded=excluded, reference_lufs=balance['a1_speech_reference_lufs'])
    compared = []
    for row in previous.get('a1_voice_candidates', []):
        level = voice_level(energy, row['windows'])
        refs = [voice_level(energy, row[key]) for key in ('previous_windows', 'following_windows')]
        gaps = [round(value-level, 3) if value is not None else None for value in refs]
        old = row['gaps_lu']
        compared.append({'id': row['id'], 'frames': row['frames'], 'before_lufs': row['level_lufs'],
                         'after_lufs': level, 'before_gaps_lu': old, 'after_gaps_lu': gaps,
                         'residual_two_sided': None not in gaps and
                         (min(gaps) > REVIEW_LU or max(gaps) < -REVIEW_LU)})
    # Cache exact voiced ranges so a short-word measurement can be bound to
    # the same current A1 throughout planning, writing and readback.
    protected = np.zeros(frames, dtype=bool)
    for a, b in excluded:
        protected[max(0,a):b] = True
    return {**balance, 'a1_join_support':speech_support((nominal|extra)&~protected, periodic, protected),
            'a1_voice_candidates': candidates, 'a1_voice_comparisons': compared,
            'a1_voice_coverage': {'frames': [0, frames], 'nominal_frames': int(nominal.sum()),
                                  'supplemental_frames': int(extra.sum()),
                                  'supplemental_ranges': [list(x) for x in true_ranges(extra, 1)]}}
