"""Validate an explicitly reviewed timing proposal; never infer consent or edit Resolve."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
from subtitles import parse, serialize, sha, require, integer, publish, json_bytes, stamp


def apply(data, plan, confirmation):
    doc = parse(data)
    require(plan.get('source_sha256') == sha(data), '借时输入已变化')
    identity = sha(json_bytes(plan))
    require(confirmation.get('plan_sha256') == identity, '确认未绑定当前完整计划')
    groups = plan.get('groups')
    require(isinstance(groups, list) and groups, '缺少借时组')
    ids = [g.get('id') for g in groups]
    require(all(isinstance(i, str) and i for i in ids) and len(set(ids)) == len(ids), '借时组编号无效')
    require(confirmation.get('approved_group_ids') == ids, '确认范围与计划不一致；只保留已确认组再生成计划')
    require(isinstance(confirmation.get('user_feedback'), str) and confirmation['user_feedback'].strip(), '缺少实际用户反馈记录')
    limit = integer(plan.get('end_limit_ms'), '视频结束上限', 1)
    max_duration = integer(plan.get('max_duration_ms', 120000), '单段上限', 1)
    anchors = plan.get('anchors_ms')
    require(isinstance(anchors, dict), '须明确锚点映射，可为空但不能省略')
    lookup = {c.id: c for c in doc.cues}
    require(set(anchors) <= set(lookup), '未知锚点字幕')
    for cid, value in anchors.items():
        integer(value, '锚点毫秒')
        require(lookup[cid].start == value, '基准锚点不符')
    changed = {}
    for group in groups:
        require(isinstance(group.get('reason'), str) and group['reason'].strip(), '缺少借时依据')
        allowed = group.get('approved_range_ms')
        require(isinstance(allowed, list) and len(allowed) == 2, '缺少人工审核借时范围')
        left, right = [integer(v, '借时范围') for v in allowed]
        require(left < right <= limit, '借时范围无效')
        rows = group.get('cues')
        require(isinstance(rows, list) and rows, '缺少借时字幕')
        for row in rows:
            cid = row.get('id')
            require(cid in lookup and cid not in changed, '未知或重复字幕')
            cue = lookup[cid]
            require(row.get('before_ms') == [cue.start, cue.end], '旧时间不符')
            times = row.get('after_ms')
            require(isinstance(times, list) and len(times) == 2, '缺少新时间')
            start, end = [integer(v, '新时间') for v in times]
            require(left <= start < end <= right and end-start <= max_duration, '新时间越过已审范围或时长上限')
            require(cid not in anchors or start == anchors[cid], '不得移动固定锚点')
            changed[cid] = replace(cue, start=start, end=end)
    result = serialize([changed.get(c.id, c) for c in doc.cues])
    checked = parse(result)
    require(checked.cues[-1].end <= limit, '越过视频结束')
    require([(c.id,c.lines) for c in checked.cues] == [(c.id,c.lines) for c in doc.cues], '正文或顺序变化')
    return result, {'source_sha256':sha(data),'plan_sha256':identity,'output_sha256':sha(result),
                    'approved_group_ids':ids,'resolve_verified':False}


if __name__ == '__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for arg in ['input','plan','confirmation','output','report']: p.add_argument('--'+arg,required=True)
    a=p.parse_args()
    result,audit=apply(Path(a.input).read_bytes(),json.loads(Path(a.plan).read_text(encoding='utf-8-sig')),json.loads(Path(a.confirmation).read_text(encoding='utf-8-sig')))
    require(Path(a.output).resolve()!=Path(a.report).resolve(),'报告与字幕输出相同')
    publish({a.output:result,a.report:json_bytes(audit)},[a.input,a.plan,a.confirmation])


def planned_rate_windows(rows, gap_after, movable, hard_points, end_limit, is_safe, *, auto=False):
    """Fit only overflowing groups by safe earlier starts, without moving neighbours.

    A required seam adds spacing; it is not permission to try ordinary overflow
    repair. Numeric feasibility never replaces the caller's audiovisual guard.
    """
    from merge_policy import expected_duration
    starts = [r['start_ms'] for r in rows]
    widths = [expected_duration(r['units'], r['rate']) for r in rows]
    original = starts[:]
    warnings = []
    used = []

    def warning(i, code, reason, **extra):
        end = extra.pop('end_ms', original[i]+widths[i])
        warnings.append({'group':str(i+1), 'source_cue_ids':rows[i]['cue_ids'],
                         'timecode':stamp(original[i]), 'start_ms':original[i],
                         'end_timecode':stamp(end), 'end_ms':end, 'code':code, 'reason':reason, **extra})

    for i in reversed(range(len(rows))):
        designated = i in gap_after
        if designated and i == len(rows)-1:
            warning(i, 'invalid_gap_seam', '末组没有下一组，不能指定组间距。')
            continue
        next_start = starts[i+1] if i+1<len(rows) else end_limit
        spacing = gap_after.get(i,0)
        hard_ceiling = min([end_limit, *[p for p in hard_points if p>original[i]]])
        limit = min(next_start-spacing, hard_ceiling)
        if starts[i]+widths[i] <= limit:
            continue
        prior = starts[i-1]+widths[i-1]+gap_after.get(i-1,0) if i else 0
        latest = limit-widths[i]
        if latest < prior:
            warning(i, 'borrow_insufficient',
                    '在不移动相邻字幕块的范围内，可借时窗不足；由 Agent 继续核对该局部的完整句分组和安全时窗。',
                    required_gap_ms=spacing, required_duration_ms=widths[i],
                    available_duration_ms=max(0,limit-prior), earliest_start_ms=prior,
                    latest_start_ms=latest, failure_kind='insufficient_window')
            continue
        proposal = movable.get(str(i+1))
        if not proposal and auto and 0 <= latest < original[i]:
            # Use the latest safe start needed to meet the requested spacing; moving farther cannot remove any unsafe span.
            proposal={'start_ms':latest, 'available_picture_ms':[latest,original[i]],
                      'evidence':'按该语种时码仅向前借所需的最少时长，核对同版原声、粗剪角色、实际二号原片画面及锚点。'}
        if not proposal:
            warning(i, 'borrow_missing', '当前字幕块超窗，缺少经核准的安全前移提案；由 Agent 补该局部的同一说话人发声画面证据。',
                    next_start_ms=next_start, required_gap_ms=spacing,
                    failure_kind='missing_proposal_evidence')
            continue
        start=proposal.get('start_ms') if isinstance(proposal,dict) else None
        avail=proposal.get('available_picture_ms') if isinstance(proposal,dict) else None
        if (type(start) is not int or not 0<=start<starts[i] or
                not isinstance(avail,list) or len(avail)!=2 or
                any(type(x) is not int for x in avail) or
                not (0<=avail[0]<=start<original[i]<=avail[1]<=end_limit) or
                not isinstance(proposal.get('evidence'),str) or not proposal['evidence'].strip()):
            warning(i,'borrow_invalid','借时只能将组首向前移动，须注明证据和有效画面窗口。')
            continue
        if start < prior or start+widths[i] > limit:
            warning(i,'borrow_insufficient','提案可借时间不足，或会挤到前一组、下一组或固定边界。',
                    required_gap_ms=spacing, failure_kind='insufficient_window')
            continue
        crossed=[p for p in hard_points if start < p <= original[i]]
        if crossed:
            warning(i,'borrow_unsafe','前移会移动固定锚点组首或跨越硬边界，保留原帧位。',
                    required_gap_ms=spacing, failure_kind='fixed_boundary',
                    blocked_by_points_ms=sorted(crossed))
            continue
        failure=is_safe(i,start,original[i],proposal)
        if failure:
            warning(i,'borrow_unsafe',failure,required_gap_ms=spacing)
            continue
        starts[i]=start
        used.append({'group':str(i+1), 'from_ms':original[i], 'to_ms':start,'evidence':proposal['evidence']})
    # Recheck after moving any neighbour; ordinary cuts aren't promoted to mandatory gaps.
    warned={x['group'] for x in warnings}
    for i in range(len(rows)-1):
        delta=starts[i+1]-(starts[i]+widths[i])
        if delta < gap_after.get(i,0) and str(i+1) not in warned:
            warning(i,'gap_still_tight','实际试排后仍不足指定间距或出现重叠，由 Agent 继续处理该局部。',
                    actual_gap_ms=delta,required_gap_ms=gap_after.get(i,0))
    return starts, list(reversed(used)), sorted(warnings,key=lambda x:x['start_ms'])


def resolve_no_black_escalation(
    rows, starts, gap_after, hard_points, protected_regions, end_limit, fps,
    *, moderate_max_ratio=1.25, window_guard=None, lock_starts=False
):
    """Zero-black, zero-video-slowdown 3-tier timing resolver inside legal hard bounds.

    Tier 1 (gap_compressed): squeeze non-protected inter-subtitle gaps inside each
        hard-bounded same-speaker block at 1.00x base rate.
    Tier 2 (moderate_rate_up): raise effective_characters_per_minute uniformly on
        the tight block up to ``moderate_max_ratio`` (default 1.25x).
    Tier 3 (forced_fit_for_fine_edit): raise effective_characters_per_minute as
        needed (> moderate_max_ratio) to fit the original window without black
        padding or text edits, flagging the entry for post-HeyGen fine-edit review.
    """
    from fractions import Fraction
    import math
    from merge_policy import expected_duration, production_duration, frame_fitted_end

    fps_frac = Fraction(fps)
    hard_sorted = sorted(set(hard_points))
    hard_set = set(hard_sorted)
    regions = sorted((int(a), int(b)) for a, b in protected_regions)
    new_starts = list(starts)
    effective_rates = [None] * len(rows)
    rate_tiers = [None] * len(rows)
    adjustments = []

    # Partition into contiguous hard-bounded same-speaker blocks.
    # When lock_starts=True (following Chinese master blocks), every block keeps its exact start_ms.
    blocks = []
    if lock_starts:
        blocks = [(i, i) for i in range(len(rows))]
    else:
        block_start = 0
        for i in range(1, len(rows)):
            prev_s = rows[i - 1]['start_ms']
            curr_s = rows[i]['start_ms']
            split = (
                curr_s in hard_set
                or rows[i]['role'] != rows[i - 1]['role']
                or any(prev_s < p <= curr_s for p in hard_sorted)
                or any(prev_s < a and b <= curr_s for a, b in regions)
            )
            if split:
                blocks.append((block_start, i - 1))
                block_start = i
        if rows:
            blocks.append((block_start, len(rows) - 1))

    def _window_ok(idx, s_ms, e_ms):
        if any(s_ms < b and a < e_ms for a, b in regions):
            return False
        if window_guard is not None and not window_guard(idx, s_ms, e_ms):
            return False
        return True

    def _check_group(idx, s_ms, ceil_ms, rate_val, base_rate):
        units = rows[idx]['units']
        if units <= 0:
            return None
        req_end = s_ms + expected_duration(units, rate_val)
        if req_end > ceil_ms:
            return None
        prod_end = s_ms + production_duration(units, rate_val)
        fit_end = frame_fitted_end(s_ms, prod_end, units, {'rate': rate_val}, fps_frac)
        if fit_end <= s_ms or fit_end > ceil_ms:
            return None
        f0 = round(Fraction(s_ms) * fps_frac / 1000)
        f1 = round(Fraction(fit_end) * fps_frac / 1000)
        if f1 <= f0:
            return None
        actual_rate = Fraction(units * 60) * fps_frac / (f1 - f0)
        if actual_rate < Fraction(str(base_rate)):
            return None
        if not _window_ok(idx, s_ms, fit_end):
            return None
        return fit_end

    def _block_passes_as_is(a, b, hi):
        for i in range(a, b + 1):
            nxt = new_starts[i + 1] if i < b else hi
            ceil_i = nxt - gap_after.get(i, 0) if i < b else hi
            if _check_group(i, new_starts[i], ceil_i, rows[i]['rate'], rows[i]['rate']) is None:
                return False
        return True

    def _pack_block(a, b, lo, hi, rate_val):
        base_rate = rows[a]['rate']
        widths = [expected_duration(rows[i]['units'], rate_val) for i in range(a, b + 1)]
        seams_sum = sum(gap_after.get(i, 0) for i in range(a, b))
        if sum(widths) + seams_sum > hi - lo:
            return None
        latest = [0] * (b - a + 1)
        latest[-1] = hi - widths[-1]
        for k in range(b - a - 1, -1, -1):
            latest[k] = latest[k + 1] - gap_after.get(a + k, 0) - widths[k]
        if latest[0] < lo:
            return None
        packed = [0] * (b - a + 1)
        a_fixed = lock_starts or rows[a]['start_ms'] in hard_set
        packed[0] = lo if a_fixed else min(max(new_starts[a], lo), latest[0])
        for k in range(1, b - a + 1):
            earliest_k = packed[k - 1] + widths[k - 1] + gap_after.get(a + k - 1, 0)
            packed[k] = min(max(new_starts[a + k], earliest_k), latest[k])
        ends = []
        for k in range(b - a + 1):
            idx = a + k
            nxt = packed[k + 1] - gap_after.get(idx, 0) if k < b - a else hi
            fit_end = _check_group(idx, packed[k], nxt, rate_val, base_rate)
            if fit_end is None:
                return None
            ends.append(fit_end)
        return packed, ends

    for a, b in blocks:
        lo = new_starts[a]
        hard_hi = min([
            end_limit,
            *[p for p in hard_sorted if p > rows[b]['start_ms']],
            *[x for x, _ in regions if x > rows[b]['start_ms']],
        ])
        hi = min(hard_hi, new_starts[b + 1] - gap_after.get(b, 0)) if b + 1 < len(rows) else hard_hi
        if _block_passes_as_is(a, b, hi):
            continue
        base_rate = rows[a]['rate']
        # Tier 1: pure inter-subtitle gap compression at 1.00x base rate.
        tier1 = _pack_block(a, b, lo, hi, base_rate)
        if tier1 is not None:
            packed, ends = tier1
            for k, idx in enumerate(range(a, b + 1)):
                if packed[k] != new_starts[idx]:
                    rate_tiers[idx] = 'gap_compressed'
                    adjustments.append({
                        'group': str(idx + 1),
                        'source_cue_ids': list(rows[idx]['cue_ids']),
                        'block_ms': [lo, hi],
                        'from_start_ms': new_starts[idx],
                        'start_ms': packed[k],
                        'end_ms': ends[k],
                        'timecode': stamp(packed[k]),
                        'end_timecode': stamp(ends[k]),
                        'units': rows[idx]['units'],
                        'base_rate': base_rate,
                        'applied_rate': base_rate,
                        'speedup_ratio': 1.0,
                        'tier': 'gap_compressed',
                        'needs_fine_edit_review': False,
                        'resolve_clip_color': None,
                        'resolve_marker_color': None,
                    })
                new_starts[idx] = packed[k]
            continue

        # Tier 2 / Tier 3: minimum integer effective rate for this block (> base_rate).
        seams_sum = sum(gap_after.get(i, 0) for i in range(a, b))
        avail_ms = hi - lo - seams_sum
        if avail_ms <= 0:
            raise ValueError(f'硬边界区间 [{stamp(lo)}, {stamp(hi)}] 可用时长不足，无法排入字幕')
        total_units = sum(rows[i]['units'] for i in range(a, b + 1))
        r_lo = max(int(math.ceil(base_rate)) + 1, int(math.ceil(total_units * 60000 / avail_ms)))
        r_hi = r_lo
        packed_sol = _pack_block(a, b, lo, hi, r_hi)
        while packed_sol is None and r_hi < max(int(base_rate) * 50, 50000):
            r_lo = r_hi + 1
            r_hi = r_hi * 2
            packed_sol = _pack_block(a, b, lo, hi, r_hi)
        if packed_sol is None:
            raise ValueError(f'硬边界区间 [{stamp(lo)}, {stamp(hi)}] 即使提速也无法在帧网格内排入全部字幕')
        # Binary search exact minimum integer rate in [r_lo, r_hi].
        best_r, best_sol = r_hi, packed_sol
        left, right = max(int(math.ceil(base_rate)) + 1, int(math.ceil(total_units * 60000 / avail_ms))), r_hi
        while left <= right:
            mid = (left + right) // 2
            sol = _pack_block(a, b, lo, hi, mid)
            if sol is not None:
                best_r, best_sol = mid, sol
                right = mid - 1
            else:
                left = mid + 1
        packed, ends = best_sol
        ratio = round(float(Fraction(best_r, 1) / Fraction(str(base_rate))), 4)
        tier = 'moderate_rate_up' if ratio <= moderate_max_ratio + 1e-9 else 'forced_fit_for_fine_edit'
        needs_review = tier == 'forced_fit_for_fine_edit'
        clip_color = 'Chocolate' if needs_review else 'Apricot'
        for k, idx in enumerate(range(a, b + 1)):
            new_starts[idx] = packed[k]
            effective_rates[idx] = best_r
            rate_tiers[idx] = tier
            adjustments.append({
                'group': str(idx + 1),
                'source_cue_ids': list(rows[idx]['cue_ids']),
                'block_ms': [lo, hi],
                'from_start_ms': starts[idx],
                'start_ms': packed[k],
                'end_ms': ends[k],
                'timecode': stamp(packed[k]),
                'end_timecode': stamp(ends[k]),
                'units': rows[idx]['units'],
                'base_rate': base_rate,
                'applied_rate': best_r,
                'speedup_ratio': ratio,
                'tier': tier,
                'needs_fine_edit_review': needs_review,
                'resolve_clip_color': clip_color,
                'resolve_marker_color': None,
            })

    return new_starts, effective_rates, rate_tiers, adjustments


def coalesce_reviewed_groups(
    groups, targets, layout, policy, speakers, hard_points, protected_regions,
    seams=None, mandatory_ids=(), acoustic=None, window_guard=None
):
    """Merge adjacent complete-sentence groups inside the same hard-bounded interval up to check_duration_ms.

    Never crosses fixed anchors, speaker changes, protected non-dub regions,
    explicit required gap seams, or mandatory single-sentence cues, and respects
    both source span and target-language expected_duration <= check_duration_ms.
    """
    from merge_policy import expected_duration
    from subtitles import count_units, partition

    if len(groups) <= 1:
        return list(groups)
    seams = seams or {}
    mandatory = set(mandatory_ids or ())
    hard_sorted = sorted(set(hard_points))
    hard_set = set(hard_sorted)
    regions = sorted((int(a), int(b)) for a, b in protected_regions)
    onset_by_cue = (acoustic or {}).get('onset_by_cue', {})
    tail_clamps = (acoustic or {}).get('tail_clamps', {})
    limit_ms = policy['check_duration_ms']
    max_cues = policy.get('max_group_cues')
    max_units = policy.get('max_group_units')

    units_by_cue = {
        cid: count_units(partition(cue, layout)[0], policy['counter'])
        for cid, cue in targets.items()
    }

    def _span(cue_ids):
        s = onset_by_cue.get(cue_ids[0], targets[cue_ids[0]].start)
        e = tail_clamps.get(cue_ids[-1], targets[cue_ids[-1]].end)
        return s, e

    merged = []
    for g in groups:
        ids = list(g['cue_ids'])
        role = speakers[ids[0]]
        if not merged:
            merged.append(dict(g, cue_ids=ids))
            continue
        prev = merged[-1]
        p_ids = prev['cue_ids']
        p_role = speakers[p_ids[0]]
        ps, pe = _span(p_ids)
        gs, ge = _span(ids)

        can_merge = True
        if role != p_role:
            can_merge = False
        elif p_ids[-1] in seams:
            can_merge = False
        elif (set(p_ids) & mandatory) or (set(ids) & mandatory):
            can_merge = False
        elif gs in hard_set or any(ps < p <= gs for p in hard_sorted):
            can_merge = False
        elif any(max(ps, a) < min(ge, b) for a, b in regions):
            can_merge = False
        elif prev.get('duration_exception_reason') or g.get('duration_exception_reason'):
            can_merge = False
        elif prev.get('voice_track') != g.get('voice_track') or prev.get('lip_sync_subject') != g.get('lip_sync_subject'):
            can_merge = False
        else:
            cand_ids = p_ids + ids
            cand_units = sum(units_by_cue[c] for c in cand_ids)
            cand_span = ge - ps
            cand_need = expected_duration(cand_units, policy['rate'])
            if cand_span > limit_ms or cand_need > limit_ms:
                can_merge = False
            elif max_cues is not None and len(cand_ids) > max_cues:
                can_merge = False
            elif max_units is not None and cand_units > max_units:
                can_merge = False
            elif window_guard is not None and not window_guard(p_role, ps, ge, prev):
                can_merge = False
        if can_merge:
            prev['cue_ids'] = p_ids + ids
        else:
            merged.append(dict(g, cue_ids=ids))
    return merged


def build_chinese_master_groups(
    cues,
    speakers_by_cue,
    hard_points_ms,
    protected_regions_ms,
    *,
    sentence_end_ids=None,
    max_duration_ms=120000,
    anchors_ms=None,
):
    """Build balanced Chinese master paragraph blocks (<= max_duration_ms) inside legal hard bounds.

    Every target language then follows these exact cue groups and locked start timestamps so all
    subtitle tracks align on identical block counts and start frames without crossing speaker
    switches, laughter/applause, or Tibetan recitation / mantra protected spans.
    """
    if not cues:
        return []
    hard_sorted = sorted(set(int(x) for x in (hard_points_ms or ())))
    hard_set = set(hard_sorted)
    regions = sorted((int(a), int(b)) for a, b in (protected_regions_ms or ()))
    anc = anchors_ms or {}
    valid_ends = set(str(x) for x in sentence_end_ids) if sentence_end_ids else {str(c.id) for c in cues}

    def _c_start(c):
        return int(anc.get(str(c.id), c.start))

    # 1. Split cues into contiguous hard-bounded same-speaker runs
    runs = []
    cur = [cues[0]]
    for c in cues[1:]:
        prev = cur[-1]
        ps, pe = _c_start(prev), int(prev.end)
        cs = _c_start(c)
        role_prev = speakers_by_cue.get(str(prev.id), 'lecturer')
        role_curr = speakers_by_cue.get(str(c.id), 'lecturer')
        split = (
            role_curr != role_prev
            or cs in hard_set
            or any(ps + 250 < p <= cs + 250 for p in hard_sorted)
            or any(pe <= a and b <= cs for a, b in regions)
            or any(max(ps, a) < min(int(c.end), b) for a, b in regions)
        )
        if split:
            runs.append(cur)
            cur = [c]
        else:
            cur.append(c)
    runs.append(cur)

    # 2. Within each run, DP-partition into minimum k blocks <= max_duration_ms with balanced durations
    master = []
    for run in runs:
        n = len(run)
        total_span = int(run[-1].end) - _c_start(run[0])
        if total_span <= max_duration_ms:
            master.append(run)
            continue
        k_est = max(2, int((total_span + max_duration_ms - 1) // max_duration_ms))
        target_dur = total_span / k_est
        # dp[i] = (num_blocks, cost, prev_idx) for prefix run[:i]
        INF = (10**9, float('inf'), -1)
        dp = [INF] * (n + 1)
        dp[0] = (0, 0.0, -1)
        for i in range(1, n + 1):
            # Allow ending at i if run[i-1] is a sentence end OR last cue of run
            if i < n and str(run[i - 1].id) not in valid_ends:
                continue
            end_ms = int(run[i - 1].end)
            for j in range(i - 1, -1, -1):
                if dp[j][0] >= 10**9:
                    continue
                span = end_ms - _c_start(run[j])
                if span > max_duration_ms and j < i - 1:
                    break
                cost = dp[j][1] + (span - target_dur) ** 2
                cand = (dp[j][0] + 1, cost, j)
                if cand[:2] < dp[i][:2]:
                    dp[i] = cand
        if dp[n][0] >= 10**9:
            # Fallback greedy split if sentence_end_ids were too sparse
            blk = [run[0]]
            for c in run[1:]:
                if int(c.end) - _c_start(blk[0]) > max_duration_ms:
                    master.append(blk)
                    blk = [c]
                else:
                    blk.append(c)
            master.append(blk)
        else:
            segs = []
            idx = n
            while idx > 0:
                prev_idx = dp[idx][2]
                segs.append(run[prev_idx:idx])
                idx = prev_idx
            master.extend(reversed(segs))

    out = []
    explicit_end_filter = bool(sentence_end_ids)
    for blk in master:
        s_ms = _c_start(blk[0])
        e_ms = int(blk[-1].end)
        span_ms = e_ms - s_ms
        issues = []
        if span_ms > max_duration_ms:
            issues.append(f'block_exceeds_max_duration:{span_ms}>{max_duration_ms}')
        if len(blk) >= 2 and any(s_ms + 250 < p <= _c_start(blk[-1]) for p in hard_sorted):
            issues.append('block_crosses_hard_boundary')
        if any(s_ms < rb and ra < e_ms for ra, rb in regions):
            issues.append('block_crosses_protected_region')
        if explicit_end_filter and str(blk[-1].id) not in valid_ends:
            issues.append('block_ends_mid_sentence')
        reviewed_ok = len(issues) == 0
        row = {
            'cue_ids': [str(c.id) for c in blk],
            'start_ms': s_ms,
            'end_ms': e_ms,
            'sentence_reviewed': reviewed_ok,
            'evidence': (
                '按中文主块完整句尾均衡合并（<=120s，严守核心锚点与不配音保护区），供全体目标语种对齐跟随。'
                if reviewed_ok
                else f'中文主块存在待复核边界（{";".join(issues)}），禁止自动盲签 sentence_reviewed=True。'
            ),
        }
        if issues:
            row['review_issues'] = issues
        out.append(row)
    return out
