"""Find brief gain-amplified syllables just beyond an existing A1 cut."""
import numpy as np

from fine_a1_dynamics import MIN_SPEECH_ENERGY


def gain_edges(report):
    return [row for row in report.get('a1_cut_measurements', ())
            if row['content'] == 'speech' and row['continuous_source'] and row.get('voiced_masks')
            and row['gain_step_db'] is not None and abs(row['gain_step_db']) >= 1.5]


def level(energy, frames, mask):
    start, end = frames
    power = max(1e-16, float(energy[start:end][mask].mean()))
    return 10 * np.log10(power) - .691


def nearby_spikes(audio, report, energy, rate, *, protected=()):
    support = report.get('a1_join_support')
    if not support:
        return []

    def mask_for(ranges):
        mask = np.zeros(len(energy), dtype=bool)
        for start, end in ranges:
            mask[start:end] = True
        return mask

    voiced = mask_for(support['voiced'])
    periodic = mask_for(support['periodic'])
    excluded = mask_for([*support['protected'], *protected])
    by_end = {clip['end']: clip for clip in audio.values()}
    width = max(1, round(.08 * rate))

    def windows(start, end, *, toward_end=False):
        positions = range(end - width, start - 1, -1) if toward_end else range(start, end - width + 1)
        for a in positions:
            b = a + width
            mask = voiced[a:b]
            if (mask.sum() >= .75 * width and periodic[a:b].sum() >= max(1, round(.30 * width))
                    and not excluded[a:b].any() and energy[a:b][mask].mean() >= MIN_SPEECH_ENERGY):
                yield a, b, mask, float(level(energy, (a, b), mask))

    result = []
    for cut in gain_edges(report):
        frame = cut['frame']
        left, right = by_end.get(frame), audio.get(frame)
        if left is None or right is None:
            continue
        step = cut['gain_step_db']
        leading = step > 0
        loud, other = (right, left) if leading else (left, right)
        a, b = loud['start'], loud['end']
        if (abs(step) < 2.5 or loud.get('fade_in_frames') or loud.get('fade_out_frames')
                or excluded[a:b].any()):
            continue
        reach = round(.30 * rate)
        context = round(.40 * rate)
        if leading:
            scan = windows(a, min(b, a + reach))
            reference = windows(max(other['start'], frame - context), frame)
        else:
            scan = windows(max(a, b - reach), b, toward_end=True)
            reference = windows(frame, min(other['end'], frame + context))
        context_levels = [db for _, _, _, db in reference]
        if len(context_levels) < 2:
            continue
        neighbor = float(np.median(context_levels))
        side = 1 if leading else 0
        onset_db = level(energy, cut['windows'][side], cut['voiced_masks'][side])
        matches = [(start, end, mask, db) for start, end, mask, db in scan
                   if (start-a if leading else b-end) >= max(1, round(.04 * rate))
                   and db >= max(neighbor + 2.0, onset_db + 2.5)
                   and db - abs(step) <= neighbor + 1.0]
        if matches:
            start, end, mask, db = max(matches, key=lambda window: window[3])
            result.append({'frame': frame, 'clip_start': a, 'frames': [start, end],
                           'voiced_mask': mask.tolist(), 'before_lufs': round(db, 3),
                           'reference_lufs': round(neighbor, 3), 'gain_step_db': step})
    return result


def acceptable_seam(before, after):
    # A nearby peak may need attenuation even when the exact cut was already matched.
    return abs(after) <= max(2., abs(before) + .20)
