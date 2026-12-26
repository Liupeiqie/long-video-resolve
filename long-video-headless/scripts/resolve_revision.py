#!/usr/bin/env python3
# coding: utf-8
"""Read-only Resolve snapshot, scoped preflight and independent revision acceptance.

Frames are absolute on the captured baseline timeline, with exclusive ends.
Evidence files are references to actual reviews, never identity or listening proof
inferred by this program. No timeline edits, saves, imports or render jobs occur.
"""
from __future__ import annotations
import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from resolve_safety import track_indices, sdk_markers, protected_marker_ids, marker_intent, check_marker_delete
FINE_AUDIO_STATE_API = 1


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for part in iter(lambda: stream.read(1048576), b''):
            h.update(part)
    return h.hexdigest()


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def fingerprint(snapshot):
    return digest({k: v for k, v in snapshot.items()
                   if k not in ('captured_at', 'fingerprint', 'backup', 'provenance')})


def source_identity(path):
    p = Path(path).resolve(strict=True)
    before = p.stat()
    h = hashlib.sha256()
    with p.open('rb') as stream:
        h.update(stream.read(1048576))
        stream.seek(max(0, before.st_size-1048576))
        h.update(stream.read(1048576))
    after = p.stat()
    require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
            'media_changed_during_identity_read')
    return {'path': str(p), 'size': before.st_size, 'mtime_ns': before.st_mtime_ns,
            'sample_sha256': h.hexdigest(), 'hash_scope': 'first_and_last_1MiB_not_full_file'}


def collect(project=None, timeline=None, *, audio_state=False):
    from resolve_course import sdk, all_items
    project = project or sdk().GetProjectManager().GetCurrentProject()
    require(project, 'no_current_project')
    timeline = timeline or project.GetCurrentTimeline()
    require(timeline, 'no_current_timeline')
    data = {'schema': 2, 'provenance': 'resolve-sdk-live',
            'captured_at': datetime.now(timezone.utc).isoformat(),
            'project_id': project.GetUniqueId(), 'project_name': project.GetName(),
            'timeline_id': timeline.GetUniqueId(), 'name': timeline.GetName(),
            'start': round(timeline.GetStartFrame()), 'end': round(timeline.GetEndFrame()),
            'settings': {k: timeline.GetSetting(k) for k in
                         ('timelineFrameRate', 'timelineResolutionWidth', 'timelineResolutionHeight')},
            'markers': {str(round(float(f))): row for f, row in sdk_markers(timeline).items()},
            'track_meta': {}, 'tracks': {}, 'sources': {}}
    for kind in ('video', 'audio', 'subtitle'):
        data['track_meta'][kind] = [{'index': n, 'name': timeline.GetTrackName(kind, n),
                                    'subtype': timeline.GetTrackSubType(kind, n) if kind == 'audio' else None}
                                   for n in track_indices(timeline, kind)]
        rows = []
        for n, item in all_items(timeline, kind):
            media = item.GetMediaPoolItem()
            path = media.GetClipProperty('File Path') if media and kind != 'subtitle' else None
            if path:
                path = str(Path(path).resolve(strict=True))
                if path not in data['sources']:
                    data['sources'][path] = source_identity(path)
            row = {'track': n, 'start': round(item.GetStart()), 'end': round(item.GetEnd()),
                   'src': round(item.GetLeftOffset()) if kind != 'subtitle' else None,
                   'path': path, 'name': item.GetName()}
            if kind == 'audio':
                row['channel_mapping'] = json.loads(item.GetSourceAudioChannelMapping())
            if kind == 'video':
                row['audio_links'] = sorted([[round(x.GetStart()), round(x.GetEnd())]
                                            for x in item.GetLinkedItems() or []
                                            if x.GetTrackTypeAndIndex()[0] == 'audio'])
            rows.append(row)
        data['tracks'][kind] = sorted(rows, key=lambda r: (r['start'], r['track'], r['end']))
    if audio_state:
        state={'capture_status':'partial-pending-native-certification','tracks':[],'clips':[],
               'fade_state':'pending-native-adapter','speed_state':'pending-native-adapter'}
        for n in track_indices(timeline,'audio'):
            try: enabled=timeline.GetIsTrackEnabled('audio',n)
            except (AttributeError,TypeError,RuntimeError): enabled=None
            state['tracks'].append({'index':n,'enabled':enabled if type(enabled) is bool else None})
        for n,item in all_items(timeline,'audio'):
            try: enabled=item.GetClipEnabled()
            except (AttributeError,TypeError,RuntimeError): enabled=None
            try: properties=item.GetProperty()
            except (AttributeError,TypeError,RuntimeError): properties=None
            state['clips'].append({'track':n,'start':round(item.GetStart()),'end':round(item.GetEnd()),
                                   'enabled':enabled if type(enabled) is bool else None,
                                   'properties':properties if isinstance(properties,dict) else None})
        data['audio_state']=state
    data['fingerprint'] = fingerprint(data)
    return data


