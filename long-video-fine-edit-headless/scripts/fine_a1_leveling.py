"""Level complete A1 turns and apply a peak ceiling on the existing clip grid."""
from bisect import bisect_right
from copy import deepcopy

import numpy as np

from fine_a1_continuity import A1Continuity
from fine_a1_join import gain_values, matched_delta
from fine_a1_turns import SpeechWindows
from fine_a1_voice import weighted_frames
from fine_media import gain_edge_amplitudes, true_peak_frames
from fine_runtime import bound_file
from fine_timeline import rate_of, rebind

POLICY = 'a1-layered-leveling-v5'
SHORT_WINDOW_SECONDS = 1.5
SILENCE_FLOOR_LUFS = -45.0
MIN_FEASIBLE_REFERENCE_LUFS = -23.0
DRIFT_MIN_SECONDS = 6.0
DRIFT_HALF_WINDOW_SECONDS = 2.0
DRIFT_DEADBAND_DB = .60
DRIFT_WEIGHT = .85
DRIFT_MAX_DB = 3.5
DRIFT_SMOOTH_SECONDS = 1.8
DRIFT_MIN_SWING_DB = 1.0
CURVE_SIMPLIFY_TOLERANCE_DB = .15
UNRESOLVED_QUIET_THRESHOLD_LU = 4.0
UNRESOLVED_QUIET_MIN_SECONDS = 1.2


def unresolved_quiet_speech_clips(report, *, rate, threshold_lu=UNRESOLVED_QUIET_THRESHOLD_LU,
                                  min_speech_seconds=UNRESOLVED_QUIET_MIN_SECONDS):
    """Surface sustained speech clips that remain more than threshold_lu below reference after leveling."""
    reference = report.get('a1_speech_reference_lufs')
    if reference is None:
        return []
    min_frames = max(1, round(min_speech_seconds * float(rate)))
    flagged = []
    for row in report.get('a1_clip_measurements', ()):
        if row.get('content') != 'speech':
            continue
        level = row.get('speech_lufs')
        if level is None or (row.get('speech_frames') or 0) < min_frames:
            continue
        deficit = round(float(reference - level), 3)
        if deficit > threshold_lu:
            flagged.append({
                'frames': list(row['frames']),
                'speech_lufs': round(float(level), 3),
                'reference_lufs': round(float(reference), 3),
                'deficit_lu': deficit,
                'gain_db': row.get('gain_db', 0.0),
            })
    return flagged


def feasible_reference(report, audit, peaks=None, ceiling=None):
    """Shift the speech reference down when a high-PLR turn would hit heavy peak limiting."""
    reference = report.get('a1_speech_reference_lufs')
    if reference is None or peaks is None or ceiling is None:
        return reference
    comfortable = []
    for turn in report.get('a1_turn_measurements', ()):
        if turn.get('source') == 'caption-speaker-label':
            continue
        whole = turn.get('sections', {}).get('whole', {})
        level = whole.get('lufs')
        if level is None or whole.get('voiced_seconds', 0.) < 1.2:
            continue
        a, b = turn['frames']
        mask = audit.voiced[a:b] & ~audit.protected[a:b]
        if int(mask.sum()) < 10:
            continue
        p98 = float(np.percentile(peaks[a:b][mask], 98))
        p98_db = 20. * np.log10(max(p98, 1e-10))
        # Allow up to 3 dB of occasional transient peak limiting before pulling loud turns down.
        comfortable.append(level + (ceiling - p98_db + 3.0))
    if not comfortable:
        return reference
    return round(max(MIN_FEASIBLE_REFERENCE_LUFS, min(reference, min(comfortable))), 3)


