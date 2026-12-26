"""Bounded volume ramps at existing A1 cuts after normal clip leveling."""
from copy import deepcopy
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import wave

import numpy as np

from fine_a1_dynamics import InternalSpeechWindows, material_gap_growth
from fine_a1_join_spikes import acceptable_seam, gain_edges, level, nearby_spikes
from fine_media import SAMPLE_RATE, sample
from fine_runtime import record, require
from fine_timeline import rate_of, rebind

POLICY = 'rc19-20-a1-join-envelopes-and-nearby-spikes-v2'


def gain_values(clip, offsets):
    points = clip.get('gain_keyframes')
    return np.interp(offsets, *zip(*points)) if points else np.full(np.shape(offsets), clip.get('gain_db', 0.))


def candidates(report):
    """Distinguish added gain steps from natural changes in continuous speech."""
    return [row for row in gain_edges(report)
            if row['delta_lu'] * row['gain_step_db'] > 0
            and material_gap_growth(row['without_gain_delta_lu'], row['delta_lu'])]


def matched_delta(energy, cut):
    left, right = [max(1e-16, float(energy[a:b][mask].mean()))
                   for (a, b), mask in zip(cut['windows'], cut['voiced_masks'])]
    return float(10*np.log10(right / left))


def local_curve(clip, offsets, reach):
    """Return to the already approved gain within the short edge windows."""
    duration = clip['end'] - clip['start']
    last = duration - 1
    before, after = offsets.get('start', 0.), offsets.get('end', 0.)
    delta = {0: before, last: after}
    if 2 * reach < last or not (before and after):
        if before and reach < last:
            delta[reach] = 0.
        if after and reach < last:
            delta[last-reach] = 0.
    offsets = sorted(set(delta) | {i for i, _ in clip.get('gain_keyframes', ())})
    frames, increments = zip(*sorted(delta.items()))
    values = gain_values(clip, offsets) + np.interp(offsets, frames, increments)
    return [[i,round(float(v),3)] for i,v in zip(offsets,values)]


def spike_curve(clip, frames, rate, reduction):
    start, end = (frame - clip['start'] for frame in frames)
    last = clip['end'] - clip['start'] - 1
    reach = max(1, round(.10 * rate))
    # Keep the clip edges at their original gain and ramp through the syllable.
    delta = {0: 0., last: 0., max(0, start-reach): 0., min(last, end-1+reach): 0.}
    for frame in (start, end-1):
        if 0 < frame < last:
            delta[frame] = -reduction
    offsets = sorted(set(delta) | {i for i, _ in clip.get('gain_keyframes', ())})
    positions, amounts = zip(*sorted(delta.items()))
    values = gain_values(clip, offsets) + np.interp(offsets, positions, amounts)
    return [[i, round(float(v), 3)] for i, v in zip(offsets, values)]


