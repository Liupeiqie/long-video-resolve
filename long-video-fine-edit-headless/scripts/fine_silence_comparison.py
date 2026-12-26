"""Build a non-ripple Resolve review axis from the applied 5.6 edit."""
from bisect import bisect_left, bisect_right
from copy import deepcopy

from fine_caption_layout import caption_text_matches
from fine_runtime import bound_file, fingerprint, load, require
from fine_silence_preferences import VALID_RESTORE_KINDS, validate_preferences
from fine_timeline import rate_of, rebind

POLICY = 'resolve-silence-comparison-v1'
GATE_POLICY = 'resolve-silence-comparison-gate-v1'
APPROVAL_POLICY = 'human-silence-review-v1'
CATEGORY = {'qa': '问答', 'lecture': '演讲', 'course': '课程'}
CLIP_COLOR = 'Orange'
RESTORE_CLIP_COLOR = 'Green'


def _merge_intervals(spans):
    out = []
    for a, b in sorted((int(x), int(y)) for x, y in spans if int(x) < int(y)):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _intersect_intervals(spans_a, spans_b):
    out = []
    i = j = 0
    while i < len(spans_a) and j < len(spans_b):
        lo = max(spans_a[i][0], spans_b[j][0])
        hi = min(spans_a[i][1], spans_b[j][1])
        if lo < hi:
            out.append([lo, hi])
        if spans_a[i][1] <= spans_b[j][1]:
            i += 1
        else:
            j += 1
    return out


def _parse_restore_cut_spec(spec):
    if isinstance(spec, int):
        return spec, 'chanting'
    if isinstance(spec, (tuple, list)) and len(spec) == 2:
        num, kind = int(spec[0]), str(spec[1]).strip().lower()
    else:
        raw = str(spec).strip()
        if ':' in raw:
            left, right = raw.split(':', 1)
            num, kind = int(left.strip()), right.strip().lower()
        else:
            num, kind = int(raw), 'chanting'
    require(kind in VALID_RESTORE_KINDS, f'不支持的原声画补回事件类型：{kind}')
    return num, kind


def _infer_restore_kind_from_markers(markers, a, b):
    for mf, m in markers.items():
        if m.get('color') != 'Green':
            continue
        dur = max(1, round(float(m.get('duration', 1))))
        if mf < b and a < mf + dur:
            txt = f"{m.get('name', '')} {m.get('note', '')}".lower()
            if 'applause' in txt or '掌声' in txt:
                return 'applause'
            if 'laughter' in txt or '笑声' in txt:
                return 'laughter'
            if 'insert' in txt or '中插' in txt:
                return 'insert'
            if 'interaction' in txt or '互动' in txt:
                return 'interaction'
    return 'chanting'


def comparison_axis_name(language, content_category=None):
    label = CATEGORY.get(content_category)
    return f'【对齐与静音刀口对照·{label}】_{language}' if label else f'【对齐与静音刀口对照】_{language}'


def _normalized_region_lines(lines, *, joiner=' '):
    cleaned = [line.strip() for line in lines if isinstance(line, str) and line.strip()]
    if not cleaned:
        return []
    if len(cleaned) <= 2:
        return cleaned
    return [cleaned[0], joiner.join(cleaned[1:])]


def pre_ripple_comparison_inputs(packet):
    """Build a pre-5.6 Resolve comparison axis from 5.5 marked snapshot and proposed cuts."""
    require(isinstance(packet, dict) and packet.get('policy') == GATE_POLICY,
            '缺少有效的 5.5 静音刀口对照包')
    marked = load(bound_file(packet['marked_snapshot']))
    require(marked['fingerprint'] == fingerprint(marked), '5.5 标记快照指纹无效')
    cuts = packet['proposed_cuts']
    require(isinstance(cuts, list)
            and all(isinstance(pair, list) and len(pair) == 2
                    and type(pair[0]) is int and type(pair[1]) is int
                    and 0 <= pair[0] < pair[1] <= marked['main_frames']
                    for pair in cuts)
            and all(x[1] <= y[0] for x, y in zip(cuts, cuts[1:])),
            '5.5 待删静音清单越界、重叠或乱序')
    model = cut_return(marked, cuts)
    language = packet['language']
    model['name'] = packet.get('axis_name') or comparison_axis_name(language, packet.get('content_category'))
    model['comparison_tracks'] = {
        'video': [f'HeyGen {language}回片', '粗剪原始视频对照', '观众', '飞标'],
        'audio': [f'HeyGen {language}配音', '粗剪原声对照'],
    }
    target_counts = marked.get('target_line_counts') or {}
    cues = []
    for row in marked['tracks']['subtitle']:
        key = str(row['cue_id'])
        source = [line for line in row['name'].splitlines() if line.strip()]
        count = target_counts.get(key)
        if type(count) is not int or not (0 < count < len(source)):
            count = max(1, len(source) - 1) if len(source) > 1 else 1
        target = _normalized_region_lines(source[:count], joiner=' ')
        chinese = _normalized_region_lines(source[count:], joiner='') if count < len(source) else target
        require(target and chinese, f'对照轴第 {key} 条字幕缺少有效文本')
        cues.append({'cue_id': key, 'start': row['start'], 'end': row['end'], 'lines': [target, chinese]})
    return rebind(model), {4: []}, cues, [list(pair) for pair in cuts]


