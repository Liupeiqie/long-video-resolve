"""Pure metadata for one reviewed black-group insertion map; no media or SDK.

All input frames use the adopted 02 coordinates. A padding entry at p is inserted
before original frame p. ``before`` excludes that entry; ``after`` includes it.
Original half-open cue ranges map with start-after/end-before, so an insertion at
a shared boundary belongs to neither original cue. Only a separately authorised
renderer may turn these metadata into media.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import threading

from merge_policy import language_policy
from subtitles import count_units, parse, serialize, Cue


POLICY = 'shared-lecture-padding-v1'


@dataclass(frozen=True)
class PaddingMap:
    """Validate-once immutable padding map supporting O(log E) frame/ms coordinate transforms."""
    plan_sha256: str
    source_frames: int
    frames: int
    rate: Fraction
    rate_str: str
    before_frames: tuple[int, ...]
    prefix_shifts: tuple[int, ...]
    derived_end_ms: tuple[int, ...]
    entries_snapshot: tuple[tuple[int, int, tuple[int, int]], ...]
    binding_digest: str

    def map_frame(self, frame: int, side: str = 'after') -> int:
        _integer(frame, '待映射原二号帧')
        _require(frame <= self.source_frames, '待映射原二号帧越界')
        _require(side in ('before', 'after'), '帧映射侧须为before或after')
        if not self.before_frames:
            return frame
        count = (bisect_right if side == 'after' else bisect_left)(self.before_frames, frame)
        return frame + self.prefix_shifts[count]

    def map_ms(self, milliseconds: int, side: str = 'after') -> int:
        _integer(milliseconds, '待映射原毫秒')
        frame = round(Fraction(milliseconds) * self.rate / 1000)
        shifted = self.map_frame(frame, side) - frame
        return milliseconds + round(Fraction(shifted * 1000) / self.rate)

    def inverse_ms(self, milliseconds: int) -> int:
        if not self.derived_end_ms:
            return milliseconds
        count = bisect_right(self.derived_end_ms, milliseconds)
        shift = self.prefix_shifts[count]
        return round(Fraction(milliseconds) - Fraction(shift * 1000) / self.rate)

    def map_ranges(self, ranges, *, split: bool = False):
        _require(isinstance(ranges, (list, tuple)), '待映射原区间须为列表')
        original = [_pair(span, self.source_frames, '待映射原区间') for span in ranges]
        _require(len({tuple(r) for r in original}) == len(original), '待映射原区间重复')
        result = []
        pts = self.before_frames
        for a, b in original:
            if split and pts:
                lo_i = bisect_right(pts, a)
                hi_i = bisect_left(pts, b)
                edges = [a, *pts[lo_i:hi_i], b]
            else:
                edges = [a, b]
            result.extend([self.map_frame(x, 'after'), self.map_frame(y, 'before')] for x, y in zip(edges, edges[1:]))
        return result

    def remap_srt(self, raw):
        doc = parse(raw)
        if not self.before_frames:
            return raw
        pts = self.before_frames
        fps = self.rate
        output = []
        for cue in doc.cues:
            a, b = round(Fraction(cue.start) * fps / 1000), round(Fraction(cue.end) * fps / 1000)
            _require(0 <= a < b <= self.source_frames, '待映射字幕越界或不足一帧')
            lo_i = bisect_right(pts, a)
            if lo_i < len(pts) and pts[lo_i] < b:
                # Verify any interior insertion has non-zero frames.
                for idx in range(lo_i, bisect_left(pts, b)):
                    if self.entries_snapshot[idx][1]:
                        _require(False, '补黑落在该字幕内部，不得延长原字幕盖黑')
            start = cue.start + round(Fraction((self.map_frame(a, 'after') - a) * 1000) / fps)
            end = cue.end + round(Fraction((self.map_frame(b, 'before') - b) * 1000) / fps)
            output.append(Cue(cue.id, start, end, cue.lines))
        return serialize(output)


_PADDING_MAP_LOCK = threading.Lock()
_PADDING_MAP_CACHE: dict[str, PaddingMap] = {}
_MAX_PADDING_MAP_CACHE = 256


def _build_padding_map(value: dict) -> PaddingMap:
    fps = Fraction(value['rate'])
    entries = value['entries']
    before_frames = tuple(e['before_frame'] for e in entries)
    shifts = [0]
    derived_end_ms = []
    snap = []
    for e in entries:
        shifts.append(shifts[-1] + e['frames'])
        df = e['derived_frames']
        derived_end_ms.append(round(Fraction(df[1] * 1000) / fps))
        snap.append((e['before_frame'], e['frames'], (df[0], df[1])))
    return PaddingMap(
        plan_sha256=value['plan_sha256'],
        source_frames=value['source_frames'],
        frames=value['frames'],
        rate=fps,
        rate_str=str(value['rate']),
        before_frames=before_frames,
        prefix_shifts=tuple(shifts),
        derived_end_ms=tuple(derived_end_ms),
        entries_snapshot=tuple(snap),
        binding_digest=_digest(value['binding']),
    )


def _dict_matches_map(value: dict, pmap: PaddingMap) -> bool:
    if (
        value.get('source_frames') != pmap.source_frames
        or value.get('frames') != pmap.frames
        or str(value.get('rate')) != pmap.rate_str
        or value.get('policy') != POLICY
        or value.get('schema') != 1
    ):
        return False
    entries = value.get('entries')
    if not isinstance(entries, list) or len(entries) != len(pmap.entries_snapshot):
        return False
    for e, (bf, fr, df) in zip(entries, pmap.entries_snapshot):
        if (
            not isinstance(e, dict)
            or e.get('before_frame') != bf
            or e.get('frames') != fr
            or not isinstance(e.get('derived_frames'), (list, tuple))
            or len(e['derived_frames']) != 2
            or (e['derived_frames'][0], e['derived_frames'][1]) != df
        ):
            return False
    return True


def compile_padding_map(value, binding=None) -> PaddingMap:
    """Return a validated immutable PaddingMap, reusing a safe process-local cache."""
    if isinstance(value, PaddingMap):
        if binding is not None:
            _require(_digest(binding) == value.binding_digest, '补黑计划来源版本不符')
        return value
    _require(isinstance(value, dict), '补黑计划须为对象')
    plan_sha = value.get('plan_sha256')
    if isinstance(plan_sha, str) and len(plan_sha) == 64:
        with _PADDING_MAP_LOCK:
            cached = _PADDING_MAP_CACHE.get(plan_sha)
        if cached is not None and _dict_matches_map(value, cached):
            if binding is None or _digest(binding) == cached.binding_digest:
                return cached
    validate_plan(value, binding)
    pmap = _build_padding_map(value)
    with _PADDING_MAP_LOCK:
        if len(_PADDING_MAP_CACHE) >= _MAX_PADDING_MAP_CACHE:
            _PADDING_MAP_CACHE.clear()
        _PADDING_MAP_CACHE[pmap.plan_sha256] = pmap
    return pmap


def _require(value, message):
    if not value:
        raise ValueError(message)


def _integer(value, name, minimum=0):
    _require(type(value) is int and value >= minimum, name + '须为有效整数')
    return value


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (TypeError, ValueError) as exc:
        raise ValueError('补黑元数据不是有效JSON') from exc


def _digest(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _rate(value):
    try:
        rate = Fraction(value)
    except (TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError('补黑帧率无效') from exc
    _require(rate > 0, '补黑帧率须大于零')
    return rate


def _ceil(value):
    return (value.numerator + value.denominator - 1) // value.denominator


def _pair(value, frames, name):
    _require(isinstance(value, (list, tuple)) and len(value) == 2, name + '须为帧区间')
    a, b = value
    _integer(a, name + '起点'); _integer(b, name + '终点')
    _require(a < b <= frames, name + '越界或为空')
    return [a, b]


def _ranges(rows, frames, name):
    _require(isinstance(rows, (list, tuple)), name + '须为区间列表')
    values = [_pair(row, frames, name) for row in rows]
    _require(len({tuple(r) for r in values}) == len(values), name + '重复')
    return sorted(values)


def _union(rows):
    result = []
    for a, b in sorted(rows):
        if result and a <= result[-1][1]:
            result[-1][1] = max(result[-1][1], b)
        else:
            result.append([a, b])
    return result


def _ids(row):
    ids = row.get('source_cue_ids', row.get('cue_ids'))
    _require(isinstance(ids, (list, tuple)) and ids and
             all(isinstance(cid, str) and cid for cid in ids) and len(set(ids)) == len(ids),
             '补黑组缺少唯一原cue对应')
    if 'source_cue_ids' in row and 'cue_ids' in row:
        _require(list(row['source_cue_ids']) == list(row['cue_ids']), '补黑组原cue对应冲突')
    return list(ids)


def _cue_ranges(rows, frames):
    if isinstance(rows, dict):
        rows = [{'cue_id': cid, 'frames': span} for cid, span in rows.items()]
    _require(isinstance(rows, (list, tuple)), '原cue帧表无效')
    output = []
    for row in rows:
        _require(isinstance(row, dict) and isinstance(row.get('cue_id'), str) and row['cue_id'],
                 '原cue帧表缺少身份')
        item = {'cue_id': row['cue_id'], 'frames': _pair(row.get('frames'), frames, '原cue')}
        if 'role' in row:
            _require(isinstance(row['role'], str) and row['role'].strip(), '原cue角色无效')
            item['role'] = row['role']
        output.append(item)
    _require(len({r['cue_id'] for r in output}) == len(output), '原cue身份重复')
    return sorted(output, key=lambda r: (r['frames'], r['cue_id']))


def _safe_points(rows, binding, frames, cues, protected, inserts):
    if isinstance(rows, dict):
        rows = [dict(row, id=key) for key, row in rows.items()]
    _require(isinstance(rows, (list, tuple)), '安全补黑点须为列表')
    output = []
    for row in rows:
        _require(isinstance(row, dict) and row.get('binding') == binding, '安全补黑点来源版本不符')
        _require(isinstance(row.get('id'), str) and row['id'].strip(), '安全补黑点缺少编号')
        point = _integer(row.get('frame'), '安全补黑点', 1)
        _require(point <= frames, '安全补黑点越界')
        _require(row.get('kind') == 'lecture_sentence_end' and row.get('confirmed') is True and
                 isinstance(row.get('role'), str) and row['role'].strip() and
                 isinstance(row.get('evidence_ref'), str) and row['evidence_ref'].strip(),
                 '补黑只接收已核同说话人讲解句尾，不推断安全切点')
        ids = _ids(row)
        _require(all(cid in cues for cid in ids), '安全补黑点引用未知原cue')
        _require(any(cues[cid]['frames'][1] == point for cid in ids), '安全补黑点不对应已核原cue句尾')
        _require(all(cues[cid].get('role', row['role']) == row['role'] for cid in ids), '安全补黑点角色冲突')
        _require(not any(a < point < b for a, b in protected + inserts), '补黑点落在保护区或中插内部')
        _require(not any(r['frames'][0] < point < r['frames'][1] for r in cues.values()), '补黑点落在原cue内部')
        output.append({'id': row['id'], 'frame': point, 'kind': row['kind'], 'confirmed': True,
                       'role': row['role'], 'evidence_ref': row['evidence_ref'],
                       'source_cue_ids': ids, 'binding': binding})
    _require(len({r['id'] for r in output}) == len(output), '安全补黑点编号重复')
    roles = {}
    for row in output:
        _require(row['frame'] not in roles or roles[row['frame']] == row['role'], '同一补黑点的说话人证据冲突')
        roles[row['frame']] = row['role']
    return sorted(output, key=lambda r: (r['frame'], r['id']))


def _group_proof(group, policy, fps, lo, hi, cues):
    _require(isinstance(group, dict), '补黑需求组须为对象')
    ids = _ids(group)
    _require(all(cid in cues for cid in ids), '补黑需求引用未知原cue')
    _require(all(lo <= cues[cid]['frames'][0] < cues[cid]['frames'][1] <= hi for cid in ids),
             '补黑需求组越过声明区间')
    lines = group.get('target_lines')
    _require(isinstance(lines, (list, tuple)) and lines and all(isinstance(line, str) for line in lines),
             '补黑需求须提供最终目标语正文，不接受手填缺口')
    units = count_units(lines, policy['counter'])
    _require(units > 0, '补黑需求没有有效目标语正文')
    start = group.get('start_frame', cues[ids[0]]['frames'][0])
    _integer(start, '组起声帧')
    _require(lo <= start <= hi, '组起声帧越过声明区间')
    gap = _integer(group.get('gap_after_ms', 0), '组后间隔')
    reason = group.get('duration_exception_reason')
    if reason is not None:
        _require(isinstance(reason, str) and reason.strip(), '长句例外缺少依据')
    duration_ms = Fraction(units * 60000) / Fraction(str(policy['rate']))
    _require(duration_ms <= policy['check_duration_ms'] or reason, '补黑不能绕过该语种分组时长或完整长句例外')
    _require(Fraction((cues[ids[-1]]['frames'][1] - cues[ids[0]]['frames'][0]) * 1000) / fps <= policy['check_duration_ms'] or reason,
             '补黑不能绕过原分组跨度或完整长句例外')
    _require(len(ids) <= policy.get('max_group_cues', len(ids)) and units <= policy.get('max_group_units', units),
             '补黑不能绕过已确认的分组计数上限')
    return {'source_cue_ids': ids, 'units': units, 'target_sha256': _digest(list(lines)),
            'start_frame': start, 'gap_after_ms': gap, 'duration_exception_reason': reason}


def _demand(groups, policy, fps, lo, hi, blocked):
    cursor = Fraction(lo)
    speech = Fraction(0)
    for group in groups:
        duration = Fraction(group['units'] * 60) * fps / Fraction(str(policy['rate']))
        speech += duration
        start = max(cursor, Fraction(group['start_frame']))
        # A complete group is never scheduled through a protected/native insert.
        for a, b in blocked:
            if start < b and a < start + duration:
                start = Fraction(b)
        cursor = start + duration + Fraction(group['gap_after_ms']) * fps / 1000
    return {'required_frames': _ceil(cursor - lo),
            'speech_frames': _ceil(speech),
            'available_frames': hi - lo - sum(b - a for a, b in blocked),
            'deficit_frames': max(0, _ceil(cursor - hi))}


def _entries(requests, points):
    at = {}
    for request in requests:
        if not request['deficit_frames']:
            continue
        point = points[request['safe_point_id']]
        row = at.setdefault(point['frame'], {'before_frame': point['frame'], 'frames': 0,
                                             'languages': set(), 'safe_point_ids': set()})
        row['frames'] = max(row['frames'], request['deficit_frames'])
        row['languages'].add(request['language_code'])
        row['safe_point_ids'].add(point['id'])
    result = []; prior = 0
    for point, row in sorted(at.items()):
        result.append({**row, 'languages': sorted(row['languages']), 'safe_point_ids': sorted(row['safe_point_ids']),
                       'derived_frames': [point + prior, point + prior + row['frames']]})
        prior += row['frames']
    return result


def build_plan(binding, rate, source_frames, requests, *, safe_points=(), anchors=(),
               cue_ranges=(), protected_ranges=(), insert_ranges=()):
    """Calculate per-position maximum deficits from reviewed target text.

    Request fields: binding, language_code, interval_frames, safe_point_id,
    groups=[{source_cue_ids, target_lines, start_frame?, gap_after_ms?}].
    Safe points require an explicit confirmed lecture-sentence-end evidence.
    Different languages may use different and overlapping request intervals.
    ``start_frame`` is a release time, so spare time before actual onset is not
    silently counted as usable speech time. This does not approve final timing.
    """
    _require(isinstance(binding, dict) and binding, '补黑缺少同版来源绑定')
    binding = json.loads(_json(binding))
    fps = _rate(rate); frames = _integer(source_frames, '原二号总帧', 1)
    _require(isinstance(requests, (list, tuple)), '补黑需求须为列表')
    protected = _ranges(protected_ranges, frames, '保护区')
    inserts = _ranges(insert_ranges, frames, '中插区')
    cues = _cue_ranges(cue_ranges, frames); cue_map = {r['cue_id']: r for r in cues}
    _require(isinstance(anchors, (list, tuple)), '原二号锚点须为帧列表')
    anchor_frames = sorted(_integer(f, '原二号锚点') for f in anchors)
    _require(all(f <= frames for f in anchor_frames) and len(set(anchor_frames)) == len(anchor_frames), '原二号锚点重复或越界')
    points = _safe_points(safe_points, binding, frames, cue_map, protected, inserts)
    point_map = {p['id']: p for p in points}; result = []; seen = set(); seen_cues = {}
    cue_order = {r['cue_id']: i for i, r in enumerate(cues)}
    for request in requests:
        _require(isinstance(request, dict) and request.get('binding') == binding, '补黑需求来源版本不符')
        _require(not any(k in request for k in ('frames', 'deficit_frames', 'required_frames')), '补黑缺口须由正文计算，不接受手填帧数')
        code = request.get('language_code')
        _require(isinstance(code, str) and code.strip(), '补黑需求缺少语种')
        code = code.lower().replace('_', '-').split('-')[0]
        code = {'iw': 'he', 'in': 'id'}.get(code, code)
        policy = language_policy(code, request.get('language_policy'))
        lo, hi = _pair(request.get('interval_frames'), frames, '补黑需求区间')
        _require(not any(lo < f < hi for f in anchor_frames), '补黑需求区间跨越原二号固定锚点')
        point = point_map.get(request.get('safe_point_id'))
        _require(point is not None and lo < point['frame'] <= hi, '补黑需求缺少区间内已核安全句尾')
        key = (code, lo, hi)
        _require(key not in seen, '同语种同区间补黑需求重复')
        seen.add(key)
        raw_groups = request.get('groups')
        _require(isinstance(raw_groups, (list, tuple)) and raw_groups, '补黑需求缺少已审分组')
        groups = [_group_proof(g, policy, fps, lo, hi, cue_map) for g in raw_groups]
        ids = [cid for g in groups for cid in g['source_cue_ids']]
        _require(len(set(ids)) == len(ids) and [cue_order[cid] for cid in ids] == sorted(cue_order[cid] for cid in ids),
                 '补黑需求改变了原cue顺序或重复计数')
        _require(ids == [r['cue_id'] for r in cues if lo <= r['frames'][0] and r['frames'][1] <= hi],
                 '补黑需求须完整覆盖该区间内原cue，不能遗漏邻组需求')
        _require(not (set(ids) & seen_cues.setdefault(code, set())), '同语种重复申报同一原cue的补黑需求')
        seen_cues[code].update(ids)
        _require(set(point['source_cue_ids']) <= set(ids), '安全句尾不属于该需求的原cue')
        blocked = _union([[max(lo, a), min(hi, b)] for a, b in protected + inserts if a < hi and lo < b])
        demand = _demand(groups, policy, fps, lo, hi, blocked)
        result.append({'binding': binding, 'language_code': code, 'interval_frames': [lo, hi],
                       'safe_point_id': point['id'], 'speech_policy': policy, 'groups': groups, **demand})
    result.sort(key=lambda r: (r['interval_frames'], r['language_code'], r['safe_point_id']))
    entries = _entries(result, point_map)
    value = {'schema': 1, 'policy': POLICY, 'binding': binding, 'rate': str(fps), 'source_frames': frames,
             'frames': frames + sum(e['frames'] for e in entries), 'entries': entries,
             'requests': result, 'safe_points': points, 'anchors': anchor_frames, 'cue_ranges': cues,
             'protected_ranges': protected, 'insert_ranges': inserts}
    return {**value, 'plan_sha256': _digest(value)}


plan = build_plan


def validate_plan(value, binding=None):
    """Verify a stored map, its binding, demand arithmetic and reproducible hash."""
    _require(isinstance(value, dict), '补黑计划须为对象')
    body = {k: v for k, v in value.items() if k != 'plan_sha256'}
    _require(value.get('plan_sha256') == _digest(body), '补黑计划内容校验不符')
    _require(type(value.get('schema')) is int and value['schema'] == 1 and value.get('policy') == POLICY, '补黑计划版本不符')
    _require(isinstance(value.get('binding'), dict) and value['binding'] and
             (binding is None or binding == value['binding']), '补黑计划来源版本不符')
    fps = _rate(value.get('rate')); frames = _integer(value.get('source_frames'), '原二号总帧', 1)
    cues = _cue_ranges(value.get('cue_ranges'), frames); cue_map = {r['cue_id']: r for r in cues}
    protected = _ranges(value.get('protected_ranges'), frames, '保护区')
    inserts = _ranges(value.get('insert_ranges'), frames, '中插区')
    points = _safe_points(value.get('safe_points'), value['binding'], frames, cue_map, protected, inserts)
    _require(isinstance(value.get('anchors'), list) and
             all(type(f) is int and 0 <= f <= frames for f in value['anchors']) and
             value['anchors'] == sorted(set(value['anchors'])), '原二号锚点重复或越界')
    requests = value.get('requests'); _require(isinstance(requests, list), '补黑需求证明缺失')
    point_map = {p['id']: p for p in points}; seen = set(); seen_cues = {}
    for request in requests:
        _require(isinstance(request, dict) and request.get('binding') == value['binding'], '补黑需求来源版本不符')
        code = request.get('language_code'); policy = language_policy(code, request.get('speech_policy'))
        lo, hi = _pair(request.get('interval_frames'), frames, '补黑需求区间')
        _require(not any(lo < f < hi for f in value['anchors']), '补黑需求区间跨越原二号固定锚点')
        point = point_map.get(request.get('safe_point_id'))
        _require(point is not None and lo < point['frame'] <= hi, '补黑需求安全句尾无效')
        key = (code, lo, hi); _require(key not in seen, '同语种同区间补黑需求重复'); seen.add(key)
        groups = request.get('groups'); _require(isinstance(groups, list) and groups, '补黑需求分组证明缺失')
        for group in groups:
            ids = _ids(group)
            _require(all(cid in cue_map and lo <= cue_map[cid]['frames'][0] < cue_map[cid]['frames'][1] <= hi for cid in ids),
                     '补黑需求组来源范围不符')
            _integer(group.get('units'), '目标语有效计数', 1)
            _integer(group.get('start_frame'), '组起声帧'); _integer(group.get('gap_after_ms'), '组后间隔')
            _require(lo <= group['start_frame'] <= hi, '组起声帧越过声明区间')
            _require(isinstance(group.get('target_sha256'), str) and len(group['target_sha256']) == 64 and
                     all(ch in '0123456789abcdef' for ch in group['target_sha256']),
                     '补黑需求正文校验缺失')
            duration = Fraction(group['units'] * 60000) / Fraction(str(policy['rate']))
            _require(duration <= policy['check_duration_ms'] or group.get('duration_exception_reason'), '补黑需求绕过分组时长')
            _require(Fraction((cue_map[ids[-1]]['frames'][1] - cue_map[ids[0]]['frames'][0]) * 1000) / fps <= policy['check_duration_ms'] or group.get('duration_exception_reason'),
                     '补黑需求绕过原分组跨度')
            _require(len(ids) <= policy.get('max_group_cues', len(ids)) and group['units'] <= policy.get('max_group_units', group['units']),
                     '补黑需求绕过分组计数上限')
        ids = [cid for g in groups for cid in g['source_cue_ids']]
        order = {r['cue_id']: i for i, r in enumerate(cues)}
        _require(len(set(ids)) == len(ids) and [order[cid] for cid in ids] == sorted(order[cid] for cid in ids),
                 '补黑需求改变原cue顺序或重复计数')
        _require(ids == [r['cue_id'] for r in cues if lo <= r['frames'][0] and r['frames'][1] <= hi],
                 '补黑需求未完整覆盖该区间原cue')
        _require(not (set(ids) & seen_cues.setdefault(code, set())), '同语种重复申报同一原cue的补黑需求')
        seen_cues[code].update(ids)
        _require(set(point['source_cue_ids']) <= set(ids), '安全句尾不属于该需求')
        blocked = _union([[max(lo, a), min(hi, b)] for a, b in protected + inserts if a < hi and lo < b])
        demand = _demand(groups, policy, fps, lo, hi, blocked)
        _require(all(request.get(k) == v for k, v in demand.items()), '补黑需求计算证明不符')
    expected = _entries(requests, point_map)
    _require(value.get('entries') == expected, '补黑条目不是同位置各语种需求最大值')
    _integer(value.get('frames'), '派生总帧', 1)
    _require(value.get('frames') == frames + sum(e['frames'] for e in expected), '派生总帧不符')
    pmap = _build_padding_map(value)
    with _PADDING_MAP_LOCK:
        if len(_PADDING_MAP_CACHE) >= _MAX_PADDING_MAP_CACHE:
            _PADDING_MAP_CACHE.clear()
        _PADDING_MAP_CACHE[pmap.plan_sha256] = pmap
    return value


def _mapped(value, frame, side):
    return compile_padding_map(value).map_frame(frame, side)


def map_frame(value, frame, side='after'):
    return compile_padding_map(value).map_frame(frame, side)


def map_ms(value, milliseconds, side='after'):
    return compile_padding_map(value).map_ms(milliseconds, side)


def map_ranges(value, ranges, *, split=False):
    return compile_padding_map(value).map_ranges(ranges, split=split)


def map_range(value, span):
    return map_ranges(value, [span])[0]


def remap_srt(value, raw):
    """Map existing original-axis cues without extending them into black frames.

    The caller still binds this SRT to its adopted source receipt. This operation
    preserves cue IDs and text; it does not produce target-language new grouping
    or authorise a generation/upload. An interior insertion is rejected.
    """
    return compile_padding_map(value).remap_srt(raw)


def inverse_ms(value, milliseconds):
    """Use the same signed map for local borrowing guards after black insertion."""
    return compile_padding_map(value).inverse_ms(milliseconds)