def read_live(project_id, timeline_id, *, backend=None):
    if backend == 'resolve':
        from resolve_course import sdk
        p = sdk().GetProjectManager().GetCurrentProject()
        require(p and p.GetUniqueId() == project_id, 'live_project_id_changed')
        matches = [p.GetTimelineByIndex(i) for i in range(1, p.GetTimelineCount()+1)
                   if p.GetTimelineByIndex(i).GetUniqueId() == timeline_id]
        require(len(matches) == 1, 'live_timeline_missing_or_ambiguous')
        return collect(p, matches[0])
    from headless_timeline import read_live as read_file
    return read_file(project_id, timeline_id)


def assert_latest(baseline, plan, live):
    require(baseline.get('fingerprint') == fingerprint(baseline), 'snapshot_fingerprint_invalid')
    require(plan.get('baseline_fingerprint') == baseline['fingerprint'], 'plan_baseline_changed')
    require(plan.get('project_id') == baseline['project_id'] == live['project_id']
            and plan.get('baseline_timeline_id') == baseline['timeline_id'] == live['timeline_id'],
            'project_or_timeline_id_mismatch')
    require(baseline.get('provenance') == live.get('provenance') and live.get('provenance') in ('resolve-sdk-live','headless-otio-readback'),
            'not_an_sdk_snapshot')
    require(fingerprint(live) == baseline['fingerprint'], 'live_changed_refresh_snapshot_and_plan')


def ranges(value, low, high, name):
    require(isinstance(value, list), name+'_missing')
    require(all(isinstance(r, list) and len(r) == 2 and all(type(x) is int for x in r)
                and low <= r[0] < r[1] <= high for r in value), name+'_invalid')
    result = []
    for a, b in sorted(value):
        if result and a <= result[-1][1]:
            result[-1][1] = max(b, result[-1][1])
        else:
            result.append([a, b])
    return result


def hit(a, b, c, d):
    return a < d and c < b


def covered(a, b, spans):
    return any(x <= a and b <= y for x, y in spans)


def mapped(frame, deleted):
    return frame - sum(max(0, min(frame, b)-a) for a, b in deleted)


def remaining(a, b, deleted):
    result = [(a, b)]
    for x, y in deleted:
        result = [(l, h) for c, d in result for l, h in ((c, min(d, x)), (max(c, y), d)) if l < h]
    return result


def media_signature(rows):
    return sorted((r['start'], r['end'], r['src'], r['track'], r['path']) for r in rows)


def expected_media(rows, deleted):
    out = []
    for row in rows:
        for a, b in remaining(row['start'], row['end'], deleted):
            out.append({**copy.deepcopy(row), 'start': mapped(a, deleted), 'end': mapped(b, deleted),
                        'src': row['src']+a-row['start']})
    return sorted(out, key=lambda r: (r['start'], r['track'], r['end']))


def joined(rows, ids, joiners):
    require(isinstance(joiners, list) and len(joiners) == max(0, len(ids)-1)
            and all(isinstance(j, str) and (not j or j.isspace()) for j in joiners), 'explicit_whitespace_joiners_required')
    return ''.join(rows[i]['name']+(joiners[n] if n < len(joiners) else '') for n, i in enumerate(ids))


