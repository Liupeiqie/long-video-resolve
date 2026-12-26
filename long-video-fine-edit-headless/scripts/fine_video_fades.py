"""Picture edge detection and frame-based Resolve faders for the final edit."""
from fractions import Fraction

import numpy as np

from fine_runtime import require

POLICY = 'picture-edges-500ms-title-switch-250ms-v1'
SIDES = ('FadeIn', 'FadeOut')


def frames(rate, divisor):
    return max(1, int(Fraction(rate) / divisor + Fraction(1, 2)))


def fit_fades(length, requested, existing):
    """Keep existing handles. Share available frames, leaving a full-strength frame."""
    result = {side: int(existing.get(side, 0)) for side in SIDES}
    wanted = {side: requested.get(side, 0) if not result[side] else 0 for side in SIDES}
    room = max(0, length - 1 - sum(result.values()))
    total = sum(wanted.values())
    if total > room:
        first = (wanted['FadeIn'] * room + total // 2) // total
        wanted = {'FadeIn': first, 'FadeOut': room - first}
    return {side: result[side] + wanted[side] for side in SIDES}


def detect_fade(images):
    """Frames ordered from the outside in. Reject static darkness and single cuts."""
    for color, pixels in [('black', images), ('white', 255 - images)]:
        # Bright parts of the frame remain measurable even in a dark scene.
        levels = np.percentile(pixels, 90, axis=1)
        if levels[0] > 30:
            continue
        for i in range(3, len(levels)):
            rise = levels[i] - levels[0]
            if rise < 24:
                continue
            steps = np.diff(levels[:i+1])
            if (np.count_nonzero(steps >= 2) >= 3 and steps.max() <= rise * .55
                    and np.abs(steps).sum() <= rise * 1.25):
                return color
    return None


def probe_edge(runtime, ffmpeg, row, rate, side):
    length = row['end'] - row['start']
    count = min(length, frames(rate, 1))
    offset = row['src'] + (length - count if side == 'FadeOut' else 0)
    data = runtime.command([ffmpeg, '-nostdin', '-v', 'error', '-ss',
                            f'{float(Fraction(offset, rate)):.9f}', '-i', row['path'],
                            '-map', '0:v:0', '-an', '-vf', 'scale=64:36:flags=area,format=gray',
                            '-frames:v', str(count), '-f', 'rawvideo', 'pipe:1'], capture=True)
    require(len(data) == count * 64 * 36, f'无法读取片段 {row["path"]} 的 {side} 检测帧')
    pixels = np.frombuffer(data, dtype=np.uint8).reshape(count, -1)
    color = detect_fade(pixels if side == 'FadeIn' else pixels[::-1])
    return {'source_frames': [offset, offset + count], 'baked_fade': color}


def title_fades(spans, rate, *, fade_out_last=False):
    """Use actual V4 boundaries, including those remapped onto the comparison timeline."""
    rows = sorted(spans)
    switches = {b for (_, b, kind), (c, _, other) in zip(rows, rows[1:])
                if b == c and kind != other}
    duration = frames(rate, 4)
    result = []
    last_end = rows[-1][1] if (fade_out_last and rows) else None
    for a, b, _ in rows:
        want_in = duration if a in switches else 0
        want_out = duration if (b in switches or (last_end is not None and b == last_end)) else 0
        if want_in or want_out:
            wanted = {'FadeIn': want_in, 'FadeOut': want_out}
            result.append({'track': 4, 'frames': [a, b], 'fades': fit_fades(b-a, wanted, {})})
    return result


def video_fade_plan(runtime, ffmpeg, snapshot, clips, *, has_outro=False):
    rate = Fraction(snapshot['settings']['timelineFrameRate'])
    items = []
    for row in snapshot['tracks']['video']:
        a, b = row['start'], row['end']
        if row['track'] not in (1, 3) or (a != 0 and b != snapshot['main_frames']):
            continue
        checks, wanted = {}, {}
        for side, at_edge, key in [('FadeIn', a == 0, 'fade_in_frames'),
                                   ('FadeOut', b == snapshot['main_frames'], 'fade_out_frames')]:
            if not at_edge or row.get(key):
                continue
            checks[side] = probe_edge(runtime, ffmpeg, row, rate, side)
            if not checks[side]['baked_fade']:
                wanted[side] = frames(rate, 2)
        existing = {'FadeIn': row.get('fade_in_frames', 0), 'FadeOut': row.get('fade_out_frames', 0)}
        items.append({'track': row['track'], 'frames': [a, b], 'checks': checks,
                      'fades': fit_fades(b-a, wanted, existing)})
    items.extend(title_fades([(*c['frames'], c['kind']) for c in clips], rate, fade_out_last=has_outro))
    return {'policy': POLICY, 'items': items}


def resolve_fades(timeline, items, *, apply):
    """Only write newly assembled items. Reopening an edit is read-only."""
    tracks, receipt = {}, []
    for row in items:
        track = row['track']
        if track not in tracks:
            tracks[track] = {(item.GetStart(), item.GetEnd()): item
                             for item in timeline.GetItemListInTrack('video', track) or []}
        span = tuple(row['frames'])
        item = tracks[track].get(span)
        require(item, f'找不到淡化片段 V{track} {span}')
        current = item.GetFades()
        require(isinstance(current, dict) and all(s in current for s in SIDES),
                f'无法读取 V{track} {span} 淡化')
        expected = fit_fades(span[1] - span[0], row['fades'], current)
        if expected != current:
            require(apply and item.SetFades(expected), f'V{track} {span} 缺少预定淡化')
            require(item.GetFades() == expected, f'V{track} {span} 淡化回读不符')
        receipt.append({**row, 'readback': expected})
    return receipt
