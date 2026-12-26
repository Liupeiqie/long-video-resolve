"""Tiered, grouped leveling for restored A1 field audio after speech leveling."""
from copy import deepcopy

import numpy as np

from fine_a1_join import render_join_pcm
from fine_a1_leveling import SILENCE_FLOOR_LUFS, apply_clip_curve, peak_envelope
from fine_media import gain_edge_amplitudes, true_peak_frames
from fine_runtime import bound_file
from fine_timeline import rate_of, rebind

POLICY = 'a1-field-audio-leveling-v2'
FIELD_OFFSETS_LU = {
    'chanting': -.5,
    'interaction': -.5,
    'laughter': -2.5,
    'applause': -3.5,
    'insert': -1.5,
}
KIND_PRIORITY = ('chanting', 'interaction', 'laughter', 'applause', 'insert')
REACTION_KINDS = frozenset(('laughter', 'applause'))
MAX_GROUP_DESIRED_SPREAD_DB = 3.0
MIN_GAIN_DB = -8.
MAX_GAIN_DB = 6.
MIN_DELTA_DB = .35
GROUP_GAP_FRAMES = 2


def _kind_map(source_reference):
    kinds = {}
    if not isinstance(source_reference, dict):
        return kinds
    for key in ('events', 'restoration_required'):
        for event in source_reference.get(key, ()) or ():
            event_id, kind = event.get('event_id'), event.get('kind')
            if event_id and kind in FIELD_OFFSETS_LU:
                kinds[event_id] = kind
    return kinds


def field_clip_kinds(snapshot, *, restored_audio=(), source_reference=None):
    """Map A1 clip starts to verified field-audio kinds from restoration metadata and green markers."""
    clips = sorted((r for r in snapshot['tracks']['audio'] if r['track'] == 1), key=lambda r: r['start'])
    kinds = {}
    event_kinds = _kind_map(source_reference)
    entries = restored_audio.items() if isinstance(restored_audio, dict) else ((None, row) for row in restored_audio)
    for event_id, restored in entries:
        kind = restored.get('kind') or event_kinds.get(event_id or restored.get('event_id')) or 'insert'
        if kind not in FIELD_OFFSETS_LU:
            kind = 'insert'
        span = restored['end'] - restored['start']
        for clip in clips:
            if (clip.get('path') == restored.get('path')
                    and clip['src'] < restored['src'] + span
                    and restored['src'] < clip['src'] + clip['end'] - clip['start']):
                if clip['start'] not in kinds or kinds[clip['start']] == 'insert':
                    kinds[clip['start']] = kind
    for frame, row in snapshot.get('markers', {}).items():
        if row.get('color') != 'Green':
            continue
        tags = set(str(row.get('note', '')).split('；')) & set(KIND_PRIORITY)
        if not tags:
            continue
        kind = next(k for k in KIND_PRIORITY if k in tags)
        a, b = int(frame), int(frame) + int(row.get('duration') or 0)
        for clip in clips:
            overlap = min(b, clip['end']) - max(a, clip['start'])
            if overlap > 0 and overlap >= (clip['end'] - clip['start']) / 2:
                if clip['start'] not in kinds or kinds[clip['start']] == 'insert':
                    kinds[clip['start']] = kind
    return kinds


def group_field_clips(clips, field_kinds, *, fixed=()):
    """Group contiguous field-audio clips so adjacent laughter/applause share one gain."""
    eligible = [
        clip for clip in clips
        if clip['start'] in field_kinds
        and not any(a < clip['end'] and clip['start'] < b for a, b in fixed)
    ]
    groups = []
    for clip in eligible:
        if groups and clip['start'] - groups[-1][-1]['end'] <= GROUP_GAP_FRAMES:
            groups[-1].append(clip)
        else:
            groups.append([clip])
    return groups


def plan_field_groups(snapshot, report, field_kinds, peaks, ceiling, *, fixed=()):
    """Compute shared gain deltas per contiguous field-audio group relative to post-leveling speech."""
    reference = report.get('a1_speech_reference_lufs')
    if reference is None or not field_kinds:
        return []
    clips = sorted((r for r in snapshot['tracks']['audio'] if r['track'] == 1), key=lambda r: r['start'])
    measured = {row['frames'][0]: row for row in report.get('a1_clip_measurements', ())}
    plans = []
    for group in group_field_clips(clips, field_kinds, fixed=fixed):
        active = []
        for clip in group:
            start, end = clip['start'], clip['end']
            row = measured.get(start, {})
            level = row.get('level_lufs')
            if level is None or level < SILENCE_FLOOR_LUFS:
                continue
            kind = field_kinds[start]
            target = reference + FIELD_OFFSETS_LU.get(kind, -2.5)
            desired = target - level
            if 'max_gain_db' in clip:
                existing = [v for _, v in clip.get('gain_keyframes', ())] or [clip.get('gain_db', 0.)]
                desired = min(desired, clip['max_gain_db'] - max(existing))
            active.append((clip, kind, level, desired))
        if not active:
            continue
        # Only share one conservative min(desired) gain across adjacent reaction clips
        # (laughter/applause) or same-kind clips whose desired gains agree within 3 dB.
        # Split divergent adjacent non-reaction events (e.g. quiet chanting next to a loud
        # musical ending mantra) so the loud clip never drags the quiet one down to -8 dB.
        subgroups = [[active[0]]]
        for item in active[1:]:
            prev = subgroups[-1][-1]
            both_reactions = prev[1] in REACTION_KINDS and item[1] in REACTION_KINDS
            same_kind_close = prev[1] == item[1] and abs(prev[3] - item[3]) <= MAX_GROUP_DESIRED_SPREAD_DB
            if both_reactions or same_kind_close:
                subgroups[-1].append(item)
            else:
                subgroups.append([item])
        for sub in subgroups:
            delta = float(np.clip(min(item[3] for item in sub), MIN_GAIN_DB, MAX_GAIN_DB))
            peak_hot = any(
                float(20. * np.log10(max(float(peaks[clip['start']:clip['end']].max()), 1e-10))) > ceiling
                for clip, _, _, _ in sub
                if clip['end'] > clip['start']
            )
            if abs(delta) < MIN_DELTA_DB and not peak_hot:
                continue
            if abs(delta) < MIN_DELTA_DB:
                delta = 0.
            plans.append({
                'clips': [clip for clip, _, _, _ in sub],
                'kinds': [kind for _, kind, _, _ in sub],
                'before_lufs': [round(level, 3) for _, _, level, _ in sub],
                'delta_db': round(delta, 3),
            })
    return plans