def caption_check(before, after, plan, deleted):
    old, new = before['tracks']['subtitle'], after['tracks']['subtitle']
    from course_plan import caption_frame_map, captions_outside_no_dub, verified_source_fade
    from speech_junctions import no_dub_gaps
    fades = [[r['start'],r['end']] for r in plan.get('turns', []) if verified_source_fade(r, plan)]
    gaps = no_dub_gaps(plan.get('turns', []),plan,deleted)
    if fades or gaps:
        expected = caption_frame_map([(c['start'],c['end']) for c in old], deleted, fades, after['end'])
        expected = captions_outside_no_dub(expected,gaps)
        kept = {i for i, _, _ in expected}
        require(set(range(len(old)))-kept <= set(plan.get('allowed_caption_indices', [])),
                'subtitle_removal_not_fully_authorized')
        require([(a,b,old[i]['track'],old[i]['name']) for i,a,b in expected] ==
                [(c['start'],c['end'],c['track'],c['name']) for c in new], 'source_fade_caption_mapping_wrong')
        return
    groups = plan.get('caption_groups')
    if groups is None:
        require(len(old) == len(new), 'subtitle_count_changed_without_source_mapping')
        for n, (a, b) in enumerate(zip(old, new)):
            require(a['name'] == b['name'], f'subtitle_text_or_whitespace_changed:{n}')
            require((b['start'], b['end'], b['track']) ==
                    (mapped(a['start'], deleted), mapped(a['end'], deleted), a['track']),
                    f'subtitle_frame_or_track_mismatch:{n}')
            require(b['end'] > b['start'], 'empty_subtitle_after_delete')
        return
    require([i for g in groups for i in g['source_indices']] == list(range(len(old))), 'caption_source_coverage')
    require([i for g in groups for i in g['output_indices']] == list(range(len(new))), 'caption_output_coverage')
    authorized = plan.get('allowed_caption_indices', [])
    for group in groups:
        ids, outs = group['source_indices'], group['output_indices']
        if not outs:
            require(all(i in authorized and covered(old[i]['start'], old[i]['end'], deleted) for i in ids),
                    'subtitle_removal_not_fully_authorized')
            continue
        order = group.get('restore_order', outs)
        require(sorted(order) == outs and (order == outs or group.get('reorder_evidence_ref')), 'caption_reorder_unproven')
        require(joined(old, ids, group.get('source_joiners', [])) ==
                joined(new, order, group.get('output_joiners', [])), 'caption_original_text_not_restored')
        segments = group.get('segments', [])
        expected_source = [piece for j in ids for piece in remaining(old[j]['start'], old[j]['end'], deleted)]
        actual_source = [r for seg in segments for r in
                         (seg['baseline_ranges'] if 'baseline_ranges' in seg else [seg['baseline_range']])]
        require(sum(b-a for a,b in actual_source) == sum(b-a for a,b in expected_source), 'caption_range_duplicate_or_missing')
        require(sorted(map(tuple, actual_source)) == sorted(map(tuple, expected_source)) or
                (all(i in authorized for i in ids) and
                 ranges(actual_source, before['start'], before['end'], 'caption_source_segments') ==
                 ranges([list(x) for x in expected_source], before['start'], before['end'], 'caption_expected_segments')),
                'caption_source_range_coverage_or_duplicate')
        require(len(segments) == len(outs), 'caption_segment_mapping_missing')
        for i, seg in zip(outs, segments):
            parts = seg['baseline_ranges'] if 'baseline_ranges' in seg else [seg['baseline_range']]
            require(parts and all(any(old[j]['start'] <= a < b <= old[j]['end'] for j in ids) for a, b in parts),
                    'caption_segment_outside_source')
            times = [(mapped(a, deleted), mapped(b, deleted)) for a, b in parts]
            require(all(a[1] == b[0] for a, b in zip(times, times[1:])) and
                    (new[i]['start'], new[i]['end']) == (times[0][0], times[-1][1]), 'caption_split_frame_mismatch')
        if len(ids) != 1 or len(outs) != 1:
            require(set(ids) <= set(authorized), 'caption_split_outside_scope')


