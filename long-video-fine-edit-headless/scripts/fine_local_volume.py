"""Flag possible local A1 level problems for listening on the current PCM."""
from bisect import bisect_left
from math import ceil, floor, log10
from statistics import median

from fine_a1_balance import REVIEW_LU, TARGET_GAP_LU
from fine_a1_turns import turn_gain_proposals

LOCAL_REVIEW_POLICY = 'local-speech-review-v5-post-edit'
LOCAL_REVIEW_LU = REVIEW_LU


def local_level_candidates(levels, rate=None):
    speech = [row for row in levels['speech_segments'] if row['median_400ms_lufs'] is not None]
    windows = iter(levels['speech_400ms_windows'])
    window = next(windows, None)
    candidates = []

    def flag(reason, frames, **details):
        candidates.append({'id': f'{reason}:{frames[0]}-{frames[1]}',
                           'reason': reason, 'frames': frames, **details})

    for index, row in enumerate(speech):
        start, end = row['frames']
        values = []
        while window is not None and window['frames'][0] < end:
            if start <= window['frames'][0] and window['frames'][1] <= end:
                values.append(window['lufs'])
            window = next(windows, None)
        neighbors = speech[max(0, index-1):index] + speech[index+1:index+2]
        if neighbors:
            ref = max(neighbors, key=lambda neighbor: neighbor['median_400ms_lufs'])
            delta = ref['median_400ms_lufs'] - row['median_400ms_lufs']
            if delta > LOCAL_REVIEW_LU:
                flag('quiet-relative-to-adjacent-speech', row['frames'],
                     reference_frames=ref['frames'], difference_lu=delta)
        if len(values) >= 3:
            first, last = len(values)//3, ceil(2*len(values)/3)
            delta = median(values[last:]) - median(values[:first])
            if abs(delta) > LOCAL_REVIEW_LU:
                flag('within-speech-change', row['frames'], first_to_last_change_lu=delta)
        low, high = levels['standard']['speech_peak_reference_dbfs']
        peak = row.get('median_400ms_peak_dbfs')
        if peak is None and row['sample_peak_dbfs'] is not None and row['sample_peak_dbfs'] < low:
            peak = row['sample_peak_dbfs']
        if len(values) >= 6 and peak is not None:
            if peak < low:
                flag('sustained-low-speech-peak', row['frames'], peak_dbfs=peak)
            elif peak > high:
                flag('sustained-high-speech-peak', row['frames'], peak_dbfs=peak)
    for joint in levels['cut_joints']:
        if abs(joint['delta_lu']) > LOCAL_REVIEW_LU:
            at = joint['frame']
            flag('speech-level-at-cut', [at, at+1], **joint)
    if rate is not None:
        for frames, parts in speech_trends(levels['speech_400ms_windows'], float(rate)):
            flag('across-speech-trend', frames, thirds_lufs=parts)
    return candidates


