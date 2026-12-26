"""Audit rough-cut sound instructions, independent listening, and the final A1."""
from fractions import Fraction
from pathlib import Path
import re

from fine_runtime import bound_file, load, require
from resolve_revision import fingerprint


KINDS = {'laughter', 'applause', 'interaction', 'chanting', 'insert'}
KEEP_ORIGINAL = re.compile(r'(?<!不)保留原[声音]|原[声音]保留|原画原声保留|原声(?:笑声|掌声)')


def picture_grid(axis):
    return sorted((row['track'], row['start'], row['end'], row['src'], row['path'])
                  for row in axis['tracks']['video'])


def marker_requests(handoff, axes):
    """Later approved axes amend the same marker ID and add new markers."""
    primary, *supplemental = (load(bound_file(ref)) for ref in axes)
    shared = load(bound_file(handoff['shared_plan']))
    frame_rate = Fraction(primary.get('settings', {}).get('timelineFrameRate', shared['rate']))
    padding = load(bound_file(handoff['padding_plan'])) if handoff.get('padding_plan') else None
    markers = {}
    for axis in (primary, *supplemental):
        require(axis['project_id'] == handoff['binding']['project_id']
                and axis['fingerprint'] == fingerprint(axis)
                and axis['start'] == primary['start'] and axis['end'] == primary['end']
                and Fraction(axis.get('settings', {}).get('timelineFrameRate', shared['rate'])) == frame_rate
                and (axis is primary or picture_grid(axis) == picture_grid(primary)),
                '原声标记轴与交接主轴的工程或帧坐标不一致')
        for key, marker in axis['markers'].items():
            tag = marker.get('customData', '')
            identified = tag.startswith('long-video-resolve:no-subtitle:')
            marker_id = tag if identified else f'{axis["timeline_id"]}:{key}'
            label = marker.get('name', '') + ' ' + marker.get('note', '')
            if not KEEP_ORIGINAL.search(label) or marker['duration'] < 2:
                if identified:
                    markers.pop(marker_id, None)
                continue
            start = int(key)
            stop = start + marker['duration']
            if padding:
                from shared_padding import map_ranges
                ranges = map_ranges(padding, [(start, stop)], split=True)
            else:
                ranges = [(start, stop)]
            require(all(0 <= a < b <= shared['frames'] for a, b in ranges),
                    f'原声标记超出上传粗剪范围 {marker_id} {ranges}')
            markers[marker_id] = [
                {'id': f'{marker_id}@{a}-{b}', 'marker_id': marker_id, 'axis': axis['name'],
                 'rough_frames': [a, b], 'label': label.strip()}
                for a, b in ranges
            ]
    return [row for rows in markers.values() for row in rows]


def match_marker_events(markers, reference):
    """Check every marked frame against explicitly scheduled source audio."""
    matches, unresolved = [], []
    for marker in markers:
        a, b = marker['rough_frames']
        parts = []
        for event in reference['restoration_required']:
            if 'audio' not in event['restore_components']:
                continue
            ra, rb = event['rough_frames']
            if ra == rb:
                continue
            src_a, _ = event['source_frames']
            sound_a, sound_b = event['audio_source_frames']
            lo, hi = max(a, ra + sound_a - src_a), min(b, ra + sound_b - src_a)
            if lo < hi:
                parts.append((lo, hi, event['event_id']))
        cursor = a
        details = []
        for lo, hi, event_id in sorted(parts):
            if lo != cursor:
                break
            details.append({'event_id': event_id, 'rough_frames': [lo, hi]})
            cursor = hi
        if cursor == b and len(details) == len(parts):
            matches.append({**marker, 'events': details})
        else:
            unresolved.append({**marker, 'first_unverified_rough_frame': min(cursor, b - 1)})
    return matches, unresolved


def scan_items(handoff, reference):
    rows = []
    for segment in handoff['segments']:
        ordinal = segment['ordinal']
        original = reference['original']['segments'][str(ordinal)]
        for side, media, frames in (('original', original['media'], original['frames']),
                                    ('return', segment['video'], segment['video_frames'])):
            rows.append({'id': f'{ordinal}:{side}', 'ordinal': ordinal, 'side': side,
                         'media': media, 'frames': [0, frames]})
    return rows