def marker_check(before, after, plan, deleted):
    old, actual = before['markers'], after['markers']
    preserve = protected_marker_ids(old, plan)
    for f in preserve:
        require(f in old, 'unknown_protected_marker')
        m = old[f];start = int(f);end = start+m['duration']
        require(not any(hit(start, end, a, b) for a, b in deleted), 'protected_marker_deleted_without_resolved_exception')
        require(actual.get(str(mapped(start, deleted))) == m, 'protected_marker_text_color_or_mapping_changed:'+f)
    for f, m in old.items():
        intersects = any(hit(int(f), int(f)+m['duration'], a, b) for a,b in deleted)
        changed = actual.get(str(mapped(int(f), deleted))) != m
        if intersects:
            check_marker_delete(f, m, plan)
        elif m.get('color') == 'Cream' and f not in preserve and changed and marker_intent(plan, f) is None:
            require(False, 'cream_marker_intent_unresolved:'+f)
    archive = set(map(str, plan.get('archive_feedback_marker_ids', [])))
    require(archive <= set(map(str, plan.get('feedback_marker_ids', []))), 'unregistered_feedback_archive')
    editable = set(map(str, plan.get('allowed_marker_ids', [])))
    for f, m in old.items():
        if f not in archive and f not in editable and f not in preserve:
            require(not any(hit(int(f), int(f)+m['duration'], a, b) for a, b in deleted), 'unauthorized_marker_deleted:'+f)
            require(actual.get(str(mapped(int(f), deleted))) == m, 'out_of_scope_marker_changed:'+f)
    events = set()
    for a in plan.get('anchors', []):
        require(a.get('event_id') and a['event_id'] not in events, 'duplicate_anchor_event')
        events.add(a['event_id'])
        require(a.get('purpose') in ('user_requested', 'speaker_boundary', 'interaction_resume', 'display', 'specific_gesture',
                                     'no_subtitle_interaction','no_dub_gap','insert_boundary','dialogue_mode_boundary')
                and a.get('evidence_ref') and a.get('purpose') != 'ordinary_shot', 'anchor_has_no_sync_purpose')
        origin = a['baseline_frame'];frame = mapped(origin, deleted)
        require(not any(x <= origin < y for x, y in deleted), 'fixed_event_inside_deletion')
        require(a['frame'] == frame and before['start'] <= origin < before['end'], 'anchor_mapping_wrong')
        require(actual.get(str(frame)) == a['marker'], 'anchor_actual_properties_mismatch')
    for event in plan.get('fixed_events', []):
        f = event['baseline_frame']
        require(not any(a <= f < b for a, b in deleted), 'fixed_start_deleted')
        require(event['final_frame'] == mapped(f, deleted), 'fixed_start_mapping_wrong')
    feedback = plan.get('feedback', [])
    if 'feedback_marker_ids' in plan:
        ids = list(map(str, plan['feedback_marker_ids']))
        require(len(ids) == len(set(ids)) and set(ids) <= set(old), 'feedback_source_invalid')
        require([str(f['marker_frame']) for f in feedback] == ids, 'feedback_not_exhaustive')
        require(all(f.get('status') in ('resolved', 'accepted') and f.get('evidence_ref') for f in feedback), 'feedback_not_closed')


def evidence_ref(ref, plan, kind=None):
    entry = plan.get('evidence_files', {}).get(ref, {})
    try:
        return (entry.get('baseline_fingerprint') == plan['baseline_fingerprint'] and
                entry.get('sha256') == file_sha(entry['path']) and (not kind or entry.get('kind') == kind))
    except (KeyError, OSError):
        return False


def reviewed_caption_display_overlap(cue, cue_index, turns, plan, deleted):
    """Allow a one-speaker caption whose display outlasts its speech."""
    ref = plan.get('caption_display_overlap_reviews', {}).get(str(cue_index))
    if ref is None:
        return False
    from speech_junctions import artifact
    review = artifact(plan, ref, 'subtitle_audio_alignment')
    start, end = cue['start'], cue['end']
    role = review.get('text_speaker')
    cue_turns = [t for t in turns if hit(start, end, t['start'], t['end'])]
    later = [[max(start, t['start']), min(end, t['end'])] for t in cue_turns if t['actual_speakers'] != [role]]
    scope = review.get('reviewed_range', [])
    require(review.get('confirmed') is True and review.get('subtitle_audio_matched') is True
            and review.get('display_only_overlap') is True and review.get('evidence_ref')
            and review.get('caption_text') == cue['name'] and review.get('cue_range') == [start, end]
            and len(scope) == 2 and scope[0] <= start < end <= scope[1]
            and any(t['actual_speakers'] == [role] for t in cue_turns)
            and len(later) == 1 and later[0] == review.get('overlap_range') and later[0][1] == end
            and later[0][0] > max(t['start'] for t in cue_turns if t['actual_speakers'] == [role])
            and not any(hit(start, end, a, b) for a, b in deleted), 'caption_display_overlap_not_verified')
    return True


