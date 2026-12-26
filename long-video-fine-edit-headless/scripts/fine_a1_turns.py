"""Measure complete speaking turns on the current A1 frame grid."""
from bisect import bisect_left, bisect_right
from pathlib import Path
import re
from statistics import median

from fine_a1_voice import REVIEW_LU
from fine_runtime import bound_file, load, require
from shared_padding import map_frame


TURN_POLICY = 'a1-speaking-turns-v4'
REFERENCE_SECONDS = 12
AUTO_VOICED_SECONDS = 1.2
PARTS = ('opening', 'middle', 'closing')
ROLE_TAG = re.compile(r'(?:^|[-:])(audience\d*|lecturer|host|moderator|interpreter)(?=$|[-:])')
SPEECH_TAG = re.compile(r'(?:^|[-:])(onset|opening|closing|answer|question|thanks)(?=$|[-:])')
ANCHOR_PREFIX = 'long-video-resolve:anchor:'


def speaker_onsets(markers):
    """Read explicitly named, evidenced speech anchors already in the edit."""
    for frame, row in sorted(markers.items(), key=lambda pair: int(pair[0])):
        tag = str(row.get('customData') or '').casefold().removeprefix(ANCHOR_PREFIX)
        marker = str(row.get('name') or '').strip()
        if row.get('duration') != 1 or not str(row.get('note') or '').strip():
            continue
        if tag.startswith('speaker-onset:'):
            yield int(frame), tag.partition(':')[2].strip() or None
            continue
        if row.get('color') != 'Purple' and not str(row.get('customData') or '').startswith(ANCHOR_PREFIX):
            continue
        speech_name = any(word in marker for word in ('开口', '起音', '发声', '接话', '开场'))
        match = ROLE_TAG.search(tag)
        if match and (speech_name or SPEECH_TAG.search(tag)):
            role = match[1]
            if role == 'moderator':
                role = 'host'
            if role == 'audience':
                role = f'audience:{frame}'
            yield int(frame), role
        elif tag.replace('_', '-').startswith(('speaker-boundary', 'speaker-change')):
            yield int(frame), None
        elif speech_name:
            for prefixes, role in ((('主持人', '司仪'), 'host'), (('主讲人', '堪布'), 'lecturer'),
                                   (('译员', '口译'), 'interpreter')):
                if marker.startswith(prefixes):
                    yield int(frame), role
                    break


def _onset_ranges(onsets, end):
    distinct = []
    for frame, speaker in onsets:
        if 0 <= frame < end and (not distinct or speaker != distinct[-1][1]):
            distinct.append((frame, speaker))
    for (a, speaker), (b, _) in zip(distinct, [*distinct[1:], (end, None)]):
        if speaker and a < b:
            yield a, b, speaker


def _mapped_turns(snapshot, handoff, reference):
    """Project rough anchors through verified return spans and retained A1 source frames."""
    anchors = load(bound_file(handoff['anchors']))
    end = anchors['end'] - anchors.get('start', 0)
    onsets = list(speaker_onsets(anchors['markers']))
    if not onsets:
        return []
    if handoff.get('padding_plan'):
        padding = load(bound_file(handoff['padding_plan']))
        onsets = [(map_frame(padding, f), speaker) for f, speaker in onsets]
        end = padding['frames']
    segments = {row['ordinal']: Path(row['video']['path']).resolve() for row in handoff['segments']}
    clips = {path: [] for path in segments.values()}
    for row in snapshot['tracks']['audio']:
        if row['track'] != 1 or not row.get('path'):
            continue
        group = clips.get(Path(row['path']).resolve())
        src = row.get('src')
        if group is not None and isinstance(src, (int, float)) and int(src) == src:
            group.append((int(src), row['start'], min(row['end'], snapshot['main_frames'])))
    pieces = sorted(reference['pieces'], key=lambda row: row['rough_frames'])
    rows = []
    for a, b, speaker in _onset_ranges(onsets, end):
        surviving = []
        cursor = a
        for piece in pieces:
            p, q = piece['rough_frames']
            left, right = max(a, p), min(b, q)
            if left >= right:
                continue
            if left != cursor:
                break
            x, y = piece['return_frames']
            if piece.get('frame_sync') is True and q - p == y - x:
                x, y = x + left - p, x + right - p
            elif (left, right) != (p, q):
                break  # A speaker boundary inside an unverified retime has no frame mapping.
            for src, start, stop in clips[segments[piece['ordinal']]]:
                lo, hi = max(x, src), min(y, src + stop - start)
                if lo < hi:
                    surviving.append((start + lo - src, start + hi - src))
            cursor = right
        if cursor == b and surviving:
            rows.append({'frames': [min(x for x, _ in surviving), max(y for _, y in surviving)],
                         'speaker': speaker, 'source': 'rough-speech-anchors', 'rough_frames': [a, b]})
    return rows


