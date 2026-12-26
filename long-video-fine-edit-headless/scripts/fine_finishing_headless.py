"""Apply RC19 source restoration and finishing rules to the file timeline."""
from copy import deepcopy
from fractions import Fraction
from pathlib import Path

from fine_finishing import FADE_FRAMES, audio_fade, audience_cutaway, span
from fine_source_reference import restoration_components, verify_restored_event
from fine_runtime import bound_file, require
from fine_timeline import media_row, rate_of, rebind
from resolve_revision import hit

AUDIENCE_POLICY = 'headless-audience-min1.5-end-to-start-300s-host-speech-v2'
NATIVE_FADE_POLICY = 'restored-a1-applause-outer-only-laughter-dry-v1'
MIN_AUDIENCE_SECONDS = Fraction(3, 2)
AUDIENCE_REUSE_SECONDS = 300


def audience_placement_issue(row, peers, rate):
    """Return the reason a particular set of final frames cannot be used."""
    a, b = row['frames']
    if b - a < rate * MIN_AUDIENCE_SECONDS:
        return f"补镜 {row['id']} 不足 1.5 秒"
    s, t = row['source_frames']
    group = row.get('picture_group')
    origin = row.get('source_origin')
    for peer in peers:
        x, y = peer['frames']
        if max(a, x) - min(b, y) >= rate * AUDIENCE_REUSE_SECONDS:
            continue
        same_file = row['media']['sha256'] == peer['media']['sha256']
        same_frames = same_file and hit(s, t, *peer['source_frames'])
        peer_origin = peer.get('source_origin')
        if origin and peer_origin and Path(origin['path']) == Path(peer_origin['path']):
            offset = origin['offset'] - peer_origin['offset']
            same_frames = same_frames or hit(s + offset, t + offset, *peer['source_frames'])
        peer_group = peer.get('picture_group')
        same_picture = group and group == peer_group
        same_legacy_asset = ((not group or not peer_group) and same_file and row.get('asset_frames')
                             and row['asset_frames'] == peer.get('asset_frames'))
        if same_frames or same_picture or same_legacy_asset:
            return f"补镜 {row['id']} 与 {peer['id']} 重用同一观众画面，上一镜结束至下一镜开始不足 5 分钟"
    return None


def place_cutaway(row, handoff, snapshot, main, edges, peers, *, protected_frames=()):
    group = row.get('picture_group')
    require(group is None or isinstance(group, str) and group.strip() == group and group,
            '观众补镜的 picture_group 须使用复核后的稳定画面编号')
    rate = rate_of(snapshot)

    def check(candidate):
        return audience_placement_issue({**candidate, 'picture_group': group}, peers, rate)

    result = audience_cutaway(row, handoff, snapshot, main, edges, protected_frames=protected_frames,
                              placement_issue=check)
    if group:
        result['picture_group'] = group
    return result


def native_restoration(event, proof, snapshot, handoff, reference):
    components = restoration_components(event, proof)
    segment = next(row for row in handoff['segments'] if row['ordinal'] == event['ordinal'])
    returned = bound_file(segment['video'])
    clips = [row for row in snapshot['tracks']['video']
             if row['track'] == 1 and Path(row['path']).resolve() == returned]

    def mapped(frame):
        matches = {row['start'] + frame - row['src'] for row in clips
                   if row['src'] <= frame <= row['src'] + row['end'] - row['start']}
        require(len(matches) == 1, '恢复事件的回片源帧边界已丢失或重复')
        return matches.pop()

    start, end = map(mapped, event['return_frames'])
    require(proof.get('range') == [start, end] and 0 <= start <= end <= snapshot['main_frames']
            and proof.get('evidence') and all(proof.get(key) is True for key in
                 ('speech_boundaries_verified', 'picture_boundaries_verified')),
            '现场原声画恢复须核准当前轴两端发声、画面和本版原声')
    frames = event['source_frames']
    if 'audio' in components:
        require(proof.get('original_av_verified') is True, '恢复原声缺本版核准')
        frames = event['audio_source_frames']
        require('video' not in components or frames == event['source_frames'],
                '声画恢复范围不同，须将现场声画拆开登记')
    original = reference['original']['segments'][str(event['ordinal'])]
    require(Fraction(original['rate']) == rate_of(snapshot), '恢复原始事件只能使用同帧率原速声画')
    return {'event_id': event['event_id'], 'frame': start, 'end': end, 'components': components,
            'asset_frames': frames, 'media': original['media'], 'evidence': proof['evidence'],
            'mode': 'insert' if start == end else 'replace'}


