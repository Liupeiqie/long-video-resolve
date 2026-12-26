"""Local shared-base extension: measured slow-down, unused native picture, black.

Pure frame arithmetic and small cached metadata only. No SDK or media decoding.
The v1 measurement remains embedded so old proofs cannot become handwritten gaps.
"""
from copy import deepcopy
from fractions import Fraction
from functools import lru_cache
import json

POLICY = 'shared-lecture-timing-v2'
MIN_SPEED = Fraction(9, 10)
MIN_SOURCE_FRAMES = int(MIN_SPEED / (1-MIN_SPEED))


def _p():
    import shared_padding
    return shared_padding


def _subtract(span, blocked):
    rows = [list(span)]
    for c, d in sorted(blocked):
        rows = [part for a, b in rows for part in ([a, min(b, c)], [max(a, d), b]) if part[0] < part[1]]
    return rows


def _mapped(value, frame, side='after'):
    extra = Fraction(0)
    for row in value.get('retimes', []):
        a, b = row['source_frames']
        extra += Fraction(max(0, min(frame, b) - a) * row['added_frames'], b - a)
    extra += sum(e['insert_frames'] for e in value.get('entries', [])
                 if e['before_frame'] < frame or (side == 'after' and e['before_frame'] == frame))
    return frame + round(extra)


def _remaining(request, value):
    p = _p(); lo, hi = request['interval_frames']
    groups = [{**g, 'start_frame': _mapped(value, g['start_frame'])} for g in request['groups']]
    blocked = p._union([[_mapped(value, a), _mapped(value, b, 'before')]
                        for a, b in value['protected_ranges'] + value['insert_ranges'] if a < hi and lo < b])
    return p._demand(groups, request['speech_policy'], Fraction(value['rate']),
                     _mapped(value, lo), _mapped(value, hi), blocked)['deficit_frames']


def _eligible(base, request, exclusions):
    p = _p(); lo, hi = request['interval_frames']; point = next(
        x for x in base['safe_points'] if x['id'] == request['safe_point_id'])
    lo = max(lo, min(g['start_frame'] for g in request['groups']))
    hi = min(hi, point['frame'])
    denied = base['protected_ranges'] + base['insert_ranges'] + [r['frames'] for r in exclusions]
    denied += [r['frames'] for r in base['cue_ranges'] if r.get('role', point['role']) != point['role']]
    edges = sorted({lo, hi, *(x['frame'] for x in base['safe_points'] if lo < x['frame'] < hi)})
    return [part for a, b in zip(edges, edges[1:]) for part in _subtract([a, b], denied) if part[1] - part[0] >= MIN_SOURCE_FRAMES]


def _hint(context, point, need, used, prior=()):
    join = context.get('joins', {}).get(point['id'])
    if not join:
        return [], '同一连续镜头的两侧源帧不能确认，或补点存在其他画面覆盖'
    left, right = join['left'], join['right']; a, b = join['scene_frames']
    if prior:left=max(left,max(r['source_frames'][1] for r in prior))
    _p()._require(0 <= a <= left <= right <= b <= context['movie_frames'], '同镜头补画边界无效')
    parts = _subtract([left, right], used)
    # Forward source order prevents a previous/future gesture from replaying.
    hints = []
    for start, stop in sorted(parts, key=lambda row: (row[0] - left, right - row[1])):
        width=min(stop-start,need)
        for first,last in dict.fromkeys(((start,start+width),(stop-width,stop))):
            hints.append({'point_id': point['id'], 'source_path': context['source_path'],
                          'source_frames': [first, last], 'scene_frames': [a, b],
                          'left_source_frame': left - 1, 'right_source_frame': right,
                          'context_sha256': _p()._digest(context)})
    return hints, '同镜头没有足够且未播放过的源帧'