def plan_a1_gains(levels, clips, peaks, energy, rate, *, fixed=(), protected=(), peak_target=-4.1,
                  boundary=None, turn_true_peaks=None, edge_amplitudes=None):
    """Evaluate every VAD segment using adjacent speech and exact local peak headroom.

    \x60gain_db\x60 is absolute clip gain. PCM measurements already include the input gain.
    """
    import numpy as np

    speech = levels['speech_segments']
    windows = levels['speech_400ms_windows']
    mids = [window_midpoint(row) for row in windows]
    clip_starts = [row['start'] for row in clips]
    rating = [row['median_400ms_lufs'] if row['median_400ms_lufs'] is not None else
              10*log10(max(1e-20, float(energy[a:b].mean())))
              for row in speech for a,b in [row['frames']]]
    # Calibrate the fallback for speech shorter than a 400 ms loudness window.
    calibrated = [level - 10*log10(max(1e-20, float(energy[a:b].mean())))
                  for row,level in zip(speech,rating) for a,b in [row['frames']]
                  if row['median_400ms_lufs'] is not None]
    offset = median(calibrated) if calibrated else 0
    rating = [v if row['median_400ms_lufs'] is not None else v+offset for row,v in zip(speech,rating)]
    baseline = median(rating) if rating else None
    fixed = sorted(fixed)
    minimum = max(1, round(rate * .08))
    regions, assessed = [], []

    def db(sample):
        return 20*log10(max(1e-10, float(sample)))

    def quiet_edge(anchor, lo, hi):
        if lo >= hi:
            return lo
        def score(f):
            quiet = max(peaks[max(0,f-1):f+1])
            if boundary is not None and f<len(peaks):
                quiet = .45*quiet + 3*boundary[f]
            return quiet + .002*abs(f-anchor)
        return min(range(lo,hi+1), key=score)

    def add(left, right, delta, *, peak_fix=False, turn_id=None):
        start = max(0, bisect_left(clip_starts, left) - 1)
        added = []
        for clip in clips[start:]:
            a,b = max(left,clip['start']),min(right,clip['end'])
            if clip['start'] >= right:
                break
            protected_peak = peak_fix and any(x < b and a < y for x, y in protected)
            if (clip.get('fade_in_frames') or clip.get('fade_out_frames')
                    or clip.get('allow_gain_split') is False or protected_peak):
                if b<=a:
                    continue
                if peak_fix:
                    a,b = clip['start'],clip['end']
                elif (a,b)!=(clip['start'],clip['end']):
                    continue
            blocked = [*fixed, *[entry['frames'] for entry in regions]]
            if not peak_fix:
                blocked.extend(protected)
            if b<=a or any(x<b and a<y for x,y in blocked):
                continue
            peak = db(peaks[a:b].max())
            if turn_true_peaks is not None:
                peak = max(peak, db(turn_true_peaks[a:b].max()))
            ceiling = clip.get('max_gain_db', float('inf')) - clip.get('gain_db',0)
            if peak_fix:
                delta_db = round(peak_target - peak, 2)
            elif delta < 0:
                delta_db = round(max(delta, -10), 2)
            else:
                delta_db = round(max(0, min(delta, peak_target - peak, ceiling, 10)), 2)
            if (peak_fix and delta_db >= 0) or (not peak_fix and (abs(delta_db) < .5 or b-a < minimum)):
                continue
            entry = {'frames':[a,b], 'gain_db':round(clip.get('gain_db',0)+delta_db,2),
                     'delta_db':delta_db, 'kind':'peak' if peak_fix else 'speech'}
            if turn_id:
                entry['turn_id'] = turn_id
            regions.append(entry)
            added.append(entry)
        return added

    # Locate overloads even when the loudest element is an applause or laugh.
    if any(v is not None and v > -3 for v in (
            levels['metrics'].get('sample_peak_dbfs'),levels['metrics'].get('true_peak_dbtp'))):
        hot_grid = np.maximum(peaks, turn_true_peaks) if turn_true_peaks is not None else peaks
        hot = np.flatnonzero(hot_grid > 10**(-3.6/20))
        for run in np.split(hot,np.flatnonzero(np.diff(hot)>round(.24*rate))+1):
            if len(run):
                a,b = int(run[0]),int(run[-1])+1
                pad = max(1,round(.12*rate))
                add(quiet_edge(a,max(0,a-pad),a),quiet_edge(b,b,min(len(peaks),b+pad)),0,peak_fix=True)

    def add_balance_rows(reason):
        rows = (row for row in levels.get('a1_balance_candidates', ()) if row['reason'] == reason)
        for row in rows:
            requested = row['requested_delta_db'] if row['automatic'] else 0
            added = add(*row['frames'], requested) if requested else []
            for entry in added:
                entry['balance_id'] = row['id']
            assessed.append({'id': row['id'], 'frames': row['frames'], 'measurement': reason,
                             'requested_delta_db': requested, 'adjustments': added,
                             'needs_audition': not bool(added), 'result': 'adjust' if added else 'review'})

    add_balance_rows('short-speech-level-at-cut')

    # Normalize sustained differences before adding the small, local adjustments.
    turn_plans = []
    existing_edges = set(clip_starts) | {clip['end'] for clip in clips}
    pad = max(1, round(.12 * rate))
    for row, proposals in turn_gain_proposals(levels, clips, rate):
        added = []
        for (a, b), delta in proposals:
            left = a if a in existing_edges else quiet_edge(a, a, max(a, min(b - minimum, a + pad)))
            right = b if b in existing_edges else quiet_edge(b, min(b, max(left + minimum, b - pad)), b)
            added.extend(add(left, right, delta, turn_id=row['id']))
        requested = max((delta for _, delta in proposals), key=abs, default=0)
        turn_plans.append((row, proposals, added, requested))
    for row, proposals, added, requested in turn_plans:
        applied = added
        needs_review = not applied or sum(b - a for entry in applied for a, b in [entry['frames']]) < sum(
            b - a for (a, b), _ in proposals) or any(
            abs(entry['delta_db']) + .15 < abs(delta) for entry in applied for (a, b), delta in proposals
            if a <= entry['frames'][0] < entry['frames'][1] <= b)
        assessed.append({'id': row['id'], 'frames': row['frames'], 'measurement': 'speaking-turn',
                         'target_lufs': row['target_lufs'], 'requested_delta_db': requested,
                         'adjustments': applied, 'needs_audition': needs_review,
                         'result': 'limited-or-already-covered' if needs_review else 'adjust'})

    add_balance_rows('sustained-clip-level')

    if 'a1_voice_candidates' in levels:
        candidates = levels['a1_voice_candidates']
        for row in sorted(candidates, key=lambda r: r['difference_lu'], reverse=True):
            a,b = row['frames']
            requested = 0.0
            added = []
            if row['automatic']:
                supported = row.get('voiced_gaps_lu', row['gaps_lu'])
                deficit = min(abs(g) for g in (*row['gaps_lu'], *supported))
                direction = 1 if row['gaps_lu'][0] > 0 else -1
                requested = round(direction * min(deficit * .8, deficit - TARGET_GAP_LU), 2)
                pad = max(1,round(.12*rate))
                left = quiet_edge(a,max(0,a-pad),a)
                right = quiet_edge(b,b,min(len(peaks),b+pad))
                if 'a1_clip_measurements' in levels:
                    # Nearby existing edits can cover the word without a micro-split.
                    for clip in clips[max(0, bisect_left(clip_starts, left) - 1):]:
                        start, end = clip['start'], clip['end']
                        if start >= right:
                            break
                        if 0 < left - start <= min(pad, round(.06 * rate)):
                            left = start
                        if 0 < end - right <= min(pad, round(.06 * rate)):
                            right = end
                # Preserve narrow candidates up to the write boundary. Allow
                # the other portion of a partly handled utterance to be planned.
                pending = [(left,right)]
                for lo,hi in [*fixed,*protected,*[entry['frames'] for entry in regions]]:
                    pending = [part for x,y in pending
                               for part in ((x,min(y,lo)), (max(x,hi),y)) if part[0]<part[1]]
                for x,y in pending:
                    if x < b and a < y:
                        added.extend(add(x,y,requested))
                for entry in added:
                    entry['voice_id'] = row['id']
            applied = min((abs(r['delta_db']) for r in added), default=0.0)
            hits = sum(max(0,min(b,y)-max(a,x)) for x,y in (r['frames'] for r in added))
            needs_review = not row['automatic'] or applied+.15<abs(requested) or hits<b-a
            reference = levels.get('a1_speech_reference_lufs')
            raw_peak = db(peaks[a:b].max()) if requested > 0 else 0
            if requested > 0 and turn_true_peaks is not None:
                raw_peak = max(raw_peak, db(turn_true_peaks[a:b].max()))
            if (requested > 0 and applied + .15 < requested and reference is not None
                    and peak_target - raw_peak + .15 < requested):
                # If a quiet word is peak-limited, a verified louder reference
                # can move toward the program level without boosting the peak.
                for key, level in zip(('previous_windows', 'following_windows'), row['adjacent_lufs']):
                    windows = row.get(key, ())
                    if not windows or level is None or level <= reference + TARGET_GAP_LU:
                        continue
                    first, last = windows[0][0], windows[-1][1]
                    reduction = min(requested - applied, level - reference - TARGET_GAP_LU)
                    for clip in clips[max(0, bisect_left(clip_starts, first) - 1):]:
                        x, y = clip['start'], clip['end']
                        if x >= last:
                            break
                        if min(last, y) - max(first, x) < max(.4 * rate, .8 * (y - x)):
                            continue
                        for entry in add(x, y, -reduction):
                            entry['balance_id'] = row['id']
            assessed.append({'id':row['id'],'frames':[a,b],'estimate_lufs':row['level_lufs'],
                             'adjacent_lufs':row['adjacent_lufs'],'gaps_lu':row['gaps_lu'],
                             'measurement':row['evidence'],'requested_delta_db':requested,
                             'adjustments':added,'needs_audition':needs_review,
                             'result':('limited-or-already-covered' if row['automatic'] and needs_review else
                                       'adjust' if added else 'review-voice-context')})
        if edge_amplitudes is not None:
            limit_gain_edges(regions, edge_amplitudes, len(peaks))
            for row in assessed:
                if any(r.get('edge_limited') for r in row['adjustments']):
                    row['needs_audition'] = True
                    row['result'] = 'limited-at-gain-edge'
        return sorted((r for r in regions if r['delta_db']), key=lambda row: row['frames']), sorted(
            assessed, key=lambda row: row['frames'])

    def inspect(a,b, level, ref, lower, upper, representative_peak):
        deficit = ref-level
        # Clearly lower adjacent speech, or persistently low speech peaks with a smaller deficit.
        if deficit < 2.75 and (deficit < 1.7 or representative_peak is None or representative_peak >= -13):
            return [], False
        delta = deficit*.8
        pad = max(1,round(.1*rate))
        left,right = quiet_edge(a,max(lower,a-pad),a),quiet_edge(b,b,min(upper,b+pad))
        spans = [(left,right)]
        if right-left >= 1.6*rate and peak_target-db(peaks[left:right].max()) < min(delta,1.75):
            middle = (left+right)//2
            cut = quiet_edge(middle,middle-pad,middle+pad)
            spans = [(left,cut),(cut,right)]
        additions = [entry for x,y in spans for entry in add(x,y,delta)]
        return additions, not additions or max(x['delta_db'] for x in additions) < min(delta*.6,1.5)

    for index,(row,level) in enumerate(zip(speech,rating)):
        a,b = row['frames']
        lo = speech[index-1]['frames'][1] if index else 0
        hi = speech[index+1]['frames'][0] if index+1<len(speech) else len(peaks)
        neighbors = rating[max(0,index-2):index]+rating[index+1:index+3]
        reference = median([*neighbors,baseline])
        options = windows[bisect_left(mids,a):bisect_left(mids,b)]
        potential = []
        if len(options) >= 6:
            # Assess quieter parts of a sentence independently of a loud onset or stressed word.
            count = max(3, round((b-a)/(1.5*rate)))
            parts = np.array_split(options,min(count,len(options)//2))
            internal = [quiet_edge(round(window_midpoint(part[0])),
                        round(window_midpoint(part[0]))-minimum,
                        round(window_midpoint(part[0]))+minimum) for part in parts[1:]]
            for left,right,part in zip([a,*internal],[*internal,b],parts):
                potential.append((left,right,median(w['lufs'] for w in part),left,right))
            part_levels = [p[2] for p in potential]
            reference = max(reference, min(max(part_levels), baseline+1.5))
            if max(part_levels)-min(part_levels) < 2.75:
                potential = []
        if not potential:
            potential = [(a,b,level,lo,hi)]
        inspected = [inspect(x,y,value,reference,l,r,row.get('median_400ms_peak_dbfs')) for x,y,value,l,r in potential]
        added = [entry for additions,_ in inspected for entry in additions]
        previous = any(x < b and a < y for x,y in fixed)
        needs_review = ((not calibrated and row['median_400ms_lufs'] is None) or
                        any(needs_review for _,needs_review in inspected))
        assessed.append({'frames':[a,b],'estimate_lufs':round(level,3),'reference_lufs':round(reference,3),
                         'measurement':'400ms-lufs' if row['median_400ms_lufs'] is not None else 'short-window-energy',
                         'adjustments':added, 'result':('review-gain' if previous else 'adjust' if added
                                     else 'check-context-or-headroom' if needs_review else 'within-context'),
                         'needs_audition':needs_review and not previous})
    return sorted(regions,key=lambda row:row['frames']),assessed


def limit_gain_edges(regions, read_amplitudes, frames):
    """Reduce automatic changes toward unity at exposed sample boundaries."""
    regions = sorted(regions, key=lambda row: row['frames'])
    if not regions:
        return
    factors = [10 ** (row['delta_db'] / 20) for row in regions]
    starts = {row['frames'][0]: i for i, row in enumerate(regions)}
    ends = {row['frames'][1]: i for i, row in enumerate(regions)}
    edges = sorted(f for f in set(starts) | set(ends) if 0 < f < frames)
    levels = read_amplitudes(edges) if edges else {}
    margin = .0035

    def factor(i):
        return factors[i] if i is not None else 1.0

    for _ in range(3):
        for at in (*edges, *reversed(edges)):
            left, right = ends.get(at), starts.get(at)
            rising = factor(right) >= factor(left)
            high, low = (right, left) if rising else (left, right)
            upper, lower = factor(high), factor(low)
            cap = margin / max(levels[at][int(rising)], 1e-10)
            if upper - lower <= cap:
                continue
            if upper > 1 > lower:
                strain = cap / (upper - lower)
                factors[high] = 1 + (upper - 1) * strain
                factors[low] = 1 + (lower - 1) * strain
            elif upper > 1:
                factors[high] = lower + cap
            else:
                factors[low] = upper - cap
    for row, factor in zip(regions, factors):
        signed = 2000 * log10(factor)
        delta = (floor(signed + 1e-8) if signed >= 0 else ceil(signed - 1e-8)) / 100
        if abs(delta) + .01 < abs(row['delta_db']):
            row['edge_limited'] = True
        row['gain_db'] = round(row['gain_db'] - row['delta_db'] + delta, 2)
        row['delta_db'] = delta


def window_midpoint(window):
    start, end = window['frames']
    return (start + end) / 2


def third_edges(start, end):
    return [start + (end - start) * i / 3 for i in range(4)]


def speech_trends(windows, rate):
    """Look across adjacent utterances. Listening confirms speaker and content."""
    if not windows:
        return
    midpoints = [window_midpoint(w) for w in windows]
    runs = [0]
    runs.extend(i for i in range(1, len(windows))
                if windows[i]['frames'][0] - windows[i-1]['frames'][1] > 2 * rate)
    runs.append(len(windows))
    hop = round(5 * rate)
    for first, stop in zip(runs, runs[1:]):
        start, end = windows[first]['frames'][0], windows[stop-1]['frames'][1]
        picks = []
        for seconds in (10, 20, 30):
            length = round(seconds * rate)
            if end - start < length:
                continue
            starts = set(range(start, end-length+1, hop)) | {end-length}
            for left in sorted(starts):
                right = left + length
                edges = [bisect_left(midpoints, edge, first, stop) for edge in third_edges(left, right)]
                if any(b-a < 3 for a,b in zip(edges, edges[1:])):
                    continue
                parts = [round(median(w['lufs'] for w in windows[a:b]), 3) for a,b in zip(edges, edges[1:])]
                early, middle, late = parts
                slope = late - early
                monotone = (middle-early)*(late-middle) > 0 and min(abs(middle-early), abs(late-middle)) >= 0.75
                if abs(slope) > LOCAL_REVIEW_LU or (monotone and abs(slope) >= 3):
                    picks.append((abs(slope), left, right, parts))
        # Keep the strongest observation for substantially overlapping scans in the same direction.
        selected = []
        for score, left, right, parts in sorted(picks, key=lambda row: (-row[0], row[1], row[2])):
            if any(min(right,b)-max(left,a) >= 0.5*min(right-left,b-a)
                   and (parts[-1]-parts[0])*(values[-1]-values[0]) > 0
                   for a,b,values in selected):
                continue
            selected.append((left,right,parts))
        for left,right,parts in sorted(selected):
            yield [left,right], parts


def compare_local_levels(initial, adjusted, candidates):
    """Compare identical voice windows, independent of the second VAD pass."""
    before = initial.get('speech_400ms_windows', [])
    midpoints = [window_midpoint(w) for w in before]
    after = {tuple(w['frames']): w['lufs'] for w in adjusted.get('comparison_400ms_windows', [])}
    comparisons = []
    for candidate in candidates:
        start, end = candidate['frames']
        edges = [bisect_left(midpoints, edge) for edge in third_edges(start, end)]
        pairs = [before[a:b] for a,b in zip(edges, edges[1:])]
        initial_lufs = [round(median(w['lufs'] for w in part), 3) if part else None for part in pairs]
        matched = [[after.get(tuple(w['frames'])) for w in part] for part in pairs]
        adjusted_lufs = [round(median(part), 3) if part and None not in part else None for part in matched]
        complete = None not in initial_lufs and None not in adjusted_lufs
        is_trend = candidate['reason'] in ('within-speech-change', 'across-speech-trend')
        worse = (complete and is_trend and
                 abs(adjusted_lufs[-1]-adjusted_lufs[0]) > abs(initial_lufs[-1]-initial_lufs[0]) + 0.1)
        comparisons.append({'id': candidate['id'], 'frames': candidate['frames'],
                            'before_lufs': initial_lufs, 'after_lufs': adjusted_lufs,
                            'window_counts': [len(part) for part in pairs], 'trend_worsened': worse})
    return comparisons


def local_review_complete(candidates, decisions, *, zones=None, zone_decisions=None):
    """Require an explicit decision and listening evidence for each flagged range.

    Accepts either per-candidate `decisions` (matching candidate['id']) or grouped
    `zone_decisions` (matching zone['zone_id'] from `group_local_candidates`).
    """
    heard = {row.get('id') for row in (decisions or [])
             if isinstance(row, dict) and row.get('result') in ('keep', 'adjust')
             and isinstance(row.get('evidence'), str) and row['evidence'].strip()}
    if zones and zone_decisions:
        zone_map = {z['zone_id']: z for z in zones if isinstance(z, dict) and z.get('zone_id')}
        for row in zone_decisions:
            if (isinstance(row, dict) and row.get('zone_id') in zone_map
                    and row.get('result') in ('keep', 'adjust')
                    and isinstance(row.get('evidence'), str) and row['evidence'].strip()):
                heard.update(zone_map[row['zone_id']].get('candidate_ids', []))
    return all(candidate['id'] in heard for candidate in candidates)


def expand_zone_decisions(zones, zone_decisions):
    """Expand grouped zone_decisions into per-candidate decision dicts."""
    zone_map = {z['zone_id']: z for z in (zones or []) if isinstance(z, dict) and z.get('zone_id')}
    expanded = []
    for row in (zone_decisions or []):
        if not isinstance(row, dict) or row.get('zone_id') not in zone_map:
            continue
        zone = zone_map[row['zone_id']]
        for cid in zone.get('candidate_ids', []):
            expanded.append({
                'id': cid,
                'zone_id': row['zone_id'],
                'result': row.get('result'),
                'evidence': row.get('evidence', ''),
            })
    return expanded


def group_local_candidates(candidates, rate=50.0, *, merge_gap_seconds=10.0):
    """Merge overlapping or nearby local volume candidates into contiguous review zones.

    Prevents hundreds of overlapping cut/window/trend flags from requiring hundreds of
    separate AI sign-offs; each zone identifies a representative worst-case spot-check range.
    """
    if not candidates:
        return []
    gap_frames = round(float(rate or 50.0) * merge_gap_seconds)
    ordered = sorted(candidates, key=lambda c: (c['frames'][0], c['frames'][1], c.get('id', '')))
    zones = []
    for item in ordered:
        a, b = item['frames']
        if zones and a <= zones[-1]['frames'][1] + gap_frames:
            z = zones[-1]
            z['frames'][1] = max(z['frames'][1], b)
            z['candidate_ids'].append(item['id'])
            if item.get('reason') and item['reason'] not in z['reasons']:
                z['reasons'].append(item['reason'])
            z['items'].append(item)
        else:
            zones.append({
                'frames': [a, b],
                'candidate_ids': [item['id']],
                'reasons': [item['reason']] if item.get('reason') else [],
                'items': [item],
            })
    result = []
    for idx, z in enumerate(zones, 1):
        # Pick highest-magnitude candidate inside the zone as the spot-check sample.
        def severity(c):
            return max(
                abs(c.get('difference_lu', 0) or 0),
                abs(c.get('second_half_change_lu', 0) or 0),
                abs(c.get('delta_lu', 0) or 0),
                abs((c.get('peak_dbfs') or -12) + 12) if c.get('reason') == 'sustained-low-speech-peak' else 0,
            )
        worst = max(z['items'], key=severity)
        result.append({
            'zone_id': f'vol-zone-{idx:02d}',
            'frames': z['frames'],
            'count': len(z['candidate_ids']),
            'reasons': z['reasons'],
            'candidate_ids': z['candidate_ids'],
            'spot_check_frames': worst['frames'],
            'spot_check_reason': worst.get('reason'),
        })
    return result