def content_check(before, after, plan, deleted):
    from speech_junctions import verified_exchange
    from course_plan import (nonsemantic_trim, packaged_intro, verified_caption_padding,
                             verified_caption_head_overhang, verified_caption_overhang,
                             verified_insert_extraction, verified_source_fade)
    from short_shots import allowed_trim, validate_trims
    from interpretation_review import verified_gap_cleanup
    turns = plan.get('turns', [])
    require(turns and turns[0]['start'] == before['start'] and turns[-1]['end'] == before['end']
            and all(type(r['start']) is int and type(r['end']) is int and r['start'] < r['end'] for r in turns)
            and all(a['end'] == b['start'] for a, b in zip(turns, turns[1:])), 'full_timeline_evidence_coverage_missing')
    validate_trims(before,plan)
    decisions = []
    exchanges, inserts = [], []
    caption_rows = before['tracks']['subtitle']
    if any(r.get('caption_overhang_ref') or r.get('caption_head_overhang_ref') for r in turns):
        cue_ids = plan.get('source_cue_ids', [])
        require(len(cue_ids)==len(caption_rows) and len(set(cue_ids))==len(cue_ids),
                'covered_interpretation_cue_identity_missing')
        caption_rows = [{**r,'id':cid} for r,cid in zip(caption_rows,cue_ids)]
    for r in turns:
        require(all(k in r for k in ('actual_speakers', 'picture_subjects', 'voice_tracks', 'lip_sync_subjects')),
                'four_role_dimensions_not_separated')
        require(r.get('action') in ('keep', 'delete', 'review'), 'invalid_turn_action')
        require(all(type(r.get(k)) is bool for k in ('protected','overlap','conflict','interaction')), 'uncertainty_flags_must_be_explicit')
        require('unknown' not in r['actual_speakers'] or r['action']=='review', 'unknown_role_must_review')
        require(r.get('role_confirmed') is True or r['action'] == 'review', 'unconfirmed_role_must_review')
        require(all(isinstance(r[k], list) and r[k] for k in ('actual_speakers', 'picture_subjects', 'voice_tracks', 'lip_sync_subjects')), 'missing_role_dimensions')
        exchange = verified_exchange(r, plan)
        if exchange:
            exchanges.append((r['start'], r['end']))
        protected = (r.get('protected') or r.get('conflict') or ((r.get('overlap') or r.get('interaction')) and not exchange)
                     or r.get('purpose') in ('interaction', 'laughter', 'applause', 'meaningful_action')
                     or r.get('action') == 'review')
        intersects = any(hit(r['start'], r['end'], a, b) for a, b in deleted)
        require(not (intersects and protected), 'deletion_intersects_protected_or_review_turn')
        if r['action'] == 'delete':
            interpretation = (r['actual_speakers'] == ['interpreter'] and r.get('purpose') == 'repeat_interpretation'
                              and r.get('role_confirmed') is True and not protected)
            tail = (r.get('purpose') == 'post_lecture_tail' and r['actual_speakers'] in (['lecturer'],['none'])
                    and r.get('role_confirmed') is True and not protected)
            trim = (r.get('purpose') in ('empty_intro', 'fade')
                    and r.get('user_authorized_trim') and r.get('role_confirmed')
                    and set(r['actual_speakers']) <= {'none', 'lecturer'} and not protected) or nonsemantic_trim(r)
            padding=verified_caption_padding(r,plan,before['tracks']['subtitle'],before['settings']['timelineFrameRate'])
            automatic_short = allowed_trim(r,plan,[(c['start'],c['end']) for c in caption_rows])
            gap_cleanup = verified_gap_cleanup(r,plan,[(c['start'],c['end']) for c in caption_rows])
            fade = verified_source_fade(r,plan)
            if r.get('caption_overhang_ref'):
                verified_caption_overhang(r,plan,caption_rows)
            if r.get('caption_head_overhang_ref'):
                verified_caption_head_overhang(r,plan,caption_rows,before['settings']['timelineFrameRate'])
            insert = verified_insert_extraction(r, plan, [(c['start'],c['end']) for c in before['tracks']['subtitle']])
            if insert:
                inserts.append(insert)
            if packaged_intro(r):
                from edit_finish import intro_boundary
                intro_boundary(r,plan)
            require(interpretation or trim or tail or packaged_intro(r) or padding or exchange or fade or insert or automatic_short or gap_cleanup,
                    'not_independent_repeat_interpretation_or_authorized_nonspeech_trim')
            keys = ('subtitle', 'audio', 'picture', 'role_match', 'semantic') if interpretation else ('audio', 'picture', 'semantic')
            require(automatic_short or all(evidence_ref(r.get('evidence', {}).get(k), plan) for k in keys),
                    'delete_evidence_missing_or_stale')
            decisions.append([r['start'], r['end']])
        elif intersects:
            require(False, 'deletion_of_kept_or_actual_speech_turn')
    require(ranges(decisions, before['start'], before['end'], 'decision_deletes') == deleted, 'decision_delete_union_mismatch')
    require(inserts == plan.get('insert_extractions', []), 'insert_extraction_missing_from_restore_plan')
    # Unresolved, unchanged audio stays on the work timeline. Its possible roles
    # cannot authorize a subtitle split or count as a final content pass.
    audible_turns = [t for t in turns if t['action'] == 'keep' and t['actual_speakers'] != ['none']]
    for cue_index, cue in enumerate(before['tracks']['subtitle']):
        if covered(cue['start'], cue['end'], deleted):
            require(not any(hit(cue['start'], cue['end'], a, b) for a, b in exchanges),
                    'coordination_cannot_remove_whole_caption')
            continue
        roles = {role for t in audible_turns if hit(cue['start'], cue['end'], t['start'], t['end']) for role in t['actual_speakers']}
        if len(roles) > 1:
            if reviewed_caption_display_overlap(cue, cue_index, audible_turns, plan, deleted):
                continue
            group = next((g for g in plan.get('caption_groups', []) if cue_index in g['source_indices']), None)
            require(group and len(group['output_indices']) > 1 and group.get('turn_mapping_reviewed')
                    and group.get('turn_evidence_ref') and group.get('segments'), 'same_cue_multiple_speakers_requires_real_turn_split')
            for seg in group['segments']:
                parts = seg['baseline_ranges'] if 'baseline_ranges' in seg else [seg['baseline_range']]
                segment_roles = {role for t in audible_turns if any(hit(a,b,t['start'],t['end']) for a,b in parts)
                                 for role in t['actual_speakers']}
                require(len(segment_roles) == 1 and seg.get('actual_speaker') in segment_roles
                        and seg.get('voice_track') and seg.get('lip_sync_subject'), 'split_segment_crosses_actual_speaker')
    for anchor in plan.get('anchors', []):
        require(evidence_ref(anchor.get('evidence_ref'), plan), 'anchor_evidence_missing_or_stale')
    require(not any(r['action'] == 'review' or r.get('conflict') for r in turns), 'unresolved_review_turns')