def read_approved_cuts_from_timeline(timeline, packet, *, exclude_numbers=(), restore_cuts=(), return_details=False):
    """Read back the reviewed comparison timeline (keep, trimmed sub-cuts, and green restore marks)."""
    proposed = [list(pair) for pair in packet['proposed_cuts']]
    cut_items_by_num = {
        int(row['number']): row
        for row in (packet.get('cut_items') or [])
        if isinstance(row, dict) and 'number' in row
    }
    excluded_nums = set()
    for number in exclude_numbers:
        require(type(number) is int and 1 <= number <= len(proposed),
                f'排除刀口编号超出范围：{number}（共 {len(proposed)} 处）')
        excluded_nums.add(number)

    restore_map = {}
    for spec in restore_cuts or ():
        num, kind = _parse_restore_cut_spec(spec)
        require(1 <= num <= len(proposed), f'补回原声画刀口编号超出范围：{num}（共 {len(proposed)} 处）')
        restore_map[num] = kind

    markers = {}
    for frame, row in (timeline.GetMarkers() or {}).items():
        markers[round(float(frame))] = row or {}

    track_clips = {}
    for kind in ('video', 'audio'):
        clips = sorted(timeline.GetItemListInTrack(kind, 1) or [], key=lambda item: item.GetStart())
        track_clips[kind] = [(round(float(item.GetStart())), round(float(item.GetEnd())), item.GetClipColor()) for item in clips]

    def _build_restore_event(meta, a, b, ga, gb, kind_name, source_tag):
        if not (meta and 'ordinal' in meta and isinstance(meta.get('source_frames'), list)
                and isinstance(meta.get('rough_frames'), list)):
            return None
        off_a, off_b = ga - a, gb - a
        sa0 = int(meta['source_frames'][0]) + off_a
        sb0 = int(meta['source_frames'][0]) + off_b
        ra0 = int(meta['rough_frames'][0]) + off_a
        rb0 = int(meta['rough_frames'][0]) + off_b
        if not (0 <= sa0 < sb0 and 0 <= ra0 < rb0):
            return None
        return {
            'ordinal': int(meta['ordinal']),
            'kind': kind_name,
            'source_frames': [sa0, sb0],
            'rough_frames': [ra0, rb0],
            'slot': meta.get('slot'),
            'reason': f'达芬奇对照轴标记恢复原画原声（{source_tag}，原刀口 #{meta.get("number")} [{ga},{gb})）',
        }

    approved = []
    excluded = []
    trimmed = []
    detected_restores = []
    for number, (a, b) in enumerate(proposed, 1):
        meta = cut_items_by_num.get(number) or {'number': number}
        if number in restore_map:
            ev = _build_restore_event(meta, a, b, a, b, restore_map[number], 'explicit-restore-cut')
            if ev is not None:
                detected_restores.append(ev)
            excluded.append({'number': number, 'frames': [a, b], 'reason': f'explicit-restore-cut:{restore_map[number]}'})
            continue
        if number in excluded_nums:
            excluded.append({'number': number, 'frames': [a, b], 'reason': 'explicit-exclude-cut'})
            continue

        # Detect any Green-recolored sub-ranges inside [a, b] as shared V1+A1 restore requests
        green_v = _merge_intervals(
            (max(a, s), min(b, e)) for s, e, col in track_clips['video']
            if col == RESTORE_CLIP_COLOR and s < b and a < e
        )
        green_a = _merge_intervals(
            (max(a, s), min(b, e)) for s, e, col in track_clips['audio']
            if col == RESTORE_CLIP_COLOR and s < b and a < e
        )
        green_spans = _merge_intervals(green_v + green_a)
        for ga, gb in green_spans:
            ev = _build_restore_event(
                meta, a, b, ga, gb, _infer_restore_kind_from_markers(markers, ga, gb), 'resolve-green-clip',
            )
            if ev is not None:
                detected_restores.append(ev)

        blue_spans = _merge_intervals(
            (max(a, mf), min(b, mf + max(1, round(float(m.get('duration', 0))))))
            for mf, m in markers.items()
            if m.get('color') == 'Blue' and mf < b and a < mf + max(1, round(float(m.get('duration', 0))))
        )
        if not blue_spans:
            reason = 'human-marked-green-restore' if green_spans else 'human-removed-blue-marker'
            excluded.append({'number': number, 'frames': [a, b], 'reason': reason})
            continue

        orange_v = _merge_intervals(
            (max(a, s), min(b, e)) for s, e, col in track_clips['video']
            if col == CLIP_COLOR and s < b and a < e
        )
        orange_a = _merge_intervals(
            (max(a, s), min(b, e)) for s, e, col in track_clips['audio']
            if col == CLIP_COLOR and s < b and a < e
        )
        orange_spans = _intersect_intervals(orange_v, orange_a)
        effective = _intersect_intervals(orange_spans, blue_spans)
        if not effective:
            reason = 'human-marked-green-restore' if green_spans else 'human-cleared-orange-clip'
            excluded.append({'number': number, 'frames': [a, b], 'reason': reason})
            continue

        approved.extend(effective)
        if effective != [[a, b]]:
            trimmed.append({
                'number': number,
                'proposed_frames': [a, b],
                'approved_subcuts': effective,
                'pad_before_frames': effective[0][0] - a,
                'pad_after_frames': b - effective[-1][1],
                'slot': meta.get('slot'),
            })
    if return_details:
        return approved, excluded, {'trimmed': trimmed, 'restore_events': detected_restores}
    return approved, excluded