def build_plan(base, context, picture_reviews=(), retime_exclusions=()):
    p = _p(); p.validate_plan(base)
    p._require(base['schema'] == 1, '分级补时只从原二号测量开始，不能累加旧补时')
    p._require(isinstance(context, dict) and context.get('binding') == base['binding'], '补时上下文版本不符')
    p._require(isinstance(context.get('used_source_ranges'), list), '补时缺少实际源帧使用清单')
    for span in context['used_source_ranges']:p._pair(span, context['movie_frames'], '已用源帧')
    exclusions = deepcopy(list(retime_exclusions))
    for row in exclusions:
        p._pair(row.get('frames'), base['source_frames'], '不宜减速区')
        p._require(row.get('confirmed') is True and isinstance(row.get('reason'), str) and row['reason'].strip(),
                   '不宜减速区须有具体局部依据')
    reviews = deepcopy(list(picture_reviews))
    p._require(all(isinstance(r, dict) for r in reviews), '补画审查须为对象列表')
    value = {k: deepcopy(base[k]) for k in ('binding', 'rate', 'source_frames', 'requests', 'safe_points',
                                          'anchors', 'cue_ranges', 'protected_ranges', 'insert_ranges')}
    value.update(schema=2, policy=POLICY, base_measurement=deepcopy(base), context=deepcopy(context),
                 picture_reviews=reviews, retime_exclusions=exclusions, retimes=[], entries=[],
                 pending_picture_reviews=[], warnings=[])
    points = {r['id']: r for r in base['safe_points']}; used = deepcopy(context['used_source_ranges'])
    at = {}
    def addition(point, language):
        row = at.setdefault(point['frame'], {'before_frame': point['frame'], 'frames': 0,
                            'insert_frames': 0, 'languages': [], 'safe_point_ids': [], 'pictures': [], 'black_frames': 0})
        if language not in row['languages']:row['languages'].append(language)
        if point['id'] not in row['safe_point_ids']:row['safe_point_ids'].append(point['id'])
        value['entries'] = sorted(at.values(), key=lambda r: r['before_frame'])
        return row
    for request in sorted(base['requests'], key=lambda r: (r['interval_frames'][1], r['interval_frames'][0], r['language_code'])):
        need = _remaining(request, value)
        if not need:continue
        point = points[request['safe_point_id']]; entry = addition(point, request['language_code'])
        windows = _eligible(base, request, exclusions)
        existing = [r for r in value['retimes'] if any(a <= r['source_frames'][0] < r['source_frames'][1] <= b for a, b in windows)]
        new = [part for span in windows for part in _subtract(span, [r['source_frames'] for r in value['retimes']])]
        candidates = existing + [{'source_frames': part, 'added_frames': 0, 'role': point['role'],
                     'safe_point_id': point['id']} for part in sorted(new, key=lambda r: (-(r[1]-r[0]), r)) if part[1]-part[0] >= MIN_SOURCE_FRAMES]
        for row in candidates:
            if not _remaining(request, value):break
            a, b = row['source_frames']; old = row['added_frames']; cap = int((b-a)*(1/MIN_SPEED-1))
            if cap <= old:continue
            fresh = row not in value['retimes']
            if fresh:value['retimes'].append(row)
            row['added_frames'] = cap
            if not _remaining(request, value):
                left, right = old + 1, cap
                while left < right:
                    mid = (left + right) // 2; row['added_frames'] = mid
                    if _remaining(request, value):left = mid + 1
                    else:right = mid
                row['added_frames'] = left
            entry['frames'] += row['added_frames'] - old
        need = _remaining(request, value)
        if not need:continue
        hints, reason = _hint(context, point, need, used,entry['pictures'])
        for hint in hints:
            applicable = [r for r in reviews if all(r.get(k) == v for k, v in hint.items())]
            p._require(len(applicable) <= 1, '同一局部补画审查重复或冲突')
            if not applicable:
                value['pending_picture_reviews'].append({**hint, 'needed_frames': need,
                    'checks': ['entry_reviewed', 'exit_reviewed', 'gesture_continuous', 'gaze_continuous', 'microphone_continuous']})
                continue
            review = applicable[0]
            p._require(isinstance(review.get('reason'), str) and review['reason'].strip(), '补画审查缺少具体依据')
            p._require(type(review.get('confirmed')) is bool,'补画采用/拒绝须明确为布尔值')
            if not review.get('confirmed'):
                reason = review['reason'];continue
            p._require(all(review.get(k) is True for k in ('entry_reviewed', 'exit_reviewed', 'gesture_continuous',
                        'gaze_continuous', 'microphone_continuous')), '补画须核准接入和接出两端的动作、视线及麦克风')
            width = hint['source_frames'][1] - hint['source_frames'][0]
            picture = {**hint, 'role': point['role'], 'reason': review['reason'], 'frames': width}
            entry['pictures'].append(picture);entry['insert_frames'] += width;entry['frames'] += width
            used.append(hint['source_frames']);need = _remaining(request, value)
            if not need:
                value['pending_picture_reviews']=[r for r in value['pending_picture_reviews'] if r['point_id']!=point['id']]
                break
        if need:
            entry['black_frames'] += need;entry['insert_frames'] += need;entry['frames'] += need
            value['warnings'].append({'before_frame': point['frame'], 'frames': need,
                    'language_code': request['language_code'], 'reason': '已尝试最低90%减速；'+reason,
                    'must_notify_user': True})
    value['retimes'].sort(key=lambda r: r['source_frames'])
    for row in value['retimes']:
        a, b = row['source_frames'];row['speed'] = str(Fraction(b-a, b-a+row['added_frames']))
        row['derived_frames'] = [_mapped(value, a), _mapped(value, b, 'before')]
    for row in value['entries']:
        row['languages'].sort();row['safe_point_ids'].sort()
        a = _mapped(value, row['before_frame'], 'before');row['derived_frames'] = [a, a + row['insert_frames']]
        pos = a
        for picture in row['pictures']:
            picture['derived_frames'] = [pos, pos + picture['frames']];pos += picture['frames']
        row['black_derived_frames'] = [pos, pos + row['black_frames']]
    from subtitles import stamp
    warnings=[];fps=Fraction(value['rate'])
    for entry in value['entries']:
        own=[w for w in value['warnings'] if w['before_frame']==entry['before_frame']]
        if own:
            warnings.append({'before_frame':entry['before_frame'],'frames':entry['black_frames'],
                'source_timecode':stamp(round(Fraction(entry['before_frame']*1000)/fps)),
                'derived_frames':entry['black_derived_frames'],
                'language_codes':sorted({w['language_code'] for w in own}),
                'reason':'；'.join(dict.fromkeys(w['reason'] for w in own)), 'must_notify_user':True})
    value['warnings']=warnings
    value['frames'] = value['source_frames'] + sum(r['frames'] for r in value['entries'])
    value['remaining_by_request'] = [{'language_code': r['language_code'], 'interval_frames': r['interval_frames'],
                                      'frames': _remaining(r, value)} for r in base['requests']]
    p._require(not any(r['frames'] for r in value['remaining_by_request']), '分级补时未满足完整区间需求')
    return {**value, 'plan_sha256': p._digest(value)}