def listening_check(after, plan, deleted):
    ref = plan.get('listening_log_ref')
    require(evidence_ref(ref, plan, 'human_listening_log'), 'actual_listening_log_missing_ASR_is_not_listening')
    log = load(plan['evidence_files'][ref]['path'])
    require(log.get('snapshot_fingerprint') == fingerprint(after) and log.get('method') == 'human_listening'
            and log.get('reviewer') and log.get('observed_at') and log.get('evidence_ref'), 'listening_log_not_current_or_not_human_review')
    require(log.get('covered_output_frames') == [after['start'], after['end']]
            and log.get('retained_speech_verified') is True and log.get('residual_interpretation') == [], 'whole_remaining_speech_not_listened')
    expected = sorted({mapped(a, deleted) for a, _ in deleted if after['start'] < mapped(a, deleted) < after['end']})
    rows = log.get('joins', [])
    require([r.get('frame') for r in rows] == expected and all(r.get('speech_intact') and r.get('picture_pass')
            and r.get('av_subtitles_in_sync') and r.get('evidence_ref') for r in rows), 'joins_not_actually_reviewed')


def validate(before, after, plan, live_before=None, live_after=None, historical=False):
    errors = {'binding': [], 'structure': [], 'content_evidence': [], 'speech_boundary': [], 'actual_listening': []}
    def test(stage, operation):
        try:
            operation()
        except (ValueError, KeyError, TypeError, IndexError, OSError) as exc:
            errors[stage].append(str(exc))
    test('binding', lambda: assert_latest(before, plan, live_before or before))
    if live_after is not None:
        test('binding', lambda: require(fingerprint(live_after) == fingerprint(after), 'candidate_live_changed'))
    deleted = []
    def structure():
        nonlocal deleted
        require(plan.get('coordinate_system') == 'baseline_timeline_frames', 'coordinate_system_not_explicit')
        deleted = ranges(plan.get('deleted_ranges'), before['start'], before['end'], 'deleted_ranges')
        scope = ranges(plan.get('authorized_ranges'), before['start'], before['end'], 'authorized_ranges')
        require(all(covered(a, b, scope) for a, b in deleted), 'deletion_outside_authorized_scope')
        protected = ranges(plan.get('protected_ranges'), before['start'], before['end'], 'protected_ranges')
        require(not any(hit(a, b, c, d) for a, b in deleted for c, d in protected), 'deletion_intersects_protected_range')
        require(after['project_id'] == before['project_id'] and after['timeline_id'] not in plan.get('excluded_timeline_ids', []), 'candidate_project_or_excluded_segment')
        require(after['timeline_id'] != before['timeline_id'] or plan.get('operation') == 'anchors', 'edit_requires_working_copy')
        require(plan.get('parent_timeline_id') == before['timeline_id'], 'working_copy_parent_not_bound')
        require(after['settings'] == before['settings'] and after['track_meta'] == before['track_meta'], 'track_classification_or_settings_changed')
        require(after['sources'] == before['sources'], 'source_media_identity_changed')
        require(after['start'] == before['start'] and after['end'] == before['end']-sum(b-a for a, b in deleted), 'duration_or_fixed_origin_wrong')
        for kind in ('video', 'audio'):
            require(media_signature(after['tracks'][kind]) == media_signature(expected_media(before['tracks'][kind], deleted)), kind+'_source_frame_track_or_outside_scope_change')
        for snap in (before, after):
            video = snap['tracks']['video'];require(video and video[0]['start'] == snap['start'] and video[-1]['end'] == snap['end']
                and all(a['end'] == b['start'] for a, b in zip(video, video[1:])), 'source_frame_coverage_gap_or_overlap')
        require(len(after['track_meta']['audio']) == 1 and after['track_meta']['audio'][0]['subtype'] == 'stereo', 'not_single_stereo_track')
        for row in after['tracks']['audio']:
            route = row['channel_mapping']['track_mapping']['1']
            require(route['channel_idx'] == [1, 2] and route['mute'] is False, 'left_or_right_channel_lost')
        for row in after['tracks']['video']:
            require(row['audio_links'] == [[row['start'], row['end']]], 'audio_video_link_mismatch')
        caption_check(before, after, plan, deleted)
    test('structure', structure)
    test('structure', lambda: marker_check(before, after, plan, deleted))
    test('content_evidence', lambda: content_check(before, after, plan, deleted))
    from speech_junctions import check as check_junctions
    test('speech_boundary', lambda: check_junctions([(r['start'],r['end']) for r in before['tracks']['subtitle']], plan.get('turns',[]), deleted, {**plan,'source_frame_rate':before['settings']['timelineFrameRate']}))
    test('actual_listening', lambda: listening_check(after, plan, deleted))
    mechanical = not errors['binding'] and not errors['structure']
    junction_pass = not errors['speech_boundary']
    evidence = mechanical and not errors['content_evidence'] and junction_pass
    safe_deletions = mechanical and junction_pass and errors['content_evidence'] in ([], ['unresolved_review_turns'])
    real_live = live_before is not None and live_after is not None and not historical
    return {'schema': 1, 'status': 'pass' if real_live and evidence and not errors['actual_listening'] else 'machine-reviewed' if real_live and evidence and plan.get('review_mode')=='machine' else 'pending-or-fail',
            'mechanical_structure_pass': mechanical, 'content_evidence_pass': evidence,
            'safe_deletions_verified': safe_deletions, 'speech_boundary_policy_verified': junction_pass,
            'actual_listening_pass': real_live and not errors['actual_listening'],
            'final_content_pass': real_live and evidence and not errors['actual_listening'],
            'ready_for_live_edit': False, 'historical_regression': historical,
            'review_state': ('machine-reviewed' if evidence and plan.get('review_mode')=='machine' else
                             'human-review-pending' if safe_deletions and plan.get('review_mode')=='machine' else
                             'structural-pass' if mechanical else 'failed'),
            'human_review_status':'passed' if real_live and not errors['actual_listening'] else 'pending',
            'heygen_saved_verified': False, 'final_render_lip_sync_verified': False,
            'live_readback_verified': real_live, 'errors': errors,
            'project_id': after['project_id'], 'timeline_id': after['timeline_id'],
            'baseline_fingerprint': fingerprint(before), 'candidate_fingerprint': fingerprint(after),
            'feedback_checked': len(plan.get('feedback', [])),
            'evidence_scope': 'Declared evidence artifacts and exact SDK/source-frame differences; no automatic speaker identification or proof of human hearing.'}