def validate_human_silence_approval(approval, *, handoff_id, marked_fingerprint, packet_ref, proposed_cuts,
                                    course_binding=None):
    """Strictly verify human Resolve review approval or bound course-level human preference auto-approval."""
    require(isinstance(approval, dict), '缺少人工静音刀口审核回执')
    require(approval.get('policy') == APPROVAL_POLICY,
            f'人工静音刀口审核回执版本不符（应为 {APPROVAL_POLICY}）')
    require(approval.get('handoff_id') == handoff_id, '人工静音刀口审核回执与当前交接不符')
    require(approval.get('marked_fingerprint') == marked_fingerprint,
            '人工静音刀口审核回执与当前 5.5 标记快照不符，请重新导入并审核对照轴')
    require(approval.get('comparison_packet_sha256') == packet_ref['sha256'],
            '人工静音刀口审核回执与当前 5.5 对照包不符，请重新导入并审核对照轴')
    require(approval.get('approved_by_human') is True, '人工尚未批准执行 5.6 删静音')
    require(bool(str(approval.get('reviewed_by') or '').strip()), '人工审核回执缺少审核人 reviewed_by')
    require(bool(str(approval.get('review_note') or '').strip()), '人工审核回执缺少审核说明 review_note')

    source = approval.get('source') or 'resolve-comparison-readback'
    if source == 'course-silence-preferences-auto':
        pref_ref = approval.get('preferences_ref')
        require(isinstance(pref_ref, dict) and pref_ref.get('path') and pref_ref.get('sha256'),
                '自动套用偏好回执缺少 preferences_ref 绑定')
        pref_data = load(bound_file(pref_ref))
        validate_preferences(pref_data, expected_binding=course_binding)
    else:
        comp_ref = approval.get('comparison_receipt')
        require(isinstance(comp_ref, dict) and comp_ref.get('path') and comp_ref.get('sha256'),
                '人工审核回执缺少达芬奇对照轴导入回执 comparison_receipt')
        comp = load(bound_file(comp_ref))
        require(isinstance(comp, dict)
                and comp.get('policy') == GATE_POLICY
                and comp.get('comparison_packet_sha256') == packet_ref['sha256']
                and comp.get('marked_fingerprint') == marked_fingerprint
                and comp.get('readback') == 'passed'
                and bool(comp.get('timeline_id'))
                and bool(comp.get('timeline_name')),
                '达芬奇静音刀口对照轴回执无效或已过期，请重新导入对照轴并人工审核')

    proposed_list = [list(pair) for pair in proposed_cuts]
    raw_approved = approval.get('approved_cuts')
    require(isinstance(raw_approved, list), '人工审核回执缺少 approved_cuts 列表')
    approved = []
    for pair in raw_approved:
        require(isinstance(pair, list) and len(pair) == 2
                and type(pair[0]) is int and type(pair[1]) is int and pair[0] < pair[1],
                f'approved_cuts 包含非法帧段：{pair!r}')
        require(any(pa <= pair[0] and pair[1] <= pb for pa, pb in proposed_list),
                f'approved_cuts 包含未在 5.5 计划中的帧段：{pair!r}')
        approved.append([pair[0], pair[1]])
    require(all(x[1] <= y[0] for x, y in zip(approved, approved[1:])),
            'approved_cuts 重叠或乱序')

    recorded_reasons = {}
    for row in approval.get('excluded_cuts') or []:
        if isinstance(row, dict) and isinstance(row.get('frames'), list) and len(row['frames']) == 2:
            recorded_reasons[tuple(row['frames'])] = row.get('reason') or 'excluded-by-human'
    excluded = [
        {'number': number, 'frames': pair, 'reason': recorded_reasons.get(tuple(pair), 'excluded-by-human')}
        for number, pair in enumerate(proposed_list, 1)
        if not any(ca >= pair[0] and cb <= pair[1] for ca, cb in approved)
    ]
    return approved, excluded