def field_audio_review(items, reference, review):
    """Account for both audio inputs and every reported candidate."""
    require(isinstance(review, dict) and 'scans' in review, '缺少原声与回片的独立现场声核查')
    scans = review['scans']
    require(isinstance(scans, dict) and set(scans) == {item['id'] for item in items},
            '每一上传分段均须核查原声与回片两端的完整音频')
    events = {event['event_id']: event for event in reference['events']}
    confirmed = set()
    for item in items:
        scan = scans[item['id']]
        require(scan['media'] == item['media'] and scan['frames'] == item['frames']
                and scan['method'] in {'full_audition', 'full_audio_event_scan'}
                and scan.get('includes_overlapping_speech') is True and scan['evidence'].strip(),
                f'{item["id"]} 缺少同版全段现场声音核查，包括讲话重叠区')
        for row in scan['candidates']:
            a, b = row['frames']
            require(type(a) is int and type(b) is int and 0 <= a < b <= item['frames'][1]
                    and row.get('audition_evidence', '').strip(),
                    f'{item["id"]} 现场声音候选缺实际复听依据 {row["frames"]}')
            decision = row['decision']
            if decision == 'event':
                event = events.get(row.get('event_id'))
                coordinates = 'source_frames' if item['side'] == 'original' else 'return_frames'
                require(event and event['kind'] in KINDS and event['ordinal'] == item['ordinal']
                        and event[coordinates][0] < b and a < event[coordinates][1],
                        f'{item["id"]} 已确认的现场声尚未登记到同段事件清单 {row["frames"]}')
                confirmed.add((event['event_id'], item['side']))
            else:
                require(decision == 'not_original_event',
                        f'{item["id"]} 有尚待核实的现场声音 {row["frames"]}')
    required = {(event['event_id'], side) for event in reference['events']
                if event['kind'] in KINDS and event['rough_frames'][0] < event['rough_frames'][1]
                for side in (('original', 'return') if event['return_preserved'] else ('original',))}
    require(required <= confirmed, '已登记现场声缺逐端核查条目 ' + ', '.join(
        f'{event_id}:{side}' for event_id, side in sorted(required - confirmed)))


def final_a1_readback(snapshot, restoration, marker_audit):
    """Check the actual A1 source and its alignment over every restored frame."""
    a1 = [row for row in snapshot['tracks']['audio'] if row['track'] == 1]
    clips = {}
    entries = {row['event_id']: row for row in restoration['entries'] if 'audio' in row['components']}
    for event_id, entry in entries.items():
        start, end = restoration['component_readback'][event_id]['frames']
        source = bound_file(entry['media'])
        x, y = entry['asset_frames']
        cursor = start
        for row in sorted(a1, key=lambda row: row['start']):
            lo, hi = max(row['start'], start), min(row['end'], end)
            if lo >= hi:
                continue
            mapping = row.get('channel_mapping', {}).get('track_mapping', {})
            require(lo == cursor and Path(row['path']).resolve() == source
                    and row['src'] + lo - row['start'] == x + lo - start
                    and not row.get('mute') and not row.get('muted')
                    and (not mapping or any(not ch.get('mute') for ch in mapping.values())),
                    f'最终 A1 未连续使用核准原声 {event_id} [{lo}, {hi})')
            cursor = hi
        require(start < end and cursor == end and end - start == y - x,
                f'最终 A1 原声范围不完整 {event_id}')
        clips[event_id] = {'frames': [start, end], 'source_frames': [x, y], 'media': entry['media']}
    skipped = set(restoration.get('skipped_legacy_outro_inserts') or ())
    require(all(part['event_id'] in clips or part['event_id'] in skipped
                for marker in marker_audit for part in marker['events']),
            '最终 A1 缺少粗剪审核轴明确要求的原声')
    return {'markers': marker_audit, 'a1': clips, **({'skipped_legacy_outro_inserts': sorted(skipped)} if skipped else {})}