def predicted(before, plan):
    after = copy.deepcopy(before);deleted = ranges(plan.get('deleted_ranges'), before['start'], before['end'], 'deletes')
    after['timeline_id'] = 'planned-working-copy' if plan.get('operation') != 'anchors' else before['timeline_id']
    after['end'] -= sum(b-a for a, b in deleted)
    for k in ('video', 'audio'):
        after['tracks'][k] = expected_media(before['tracks'][k], deleted)
    for row in after['tracks']['video']:
        row['audio_links'] = [[row['start'], row['end']]]
    if plan.get('candidate_subtitles') is not None:
        after['tracks']['subtitle'] = copy.deepcopy(plan['candidate_subtitles'])
    else:
        for row in after['tracks']['subtitle']:
            row['start'], row['end'] = mapped(row['start'], deleted), mapped(row['end'], deleted)
    after['markers'] = {str(mapped(int(f), deleted)): copy.deepcopy(m) for f, m in before['markers'].items()
                        if not any(hit(int(f), int(f)+m['duration'], a, b) for a, b in deleted)}
    after['markers'].update({str(a['frame']): a['marker'] for a in plan.get('anchors', [])})
    return after


def preflight(snapshot_path, plan_path, live=None):
    before, plan = load(snapshot_path), load(plan_path)
    require(plan.get('baseline_snapshot_sha256') == file_sha(snapshot_path), 'snapshot_file_binding_wrong')
    live = live or read_live(before['project_id'], before['timeline_id'])
    result = validate(before, predicted(before, plan), plan, live_before=live)
    require(result['mechanical_structure_pass'] and (result['safe_deletions_verified'] or
            (plan.get('operation') == 'anchors' and plan.get('deleted_ranges') == [])),
            'revision_preflight_failed:'+json.dumps(result['errors'], ensure_ascii=False))
    require(not plan.get('audit_only'), 'audit_receipt_cannot_authorize_edit')
    return {**result, 'ready_for_live_edit': True, 'plan_sha256': file_sha(plan_path)}


