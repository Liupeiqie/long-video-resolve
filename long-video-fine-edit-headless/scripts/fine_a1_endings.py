"""Keep automatic gain from turning a speaker's natural ending into an accent."""
from copy import deepcopy

import numpy as np

from fine_a1_continuity import A1Continuity, relative_energy
from fine_a1_dynamics import MIN_SPEECH_ENERGY, material_gap_growth
from fine_a1_join import gain_values, matched_delta
from fine_timeline import rebind


POLICY = 'a1-natural-speech-ending-v1'


def peak_level(energy, start, end, width):
    """Use short audible peaks as a check on the ending and its own phrase."""
    values = energy[start:end]
    if len(values) < width:
        return -np.inf
    windows = np.convolve(values, np.full(width, 1/width), mode='valid')
    return float(10*np.log10(max(1e-16, windows.max()))-.691)


def clip_gain_ceiling(clip, start, end, ceiling, ramp):
    """Cap gain in the ending, interpolating to the existing curve outside it."""
    base = clip['start']
    last = clip['end'] - base - 1
    a, b = start-base, end-base-1
    left, right = max(0,a-ramp), b
    if end < clip['end']:
        # Finish the return to the original gain before any following speech.
        b = max(a,b-ramp)
    else:
        right = last
    offsets = np.array(sorted({0,last,*range(left,right+1),
                               *(i for i,_ in clip.get('gain_keyframes', ()))}))
    original = gain_values(clip,offsets)
    cap = original.copy().astype(float)
    mask = (offsets>=a) & (offsets<=b)
    cap[mask] = np.minimum(original[mask],ceiling)
    for near, far, inside in ((a,left,(offsets>=left)&(offsets<a)),
                              (b,right,(offsets>b)&(offsets<=right))):
        if inside.any():
            nearby_gain = float(gain_values(clip,near))
            taper = (offsets[inside]-far)/(near-far)
            trim = max(0.,nearby_gain-ceiling)
            cap[inside] = original[inside]-taper*trim
    if (original-cap).max() < .001:
        return None
    points = [[int(i),round(float(gain),3)] for i,gain in zip(offsets,cap)]
    result = []
    for x,y in points:
        if len(result)>=2:
            a,c = result[-2]
            b,d = result[-1]
            if abs((c+(y-c)*(b-a)/(x-a))-d)<.001:
                result.pop()
        result.append([x,y])
    return {**clip,'gain_keyframes':result}


def ending_positions(audit):
    """Prefer confirmed speaker changes and use actual quiet gaps within a turn."""
    rate = audit.rate
    turns = [tuple(t['frames']) for t in audit.turns]
    confirmed = {end:start for start,end in turns}
    audible = audit.voiced & (audit.source >= MIN_SPEECH_ENERGY)
    gaps = np.flatnonzero(np.diff(np.r_[True,audible,True].astype(np.int8))).reshape(-1,2)
    pause = round(.24*rate)
    for end,following in gaps:
        if end == 0 or following-end < pause or any(abs(end-boundary)<=pause*2 for boundary in confirmed):
            continue
        start = next((a for a,b in turns if a<=end<b),0)
        yield int(end), int(start)
    yield from sorted(confirmed.items())


