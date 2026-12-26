"""Offline native-frame plans for audio fades and video-only audience cutaways."""
from fractions import Fraction
from pathlib import Path
import math
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'long-video-resolve' / 'scripts'))
from course_plan import require
from delivery_plan import bound_file
from resolve_revision import fingerprint, hit

POLICY = 'fine-finishing-v1-8f6f'
FADE_FRAMES = 8
EXTRA_TAIL_FRAMES = 6


def silence_bounds(a, b, rate):
    """Retain the existing 100 ms per side, plus six frames on the outgoing side."""
    margin = math.ceil(Fraction(rate) / 10)
    return a + margin + EXTRA_TAIL_FRAMES, b - margin


def span(value, label):
    require(isinstance(value, list) and len(value) == 2
            and all(type(x) is int for x in value) and value[0] < value[1], label + '须为半开整数帧区间')
    return value


def contains(outer, inner):
    return outer[0] <= inner[0] < inner[1] <= outer[1]


def audio_fade(row, snapshot):
    """Never shorten a fade to fit, or infer safe acoustic handles from duration alone."""
    target = row.get('clip', {})
    fields = ('track', 'path', 'src', 'start', 'end')
    matches = [clip for clip in snapshot['tracks']['audio']
               if all(clip.get(k) == target.get(k) for k in fields)]
    require(len(matches) == 1 and all(k in target for k in fields), '淡化目标不是当前唯一原生音频片段')
    a, b = span([target['start'], target['end']], '音频片段')
    safe_in = span(row.get('safe_in'), '已核准淡入余量')
    safe_out = span(row.get('safe_out'), '已核准淡出余量')
    require(safe_in[0] == a and safe_out[1] == b
            and contains([a, b], safe_in) and contains([a, b], safe_out), '淡化余量越过当前音频片段')
    protected = [span(x, '保护声') for x in row.get('protected', [])]
    require(all(contains([a, b], x) for x in protected), '保护声范围越过音频片段')
    expected = [[a, a + FADE_FRAMES], [b - FADE_FRAMES, b]]
    natural = set(row.get('existing_source_fades', []))
    require(natural <= {'in', 'out'}, '未知原声淡化方向')
    values = {}
    for side, interval, handle in zip(('in', 'out'), expected, (safe_in, safe_out)):
        existing = matches[0].get(f'fade_{side}_frames', 0)
        if side in row.get('internal', ()):
            values[side] = 0
        elif existing or side in natural:
            values[side] = existing
        elif contains(handle, interval) and not any(hit(*interval, c, d) for c, d in protected):
            values[side] = FADE_FRAMES
        else:
            values[side] = None
    safe = None not in values.values() and sum(values.values()) <= b - a
    return {'id': row['id'], 'clip': {k: target[k] for k in fields},
            'status': 'planned' if safe else 'needs-review',
            'fade_in_frames': values['in'] if safe else None,
            'fade_out_frames': values['out'] if safe else None,
            'reason': '逐端核对原声、内部接点及 8 帧余量' if safe else '安全余量不足，保留并报告',
            'evidence': row['evidence']}


def audience_cutaway(row, handoff, snapshot, main, edges, *, protected_frames=(), placement_issue=None):
    media = row.get('media')
    assets = [asset for asset in handoff.get('audience', []) if asset.get('media') == media]
    if len(assets) > 1:
        # When multiple audience clips share one master source file (e.g. course master MP4),
        # narrow by explicit asset_source_frames or by the unique clip containing safe_source_frames.
        explicit = row.get('asset_source_frames')
        if explicit is not None:
            assets = [a for a in assets if a.get('source_frames') == explicit or a.get('asset_frames') == explicit]
        else:
            raw_handles = row.get('safe_source_frames')
            if isinstance(raw_handles, list) and len(raw_handles) == 2:
                h_a, h_b = raw_handles
                matched = []
                for a in assets:
                    af = a.get('asset_frames', [0, a['source_frames'][1] - a['source_frames'][0]])
                    if af[0] <= h_a < h_b <= af[1]:
                        matched.append(a)
                if matched:
                    assets = matched
    require(len(assets) == 1, '观众补镜必须来自本课唯一交接资产')
    path = str(bound_file(media))
    asset = assets[0]
    rate = Fraction(str(snapshot['settings']['timelineFrameRate']).split()[0])
    require(Fraction(asset['source_rate']) == rate, '观众素材帧率不符，不能拉伸凑字幕边缘')
    asset_frames = span(asset['source_frames'], '交接原始观众源范围')
    # The handoff media is an independently exported asset: its own frames start at zero.
    available = span(asset.get('asset_frames', [0, asset_frames[1] - asset_frames[0]]), '独立观众素材有效帧')
    a, b = span(row.get('frames'), '补镜落点')
    s, t = span(row.get('source_frames'), '独立观众文件源帧')
    window = span(row.get('safe_timeline_frames'), '已核准画面窗口')
    handles = span(row.get('safe_source_frames'), '已核准原速源窗口')
    cover = span(row.get('cover_frames'), '须遮住的跳变')
    require(contains(main, window) and contains(window, [a, b]) and contains([a, b], cover)
            and contains(available, handles) and contains(handles, [s, t]) and b - a == t - s,
            '补镜、画面窗口、源余量或遮挡范围不一致')

    identity = {'media': media, 'asset_frames': available}
    if asset.get('source_path'):
        identity['source_origin'] = {'path': asset['source_path'], 'offset': asset_frames[0] - available[0]}

    def issue(x, y):
        if placement_issue is None:
            return None
        return placement_issue({**identity, 'id': row['id'], 'frames': [x, y],
                                'source_frames': [s + x - a, t + y - b]})

    def valid_window(x, y):
        source = [s + x - a, t + y - b]
        return (contains(window, [x, y]) and contains([x, y], cover) and contains(handles, source)
                and not any(hit(x, y, *span) for span in protected_frames)
                and not any(clip['track'] == 3 and hit(x, y, clip['start'], clip['end'])
                            for clip in snapshot['tracks']['video']))

    require(valid_window(a, b), '原补镜落点与现存 V3 或保留画面冲突，须先核准空位')
    original_issue = issue(a, b)
    require(original_issue is None, original_issue)
    choices = []
    if a in edges or b in edges:
        choices.append((0, a, b))
    else:
        for edge in edges:
            if edge < b and valid_window(edge, b) and issue(edge, b) is None:
                choices.append((abs(edge - a), edge, b))
            if a < edge and valid_window(a, edge) and issue(a, edge) is None:
                choices.append((abs(edge - b), a, edge))
    _, x, y = min(choices) if choices else (0, a, b)
    result = {'id': row['id'], 'media': media, 'path': path, 'track': 3, 'video_only': True,
            'before_frames': [a, b], 'frames': [x, y], 'source_frames': [s + x - a, t + y - b],
            'aligned_edges': [side for side, frame in (('start', x), ('end', y)) if frame in edges],
            'status': 'planned' if choices else 'retained-exception',
            'reason': '起点或终点至少一端贴齐最终字幕，采用最小移动' if choices
                      else '安全窗口内无法贴齐任一字幕边缘，保留已核准遮挡并报告',
            'evidence': row['evidence']}
    if placement_issue is not None:
        result.update(identity)
    return result


