"""Measure A1 clips and joins on the original speech windows."""
from math import log10
from statistics import median

import numpy as np
from fine_a1_join import gain_values

A1_BALANCE_POLICY = 'a1-bidirectional-clip-balance-v4'
REVIEW_LU = 4.0
TARGET_GAP_LU = 2.0


def loudness(values):
    return round(-.691 + 10 * log10(max(float(values.mean()), 1e-20)), 3) if len(values) else None


def same_source_at_cut(left, right):
    return bool(left and right and left.get('path') and left['path'] == right.get('path')
                and left.get('src') is not None and right.get('src') is not None
                and abs(left['src'] + left['end'] - left['start'] - right['src']) < .01)


def measure_clip_balance(snapshot, energy, voiced, periodic, rate, excluded, speech_windows, previous):
    extent = len(energy)
    clips = sorted((r for r in snapshot['tracks']['audio'] if r['track'] == 1), key=lambda r: r['start'])
    by_start = {r['start']: r for r in clips}
    by_end = {r['end']: r for r in clips}
    ambience = np.zeros(extent, dtype=bool)
    for a, b in excluded:
        ambience[max(0, a):b] = True
    voiced = voiced & ~ambience
    gains = np.zeros(extent)
    reference = round(median(w['lufs'] for w in speech_windows), 3) if speech_windows else None
    clip_levels, candidates = [], []
    sustained = max(1, round(1.2 * rate))
    for clip in clips:
        a, b = max(0, clip['start']), min(extent, clip['end'])
        if a >= b:
            continue
        gain = clip.get('gain_db', 0)
        gains[a:b] = gain_values(clip, np.arange(a-clip["start"], b-clip["start"]))
        active = voiced[a:b]
        voice_count = int(active.sum())
        kind = 'speech' if voice_count else 'ambient' if ambience[a:b].any() else 'no-confirmed-speech'
        level = loudness(energy[a:b][active])
        gap = round(reference - level, 3) if level is not None and reference is not None else None
        entry = {'frames': [a, b], 'gain_db': gain, 'content': kind, 'speech_frames': voice_count,
                 'speech_lufs': level, 'level_lufs': loudness(energy[a:b]), 'reference_gap_lu': gap}
        clip_levels.append(entry)
        if gap is None or abs(gap) <= REVIEW_LU or voice_count < sustained:
            continue
        middle = (a + b) // 2
        sections = [loudness(energy[x:y][voiced[x:y]]) for x, y in ((a, middle), (middle, b))]
        direction = 1 if gap > 0 else -1
        supported = all(value is not None and (reference - value) * direction > REVIEW_LU for value in sections)
        automatic = (supported and not ambience[a:b].any()
                     and all(int((periodic[x:y] & voiced[x:y]).sum()) >= sustained // 6
                             for x, y in ((a, middle), (middle, b))))
        candidates.append({'id': f'a1-clip:{a}-{b}', 'reason': 'sustained-clip-level', **entry,
                           'difference_lu': abs(gap), 'automatic': automatic,
                           'requested_delta_db': round(gap - direction * TARGET_GAP_LU, 2)})

    width = max(1, round(.16 * rate))
    clip_speech = {row['frames'][0]: row['speech_lufs'] for row in clip_levels}
    cuts, matches = [], []
    scaled_energy = energy * 10 ** (-gains / 10)
    for at in sorted(set(by_start) | set(by_end)):
        if not 0 < at < extent:
            continue
        left, right = by_end.get(at), by_start.get(at)
        spans = [[max(0, at - width), at], [at, min(extent, at + width)]]
        speech_counts = [int(voiced[a:b].sum()) for a, b in spans]
        enough_voice = all(count >= .75 * width and (periodic[a:b] & voiced[a:b]).any()
                           for count, (a, b) in zip(speech_counts, spans))
        values = [loudness(energy[a:b][voiced[a:b]]) for a, b in spans] if enough_voice else [None, None]
        delta = round(values[1] - values[0], 3) if enough_voice else None
        continuous = same_source_at_cut(left, right)
        step = round(float(gain_values(right,0) - gain_values(left,at-left['start']-1)),3) if left and right else None
        raw = [loudness(scaled_energy[a:b][voiced[a:b]]) for a, b in spans] if enough_voice else [None, None]
        original_delta = round(raw[1] - raw[0], 3) if enough_voice else None
        marked = any(ambience[a:b].any() for a, b in spans)
        short_levels = [loudness(energy[a:b]) for a, b in spans]
        entry = {'frame': at, 'windows': spans, 'speech_frames': speech_counts, 'speech_lufs': values,
                 'short_level_lufs': short_levels, 'delta_lu': delta,
                 'continuous_source': continuous, 'gain_step_db': step, 'without_gain_delta_lu': original_delta,
                 'content': 'ambient' if marked else 'speech' if enough_voice else 'incomplete-speech'}
        cuts.append(entry)
        if marked and None not in short_levels and abs(short_levels[1] - short_levels[0]) > REVIEW_LU:
            candidates.append({'id': f'a1-cut-ambient:{at}', 'reason': 'short-ambient-level-at-cut',
                               **entry, 'frames': [at, at + 1], 'automatic': False,
                               'difference_lu': round(abs(short_levels[1] - short_levels[0]), 3)})
        if delta is None or abs(delta) <= REVIEW_LU:
            continue
        lift = reference is not None and max(values) < reference - TARGET_GAP_LU
        louder_side = 1 if delta > 0 else 0
        side = 1 - louder_side if lift else louder_side
        target = (left, right)[side]
        a, b = spans[side]
        adjustment = 0.
        if (continuous and not marked and step * delta > 0 and abs(step) >= TARGET_GAP_LU
                and target['start'] <= a and b <= target['end']
                and not any(target.get(k) for k in ('fade_in_frames', 'fade_out_frames'))):
            # The opposite window can include other contiguous clips. Estimate
            # the actual effect of aligning the selected clip's gain.
            aligned = values.copy()
            requested = abs(step) if lift else -abs(step)
            aligned[side] += requested
            clip_level = clip_speech.get(target['start'])
            consistent = (target['end'] - target['start'] <= rate * .6 or reference is None
                          or (clip_level is not None and (clip_level + requested - reference)
                              * (1 if lift else -1) <= REVIEW_LU))
            if consistent and abs(aligned[1] - aligned[0]) <= REVIEW_LU:
                adjustment = requested
        candidate_frames = [target['start'], target['end']] if adjustment else [at, at + 1]
        candidates.append({'id': f'a1-cut-short:{at}', 'reason': 'short-speech-level-at-cut',
                           **entry, 'frames': candidate_frames, 'difference_lu': abs(delta),
                           'automatic': bool(adjustment), 'requested_delta_db': round(adjustment, 2)})

    for cut in previous.get('a1_cut_measurements', ()):
        if cut['delta_lu'] is None:
            continue
        values = [loudness(energy[a:b][mask] if mask is not None else energy[a:b])
                  for (a, b), mask in zip(cut['windows'], cut.get('voiced_masks', [None, None]))]
        matches.append({'frame': cut['frame'], 'windows': cut['windows'], 'before_delta_lu': cut['delta_lu'],
                        'after_delta_lu': round(values[1] - values[0], 3)})
    for cut in cuts:
        if cut['delta_lu'] is not None:
            cut['voiced_masks'] = [voiced[a:b].tolist() for a, b in cut['windows']]
    return {'a1_clip_measurements': clip_levels, 'a1_cut_measurements': cuts, 'a1_cut_comparisons': matches,
            'a1_speech_reference_lufs': reference, 'a1_balance_candidates': candidates}


def balance_issues(report):
    """Use the strongest measurement per scope when evaluating another gain pass."""
    issues = {}
    for row in (*report.get('a1_balance_candidates', ()), *report.get('a1_voice_candidates', ())):
        if row['automatic']:
            key = row['id']
            if row['reason'] == 'localized-voice-level':
                key = ('voice', *row['frames'])
            issues[key] = row['difference_lu']
    for row in report.get('a1_turn_candidates', ()):
        if row['automatic_ranges']:
            issues[row['id']] = row['difference_lu']
    return issues