def verify_machine_receipt(report):
    require(all(report.get(k) is True for k in ('mechanical_structure_pass',
            'safe_deletions_verified','speech_boundary_policy_verified','live_readback_verified'))
            and (report.get('content_evidence_pass') is True or
                 report.get('errors',{}).get('content_evidence')==['unresolved_review_turns'])
            and not report.get('historical_regression'), 'current_machine_acceptance_required')
    actual = read_live(report['project_id'], report['timeline_id'])
    require(fingerprint(actual) == report['candidate_fingerprint'], 'machine_reviewed_timeline_changed')
    return True


def verify_live_receipt(report):
    require(report.get('final_content_pass') is True and report.get('live_readback_verified') is True
            and report.get('speech_boundary_policy_verified') is True
            and not report.get('historical_regression'), 'final_current_content_acceptance_required')
    actual = read_live(report['project_id'], report['timeline_id'])
    require(fingerprint(actual) == report['candidate_fingerprint'], 'accepted_timeline_changed')
    return True


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=('capture', 'preflight', 'check'))
    for key in ('baseline', 'candidate', 'plan', 'output'):
        p.add_argument('--'+key, type=Path, required=key == 'output')
    p.add_argument('--project-id');p.add_argument('--timeline-id');p.add_argument('--historical', action='store_true')
    a = p.parse_args();require(not a.output.exists(), 'refusing_to_overwrite_report')
    from resolve_course import sdk_lock
    with sdk_lock():
        if a.command == 'capture':
            result = read_live(a.project_id, a.timeline_id) if a.project_id and a.timeline_id else collect()
            second = read_live(result['project_id'], result['timeline_id'])
            require(fingerprint(second) == result['fingerprint'], 'changed_during_capture_retry_from_new_snapshot')
        elif a.command == 'preflight':
            require(a.baseline and a.plan and not a.historical, 'preflight_requires_live_baseline_and_plan')
            result = preflight(a.baseline, a.plan)
        else:
            require(a.baseline and a.candidate and a.plan, 'check_requires_baseline_candidate_plan')
            before, after, plan = map(load, (a.baseline, a.candidate, a.plan))
            require(plan.get('baseline_snapshot_sha256') == file_sha(a.baseline), 'snapshot_file_binding_wrong')
            result = validate(before, after, plan,
                live_before=None if a.historical else read_live(before['project_id'], before['timeline_id']),
                live_after=None if a.historical else read_live(after['project_id'], after['timeline_id']), historical=a.historical)
            result['plan_sha256'] = file_sha(a.plan)
        a.output.parent.mkdir(parents=True, exist_ok=True)
        with a.output.open('x', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    print(json.dumps({k: result.get(k) for k in ('status', 'mechanical_structure_pass', 'final_content_pass', 'ready_for_live_edit', 'fingerprint')}))
    return 0 if a.command == 'capture' or result.get('ready_for_live_edit') or result.get('final_content_pass') or (result.get('review_state') in ('machine-reviewed','human-review-pending') and result.get('live_readback_verified')) else 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(json.dumps({'status': 'fail', 'stage': 'resolve_revision', 'error': str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