def resolve_turns(snapshot, *, handoff=None, source_reference=None):
    """Resolve optional speaker evidence without treating cuts as speaker changes."""
    end = snapshot['main_frames']
    explicit = snapshot.get('a1_speakers') or []
    if explicit:
        require(all(row.get('speaker') is not None for row in explicit), 'Missing verified A1 speaker identity')
        rows = [{'frames': list(row['frames']), 'speaker': str(row['speaker']),
                 'source': 'verified-a1-range'} for row in explicit]
    elif handoff is not None and source_reference is not None:
        rows = _mapped_turns(snapshot, handoff, source_reference)
    else:
        rows = [{'frames': [a, b], 'speaker': speaker, 'source': 'timeline-speech-anchor'}
                for a, b, speaker in _onset_ranges(speaker_onsets(snapshot.get('markers', {})), end)]
    if not rows:
        for cue in snapshot['tracks'].get('subtitle', []):
            speaker = cue.get('speaker_id') or cue.get('speaker')
            a, b = cue['start'], cue['end']
            if speaker is None:
                continue
            if rows and rows[-1]['speaker'] == str(speaker) and rows[-1]['frames'][1] == a:
                rows[-1]['frames'][1] = b
            else:
                rows.append({'frames': [a, b], 'speaker': str(speaker), 'source': 'caption-speaker-label'})
    rows.sort(key=lambda row: row['frames'])
    previous = 0
    for row in rows:
        a, b = row['frames']
        require(type(a) is int and type(b) is int and previous <= a < b <= end and row['speaker'].strip(),
                'Invalid speaking-turn evidence on current A1')
        previous = b
    return rows


class SpeechWindows:
    """Quick lookup of contained 400 ms windows on a single frame grid."""
    def __init__(self, rows, rate):
        self.rows = sorted(rows, key=lambda row: row['frames'])
        self.starts = [row['frames'][0] for row in self.rows]
        self.rate = rate

    def contained(self, a, b):
        return [w for w in self.rows[bisect_left(self.starts, a):bisect_left(self.starts, b)]
                if w['frames'][1] <= b]

    def summarize(self, a, b, levels):
        windows = self.contained(a, b)
        values = [levels.get(tuple(row['frames'])) for row in windows]
        duration = stop = 0
        for row in windows:
            x, y = row['frames']
            duration += max(0, y - max(x, stop))
            stop = max(y, stop)
        return {'frames': [a, b], 'lufs': round(median(values), 3) if values and None not in values else None,
                'windows': len(windows), 'voiced_seconds': round(duration / self.rate, 3),
                'matched': None not in values}