def ending_candidates(audit):
    rate = audit.rate
    tail, context, width = (max(1,round(seconds*rate)) for seconds in (.65,1.25,.08))
    ramp = max(1,round(.08*rate))
    gain = np.zeros_like(audit.energy)
    clips = list(audit.clips.values())
    for clip in clips:
        a,b = clip['start'],clip['end']
        gain[a:b] = gain_values(clip,np.arange(b-a)+.5)
    body_minimum = max(width,round(.18*rate))
    for end, turn_start in ending_positions(audit):
        a,b = max(turn_start,end-context),end-tail
        if a >= b or audit.protected[a:end].any() or audit.periodic[a:b].sum() < body_minimum:
            continue
        voiced = audit.voiced[a:b] & (audit.energy[a:b]>=MIN_SPEECH_ENERGY)
        if voiced.sum() < body_minimum or not audit.periodic[b:end].any():
            continue
        body_gain = float(np.median(gain[a:b][voiced]))
        # Allow a modest amount of extra gain on an otherwise audible ending.
        ceiling = body_gain+1.
        body = peak_level(audit.energy,a,b,width)
        ending = peak_level(audit.energy,b,end,width)
        if ending < body-2. or (gain[b:end][audit.voiced[b:end]] > ceiling+1.).sum() < width:
            continue
        caps = {}
        for clip in clips:
            left,right = max(b,clip['start']),min(end,clip['end'])
            if left>=right or not audit.adjustable(clip):
                continue
            if not (audit.voiced[left:right] & (gain[left:right]>ceiling+1.)).any():
                continue
            patch = clip_gain_ceiling(clip,left,right,ceiling,ramp)
            if patch:
                caps[clip['start']] = patch
        if caps:
            yield {'frame':end,'frames':[b,end],'body_frames':[a,b],'body_gain_db':round(body_gain,3),
                   'cap_db':round(ceiling,3),'before_lufs':round(ending,3)},caps


def ending_regressions(audit, energy, edits):
    """Validate the ending against its own phrase and original speech dynamics."""
    extents = [extent for row in edits for extent in row['changes']]
    turn_starts = {t['frames'][0]:t['speaker'] for t in audit.turns}
    turn_ends = {t['frames'][1]:t['speaker'] for t in audit.turns}
    speaker_changes = {f for f in turn_starts.keys() & turn_ends.keys()
                       if turn_starts[f] != turn_ends[f]}
    bad = set()
    for frame in audit.regressions(energy, interior=False):
        if frame in speaker_changes and any(row['frame']==frame for row in edits):
            continue
        restored = []
        if frame in audit.pairs:
            natural = audit.gap(audit.source,frame)
            before, after = audit.gap(audit.energy,frame),audit.gap(energy,frame)
            if material_gap_growth(before,after):
                restored.append(abs(after-natural) <= abs(before-natural)+.15)
        row = audit.cuts.get(frame)
        if row and row.get('voiced_masks') and row['content']=='speech':
            natural = matched_delta(audit.source,row)
            before, after = matched_delta(audit.energy,row),matched_delta(energy,row)
            if material_gap_growth(before,after):
                restored.append(abs(after-natural) <= abs(before-natural)+.15)
        if not restored or not all(restored):
            bad.add(frame)
    bad.update(r['frame'] for r in audit.interior.regressions(energy,changed=extents) if r['blocking'])
    return sorted(bad)


def plan_endings(snapshot, audit, *, skip=()):
    energy = audit.energy.copy()
    width = max(1,round(audit.rate*.08))
    accepted, changed = [], {}
    for row, caps in ending_candidates(audit):
        if any(a in skip or a in changed for a in caps):
            continue
        predicted = energy.copy()
        extents = []
        for a,patch in caps.items():
            b = patch['end']
            predicted[a:b] = relative_energy(energy[a:b],audit.clips[a],patch)
            extents.append((a,b))
        a,b = row['frames']
        after = peak_level(predicted,a,b,width)
        # Keep the rest of the phrase comfortable, including its approach to the ending.
        adjustment = {**row,'changes':[list(x) for x in extents],'after_lufs':round(after,3)}
        if row['before_lufs']-after < .6 or ending_regressions(audit,predicted,[*accepted,adjustment]):
            continue
        accepted.append(adjustment)
        changed.update(caps)
        energy = predicted
    if not accepted:
        return snapshot,[]
    result = deepcopy(snapshot)
    result['tracks']['audio'] = [changed.get(clip['start'],clip) if clip['track']==1 else clip
                                for clip in result['tracks']['audio']]
    return rebind(result),accepted