def restoration_readback(before, actual, planned, entries, events, boundaries):
    for track in (1, 2):
        planned_rows = [r for r in planned['tracks']['audio'] if r['track'] == track]
        actual_rows = [r for r in actual['tracks']['audio'] if r['track'] == track]
        require(actual_rows == planned_rows, f'5.7 A{track} 音频范围、素材或路由回读不符')
    if all('audio' not in entry['components'] for entry in entries):
        require(actual['tracks']['audio'] == before['tracks']['audio'], '只恢复画面须保持 A1/A2')
    offset = 0
    audio, readback = {}, {}
    by_id = {event['event_id']: event for event in events}
    for entry in sorted(entries, key=lambda row: row['frame']):
        name = entry['event_id']
        start = entry['frame'] + offset
        src, stop = entry['asset_frames']
        end = start + stop - src
        offset += end - start - (entry['end'] - entry['frame'])
        clip = {'track': 1, 'path': str(bound_file(entry['media'])), 'src': src, 'start': start, 'end': end}
        components = entry['components']
        for component in components:
            require(any(all(row.get(k) == v for k, v in clip.items()) for row in actual['tracks'][component]),
                    f'{name} 恢复后的 {component} 读回不符')
        proof = boundaries[name]
        receipt = {'restored_components': components, 'frames': [start, end], 'media': entry['media']}
        if 'audio' in components:
            audio[name] = clip
            receipt.update(audio_source_frames=proof['audio_source_frames'],
                           source_audio_content_checked=proof['source_audio_content_checked'],
                           unrelated_source_speech_excluded=proof['unrelated_source_speech_excluded'])
        else:
            receipt.update(target_audio_preserved=True, original_audio_added=False)
        verify_restored_event(by_id[name], receipt)
        readback[name] = receipt
    return audio, readback


def apply_native_fades(snapshot, after, review, restored, kinds):
    """Use the reviewed event kind and the actual A1 splice, not ID prefixes."""
    fades = review.get('fades', {})
    laughter = {key for key in restored if kinds.get(key) == 'laughter'}
    require(restored.keys() - laughter <= fades.keys() <= restored.keys(), '恢复原声淡化复核范围不符')
    fade_results = []
    internal = {name: set() for name in restored}
    def applause_join(left, right):
        a, b = restored[left], restored[right]
        # Removing speech can leave a gap in the source but no gap on A1.
        return (kinds.get(left) == kinds.get(right) == 'applause'
                and a['track'] == b['track'] == 1 and a['path'] == b['path']
                and a['end'] == b['start'] and a['src'] + a['end'] - a['start'] <= b['src'])

    ordered = sorted(restored, key=lambda key: (restored[key]['track'], restored[key]['start']))
    for left, right in zip(ordered, ordered[1:]):
        if applause_join(left, right):
            internal[left].add('out')
            internal[right].add('in')

    grouped = set()
    for group in review.get('continuous_native_audio', []):
        ids = group['events']
        require(len(ids) >= 2 and group.get('evidence') and set(ids) <= restored.keys()
                and len(set(ids)) == len(ids) and not grouped.intersection(ids), '连续原声缺复核依据或编号重复')
        for left, right in zip(ids, ids[1:]):
            a, b = restored[left], restored[right]
            require(applause_join(left, right) or (a['end'] == b['start'] and a['path'] == b['path']
                    and a['track'] == b['track'] and a['src'] + a['end'] - a['start'] == b['src']),
                    '连续掌声必须同轨、同源且源帧相接')
            internal[left].add('out')
            internal[right].add('in')
        grouped.update(ids)
    for name, clip in restored.items():
        matches = [r for r in after['tracks']['audio'] if all(r.get(k) == v for k, v in clip.items())]
        require(len(matches) == 1, '恢复原声须对应唯一的当前片段')
        row = matches[0]
        if name in laughter:
            result = {'id': name, 'clip': clip, 'status': 'planned', 'fade_in_frames': 0,
                      'fade_out_frames': 0, 'reason': '笑声保留原始包络，不加淡入淡出',
                      'evidence': {'event_id': name, 'kind': 'laughter'}}
        else:
            spec = fades[name]
            require(spec.get('evidence'), '淡化缺安全余量复核依据')
            result = audio_fade({**spec, 'id': name, 'clip': clip, 'internal': internal[name]}, snapshot)
        if result['status'] == 'planned':
            row['fade_in_frames'] = result['fade_in_frames']
            row['fade_out_frames'] = result['fade_out_frames']
        for side in internal[name]:
            row[f'fade_{side}_frames'] = 0
            result[f'fade_{side}_frames'] = 0
        fade_results.append({**result, 'kind': kinds.get(name), 'internal': sorted(internal[name])})
    return fade_results


