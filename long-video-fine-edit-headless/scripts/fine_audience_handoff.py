"""Bind a verified rough-cut audience list to the matching local source."""
from fractions import Fraction
from pathlib import Path

from fine_runtime import bound_file, load, record, require
from resolve_revision import source_identity


def attach_audience(handoff, course, manifest_path):
    require(not handoff['audience'], '本次交接已包含观众素材，请沿用已绑定的观众清单')
    manifest_ref = record(manifest_path)
    manifest = load(bound_file(manifest_ref))
    require(manifest.get('schema') == 'axis03-audience-assets-v1' and manifest.get('status') == 'verified',
            '观众素材清单缺少三号轴核验')
    axis = manifest['axis03']
    require(axis.get('status') == 'structural-pass' and axis.get('fingerprint')
            and axis.get('layout_policy') == 'packed-assets-v1',
            '观众素材清单缺少三号轴回读指纹')
    source = course['source']
    identity = source_identity(source['path'])
    proof = manifest['source']
    require(all(identity[k] == proof[k] for k in ('size', 'sample_sha256'))
            and Fraction(source['rate']) == Fraction(proof['rate']) and source['frames'] == proof['frames'],
            '观众素材清单与当前课程原片不同')
    verified = [row for row in axis['assets'] if row['kind'] == 'audience']
    ranges = [span for span in axis['source_ranges'] if span[2] == 2]
    rows = manifest['audience']
    require(verified and len(verified) == len(rows)
            and len({row['event_id'] for row in verified}) == len(verified)
            and len({row['asset_id'] for row in verified}) == len(verified)
            and ranges == [[*row['source_frames'], 2] for row in verified],
            '观众素材清单未完整对应三号轴 V2')
    audience = []
    original = None
    for row, expected in zip(rows, verified, strict=True):
        a, b = expected['source_frames']
        require(all(row.get(k) == v for k, v in expected.items())
                and all(type(frame) is int for frame in (a, b)) and 0 <= a < b <= source['frames'],
                '观众素材源帧与三号轴回读不符')
        media = row.get('media')
        if media:
            name = media['path']
            require(Path(name).name == name and '/' not in name and '\\' not in name and ':' not in name
                    and Path(name).suffix.lower() in ('.mov', '.mp4')
                    and media['verification']['frames'] == b-a
                    and media['verification']['source_frame_grid_verified'] is True,
                    '观众片段缺少可核对的导出回执')
            media = {**media, 'path': str((manifest_path.parent/name).resolve())}
            bound_file(media)
            span = [0, b-a]
        else:
            if original is None:
                original = record(Path(source['path']))
            media, span = original, [a, b]
        audience.append({**expected, 'source_rate': proof['rate'], 'asset_frames': span, 'media': media})
    rebound = {**handoff['axis03'], 'status': 'structural-pass', 'project_id': handoff['binding']['project_id'],
               'audience_manifest': manifest_ref,
               'audience_source_axis': {key: axis[key] for key in ('project_id', 'timeline_id', 'fingerprint')}}
    return {**handoff, 'axis03': rebound, 'audience': audience}