def speech_offsets(report, audit, *, peaks=None, ceiling=None):
    """Return the proposed gain, its speaking turn, and the turn-only gain."""
    raw_reference = report.get('a1_speech_reference_lufs')
    if raw_reference is None:
        return {}
    reference = feasible_reference(report, audit, peaks, ceiling)
    shifted = reference < raw_reference - .5
    lookup = SpeechWindows(report['speech_400ms_windows'], audit.rate)
    measured = {row['frames'][0]: row for row in report['a1_clip_measurements']}
    scopes = []
    for turn in report.get('a1_turn_measurements', ()):
        sections = {tuple(section['frames']): section for section in turn['sections'].values()}
        has_whole = False
        for scope in turn['automatic_scopes']:
            a, b = scope['frames']
            level = sections[a, b]['lufs']
            direction = scope['direction']
            # Avoid chasing two quiet questions by making the main speaker quiet too,
            # and cap upward targets at the shifted feasible reference when loud turns are lowered.
            if direction > 0:
                target = min(scope['target_lufs'], reference) if shifted else max(scope['target_lufs'], reference - .4)
            else:
                target = max(scope['target_lufs'], reference + 1.0)
            amount = direction * max(0., (target - level) * direction)
            whole = list(scope['frames']) == turn['frames']
            if whole:
                has_whole = True
            scopes.append((a, b, amount, whole, turn['id'], level))
        if shifted and not has_whole and turn.get('source') != 'caption-speaker-label':
            whole_section = turn.get('sections', {}).get('whole', {})
            level = whole_section.get('lufs')
            if level is not None and whole_section.get('voiced_seconds', 0.) >= 1.2 and level > reference + 2.0:
                a, b = turn['frames']
                scopes.append((a, b, reference + 1.0 - level, True, turn['id'], level))
    offsets = {}
    for start, clip in audit.clips.items():
        end = clip['end']
        row = measured.get(start, {})
        if audit.protected[start:end].any() or not audit.voiced[start:end].any():
            continue
        if row.get('level_lufs') is not None and row['level_lufs'] < SILENCE_FLOOR_LUFS:
            continue
        matching = [scope for scope in scopes if min(end,scope[1])-max(start,scope[0]) > (end-start)/2]
        whole = next((scope for scope in matching if scope[3]), None)
        part = next((scope for scope in matching if not scope[3]), None)
        anchor = whole or part
        delta = anchor[2] if anchor else 0.
        if whole and part:
            delta += np.clip(part[2] - delta, -2., 2.) * .6
        turn_gain = delta
        # A cut can bisect a word. Mix the clip's voiced level with nearby
        # speech, then bound how far a short clip can depart from the turn gain.
        level = row.get('speech_lufs')
        if level is not None and row['speech_frames'] >= max(4, round(.10*audit.rate)):
            if anchor:
                pad = round(.45*audit.rate)
                left,right = max(anchor[0],start-pad),min(anchor[1],end+pad)
                context = lookup.contained(left,right)
                near = np.median([w['lufs'] for w in context]) if context else level
                center = (part or whole)[5]
                gap = center - (.72*level + .28*near)
                if abs(gap) >= 1.8:
                    short_clip = (end - start) < round(SHORT_WINDOW_SECONDS * audit.rate)
                    cap = 1. if short_clip else 3.
                    local = np.sign(gap) * min(cap, .83*(abs(gap)-.70))
                    if delta * (delta+local) < 0:
                        local = -delta
                    delta += local
            else:
                # Without speaker turns (monologue/course/lecture), measure each clip
                # strictly within its own boundaries so loud neighbor clips across a cut
                # cannot mask a quiet segment, and allow up to the full peak-protected
                # [+10 dB / -8 dB] range instead of capping at +6 dB.
                context = lookup.contained(start, end)
                near = np.median([w['lufs'] for w in context]) if context else level
                gap = reference - (.72*level + .28*near)
                if abs(gap) >= 1.2:
                    cap = 10. if gap > 0 else 8.
                    local = np.sign(gap) * min(cap, .92*(abs(gap)-.30))
                    delta += local
        available = clip.get('max_gain_db', float('inf')) - clip.get('gain_db', 0.)
        delta = float(np.clip(min(delta, available), -8., 10.))
        if abs(delta) >= .35:
            offsets[start] = (delta, anchor[4] if anchor else None,
                              float(np.clip(min(turn_gain, available), -8., 10.)))
    return offsets


def smooth_ceiling(ceiling, step):
    """Spread attenuation with a maximum dB change per frame."""
    positions = np.arange(len(ceiling)) * step
    forward = np.minimum.accumulate(ceiling - positions) + positions
    return np.minimum.accumulate((forward + positions)[::-1])[::-1] - positions


def peak_envelope(peaks, delta, rate, ceiling):
    # A frame peak constrains both endpoints of a linear envelope.
    local = ceiling - 20 * np.log10(np.maximum(peaks, 1e-10))
    limits = np.r_[local[0], np.minimum(local[:-1], local[1:]), local[-1]]
    # Bound both sides of each near-peak without hard changes on word boundaries.
    return smooth_ceiling(np.minimum(limits, delta), 35./rate)