def finish(snapshot, handoff, review, restored, *, kinds=None):
    after = deepcopy(snapshot)
    fade_results = apply_native_fades(snapshot, after, review, restored, kinds or {})

    main = [0, snapshot['main_frames']]
    host_speech = review.get('host_speech', [])
    require(isinstance(host_speech, list), '主持人讲话区间须使用列表')
    protected = []
    for item in host_speech:
        require(isinstance(item, dict), '主持人讲话须逐段登记范围及依据')
        a, b = span(item.get('frames'), '主持人讲话区间')
        evidence = item.get('evidence')
        require(0 <= a < b <= main[1] and isinstance(evidence, str) and evidence.strip(),
                '主持人讲话须登记正片内已核对的发声范围及依据')
        protected.append([a, b])

    specs = review['cutaways']
    require(len({r['id'] for r in specs}) == len(specs)
            and all(r.get('evidence') and r.get('picture_verified') is True for r in specs),
            '观众补镜缺唯一编号及已核画面依据')
    cutaways = []
    for row in specs:
        cutaway = place_cutaway(row, handoff, after, main, (), cutaways, protected_frames=protected)
        cutaway['approved_window'] = {key: row[key] for key in
                                      ('safe_timeline_frames', 'safe_source_frames', 'cover_frames')}
        if 'asset_source_frames' in row:
            cutaway['approved_window']['asset_source_frames'] = row['asset_source_frames']
        cutaways.append(cutaway)
        a, b = cutaway['frames']
        after['tracks']['video'].append(media_row(cutaway['path'], a, b, cutaway['source_frames'][0], 3))
    aligned, cutaways = realign_cutaways(after, handoff, cutaways, host_speech, (), final=False)
    return aligned, fade_results, cutaways


def realign_cutaways(snapshot, handoff, planned, retained, short_shots, *, final=True):
    """Align V3 to the current subtitle edges while keeping approved coverage."""
    after = deepcopy(snapshot)
    clips = after['tracks']['video']
    edges = {row[side] for row in snapshot['tracks']['subtitle'] for side in ('start', 'end')}
    main = [0, snapshot['main_frames']]
    protected = [row['frames'] for row in retained]
    checked = []
    peers = {row['id']: row for row in planned}
    rate = rate_of(snapshot)
    for row in planned:
        other_placements = [peer for key, peer in peers.items() if key != row['id']]
        issue = audience_placement_issue(row, other_placements, rate)
        require(issue is None, issue)
        a, b = row['frames']
        require(not any(hit(a, b, *span) for span in protected),
                f"补镜 {row['id']} 覆盖须保留的原画面")
        s, t = row['source_frames']
        matches = [clip for clip in clips if clip['track'] == 3 and clip['path'] == row['path']
                   and (clip['start'], clip['end'], clip['src']) == (a, b, s)]
        require(len(matches) == 1, f"补镜 {row['id']} 与当前 V3 范围或源帧不符")
        aligned = [side for side, frame in (('start', a), ('end', b)) if frame in edges]
        if aligned:
            checked.append({**row, 'aligned_edges': aligned, 'status': 'aligned-final' if final else 'planned',
                            'reason': '起点或终点与当前字幕边缘相接'})
            continue
        window = row.get('approved_window')
        if not window:
            checked.append({**row, 'aligned_edges': [], 'status': 'retained-exception',
                            'reason': '旧回执没有核准的画面和源余量，保留原有效遮挡'})
            continue
        clip = matches[0]
        clips.remove(clip)
        must_cover = [window['cover_frames'],
                      *[span for span in short_shots if a <= span[0] < span[1] <= b]]
        spec = {**row, **window, 'frames': [a, b], 'source_frames': [s, t],
                'cover_frames': [min(span[0] for span in must_cover), max(span[1] for span in must_cover)]}
        result = place_cutaway(spec, handoff, after, main, edges, other_placements,
                               protected_frames=protected)
        peers[row['id']] = result
        x, y = result['frames']
        clips.append({**clip, 'start': x, 'end': y, 'src': result['source_frames'][0]})
        if final and result['aligned_edges']:
            result['status'] = 'realigned-final'
        checked.append({**result, 'approved_window': window})
    clips.sort(key=lambda row: (row['start'], row['track'], row['end']))
    return rebind(after), checked
