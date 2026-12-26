"""Course-scoped cross-language silence & restore preference persistence and application."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from fine_runtime import bound_file, load, obs, record, require

PREFERENCES_POLICY = 'course-silence-preferences-v1'
VALID_RESTORE_KINDS = frozenset(('chanting', 'insert', 'applause', 'laughter', 'interaction'))


def default_preferences_path(handoff_path):
    """Return the shared course-level silence-preferences.json path next to per-language fine-edit dirs."""
    path = Path(handoff_path).resolve()
    # Layout: <course>/临时/<content>/fine-edit/<language>/handoff.json
    # Shared: <course>/临时/<content>/fine-edit/silence-preferences.json
    return path.parent.parent / 'silence-preferences.json'


def course_preference_binding(handoff):
    """Language-independent course/bottom-plate binding shared across all languages of a course."""
    binding = handoff.get('binding') or {}
    shared = handoff.get('shared_plan') or {}
    return {
        'project': binding.get('project'),
        'content': binding.get('content'),
        'project_id': binding.get('project_id'),
        'timeline_id': binding.get('timeline_id'),
        'fingerprint': binding.get('fingerprint'),
        'shared_plan_sha256': shared.get('sha256'),
    }


def _v1_rough_frame_mapper(snapshot, handoff, source_reference):
    """Build a helper mapping timeline frames on snapshot V1 back to (ordinal, seg_src_frame, rough_frame)."""
    orig_segs = (source_reference.get('original') or {}).get('segments') or {}
    path_to_ordinal = {}
    for seg in handoff.get('segments') or ():
        vpath = (seg.get('video') or {}).get('path')
        if vpath:
            path_to_ordinal[str(Path(vpath).resolve()).casefold()] = int(seg['ordinal'])
    for ord_key, oseg in orig_segs.items():
        opath = oseg.get('path') or (oseg.get('media') or {}).get('path')
        if opath:
            path_to_ordinal[str(Path(opath).resolve()).casefold()] = int(ord_key)
    v1_clips = sorted(
        (c for c in (snapshot.get('tracks') or {}).get('video') or () if c.get('track') == 1),
        key=lambda c: c['start'],
    )

    def map_range(a, b):
        # Find the dominant V1 clip covering [a, b)
        best = None
        for clip in v1_clips:
            lo, hi = max(a, clip['start']), min(b, clip['end'])
            if lo >= hi:
                continue
            ov = hi - lo
            if best is None or ov > best[0]:
                best = (ov, clip)
        if best is None:
            return None
        _, clip = best
        cpath = clip.get('path')
        ordinal = path_to_ordinal.get(str(Path(cpath).resolve()).casefold()) if cpath else None
        if ordinal is None or clip.get('src') is None:
            return None
        oseg = orig_segs.get(str(ordinal)) or {}
        rough_base = (oseg.get('rough_frames') or [0, 0])[0]
        src_a = int(clip['src'] + a - clip['start'])
        src_b = int(clip['src'] + b - clip['start'])
        return {
            'ordinal': ordinal,
            'source_frames': [src_a, src_b],
            'rough_frames': [rough_base + src_a, rough_base + src_b],
        }

    return map_range


def annotate_cut_slots(cuts, *, rough_groups=(), restored_spans=(), snapshot=None, handoff=None, source_reference=None):
    """Attach language-independent anchor slots and bottom-plate coordinates to each proposed cut."""
    anchors = []
    for row in rough_groups or ():
        frames = row.get('frames')
        cid = row.get('cue_id')
        if isinstance(frames, list) and len(frames) == 2 and cid:
            anchors.append((int(frames[0]), int(frames[1]), str(cid), 'rough_cue'))
    for row in restored_spans or ():
        frames = row.get('frames')
        eid = row.get('event_id')
        if isinstance(frames, list) and len(frames) == 2 and eid:
            anchors.append((int(frames[0]), int(frames[1]), str(eid), str(row.get('kind') or 'restored')))
    anchors.sort(key=lambda r: (r[0], r[1]))

    mapper = _v1_rough_frame_mapper(snapshot, handoff, source_reference) if (snapshot and handoff and source_reference) else None
    slot_counts = {}
    annotated = []
    for idx, pair in enumerate(cuts, 1):
        a, b = int(pair[0]), int(pair[1])
        before = '__START__'
        after = '__END__'
        for sa, sb, ident, _ in anchors:
            if sb <= a:
                before = ident
            if sa >= b and after == '__END__':
                after = ident
        base_slot = f'{before} -> {after}'
        occ = slot_counts.get(base_slot, 0)
        slot_counts[base_slot] = occ + 1
        slot_key = base_slot if occ == 0 else f'{base_slot}#{occ}'
        entry = {
            'number': idx,
            'frames': [a, b],
            'slot': slot_key,
            'base_slot': base_slot,
            'slot_ordinal': occ,
            'before_anchor': before,
            'after_anchor': after,
        }
        if mapper is not None:
            mapped_info = mapper(a, b)
            if mapped_info is not None:
                entry.update(mapped_info)
        annotated.append(entry)
    return annotated


def validate_preferences(data, *, expected_binding=None):
    """Validate course silence-preferences.json structure and binding."""
    require(isinstance(data, dict) and data.get('policy') == PREFERENCES_POLICY,
            f'静音偏好文件版本不符（应为 {PREFERENCES_POLICY}）')
    binding = data.get('course_binding')
    require(isinstance(binding, dict) and binding.get('shared_plan_sha256') and binding.get('project_id'),
            '静音偏好文件缺少课程底板绑定信息')
    if expected_binding is not None:
        require(binding.get('project_id') == expected_binding.get('project_id')
                and binding.get('shared_plan_sha256') == expected_binding.get('shared_plan_sha256'),
                '静音偏好文件属于其他课程或不同版本粗剪底板，不能跨课复用')
    require(data.get('approved_by_human') is True, '静音偏好文件未经人工审阅签发')
    require(isinstance(data.get('slot_rules'), dict), '静音偏好文件缺少 slot_rules 字典')
    require(isinstance(data.get('shared_restore_events'), list), '静音偏好文件缺少 shared_restore_events 列表')
    deletions = data.get('shared_content_deletions', [])
    require(isinstance(deletions, list), '静音偏好文件 shared_content_deletions 须为列表')
    for row in deletions:
        require(isinstance(row, dict) and row.get('approved_by_human') is True
                and isinstance(row.get('deleted_rough_groups'), list) and row['deleted_rough_groups']
                and all(isinstance(g, str) and g.strip() for g in row['deleted_rough_groups']),
                f'人工内容删除规则无效：{row!r}')
    if data.get('shared_timeline_review_edits') is not None:
        from fine_timeline_review_prefs import validate_timeline_review_edits
        validate_timeline_review_edits(data['shared_timeline_review_edits'])
    return data


def deleted_rough_group_ids(preferences):
    """Return the set of human-authorized deleted rough-cut cue_ids (e.g. {'s3-c22', ...})."""
    out = set()
    for row in (preferences or {}).get('shared_content_deletions') or ():
        if isinstance(row, dict) and row.get('approved_by_human') is True:
            for gid in row.get('deleted_rough_groups') or ():
                out.add(str(gid))
    return out


def resolve_content_deletion_spans(preferences, all_rough_groups):
    """Map human-authorized shared_content_deletions onto current timeline frames for any language.

    For each deletion entry, spans from the earliest deleted group's start to the latest deleted group's end.
    The surrounding inter-group silence (after before_anchor+6f and before after_anchor-60ms) is then
    naturally merged with this span by silence_plan() into one single clean cut.
    """
    by_id = {str(g['cue_id']): g['frames'] for g in all_rough_groups if isinstance(g, dict) and g.get('cue_id')}
    spans = []
    for row in (preferences or {}).get('shared_content_deletions') or ():
        if not (isinstance(row, dict) and row.get('approved_by_human') is True):
            continue
        gids = [str(g) for g in (row.get('deleted_rough_groups') or ()) if str(g) in by_id]
        if not gids:
            continue
        a = min(int(by_id[g][0]) for g in gids)
        b = max(int(by_id[g][1]) for g in gids)
        after_id = row.get('after_anchor')
        if after_id and str(after_id) in by_id:
            b = max(b, int(by_id[str(after_id)][0]) - 3)
        if a < b:
            spans.append({
                'deletion_id': row.get('deletion_id') or f'human-delete-{gids[0]}-{gids[-1]}',
                'frames': [a, b],
                'deleted_rough_groups': gids,
                'reason': row.get('reason') or '人工审阅确认删除该内容段落',
            })
    return spans


def load_course_preferences(handoff, handoff_path, *, explicit_path=None):
    """Locate and validate course silence preferences if explicit or auto-discovered."""
    if explicit_path is not None:
        path = Path(explicit_path)
        require(path.is_file(), f'指定的静音偏好文件不存在：{path}')
    else:
        path = default_preferences_path(handoff_path)
        if not path.is_file():
            return None, None
    data = load(path)
    expected = course_preference_binding(handoff)
    if explicit_path is None:
        # Auto-discovered file must match current course & bottom plate AND be human-confirmed;
        # ignore stale, unrelated, or unconfirmed drafts and fall back to standard rules.
        b = data.get('course_binding') or {}
        if (data.get('policy') != PREFERENCES_POLICY
                or data.get('approved_by_human') is not True
                or b.get('project_id') != expected.get('project_id')
                or b.get('shared_plan_sha256') != expected.get('shared_plan_sha256')):
            return None, None
    validate_preferences(data, expected_binding=expected)
    return path, data


def build_preferences_from_approval(packet, approval, *, existing=None, restore_events=()):
    """Extract slot-based keep/trim rules and shared restore events from a human-approved comparison review."""
    course_binding = packet.get('course_binding')
    require(isinstance(course_binding, dict) and course_binding.get('shared_plan_sha256'),
            '对照包缺少 course_binding，无法沉淀跨语种偏好')
    cut_items = packet.get('cut_items') or []
    by_frames = {tuple(row['frames']): row for row in cut_items if isinstance(row.get('frames'), list) and len(row['frames']) == 2}
    proposed_list = [list(pair) for pair in packet.get('proposed_cuts') or []]
    approved_cuts = [list(pair) for pair in approval.get('approved_cuts') or []]

    slot_rules = deepcopy((existing or {}).get('slot_rules') or {})
    now = datetime.now(timezone.utc).isoformat()
    lang = packet.get('language') or ''
    lang_code = packet.get('language_code') or ''

    # Group approved sub-cuts by which original proposed cut they belong to
    for number, (a, b) in enumerate(proposed_list, 1):
        meta = by_frames.get((a, b)) or {}
        slot = meta.get('slot')
        if not slot:
            continue
        subs = [pair for pair in approved_cuts if pair[0] >= a and pair[1] <= b]
        if not subs:
            slot_rules[slot] = {
                'action': 'keep',
                'approved_by_human': True,
                'base_slot': meta.get('base_slot') or slot,
                'before_anchor': meta.get('before_anchor'),
                'after_anchor': meta.get('after_anchor'),
                'source_language': lang,
                'source_language_code': lang_code,
                'source_cut_number': number,
                'source_proposed_frames': [a, b],
                'reason': next(
                    (r.get('reason') for r in (approval.get('excluded_cuts') or [])
                     if r.get('frames') == [a, b]),
                    'human-excluded',
                ),
                'recorded_at': now,
            }
        elif len(subs) == 1 and subs[0] == [a, b]:
            # Unchanged full cut: if a previous rule existed for this slot, update to explicit delete
            if slot in slot_rules:
                slot_rules[slot] = {
                    'action': 'delete',
                    'approved_by_human': True,
                    'base_slot': meta.get('base_slot') or slot,
                    'before_anchor': meta.get('before_anchor'),
                    'after_anchor': meta.get('after_anchor'),
                    'source_language': lang,
                    'source_language_code': lang_code,
                    'source_cut_number': number,
                    'recorded_at': now,
                }
        else:
            # Trimmed or split cut: preserve relative padding margins from both sides
            pad_before = max(0, subs[0][0] - a)
            pad_after = max(0, b - subs[-1][1])
            slot_rules[slot] = {
                'action': 'trim',
                'approved_by_human': True,
                'base_slot': meta.get('base_slot') or slot,
                'before_anchor': meta.get('before_anchor'),
                'after_anchor': meta.get('after_anchor'),
                'pad_before_frames': pad_before,
                'pad_after_frames': pad_after,
                'source_language': lang,
                'source_language_code': lang_code,
                'source_cut_number': number,
                'source_proposed_frames': [a, b],
                'source_approved_subcuts': subs,
                'recorded_at': now,
            }

    # Merge shared original V1+A1 restore events (deduplicated by ordinal + source_frames)
    merged_restores = list((existing or {}).get('shared_restore_events') or [])
    seen_keys = {
        (int(r['ordinal']), tuple(r['source_frames']))
        for r in merged_restores
        if isinstance(r, dict) and 'ordinal' in r and isinstance(r.get('source_frames'), list)
    }
    for ev in restore_events or ():
        kind = str(ev.get('kind') or 'chanting').strip().lower()
        require(kind in VALID_RESTORE_KINDS, f'不支持的共享恢复事件类型：{kind}')
        ordinal = int(ev['ordinal'])
        sf = [int(ev['source_frames'][0]), int(ev['source_frames'][1])]
        rf = [int(ev['rough_frames'][0]), int(ev['rough_frames'][1])]
        require(0 <= sf[0] < sf[1] and 0 <= rf[0] < rf[1], f'共享恢复事件帧范围无效：{ev}')
        key = (ordinal, tuple(sf))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        merged_restores.append({
            'event_id': ev.get('event_id') or f'human-restore-{kind}-s{ordinal}-{sf[0]}-{sf[1]}',
            'ordinal': ordinal,
            'kind': kind,
            'source_frames': sf,
            'rough_frames': rf,
            'restore_components': ['video', 'audio'],
            'slot': ev.get('slot'),
            'approved_by_human': True,
            'reason': str(ev.get('reason') or f'人工审阅 {lang} 对照轴确认须保留原画原声').strip(),
            'source_language': lang,
            'recorded_at': now,
        })

    history = list((existing or {}).get('history') or [])
    history.append({
        'language': lang,
        'language_code': lang_code,
        'handoff_id': packet.get('handoff_id'),
        'reviewed_by': approval.get('reviewed_by'),
        'review_note': approval.get('review_note'),
        'proposed_cut_count': len(proposed_list),
        'approved_cut_count': len(approved_cuts),
        'excluded_cut_count': len(approval.get('excluded_cuts') or []),
        'recorded_at': now,
    })

    return {
        'policy': PREFERENCES_POLICY,
        'course_binding': course_binding,
        'approved_by_human': True,
        'source_language': lang,
        'source_language_code': lang_code,
        'reviewed_by': approval.get('reviewed_by') or 'human-editor',
        'review_note': approval.get('review_note') or '',
        'updated_at': now,
        'slot_rules': slot_rules,
        'shared_restore_events': merged_restores,
        'shared_content_deletions': deepcopy((existing or {}).get('shared_content_deletions') or []),
        **({'shared_timeline_review_edits': deepcopy(existing['shared_timeline_review_edits'])}
           if isinstance(existing, dict) and existing.get('shared_timeline_review_edits') is not None else {}),
        'history': history,
    }


def apply_preferences_to_cuts(annotated_cuts, preferences):
    """Apply human-confirmed course preferences (keep/trim/shared_restore) to another language's annotated cuts.

    Unconfirmed preferences or unconfirmed individual items are ignored and handled by standard rules.
    Returns (resulting_cuts, excluded_rows, applied_actions).
    """
    if not isinstance(preferences, dict) or preferences.get('approved_by_human') is not True:
        return [[int(item['frames'][0]), int(item['frames'][1])] for item in annotated_cuts], [], []
    slot_rules = preferences.get('slot_rules') or {}
    restore_events = [
        ev for ev in (preferences.get('shared_restore_events') or ())
        if isinstance(ev, dict) and ev.get('approved_by_human', True) is True
    ]
    resulting = []
    excluded = []
    applied_actions = []

    for item in annotated_cuts:
        a, b = int(item['frames'][0]), int(item['frames'][1])
        slot = item.get('slot')
        base_slot = item.get('base_slot')
        number = item.get('number')

        # 1. Check if this cut overlaps any shared original V1+A1 restore event (by rough_frames)
        rf = item.get('rough_frames')
        matched_restore = None
        if isinstance(rf, list) and len(rf) == 2:
            for ev in restore_events:
                erf = ev.get('rough_frames')
                if isinstance(erf, list) and len(erf) == 2 and rf[0] < erf[1] and erf[0] < rf[1]:
                    matched_restore = ev
                    break
        if matched_restore is not None:
            reason = f"preference-shared-restore:{matched_restore['event_id']}"
            excluded.append({'number': number, 'frames': [a, b], 'slot': slot, 'reason': reason})
            applied_actions.append({'number': number, 'slot': slot, 'action': 'keep_for_restore',
                                    'original_frames': [a, b], 'event_id': matched_restore['event_id']})
            continue

        # 2. Match slot rule (exact slot first, then base_slot fallback); skip unconfirmed rules
        rule = slot_rules.get(slot) or slot_rules.get(base_slot)
        if not rule or rule.get('approved_by_human', True) is not True or rule.get('action') == 'delete':
            resulting.append([a, b])
            continue

        action = rule.get('action')
        if action == 'keep':
            reason = f"preference-keep:{rule.get('source_language', '')}:{slot}"
            excluded.append({'number': number, 'frames': [a, b], 'slot': slot, 'reason': reason})
            applied_actions.append({'number': number, 'slot': slot, 'action': 'keep', 'original_frames': [a, b]})
        elif action == 'trim':
            pad_before = max(0, int(rule.get('pad_before_frames') or 0))
            pad_after = max(0, int(rule.get('pad_after_frames') or 0))
            na, nb = a + pad_before, b - pad_after
            if na >= nb:
                reason = f"preference-trim-collapsed:{rule.get('source_language', '')}:{slot}"
                excluded.append({'number': number, 'frames': [a, b], 'slot': slot, 'reason': reason})
                applied_actions.append({'number': number, 'slot': slot, 'action': 'keep_after_trim',
                                        'original_frames': [a, b], 'pad_before_frames': pad_before,
                                        'pad_after_frames': pad_after})
            else:
                resulting.append([na, nb])
                applied_actions.append({'number': number, 'slot': slot, 'action': 'trim',
                                        'original_frames': [a, b], 'adjusted_frames': [na, nb],
                                        'pad_before_frames': pad_before, 'pad_after_frames': pad_after})
        else:
            resulting.append([a, b])

    return resulting, excluded, applied_actions


def save_preferences(path, preferences):
    """Atomically write course silence-preferences.json and return its file record."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    obs.atomic(target, preferences)
    return record(target)