def checked_edit(packet, final):
    receipt = load(bound_file(packet['silence']))
    require(receipt.get('applied') is True, '缺少实际执行的 5.6 删剪回执')
    before = load(bound_file(receipt['marked_snapshot']))
    after = load(bound_file(receipt['post_edit_snapshot']))
    for axis in (before, after):
        require(axis['fingerprint'] == fingerprint(axis) and
                all(axis[k] == final[k] for k in ('project_id', 'timeline_id', 'settings', 'start')),
                '静音刀口对照和本次过程轴不同版')
    cuts = receipt['remove_frames']
    require(all(type(a) is int and type(b) is int and 0 <= a < b <= before['main_frames']
                for a, b in cuts) and all(x[1] <= y[0] for x, y in zip(cuts, cuts[1:])),
            '5.6 静音删剪清单越界、重叠或乱序')
    require(before['main_frames'] - sum(b-a for a, b in cuts) == after['main_frames'],
            '5.6 合拢时长与刀口清单不符')
    return before, cuts, after


def verify_cut_spans(model, after):
    """Removing the orange spans must recover the exact 5.6 source and axis frames."""
    for kind in ('video', 'audio'):
        kept = []
        cursor = 0
        for row in model['tracks'][kind]:
            if row['track'] == 1 and row.get('clip_color') != CLIP_COLOR:
                end = cursor + row['end'] - row['start']
                kept.append((row['path'], row['src'], cursor, end))
                cursor = end
        actual = [(r['path'], r['src'], r['start'], r['end'])
                  for r in after['tracks'][kind] if r['track'] == 1]
        require(kept == actual and cursor == after['main_frames'], f'5.6 {kind} 源帧与实际刀口不符')


def cut_return(snapshot, cuts):
    """Split only the linked return pair. Leave the original and audience tracks intact."""
    model = deepcopy(snapshot)
    edges = sorted({f for cut in cuts for f in cut})
    starts = [a for a, _ in cuts]
    for kind in ('video', 'audio'):
        rows = []
        for row in model['tracks'][kind]:
            if row['track'] != 1:
                rows.append(row)
                continue
            start, end = row['start'], row['end']
            points = [start, *edges[bisect_right(edges, start):bisect_left(edges, end)], end]
            for a, b in zip(points, points[1:]):
                part = dict(row, start=a, end=b, src=row['src'] + a - start)
                if 'source_end' in part:
                    part['source_end'] = part['src'] + b - a
                index = bisect_right(starts, a) - 1
                if index >= 0 and a < cuts[index][1]:
                    part['clip_color'] = CLIP_COLOR
                rows.append(part)
        model['tracks'][kind] = sorted(rows, key=lambda r: (r['start'], r['track']))
    # Gain changes can already have split A1 inside a single V1 shot.
    audio = iter(r for r in model['tracks']['audio'] if r['track'] == 1)
    for video in model['tracks']['video']:
        if video['track'] != 1:
            continue
        links = []
        cursor = video['start']
        while cursor < video['end']:
            part = next(audio, None)
            require(part and cursor == part['start'] < part['end'] <= video['end']
                    and video['path'] == part['path']
                    and video['src'] + cursor - video['start'] == part['src'],
                    f'对照轴 V1/A1 回片刀口或源帧不一致，帧 {cursor}')
            links.append([cursor, part['end']])
            cursor = part['end']
        video['audio_links'] = links
    require(next(audio, None) is None, '对照轴 A1 范围超出 V1')
    markers = {f: row for f, row in model['markers'].items() if row['color'] != 'Blue'}
    for number, (a, b) in enumerate(cuts, 1):
        require(str(a) not in markers, f'帧 {a} 与保留标记冲突，不能覆盖')
        duration = f'{float((b-a) / rate_of(model)):.2f}s'
        markers[str(a)] = {'color': 'Blue', 'duration': b-a, 'customData': POLICY,
                           'name': f'#{number} 待删静音 ({duration})',
                           'note': f'合拢前帧 [{a},{b}) 共{b-a}帧（{duration}），对照轴已打刀口未删除'}
    model['markers'] = markers
    return model


