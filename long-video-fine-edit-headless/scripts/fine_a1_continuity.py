"""Plan speech continuity corrections on the existing A1 clips."""
from copy import deepcopy

import numpy as np

from fine_a1_balance import REVIEW_LU, TARGET_GAP_LU
from fine_a1_dynamics import InternalSpeechWindows, MIN_SPEECH_ENERGY, material_gap_growth
from fine_a1_join import gain_values, matched_delta, spike_curve
from fine_timeline import rate_of, rebind

POLICY = 'a1-continuity-v2'
SHORT_CLIP_SECONDS = 1.5
MAX_TRIM_DB = 3.


def frame_mask(size, intervals):
    mask = np.zeros(size, dtype=bool)
    for start, end in intervals:
        mask[start:end] = True
    return mask


def relative_energy(energy, clip, changed):
    offsets = np.arange(clip['end'] - clip['start']) + .5
    return energy * 10 ** ((gain_values(changed, offsets) - gain_values(clip, offsets)) / 10)


def add_gain(clip, amount):
    """Shift the existing gain curve by a bounded amount."""
    last = clip['end'] - clip['start'] - 1
    positions = sorted({0, last, *(offset for offset, _ in clip.get('gain_keyframes', ()))})
    return [[offset, round(float(db + amount), 3)] for offset, db in zip(positions, gain_values(clip, positions))]


