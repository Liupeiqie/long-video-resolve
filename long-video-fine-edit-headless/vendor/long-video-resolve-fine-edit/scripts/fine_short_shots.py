"""Rebuild current V1 visible shots from native return frames, including batch ripple."""
from fractions import Fraction
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import require
from resolve_revision import fingerprint, hit

POLICY = 'fine-short-shots-v1'


def scan(snapshot, handoff, process, *, main_end=None, provenance='resolve-sdk-live', restored=()):
    require(snapshot.get('fingerprint') == fingerprint(snapshot)
            and snapshot.get('provenance') == provenance, '短镜头复扫须用当前已回读快照')
    require(snapshot['project_id']==handoff['binding']['project_id']==process['project_id']
            and snapshot['timeline_id']==process['timeline_id'] and process['handoff_id']==handoff['handoff_id'],
            '短镜头复扫串工程、过程轴或交接')
    rate = Fraction(str(snapshot['settings']['timelineFrameRate']).split()[0])
    basis = {Path(s['video']['path']).resolve(): [(0, s['video_frames'])] for s in handoff['segments']}
    cuts = {Path(r['media']['path']).resolve(): sorted(set(r['cuts'])) for r in process.get('placements', [])}
    for entry in restored:
        path = Path(entry['media']['path']).resolve()
        basis.setdefault(path, []).append(entry['asset_frames'])
        cuts.setdefault(path, [])
    start = snapshot['start']
    end = main_end if main_end is not None else start + process['main_frames']
    require(start < end <= snapshot['end'], '短镜头正片范围不符')
    runs = []
    for clip in sorted(snapshot['tracks']['video'], key=lambda r: (r['start'], r['end'])):
        a, b = max(start, clip['start']), min(end, clip['end'])
        if clip['track'] != 1 or a >= b:
            continue
        path = Path(clip['path']).resolve() if clip.get('path') else None
        require(path in basis and path in cuts and type(clip.get('src')) is int,
                '缺当前正片源帧或同版回片场景清单，不能把技术切刀当实际镜头')
        src = clip['src'] + a - clip['start']
        require(any(x <= src < src + b - a <= y for x, y in basis[path]), '短镜头源帧越界')
        points = [a, *[a + c - src for c in cuts[path] if src < c < src + b - a], b]
        for x, y in zip(points, points[1:]):
            lo = src + x - a
            scene = sum(c <= lo for c in cuts[path])
            if (runs and runs[-1]['path'] == str(path) and runs[-1]['scene'] == scene
                    and runs[-1]['frames'][1] == x and runs[-1]['source_frames'][1] == lo):
                runs[-1]['frames'][1] = y
                runs[-1]['source_frames'][1] = lo + y - x
            else:
                runs.append({'path': str(path), 'scene': scene, 'frames': [x, y],
                             'source_frames': [lo, lo + y - x]})
    require(sum(r['frames'][1] - r['frames'][0] for r in runs) == end - start
            and all(a['frames'][1] == b['frames'][0] for a, b in zip(runs, runs[1:])),
            '正片有间隙或重叠，不能据不完整镜头报告通过')
    short = [{**r, 'duration_frames': r['frames'][1] - r['frames'][0],
              'resolution': 'needs-content-decision'} for r in runs if r['frames'][1] - r['frames'][0] < 3 * rate]
    return {'policy': POLICY, 'timeline_revision': snapshot['fingerprint'],
            'binding':{'handoff_id':handoff['handoff_id'],'language':handoff['language'],
                       'project_id':snapshot['project_id'],'timeline_id':snapshot['timeline_id']},
            'main_frames': [start, end],
            'threshold_seconds': 3, 'scope': 'V1-source-shots; final V3 coverage must be read back separately',
            'short_shots': short, 'applied': False}


def check_outcomes(report, resolutions, snapshot, *, retained_cuts=None):
    require(report['timeline_revision']==snapshot['fingerprint']==fingerprint(snapshot), '短镜头结果不是当前修订')
    require(len(resolutions) == len(report['short_shots']), '不足3秒镜头仍缺逐项处理结果')
    for candidate in report['short_shots']:
        rows = [r for r in resolutions if r.get('frames') == candidate['frames']]
        require(len(rows) == 1, '短镜头结果缺失或重复')
        row = rows[0]
        require(row.get('reason') and row.get('evidence') and row.get('actual_playback_checked') is True,
                '短镜头缺当前原生播放和处理依据')
        if row.get('resolution') == 'covered':
            a, b = candidate['frames']
            covers = [r for r in snapshot['tracks']['video'] if r['track'] == 3 and r['start'] <= a < b <= r['end']]
            require(len(covers) == 1 and row.get('v3_visible_verified') is True,
                    '补镜未覆盖完整闪切或未核实实际启用可见')
        elif row.get('resolution') == 'retained-cut-exception':
            proof = (retained_cuts or {}).get(tuple(candidate['frames']))
            require(proof and (not proof['reviewed'] or proof['evidence'] == row['evidence']),
                    '短镜头缺同版保留例外的逐项复核')
        else:
            require(row.get('resolution') == 'meaningful-native-shot'
                    and row.get('required_picture_verified') is True, '无效短残镜未删除或遮挡，不能只留标记通过')
    return True