def apply_field_audio(snapshot, measured, measure_levels, target_for, *,
                      field_kinds, ffmpeg, fixed=(), comparison_basis=None, click_check=None):
    """Apply tiered, grouped field-audio leveling after speech passes and verify PCM readback."""
    pcm, ref, report = measured
    if not field_kinds or report.get('a1_speech_reference_lufs') is None:
        return snapshot, measured, [], []
    source = bound_file(pcm)
    total, rate = snapshot['main_frames'], rate_of(snapshot)
    peaks = true_peak_frames(source, total, rate, ffmpeg)
    standard = report['standard']
    ceiling = min(standard['max_sample_peak_dbfs'], standard['adjusted_true_peak_ceiling_dbtp']) - .30
    plans = plan_field_groups(snapshot, report, field_kinds, peaks, ceiling, fixed=fixed)
    if not plans:
        return snapshot, measured, [], []
    all_clips = {r['start']: r for r in snapshot['tracks']['audio'] if r['track'] == 1}
    edges = sorted({f for plan in plans for clip in plan['clips']
                    for f in (clip['start'], clip['end']) if 0 < f < total})
    amplitudes = gain_edge_amplitudes(source, rate, edges)
    tapers = set()
    skipped_groups = set()
    history = []
    for attempt in range(4):
        edited = deepcopy(snapshot)
        active_plans = [(idx, plan) for idx, plan in enumerate(plans) if idx not in skipped_groups]
        if not active_plans:
            break
        curves = {}
        group_of = {}
        for idx, plan in active_plans:
            delta = plan['delta_db']
            for clip in plan['clips']:
                a, b = clip['start'], clip['end']
                curve = peak_envelope(peaks[a:b], delta, float(rate), ceiling)
                if np.max(np.abs(curve)) >= .05:
                    curves[a] = curve
                    group_of[a] = idx
        if not curves:
            break
        # Match exposed outer boundaries to avoid clicks against adjacent speech clips.
        ends_map = {r['end']: r['start'] for r in all_clips.values()}
        for at in edges:
            left_start = ends_map.get(at)
            right_start = at if at in all_clips else None
            sides = []
            for start, right in ((left_start, False), (right_start, True)):
                if start is None or start not in all_clips:
                    continue
                length = all_clips[start]['end'] - start
                idx_pos = 0 if right else length - 1
                val = float(curves[start][idx_pos]) if start in curves else 0.
                sides.append((start, length, idx_pos, val))
            if len(sides) != 2:
                continue
            lo, hi = sides[0][-1], sides[1][-1]
            exposed = abs(10 ** (lo / 20) - 10 ** (hi / 20)) * max(amplitudes[at]) > .0035
            if at not in tapers and not exposed:
                continue
            endpoint = min(lo, hi)
            for start, length, idx_pos, val in sides:
                if start not in curves or val <= endpoint:
                    continue
                curves[start] = np.minimum(curves[start], endpoint + abs(np.arange(length + 1) - idx_pos) * 55. / float(rate))
        changes = []
        for clip in edited['tracks']['audio']:
            start = clip['start']
            if clip['track'] != 1 or start not in curves:
                continue
            curve = curves[start]
            apply_clip_curve(clip, curve)
            changes.append({
                'frames': [start, clip['end']],
                'kind': field_kinds[start],
                'group': group_of[start],
                'delta_db': round(float(np.median(curve[:-1])), 3),
                'min_delta_db': round(float(curve.min()), 3),
            })
        proposed = rebind(edited)
        preview = render_join_pcm(source, snapshot, proposed, target_for(proposed))
        out = bound_file(preview)
        next_ref, observed = measure_levels(proposed, preview, comparison_basis=comparison_basis)
        touched_edges = sorted({f for row in changes for f in row['frames'] if 0 < f < total})
        clicks = set(click_check(source, out, touched_edges, rate)) if click_check else set()
        peak_ok = observed['sample_peak_pass'] and observed['adjusted_true_peak_pass']
        accepted = peak_ok and not clicks
        history.append({
            'attempt': attempt + 1,
            'accepted': accepted,
            'changed_clips': len(changes),
            'exposed_edges': sorted(clicks),
            'peak_pass': peak_ok,
            'recheck': next_ref,
        })
        if accepted:
            return proposed, (preview, next_ref, observed), changes, history
        if not peak_ok:
            hot = true_peak_frames(out, total, rate, ffmpeg) > 10 ** (ceiling / 20)
            for a in curves:
                b = all_clips[a]['end']
                region = hot[a:b]
                if region.any():
                    peaks[a:b][region] *= 10 ** (.6 / 20)
        repeated = clicks & tapers
        tapers.update(clicks)
        for frame in repeated:
            for a in (ends_map.get(frame), frame):
                if a in group_of:
                    skipped_groups.add(group_of[a])
    return snapshot, measured, [], history