def measure_turns(turns, windows, rate, *, readback=None):
    """Compare each turn and its thirds against neighboring verified voiced speech."""
    lookup = SpeechWindows(windows, rate)
    values = {tuple(row['frames']): row['lufs'] for row in (windows if readback is None else readback)}
    distance = round(REFERENCE_SECONDS * rate)
    nearby = [lookup.contained(*row['frames']) for row in turns]

    def reference(index, step):
        cursor = turns[index]['frames'][0 if step < 0 else 1]
        for j in range(index + step, -1 if step < 0 else len(turns), step):
            row = turns[j]
            a, b = row['frames']
            gap = (b, cursor) if step < 0 else (cursor, a)
            if lookup.contained(*gap):
                return None  # The evidence cannot skip other, unlabeled speech.
            if nearby[j]:
                if step < 0:
                    b = nearby[j][-1]['frames'][1]
                    a = max(a, b - distance)
                else:
                    a = nearby[j][0]['frames'][0]
                    b = min(b, a + distance)
                return {**lookup.summarize(a, b, values), 'speaker': row['speaker'],
                        'source': row['source'], 'turn_frames': row['frames']}
            cursor = a if step < 0 else b
        return None

    turn_levels = {}
    for j, row in enumerate(turns):
        if row['source'] == 'caption-speaker-label':
            continue
        summary = lookup.summarize(*row['frames'], values)
        if summary['voiced_seconds'] >= AUTO_VOICED_SECONDS and summary['lufs'] is not None:
            turn_levels[j] = summary['lufs']
    max_window_end = max((row['frames'][1] for row in windows), default=0)

    def non_adjacent_turns_lufs(index, neighbor_frames):
        others = [
            level for j, level in turn_levels.items()
            if j != index and turns[j]['frames'] != neighbor_frames
        ]
        return round(median(others), 3) if others else None

    results, candidates = [], []
    for i, row in enumerate(turns):
        a, b = row['frames']
        refs = [reference(i, -1), reference(i, 1)]
        ref_levels = [r['lufs'] if r is not None else None for r in refs]
        edges = [a + round((b - a) * n / 3) for n in range(4)]
        scopes = [('whole', a, b), *((part, x, y) for part, x, y in zip(PARTS, edges, edges[1:]))]
        parts = {}
        for name, x, y in scopes:
            summary = lookup.summarize(x, y, values)
            level = summary['lufs']
            gaps = [round(ref - level, 3) if ref is not None and level is not None else None for ref in ref_levels]
            parts[name] = {**summary, 'gaps_lu': gaps,
                           'review': any(g is not None and abs(g) >= REVIEW_LU for g in gaps)}
        observed = all(r is not None and r['lufs'] is not None and r['voiced_seconds'] >= AUTO_VOICED_SECONDS
                       and r['source'] != 'caption-speaker-label' for r in refs)
        auto_ref_levels = ref_levels if observed else None
        if not observed and row['source'] != 'caption-speaker-label' and len(turn_levels) >= 3:
            is_opening = i == 0 and refs[0] is None and not lookup.contained(0, a)
            is_closing = i == len(turns) - 1 and refs[1] is None and not lookup.contained(b, max_window_end)
            present = refs[1] if is_opening else refs[0] if is_closing else None
            if (present is not None and present['lufs'] is not None
                    and present['voiced_seconds'] >= AUTO_VOICED_SECONDS
                    and present['source'] != 'caption-speaker-label'):
                other_level = non_adjacent_turns_lufs(i, present['turn_frames'])
                if other_level is not None:
                    auto_ref_levels = [present['lufs'], other_level]
        scopes = []
        if auto_ref_levels is not None and row['source'] != 'caption-speaker-label':
            targets = {1: min(auto_ref_levels) - 1.5, -1: max(auto_ref_levels) + 1.5}
            for name, part in parts.items():
                level = part['lufs']
                if level is None or part['voiced_seconds'] < AUTO_VOICED_SECONDS:
                    continue
                gaps = [round(ref - level, 3) for ref in auto_ref_levels]
                direction = 1 if min(gaps) >= REVIEW_LU else -1 if max(gaps) <= -REVIEW_LU else 0
                if direction:
                    scopes.append({'frames': part['frames'], 'direction': direction,
                                   'target_lufs': round(targets[direction], 3)})
                    if name == 'whole':
                        # Keep the existing thirds available for readback and
                        # defer conflicting adjustments to the next scan.
                        scopes.extend({'frames': sub['frames'], 'direction': direction,
                                       'target_lufs': round(targets[direction], 3)}
                                      for key, sub in parts.items() if key != 'whole'
                                      and sub['lufs'] is not None
                                      and sub['voiced_seconds'] >= AUTO_VOICED_SECONDS
                                      and all((ref - sub['lufs']) * direction >= REVIEW_LU for ref in auto_ref_levels))
                        break
        entry = {**row, 'id': f'a1-turn:{a}-{b}', 'reason': 'speaking-turn-level',
                 'references': refs, 'sections': parts, 'automatic_ranges': [scope['frames'] for scope in scopes],
                 'automatic_scopes': scopes, 'target_lufs': scopes[0]['target_lufs'] if scopes else None,
                 'difference_lu': max((abs(g) for part in parts.values() for g in part['gaps_lu']
                                       if g is not None), default=0)}
        results.append(entry)
        if any(part['review'] for part in parts.values()):
            candidates.append(entry)
    return results, candidates