@lru_cache(maxsize=8)
def _validate_cached(data):
    p = _p();value = json.loads(data);body = {k:v for k,v in value.items() if k != 'plan_sha256'}
    p._require(value.get('plan_sha256') == p._digest(body), '分级补时内容校验不符')
    p._require(value.get('schema') == 2 and value.get('policy') == POLICY, '分级补时版本不符')
    rebuilt = build_plan(value['base_measurement'], value['context'], value['picture_reviews'], value['retime_exclusions'])
    p._require(value == rebuilt, '分级补时、90%下限、重复源帧或重叠需求证明不符')
    p._require(not value['pending_picture_reviews'], '补画接头仍待Agent定点核准，不能当作可用底板')
    return True


def validate_plan(value, binding=None):
    _validate_cached(_p()._json(value))
    _p()._require(binding is None or value['binding'] == binding, '分级补时来源版本不符')
    return value


def inverse_frame(value, frame):
    """A derived frame in added picture/black has no original 02 coordinate."""
    p = _p();p._integer(frame, '派生帧');p._require(frame <= value['frames'], '派生帧越界')
    p._require(not any(e['derived_frames'][0] <= frame < e['derived_frames'][1] for e in value['entries']),
               '补画或黑屏帧不能反向借用为原讲法')
    lo, hi = 0, value['source_frames']
    while lo < hi:
        mid = (lo + hi) // 2
        if _mapped(value, mid) < frame:lo = mid + 1
        else:hi = mid
    return lo


def source_spans(value):
    """One partition of original 02 plus separately identified picture/silence."""
    validate_plan(value);edges = sorted({0, value['source_frames'], *[e['before_frame'] for e in value['entries']],
                                        *[f for r in value['retimes'] for f in r['source_frames']]})
    out = []
    for a, b in zip(edges, edges[1:]):
        retime = next((r for r in value['retimes'] if r['source_frames'] == [a,b]), None)
        out.append({'kind':'source', 'source_frames':[a,b], 'frames':[_mapped(value,a),_mapped(value,b,'before')],
                    'speed':retime['speed'] if retime else '1'})
        for entry in value['entries']:
            if entry['before_frame'] != b:continue
            out.extend({**r,'kind':'picture'} for r in entry['pictures'])
            if entry['black_frames']:
                out.append({'kind':'black','source_frames':[0,entry['black_frames']],
                            'frames':entry['black_derived_frames'],'speed':'1'})
    for row in out:
        if row['kind']=='picture':row['frames']=row['derived_frames'];row['speed']='1'
    p=_p();p._require(out and out[0]['frames'][0]==0 and out[-1]['frames'][1]==value['frames'] and
        all(a['frames'][1]==b['frames'][0] for a,b in zip(out,out[1:])), '分级底板存在间隙或重复覆盖')
    p._require(sum(r['source_frames'][1]-r['source_frames'][0] for r in out if r['kind']=='source')==value['source_frames'],
               '分级底板重复或遗漏原二号源帧')
    return out