class A1Continuity:
    def __init__(self, snapshot, report, energy, *, protected=()):
        self.rate = float(rate_of(snapshot))
        self.energy = energy
        self.support = report['a1_join_support']
        self.protected = frame_mask(len(energy), [*protected, *self.support['protected']])
        self.voiced = frame_mask(len(energy), self.support['voiced']) & ~self.protected
        self.periodic = frame_mask(len(energy), self.support['periodic']) & self.voiced
        self.clips = {r['start']:r for r in sorted(snapshot['tracks']['audio'], key=lambda c:c['start'])
                      if r['track'] == 1}
        self.cuts = {row['frame']:row for row in report['a1_cut_measurements']}
        self.turns = report.get('a1_speaking_turns', ())
        self.pairs = {}
        self.source = energy.copy()
        for clip in self.clips.values():
            a, b = clip['start'], clip['end']
            offsets = np.arange(b-a) + .5
            self.source[a:b] *= 10 ** (-gain_values(clip, offsets) / 10)
        for left, right in zip(self.clips.values(), list(self.clips.values())[1:]):
            a, b = left['start'], right['start']
            if left['end'] == b and self.clip_level(energy, a) is not None and self.clip_level(energy, b) is not None:
                self.pairs[b] = (a, b)
        self.whole_pairs = {f: (a, b) for f, (a, b) in self.pairs.items()
                            if min(self.clips[x]['end'] - x for x in (a, b)) >= SHORT_CLIP_SECONDS * self.rate}
        self.seams = {f: row for f, row in self.cuts.items()
                      if row.get('voiced_masks') and row['content'] == 'speech'}
        for f in self.pairs.keys() - self.whole_pairs.keys() - self.seams.keys():
            context = self.short_clip_context(f)
            if context is not None:
                self.seams[f] = context
        self.interior = InternalSpeechWindows(energy, self.support, self.cuts, self.rate)
        self.peak_windows = self.scan_windows()
        self.baseline_peaks = self.peak_contrast(energy)

    def clip_level(self, energy, start, *, audible=True):
        end = self.clips[start]['end']
        samples = energy[start:end][self.voiced[start:end]]
        if not len(samples) or (audible and samples.mean() < MIN_SPEECH_ENERGY):
            return None
        return 10 * np.log10(max(1e-16, samples.mean()))

    def gap(self, energy, frame):
        left, right = self.pairs[frame]
        return float(self.clip_level(energy, right, audible=False) - self.clip_level(energy, left, audible=False))

    def short_clip_context(self, frame):
        """Use more of the same speech when a short clip lacks a voiced cut window."""
        width = max(1, round(.4 * self.rate))
        a, b = frame-width, frame+width
        if a < 0 or b > len(self.energy) or self.protected[a:b].any():
            return None
        turns = [t['frames'] for t in self.turns if t['frames'][0] < b and a < t['frames'][1]]
        if turns:
            if not any(x <= a and b <= y for x,y in turns):
                return None
        else:
            # Widen only across source-contiguous edits when speaker turns are unavailable.
            nearby = [row for f,row in self.cuts.items() if a < f < b]
            if not nearby or not all(row.get('continuous_source') for row in nearby):
                return None
        windows = [(a,frame),(frame,b)]
        masks = [self.voiced[x:y] for x,y in windows]
        if any(mask.sum() < .6*width or not self.periodic[x:y].any()
               for mask,(x,y) in zip(masks,windows)):
            return None
        return {'windows':windows, 'voiced_masks':masks}

    def junction_gap(self, energy, frame):
        if frame in self.whole_pairs:
            return self.gap(energy,frame)
        if frame in self.seams:
            return matched_delta(energy,self.seams[frame])
        return None

    def regressions(self, energy, extents=(), *, interior=True):
        """Compare original voiced windows and all adjacent, measurable clips."""
        bad = {f for f in self.whole_pairs if material_gap_growth(self.gap(self.energy, f), self.gap(energy, f))}
        bad.update(f for f,row in self.seams.items()
                   if material_gap_growth(matched_delta(self.energy,row), matched_delta(energy,row)))
        if interior:
            bad.update(row['frame'] for row in self.interior.regressions(energy, changed=extents)
                       if row['blocking'])
            level, reference = self.peak_contrast(energy)
            before = self.baseline_peaks[0]-self.baseline_peaks[1]
            after = level-reference
            starts = self.peak_windows[0][0]
            bad.update(map(int,starts[(after > REVIEW_LU) & material_gap_growth(
                np.maximum(0.,before),np.maximum(0.,after))]))
        return sorted(bad)

    def same_speech(self, left, right):
        frame = right['start']
        return (left['end'] == frame and (self.cuts.get(frame, {}).get('continuous_source')
                or any(a <= left['start'] and right['end'] <= b
                       for a, b in (t['frames'] for t in self.turns))))

    def adjustable(self, clip):
        a, b = clip['start'], clip['end']
        return b-a > 2 and not self.protected[a:b].any() and not (
            clip.get('fade_in_frames') or clip.get('fade_out_frames'))

    def neighboring_corrections(self):
        for frame, (a, b) in self.pairs.items():
            left, right = self.clips[a], self.clips[b]
            gap = self.junction_gap(self.energy, frame)
            raw_gap = self.junction_gap(self.source, frame)
            if (gap is None or abs(gap) <= REVIEW_LU or not material_gap_growth(raw_gap, gap)
                    or not self.same_speech(left, right)):
                continue
            # Use both neighboring gaps in the planner, including the other end of a short clip.
            for start, direction in ((b, -np.sign(gap)), (a, np.sign(gap))):
                clip = self.clips[start]
                if not self.adjustable(clip) or clip['end']-start >= SHORT_CLIP_SECONDS*self.rate:
                    continue
                if direction > 0 and self.periodic[start:clip['end']].sum() < max(2, round(self.rate*.08)):
                    continue
                amount = float(direction * min(MAX_TRIM_DB, abs(gap)-max(TARGET_GAP_LU, abs(raw_gap))))
                yield {'clip_start':start, 'frame':frame, 'amount':amount,
                       'reason':'adjacent-clip', 'severity':abs(gap),
                       'before_lu':round(gap,3), 'source_estimate_lu':round(raw_gap,3)}

    def scan_windows(self):
        size = len(self.energy)
        peak, edge, context = (max(1, round(self.rate*ms/1000)) for ms in (80, 160, 400))
        starts = np.arange(context, size-peak-context+1)
        ends = starts + peak
        voice = np.r_[0, np.cumsum(self.voiced)]
        periodic = np.r_[0, np.cumsum(self.periodic)]
        blocked = np.r_[0, np.cumsum(self.protected)]
        windows = [(starts,ends,peak)]
        windows += [part for width in (edge,context)
                    for part in ((starts-width,starts,width),(ends,ends+width,width))]
        valid = np.ones(len(starts), dtype=bool)
        counts = []
        for a,b,width in windows:
            count = voice[b]-voice[a]
            valid &= ((count >= .75*width) & (periodic[b]-periodic[a] >= max(1, round(.30*width)))
                      & (blocked[b] == blocked[a]))
            counts.append(count)
        return [(a[valid],b[valid],count[valid]) for (a,b,_),count in zip(windows,counts)]

    def peak_contrast(self, energy):
        prefix = self.interior.prefix(energy)
        level, *context = [10*np.log10(np.maximum(1e-16,(prefix[b]-prefix[a])/count))
                           for a,b,count in self.peak_windows]
        return level, np.maximum.reduce(context)

    def short_peaks(self):
        """Scan every timeline frame with 80, 160 and 400 ms voiced windows."""
        starts, ends, _ = self.peak_windows[0]
        loud, reference = self.baseline_peaks
        raw_loud, raw_reference = self.peak_contrast(self.source)
        excess = loud-reference
        hits = np.flatnonzero((excess > REVIEW_LU) & (reference >= 10*np.log10(MIN_SPEECH_ENERGY)))
        width = max(1, round(.08*self.rate))
        for group in np.split(hits, np.flatnonzero(np.diff(starts[hits])>width)+1):
            if not len(group):
                continue
            index = group[np.argmax(excess[group])]
            a,b = int(starts[index]),int(ends[index])
            yield {'frame':a, 'frames':[a,b], 'severity':float(excess[index]),
                   'before_lu':round(float(excess[index]),3),
                   'source_estimate_lu':round(float(raw_loud[index]-raw_reference[index]),3),
                   'reason':'short-peak', 'reference_db':float(reference[index])}

    def peak_excess(self, energy, row):
        a,b = row['frames']
        return float(10*np.log10(max(1e-16,energy[a:b][self.voiced[a:b]].mean()))-row['reference_db'])

    def plan(self, snapshot, *, skip=()):
        current = self.energy.copy()
        changed = {}
        accepted = []
        residual = []
        peaks = list(self.short_peaks())
        candidates = list(self.neighboring_corrections())
        for row in peaks:
            a,b = row['frames']
            clip = next((c for c in self.clips.values() if c['start'] <= a and b <= c['end']), None)
            if (clip is not None and self.adjustable(clip)
                    and material_gap_growth(row['source_estimate_lu'], row['before_lu'])):
                candidates.append({**row, 'clip_start':clip['start'],
                                   'amount':-min(MAX_TRIM_DB,row['severity']-TARGET_GAP_LU)})
        for row in sorted(candidates, key=lambda r:-r['severity']):
            start = row['clip_start']
            if start in skip or start in changed:
                continue
            clip = self.clips[start]
            end = clip['end']
            frame = row['frame']
            before = (self.peak_excess(current,row) if row['reason']=='short-peak'
                      else abs(self.junction_gap(current,frame)))
            if before <= TARGET_GAP_LU:
                continue
            for fraction in (1., .6, .33):
                amount = float(np.copysign(min(abs(row['amount']), before-TARGET_GAP_LU),row['amount']) * fraction)
                curve = (spike_curve(clip,row['frames'],self.rate,-amount) if row['reason']=='short-peak'
                         else add_gain(clip, amount))
                if max(v for _,v in curve) > clip.get('max_gain_db', float('inf')):
                    continue
                patch = {**clip, 'gain_keyframes':curve}
                prediction = current.copy()
                prediction[start:end] = relative_energy(current[start:end],clip,patch)
                if row['reason']=='short-peak':
                    after = self.peak_excess(prediction,row)
                else:
                    after = abs(self.junction_gap(prediction,frame))
                if before-after < .45 or self.regressions(prediction,[(start,end)]):
                    continue
                changed[start] = patch
                current = prediction
                accepted.append({**row, 'extent':[start,end], 'after_lu':round(after,3)})
                break
        for row in peaks:
            remaining = self.peak_excess(current,row)
            if remaining > REVIEW_LU:
                residual.append({**row,'after_lu':round(remaining,3)})
        for frame, sides in self.pairs.items():
            gap = self.junction_gap(current,frame)
            if gap is not None and abs(gap)>REVIEW_LU:
                residual.append({'frame':frame,'clip_starts':list(sides),'reason':'adjacent-clip',
                                 'before_lu':round(self.junction_gap(self.energy,frame),3),'after_lu':round(gap,3)})
        if not changed:
            return snapshot, accepted, residual
        result = deepcopy(snapshot)
        result['tracks']['audio'] = [changed.get(clip['start'],clip) if clip['track']==1 else clip
                                      for clip in result['tracks']['audio']]
        return rebind(result), accepted, residual