def make_plan(handoff, process, snapshot, review):
    require(snapshot.get('provenance') == 'resolve-sdk-live'
            and snapshot.get('fingerprint') == fingerprint(snapshot)
            and snapshot['project_id'] == process['project_id'] == handoff['binding']['project_id']
            and snapshot['timeline_id'] == process['timeline_id']
            and process['handoff_id'] == handoff['handoff_id'], '接头计划须绑定当前过程轴 SDK 快照')
    binding = {'handoff_id': handoff['handoff_id'], 'language': handoff['language'],
               'project_id': snapshot['project_id'], 'timeline_id': snapshot['timeline_id'],
               'timeline_revision': snapshot['fingerprint']}
    require(review.get('binding') == binding, '接头审查与本轮语种或修订不符')
    main = span(review.get('main_frames'), '当前正片')
    require(main[0] == snapshot['start'] and main[1] <= snapshot['end'], '正片范围越界')
    for key in ('fades', 'cutaways'):
        rows = review.get(key)
        require(isinstance(rows, list), '须明确登记 ' + key + '，无项目用空清单')
        require(all(isinstance(row.get('id'), str) and row['id'].strip()
                    and isinstance(row.get('evidence'), str) and row['evidence'].strip() for row in rows)
                and len({row['id'] for row in rows}) == len(rows), '接头项目缺唯一 ID 或实际声画依据')
    fades = [audio_fade(row, snapshot) for row in review['fades']]
    require(all(contains(main, [row['clip']['start'], row['clip']['end']]) for row in fades), '淡化目标越过正片')
    signatures = [tuple(row['clip'][k] for k in ('track', 'path', 'src', 'start', 'end')) for row in fades]
    require(len(set(signatures)) == len(signatures), '同一音频片段不能重复安排淡化')
    track = review.get('subtitle_track')
    if review['cutaways']:
        require(type(track) is int and track > 0 and review.get('final_subtitle_track_verified') is True
                and review.get('all_final_subtitle_clips_enabled') is True
                and isinstance(review.get('subtitle_track_evidence'), str) and review['subtitle_track_evidence'].strip(),
                '补镜须有同版唯一启用且条目全启用的最终字幕轨及原生回读依据')
    edges = {cue[side] for cue in snapshot['tracks']['subtitle'] if cue['track'] == track
             for side in ('start', 'end')}
    cutaways = [audience_cutaway(row, handoff, snapshot, main, edges) for row in review['cutaways']]
    require(not any(hit(a['frames'][0], a['frames'][1], b['frames'][0], b['frames'][1])
                    for i, a in enumerate(cutaways) for b in cutaways[i + 1:]), '新观众补镜互相重叠，须重新核准落点')
    return {'policy': POLICY, 'binding': binding, 'applied': False,
            'status': 'offline-finishing-planned', 'main_frames': main,
            'subtitle_track': track,
            'audio_fades': fades, 'cutaways': cutaways,
            'preserve': ['main_duration', 'audio_placement', 'subtitle_text_and_times', 'markers'],
            'requested_fade_frames': FADE_FRAMES, 'extra_outgoing_tail_frames': EXTRA_TAIL_FRAMES,
            'write_limit': '仅离线计划；8 帧淡化、6 帧尾量的实际听感及补镜画面须在获授权的测试轴写入回读。'}