def range_markers(value):
    validate_plan(value);out=[]
    for row in value['retimes']:
        out.append({'kind':'slowdown','frames':row['derived_frames'],'note':
                    f"原二号{row['source_frames']}；新增{row['added_frames']}帧；速度 "+
                    str(round(float(Fraction(row['speed'])*100),6))+'%；同期音画同步，保音调'})
    for entry in value['entries']:
        out.extend({'kind':'picture','frames':r['derived_frames'],'note':
                    f"原片{r['source_frames']}；新增{r['frames']}帧；"+r['reason']} for r in entry['pictures'])
        if entry['black_frames']:
            reasons=[w['reason'] for w in value['warnings'] if w['before_frame']==entry['before_frame']]
            out.append({'kind':'black','frames':entry['black_derived_frames'],'note':'；'.join(reasons)})
    return sorted(out,key=lambda r:r['frames'])


def make_context(course, run, manifest, snapshot, binding, base):
    """Reuse scene classification and adopted readback; stat, never decode media."""
    from pathlib import Path
    from course_plan import load, require, sha
    from delivery_plan import record
    from scene_detection import identity
    movie=Path(manifest['source']['path']).resolve(strict=True)
    scenes_path=Path(run)/'scenes.json';scenes=load(scenes_path)
    require(scenes.get('course_sha256')==sha(course),'补时场检缓存与课程清单不是同一版本')
    edit_path=Path(run)/'edit.json';edit=load(edit_path)
    require(edit.get('scenes_sha256')==sha(scenes_path),'补时场检缓存不是采用二号所用版本，不重扫全片')
    require(snapshot.get('fingerprint')==binding.get('fingerprint'),'补时源帧清单不是已采用二号回读')
    frames=manifest['source']['frames'];rows=snapshot['tracks']['video'];used=[]
    for row in rows:
        if row.get('path') and Path(row['path']).resolve()==movie:
            span=[row['src'],row['src']+row['end']-row['start']]
            _p()._pair(span,frames,'二号实际使用源帧');used.append(span)
    require(used,'补时缺少本片实际使用源帧，不能猜可借画面')
    shots=scenes['shots'];joins={}
    for point in base['safe_points']:
        frame=point['frame']
        if any(r['track']>1 and r['start']<frame+1 and frame-1<r['end'] for r in rows):continue
        before=[r for r in rows if r['track']==1 and r['start']<frame<=r['end']]
        after=[r for r in rows if r['track']==1 and r['start']<=frame<r['end']]
        if len(before)!=1 or len(after)!=1:continue
        left,right=before[0],after[0]
        if not all(r.get('path') and Path(r['path']).resolve()==movie for r in (left,right)):continue
        a=left['src']+frame-left['start'];b=right['src']+frame-right['start']
        match=[r for r in shots if r['start']<=a-1<b<r['end'] and a<=b]
        if len(match)==1:joins[point['id']]={'left':a,'right':b,'scene_frames':[match[0]['start'],match[0]['end']]}
    return {'binding':binding,'snapshot_fingerprint':snapshot['fingerprint'],'source_path':str(movie),
            'source_identity':identity(movie),'movie_frames':frames,'used_source_ranges':_p()._union(used),
            'joins':joins,'course':record(Path(course)),'scenes':record(scenes_path),'edit':record(edit_path)}


def validate_context(value, manifest, snapshot):
    from delivery_plan import bound_file
    from course_plan import require
    context=value['context'];course=bound_file(context['course']);scene=bound_file(context['scenes']);bound_file(context['edit'])
    actual=make_context(course,scene.parent,manifest,snapshot,value['binding'],value['base_measurement'])
    require(context==actual,'补时场检、原片身份、实际已用源帧或两侧接头变化，只补核受影响范围')