def original_titles(clips, entries, cuts, ripple_length, final_length, titles):
    """Undo the 5.7 replacements, then restore deleted time at each 5.6 seam."""
    changes = []
    shift = 0
    for row in sorted(entries, key=lambda r: r['frame']):
        a, b = row['frame'], row['end']
        width = row['asset_frames'][1] - row['asset_frames'][0]
        changes.append((a+shift, a+shift+width, a, b))
        shift += width - (b-a)
    require(ripple_length + shift == final_length, '现场回接时长和飞标时间线不匹配')

    def original(frame):
        if frame == 0:
            return 0
        for start, end, a, b in reversed(changes):
            if frame >= end:
                frame += b - a - (end - start)
            elif frame >= start:
                frame = start + min(frame-start, b-a)
        for a, b in cuts:
            if frame < a:
                break
            frame += b - a
        return frame

    rows = []
    for clip in clips:
        a, b = map(original, clip['frames'])
        if a < b:
            rows.append((a, b, bound_file(titles[clip['kind']])))
    return {4: rows}


def comparison_inputs(packet, final, plan, cues, assets):
    before, cuts, after = checked_edit(packet, final)
    model = cut_return(before, cuts)
    verify_cut_spans(model, after)
    category = CATEGORY[plan['content_category']]
    language = plan['binding']['language']
    model['name'] = f'【对齐与静音刀口对照·{category}】_{language}'
    model['comparison_tracks'] = {
        'video': [f'HeyGen {language}回片', '粗剪原始视频对照', '观众', '飞标'],
        'audio': [f'HeyGen {language}配音', '粗剪原声对照'],
    }
    # Keep the accepted bilingual layout but use only the pre-ripple timing.
    # Cues removed inside a human-authorized content deletion cut stay visible on the
    # pre-ripple comparison timeline using their original pre-ripple lines.
    aligned = []
    locale = plan['caption_style']['settings'].get('caption_locale')
    cues_by_id = {str(cue['cue_id']): cue for cue in cues}
    matched_ids = set()
    for row in before['tracks']['subtitle']:
        key = str(row['cue_id'])
        source = row['name'].splitlines()
        count = before['target_line_counts'][key]
        require(0 < count < len(source), f'对照轴第 {key} 条字幕双语行数无效')
        cue = cues_by_id.get(key)
        if cue is not None:
            target, chinese = cue['lines']
            require(caption_text_matches(source, count, target + chinese, len(target), locale),
                    f'对照轴第 {key} 条字幕与 5.2 文案不符')
            aligned.append(dict(cue, start=row['start'], end=row['end']))
            matched_ids.add(key)
        else:
            in_deleted_cut = any(a <= row['start'] and row['end'] <= b for a, b in cuts)
            require(in_deleted_cut, f'对照轴第 {key} 条字幕缺失且不在删剪区间内')
            aligned.append({
                'cue_id': row['cue_id'],
                'start': row['start'],
                'end': row['end'],
                'lines': [source[:count], source[count:]],
            })
    require(len(matched_ids) == len(cues), '对照轴存在未匹配的最终字幕条目')
    restoration = load(bound_file(packet['restoration']))
    entries = [] if restoration.get('applied_before_silence') else restoration['entries']
    overlays = original_titles(plan['clips'], entries, cuts, after['main_frames'],
                               final['main_frames'], assets['titles'])
    return rebind(model), overlays, aligned, cuts