def plan_joins(snapshot, report, energy, *, protected=(), skip=(), spikes=None):
    """Adjust only short gain envelopes on the neighboring existing clips."""
    rate = float(rate_of(snapshot))
    audio = {r['start']: r for r in snapshot['tracks']['audio'] if r['track'] == 1}
    ends = {r['end']: r['start'] for r in audio.values()}
    measured = [row for row in report.get('a1_cut_measurements', ()) if row.get('voiced_masks')]
    rows = {row['frame']: row for row in measured}
    if spikes is None:
        spikes = nearby_spikes(audio, report, energy, rate, protected=protected)
    pending = []
    for row in candidates(report):
        f=row['frame']
        if f in skip or f not in ends or f not in audio:
            continue
        neighbors = [audio[ends[f]], audio[f]]
        if any(r['end']-r['start'] < 3 or r.get('fade_in_frames') or r.get('fade_out_frames')
               or any(a < r['end'] and r['start'] < b for a,b in protected) for r in neighbors):
            continue
        pending.append(f)
    groups = []
    for frame in sorted(pending):
        # Consider both ends of a short clip together.
        if groups and (frame-groups[-1][-1] <= .4*rate
                       or (ends.get(frame)==groups[-1][-1] and frame-groups[-1][-1]<=1.5*rate)):
            groups[-1].append(frame)
        else:
            groups.append([frame])
    support = report.get('a1_join_support')
    if not support:
        return snapshot, []
    changes = []
    for group in groups:
        watch = InternalSpeechWindows(energy, support,
                                      (row['frame'] for row in report['a1_cut_measurements']), rate)
        options = []
        for width, to_louder in product((.08,.12,.18,.20),(.15,.35,.6,.8)):
            reach=max(1,round(width*rate))
            proposals={}
            reference=report.get('a1_speech_reference_lufs')
            for frame in group:
                left, right=audio[ends[frame]], audio[frame]
                left_db, right_db=gain_values(left,left['end']-left['start']-1),gain_values(right,0)
                levels=rows[frame]['speech_lufs']
                quiet=reference is not None and max(levels) < reference-2
                # Where both sides are quiet, favor lifting the weaker voice.
                mix=to_louder if not quiet else max(.5,to_louder)
                center=min(left_db,right_db)+abs(right_db-left_db)*mix
                proposals.setdefault(left['start'],{})['end']=float(center-left_db)
                proposals.setdefault(right['start'],{})['start']=float(center-right_db)
            preview={}
            predicted=energy.copy()
            for a,delta in proposals.items():
                row=audio[a]
                b=row['end']
                curve=local_curve(row,delta,reach)
                if max(v for _,v in curve)>row.get('max_gain_db',float('inf')):
                    break
                patch={**row,'gain_keyframes':curve}
                offsets=np.arange(b-a)
                predicted[a:b] *= 10**((gain_values(patch,offsets)-gain_values(row,offsets))/10)
                preview[a]=patch
            if len(preview)!=len(proposals):
                continue
            extents=[(a,r['end']) for a,r in preview.items()]
            if any(r['blocking'] for r in watch.regressions(predicted,changed=extents)):
                continue
            nearby=[r for r in measured if any(a < r['windows'][-1][-1] and r['windows'][0][0] < b
                                               for a,b in extents)]
            pairs={r['frame']:(matched_delta(energy,r),matched_delta(predicted,r)) for r in nearby}
            if any(material_gap_growth(before,after) for f,(before,after) in pairs.items() if f not in group):
                continue
            if any(abs(pairs[f][1]) > abs(pairs[f][0])+.15 for f in group):
                continue
            improvement=sum(abs(pairs[f][0])-abs(pairs[f][1]) for f in group)
            if improvement>=.30:
                options.append((improvement-.15*to_louder-.2*width,preview,predicted))
        if options:
            _,preview,energy=max(options,key=lambda option:option[0])
            audio.update(preview)
            changes.extend({'frames':[r['start'],r['end']], 'at':list(group)} for r in preview.values())
    for spike in spikes:
        f, a = spike['frame'], spike['clip_start']
        if f in skip or any(f in item['at'] or item['frames'][0] == a for item in changes):
            continue
        clip = audio[a]
        b = clip['end']
        watch = InternalSpeechWindows(energy, support, (r['frame'] for r in measured), rate)
        reduction = min(3., spike['before_lufs'] - spike['reference_lufs'] - .8)
        for factor in (1., .75, .5):
            patch = {**clip, 'gain_keyframes': spike_curve(clip, spike['frames'], rate, reduction * factor)}
            predicted = energy.copy()
            offsets = np.arange(b-a)
            predicted[a:b] *= 10**((gain_values(patch, offsets)-gain_values(clip, offsets))/10)
            if (level(energy, spike['frames'], spike['voiced_mask'])
                    - level(predicted, spike['frames'], spike['voiced_mask']) < .65):
                continue
            if any(row['blocking'] for row in watch.regressions(predicted, changed=[(a,b)])):
                continue
            nearby = [row for row in measured if a < row['windows'][-1][-1] and row['windows'][0][0] < b]
            pairs = {row['frame']: (matched_delta(energy,row), matched_delta(predicted,row)) for row in nearby}
            if not acceptable_seam(*pairs[f]) or any(
                    material_gap_growth(*pair) for cut, pair in pairs.items() if cut != f):
                continue
            audio[a] = patch
            energy = predicted
            changes.append({'frames': [a,b], 'at': [f], 'spike': spike})
            break
    if not changes:
        return snapshot, []
    edited=deepcopy(snapshot)
    edited['tracks']['audio']=[deepcopy(audio[r['start']]) if r['track']==1 else r
                               for r in edited['tracks']['audio']]
    return rebind(edited),changes


def render_join_pcm(source, before, after, target):
    """Apply the new envelopes to the already verified headless A1 PCM."""
    source, target = Path(source), Path(target)
    left = [r for r in before['tracks']['audio'] if r['track']==1]
    right = [r for r in after['tracks']['audio'] if r['track']==1]
    rate = rate_of(before)
    keys = ('start','end','path','src','fade_in_frames','fade_out_frames')
    pairs = list(zip(left,right,strict=True))
    require(all(all(a.get(k)==b.get(k) for k in keys) for a,b in pairs),
            'A1 join envelopes may only modify gain on existing clips')
    target.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as folder:
        temporary=Path(folder)/'A1.wav'
        with wave.open(str(source),'rb') as src,wave.open(str(temporary),'wb') as dst:
            require((src.getnchannels(),src.getsampwidth(),src.getframerate(),src.getnframes()) ==
                    (2,4,SAMPLE_RATE,sample(before['main_frames'],rate)), 'Invalid prior A1 PCM')
            dst.setparams(src.getparams())
            def transfer(end):
                while src.tell()<end:
                    dst.writeframesraw(src.readframes(min(SAMPLE_RATE,end-src.tell())))
            for old,new in pairs:
                if (old.get('gain_keyframes')==new.get('gain_keyframes')
                        and old.get('gain_db',0.)==new.get('gain_db',0.)):
                    continue
                a,b=sample(new['start'],rate),sample(new['end'],rate)
                transfer(a)
                def gain(row,index):
                    points=row.get('gain_keyframes')
                    if not points:
                        return row.get('gain_db',0.)
                    frames=[sample(row['start']+f,rate)-a for f,_ in points]
                    return np.interp(index,frames,[db for _,db in points])
                while src.tell()<b:
                    first=src.tell()
                    block=np.frombuffer(src.readframes(min(SAMPLE_RATE,b-first)),dtype='<i4').reshape(-1,2)
                    index=np.arange(first-a,first-a+len(block))
                    scale=np.asarray(10**((gain(new,index)-gain(old,index))/20))
                    result=np.rint(block*scale[...,None])
                    require(np.all(result>=-2**31) and np.all(result<2**31), 'A1 gain curve clips PCM')
                    dst.writeframesraw(result.astype('<i4').tobytes())
            transfer(src.getnframes())
        temporary.replace(target)
    return record(target)