def drift_envelope(energy, voiced, rate, *, target_lufs=None):
    """Compute a slow, zero-pumping intra-clip drift correction for long speech clips."""
    n = len(energy)
    if n < round(DRIFT_MIN_SECONDS * rate):
        return np.zeros(n + 1, dtype=np.float64)
    active = voiced & (energy > 1e-5)
    if int(active.sum()) < max(15, round(2.0 * rate)):
        return np.zeros(n + 1, dtype=np.float64)
    radius = max(1, round(DRIFT_HALF_WINDOW_SECONDS * rate))
    pe = np.r_[0.0, np.cumsum(np.where(active, energy, 0.0))]
    pc = np.r_[0.0, np.cumsum(active.astype(np.float64))]
    idx = np.arange(n)
    lo = np.maximum(0, idx - radius)
    hi = np.minimum(n, idx + radius + 1)
    cnt = pc[hi] - pc[lo]
    valid = cnt >= max(5, round(.40 * rate))
    if not valid.any():
        return np.zeros(n + 1, dtype=np.float64)
    local_db = np.empty(n, dtype=np.float64)
    local_db[valid] = -.691 + 10.0 * np.log10(np.maximum((pe[hi][valid] - pe[lo][valid]) / cnt[valid], 1e-16))
    clip_median = float(np.median(local_db[valid]))
    center = float(np.clip(target_lufs, clip_median - 1.5, clip_median + 3.0)) if target_lufs is not None else clip_median
    valid_idx = np.flatnonzero(valid)
    filled = np.interp(idx, valid_idx, local_db[valid_idx])
    diff = center - filled
    excess = np.maximum(0.0, np.abs(diff) - DRIFT_DEADBAND_DB)
    raw = np.clip(np.sign(diff) * excess * DRIFT_WEIGHT, -DRIFT_MAX_DB, DRIFT_MAX_DB)
    # Keep natural trailing endings from being lifted above the preceding speech body.
    tail = min(n // 4, max(1, round(.65 * rate)))
    if tail > 0 and n > tail:
        raw[-tail:] = np.minimum(raw[-tail:], raw[-tail - 1])
    smooth_len = max(1, round(DRIFT_SMOOTH_SECONDS * rate))
    if smooth_len > 1:
        pad_left = smooth_len // 2
        pad_right = smooth_len - 1 - pad_left
        padded = np.pad(raw, (pad_left, pad_right), mode='edge')
        kernel = np.full(smooth_len, 1.0 / smooth_len)
        smoothed = np.convolve(padded, kernel, mode='valid')
    else:
        smoothed = raw
    if float(smoothed.max() - smoothed.min()) < DRIFT_MIN_SWING_DB:
        return np.zeros(n + 1, dtype=np.float64)
    return np.r_[smoothed, smoothed[-1]]


def widen_peak_dips(curve, local_frames, rate):
    """Broaden only the peak dips near blocked short-window frames without flattening the whole clip."""
    result = curve.copy()
    radius = max(1, round(.35 * rate))
    step = 15. / rate
    n = len(result)
    positions = np.arange(n)
    for pos in local_frames:
        lo, hi = max(0, pos - radius), min(n - 1, pos + radius)
        dip = float(result[lo:hi + 1].min())
        dist = np.maximum(0, np.maximum(lo - positions, positions - hi))
        result = np.minimum(result, dip + dist * step)
    return result


def simplify_curve_points(values, fixed_points, *, tolerance=CURVE_SIMPLIFY_TOLERANCE_DB, peak_tolerance=.05):
    """Thin dense keyframes with RDP while never letting chords overshoot peak dips."""
    n = len(values)
    if n <= 2:
        return sorted({0, n - 1, *fixed_points})
    kept = set(fixed_points) | {0, n - 1}
    anchors = sorted(kept)
    stack = [(a, b) for a, b in zip(anchors, anchors[1:]) if b - a > 1]
    while stack:
        a, b = stack.pop()
        xs = np.arange(a + 1, b)
        chord = values[a] + (values[b] - values[a]) * (xs - a) / (b - a)
        err = np.abs(values[a + 1:b] - chord)
        worst = int(np.argmax(err))
        if float(err[worst]) > tolerance:
            mid = a + 1 + worst
            kept.add(mid)
            if mid - a > 1:
                stack.append((a, mid))
            if b - mid > 1:
                stack.append((mid, b))
    xs_all = np.arange(n)
    for _ in range(n):
        pts = sorted(kept)
        interp = np.interp(xs_all, pts, values[pts])
        overshoot = interp - values
        worst = int(np.argmax(overshoot))
        if float(overshoot[worst]) <= peak_tolerance or worst in kept:
            break
        kept.add(worst)
    return sorted(kept)


def apply_clip_curve(clip, curve, *, tolerance=CURVE_SIMPLIFY_TOLERANCE_DB):
    """Write static gain_db for flat adjustments and thinned keyframes only when the curve varies."""
    if not clip.get('gain_keyframes') and float(curve.max() - curve.min()) < .02:
        clip['gain_db'] = round(float(clip.get('gain_db', 0.) + curve[0]), 3)
    else:
        clip['gain_keyframes'] = clip_points(clip, curve, tolerance=tolerance)


def project_offsets(audit, offsets, locked):
    """Share a local correction across the clips contributing to a bad junction."""
    links = []
    for at, (left, right) in audit.whole_pairs.items():
        links.append((left, right, audit.gap(audit.energy, at)))
    for at, row in audit.seams.items():
        if at in audit.pairs:
            left, right = audit.pairs[at]
            # A window spanning several clips cannot be projected onto only two scalar gains.
            if audit.clips[left]['start'] <= row['windows'][0][0] and row['windows'][1][1] <= audit.clips[right]['end']:
                links.append((left,right,matched_delta(audit.energy,row)))
    for _ in range(12):
        for left, right, before in links:
            low, high = offsets[left], offsets[right]
            added = high - low
            limit = abs(before) + max(.9, .24*abs(before))
            excess = before + added - np.clip(before + added, -limit, limit)
            if abs(excess) < .01 or (left in locked and right in locked):
                continue
            if left in locked:
                weight = 0.
            elif right in locked:
                weight = 1.
            else:
                weight = .5
            offsets[left] += float(excess) * weight
            offsets[right] -= float(excess) * (1-weight)


def clip_points(clip, delta, *, tolerance=0.0):
    """Combine the limiter envelope with the clip's current keyframes."""
    last = clip['end'] - clip['start'] - 1
    existing_pts = {f for f, _ in clip.get('gain_keyframes', ())}
    if tolerance > 0.0 and last > 1:
        full = gain_values(clip, np.arange(last + 1)) + delta[:last + 1]
        points = simplify_curve_points(full, existing_pts, tolerance=tolerance)
        return [[int(f), round(float(full[f]), 3)] for f in points]
    points = {0, last, *existing_pts}
    if last > 1:
        bends = np.flatnonzero(np.abs(np.diff(delta[:last+1], n=2)) > .001) + 1
        points.update(map(int, bends))
    points = sorted(points)
    return [[f, round(float(db + delta[f]), 3)] for f, db in zip(points, gain_values(clip, points))]


def affected_clips(audit, frame):
    """Include whole-clip and tight voiced windows that can explain a failed cut."""
    windows = audit.seams.get(frame, audit.cuts.get(frame, {})).get('windows', ())
    starts = list(audit.clips)
    touched = set(audit.pairs.get(frame, ())) | {frame}
    index = bisect_right(starts, frame) - 1
    if index >= 0:
        touched.add(starts[index])
        if starts[index] == frame and index:
            touched.add(starts[index-1])
    for a,b in windows:
        index = max(0, bisect_right(starts, a) - 1)
        for start in starts[index:bisect_right(starts, b-1)]:
            if audit.clips[start]['end'] > a:
                touched.add(start)
    return touched & audit.clips.keys()


def rollback_dips(audit, first, current):
    """Find sustained losses introduced by a retry within validated speaker turns."""
    width = max(1, round(SHORT_WINDOW_SECONDS * audit.rate))
    previous, updated = (audit.interior.prefix(energy) for energy in (first,current))
    speech = np.r_[0,np.cumsum(audit.voiced)]
    dips = []
    for turn in audit.turns:
        start, end = turn['frames']
        candidate = None
        for a in range(start+width, end-2*width+1, max(1,width//4)):
            limits = np.array([a-width,a,a+width,a+2*width])
            if np.any(np.diff(speech[limits]) < .65*width):
                continue
            levels = 10*np.log10(np.maximum(np.diff(updated[limits]),1e-16) /
                                 np.maximum(np.diff(previous[limits]),1e-16))
            loss = min(levels[0],levels[2]) - levels[1]
            if levels[1] > -2.5 or loss < 2.5:
                continue
            if candidate is None or loss > candidate['loss_lu']:
                candidate = {'frames':[a,a+width], 'loss_lu':round(float(loss),3)}
        if candidate is not None:
            dips.append(candidate)
    return dips


def plan_leveling(snapshot, measured, check_level, *, ffmpeg, fixed, protected, comparison_basis, click_check, preview_level=None):
    """Preview independent speech offsets and keep peak trims through local retries."""
    pcm, _, report = measured
    source = bound_file(pcm)
    total, rate = snapshot['main_frames'], rate_of(snapshot)
    audit = A1Continuity(snapshot, report, weighted_frames(source,total,rate,ffmpeg), protected=protected)
    peaks = true_peak_frames(source,total,rate,ffmpeg)
    # Retain the ceilings of the bound A1 measurement and leave room for interpolation.
    standard = report['standard']
    ceiling = min(standard['max_sample_peak_dbfs'], standard['adjusted_true_peak_ceiling_dbtp']) - .30
    proposed = speech_offsets(report, audit, peaks=peaks, ceiling=ceiling)
    locked = {a for a, clip in audit.clips.items()
              if any(x < clip['end'] and a < y for x,y in fixed)}
    excluded = locked | {a for a,clip in audit.clips.items() if audit.protected[a:clip['end']].any()}
    starts = tuple(audit.clips)
    edges = sorted(f for f in {*starts, *(r['end'] for r in audit.clips.values())} if 0 < f < total)
    amplitudes = gain_edge_amplitudes(source, rate, edges)
    history = []
    retained = {a: 1. for a in starts}
    reductions = dict.fromkeys(starts, 0)
    defaults = (0., None, 0.)
    targets = {a: 0. if a in excluded else proposed.get(a,defaults)[0] for a in starts}
    turn_gains = {a: 0. if a in excluded else proposed.get(a,defaults)[2] for a in starts}
    local_limits = dict.fromkeys(starts, 1.)
    left_clips = {r['end']:a for a,r in audit.clips.items()}
    reference = feasible_reference(report, audit, peaks, ceiling)
    drifts = {
        a: np.zeros(clip['end'] - a + 1, dtype=np.float64) if a in excluded
        else drift_envelope(
            audit.energy[a:clip['end']], audit.voiced[a:clip['end']], float(rate),
            target_lufs=(reference - targets[a]) if reference is not None else None,
        )
        for a, clip in audit.clips.items()
    }
    tapers, frozen, wide_peaks = set(), set(), set()
    wide_peak_frames = {}
    first_preview = None
    for attempt in range(12):
        edited = deepcopy(snapshot)
        curves = {}
        offsets = {a:(turn_gains[a] + (targets[a]-turn_gains[a])*local_limits[a])*retained[a] for a in starts}
        project_offsets(audit, offsets, excluded | frozen)
        for a, clip in audit.clips.items():
            if a in locked:
                continue
            b = clip['end']
            delta = offsets[a] + drifts[a] * retained[a]
            if 'max_gain_db' in clip:
                existing = [v for _,v in clip.get('gain_keyframes', ())] or [clip.get('gain_db',0.)]
                cap = max(0., clip['max_gain_db'] - max(existing))
                delta = np.minimum(delta, cap)
            delta = np.clip(delta, -8., 10.)
            curve = peak_envelope(peaks[a:b], delta, float(rate), ceiling)
            if a in wide_peak_frames:
                # A mandatory peak trim can itself deepen a voiced dip.
                # Widen only around the flagged frames instead of flattening the entire clip.
                curve = widen_peak_dips(curve, wide_peak_frames[a], float(rate))
            if np.max(np.abs(curve)) >= .05:
                curves[a] = curve
        # Match exposed boundaries and limit changes at audible sample steps.
        for at in edges:
            sides = []
            for start, right in ((left_clips.get(at),False),(at,True)):
                if start not in audit.clips:
                    continue
                length = audit.clips[start]['end'] - start
                index = 0 if right else length-1
                value = curves[start][index] if start in curves else 0.
                sides.append((start,length,index,value))
            if len(sides) != 2:
                continue
            lo, hi = (side[-1] for side in sides)
            exposed = abs(10**(lo/20) - 10**(hi/20))*max(amplitudes[at]) > .0035
            if at not in tapers and not exposed:
                continue
            endpoint = min(lo, hi)
            for start,length,index,value in sides:
                if start in excluded or start in frozen or value <= endpoint:
                    continue
                curve = curves.setdefault(start, np.zeros(length+1))
                curves[start] = np.minimum(curve, endpoint + abs(np.arange(length+1)-index)*55./float(rate))
        adjustments = []
        for clip in edited['tracks']['audio']:
            start,end = clip['start'],clip['end']
            if clip['track'] != 1 or start not in curves:
                continue
            curve = curves[start]
            apply_clip_curve(clip, curve)
            adjustments.append({'frames':[start,end], 'delta_db':round(float(np.median(curve[:-1])),3),
                                'min_delta_db':round(float(curve.min()),3),
                                'turn_id':proposed.get(start,defaults)[1]})
        if not adjustments:
            break
        preview = rebind(edited)
        if preview_level is None:
            rendered = check_level(preview, adjusted=True, comparison_basis=comparison_basis)
            pcm_ref, readback = rendered[0], lambda: rendered[1:]
        else:
            pcm_ref, readback = preview_level(snapshot, pcm, preview, comparison_basis=comparison_basis)
        out = bound_file(pcm_ref)
        after = weighted_frames(out,total,rate,ffmpeg)
        if first_preview is None:
            first_preview = after
        regressed = set(audit.regressions(after, interior=False))
        short_changes = {row['frame'] for row in audit.interior.regressions(after) if row['blocking']}
        clicks = set(click_check(source,out,edges,rate))
        affected = {f: sorted(affected_clips(audit, f) & curves.keys())
                    for f in sorted(regressed | short_changes | clicks)}
        # A required peak trim may leave a measurable change even with the
        # speech gain removed. Keep it as a local review if the wider trim
        # has already been tried and the seam has no new sample click.
        peak_review = {f for f in regressed | short_changes if affected[f]
                       and set(affected[f]) <= wide_peaks and f not in clicks}
        bad = ((regressed | short_changes) - peak_review) | clicks
        preview_ref, peak_ok = None, None
        if not bad:
            preview_ref, levels = readback()
            peak_ok = levels['sample_peak_pass'] and levels['adjusted_true_peak_pass']
        offenders = {a for f in (regressed | short_changes) - peak_review for a in affected[f]}
        repeated_clicks = clicks & tapers
        history.append({'accepted':peak_ok is True, 'adjustments':len(adjustments), 'attempt':attempt+1,
                        'exposed_edges':sorted(clicks), 'worsened_adjacent_levels':sorted(regressed),
                        'worsened_short_levels':sorted(short_changes),
                        'peak_limited_review':sorted(peak_review),
                        'affected_clips':affected, 'peak_pass':peak_ok, 'measurement':preview_ref})
        if peak_ok and not bad:
            history[-1]['rollback_dips'] = rollback_dips(audit,first_preview,after)
            return preview, (pcm_ref,preview_ref,levels), adjustments, history
        if peak_ok is False:
            # Only restrict frames whose real readback exceeds the peak ceiling.
            hot = true_peak_frames(out,total,rate,ffmpeg) > 10**(ceiling/20)
            for a in curves:
                b = audit.clips[a]['end']
                region = hot[a:b]
                if region.any() and a not in locked:
                    peaks[a:b][region] *= 10**(.6/20)
        tapers.update(clicks)
        # Prefer ramping a boundary taper on seam regressions before cutting the whole clip's gain.
        seam_edges = {f for f in ((regressed | short_changes) - peak_review) if f in edges and f not in tapers}
        if seam_edges:
            tapers.update(seam_edges)
        offenders.update(a for f in repeated_clicks for a in affected[f])
        for f in short_changes:
            for a in affected[f]:
                if a in frozen:
                    wide_peaks.add(a)
                    pos = int(np.clip(f - a, 0, audit.clips[a]['end'] - a))
                    wide_peak_frames.setdefault(a, set()).add(pos)
        for a in offenders:
            if seam_edges and not (affected and any(a in affected[f] for f in ((regressed | short_changes) - peak_review - seam_edges))):
                continue
            reductions[a] += 1
            if reductions[a] == 1 and abs(targets[a]-turn_gains[a]) >= .35:
                local_limits[a] = .55
            elif reductions[a] == 2 and local_limits[a] < 1.:
                local_limits[a] = .25
            elif reductions[a] <= 4:
                retained[a] *= .65
            else:
                retained[a] = 0.
                frozen.add(a)
    return snapshot, measured, [], history