def compare_turns(before, after):
    """Record original-window results, including a quiet portion of an otherwise normal turn."""
    measured = {row['id']: row for row in after}
    result = []
    for row in before:
        final = measured[row['id']]
        sections = {}
        for name, orig in row['sections'].items():
            new = final['sections'][name]
            sections[name] = {'frames': orig['frames'], 'window_count': orig['windows'],
                              'before_lufs': orig['lufs'], 'after_lufs': new['lufs'],
                              'before_gaps_lu': orig['gaps_lu'], 'after_gaps_lu': new['gaps_lu'],
                              'matched': new['matched'], 'residual': new['review']}
        reference_matched = [None if ref is None else actual is not None and actual['matched']
                             for ref, actual in zip(row['references'], final['references'])]
        result.append({'id': row['id'], 'frames': row['frames'], 'speaker': row['speaker'],
                       'sections': sections, 'before_references': row['references'],
                       'after_references': final['references'], 'references_matched': reference_matched})
    return result


def turn_gain_proposals(levels, clips, rate):
    """Estimate a gain per existing clip using the nearby voice within its turn."""
    candidates = [row for row in levels.get('a1_turn_candidates', []) if row['automatic_ranges']]
    if not candidates:
        return
    lookup = SpeechWindows(levels['speech_400ms_windows'], rate)
    voice = [row['frames'] for row in levels['speech_segments']]
    ends = [b for _, b in voice]
    starts = [row['start'] for row in clips]
    margin = round(1.2 * rate)
    for row in candidates:
        first, last = row['frames']
        # The whole turn, when eligible, includes all its eligible thirds.
        scopes = row.get('automatic_scopes') or [
            {'frames': frames, 'direction': 1, 'target_lufs': row['target_lufs']}
            for frames in row['automatic_ranges']]
        spans = []
        for scope in sorted(scopes, key=lambda item: item['frames']):
            a, b = scope['frames']
            direction, target = scope['direction'], scope['target_lufs']
            if spans and a <= spans[-1][1] and direction == spans[-1][2]:
                spans[-1][1] = max(b, spans[-1][1])
            else:
                spans.append([a, b, direction, target])
        proposals = []
        for clip in clips[max(0, bisect_right(starts, first) - 1):]:
            a, b = max(first, clip['start']), min(last, clip['end'])
            if a >= last:
                break
            overlaps = [(max(a, x), min(b, y), direction, target)
                        for x, y, direction, target in spans if a < y and x < b]
            if not overlaps:
                continue
            # Keep an existing clip together if most of it belongs to the eligible portion.
            if len(overlaps) == 1 and overlaps[0][1] - overlaps[0][0] >= (b - a) / 2:
                overlaps = [(a, b, *overlaps[0][2:])]
            for x, y, direction, target in overlaps:
                speech = bisect_right(ends, x)
                if speech == len(voice) or voice[speech][0] >= y:
                    continue
                nearby = lookup.contained(x, y)
                if len(nearby) < 3:
                    nearby = lookup.contained(max(first, x - margin), min(last, y + margin))
                if nearby:
                    level = median(w['lufs'] for w in nearby)
                    delta = round(target - level, 2)
                    if delta * direction >= .5:
                        proposals.append(([x, y], delta))
        yield row, proposals
