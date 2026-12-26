"""Frame-exact, multi-source process timeline for RC19."""
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from dataclasses import replace
import math

from fine_runtime import require, bound_file, load, fingerprint
from fine_caption_layout import MIN_TARGET_FIRST_LINE_WORDS, target_lines
from course_plan import frame_cues
from delivery_plan import frame_ms
from fine_edit import placements, process_title, adopted_subtitle_dir
from resolve_revision import source_identity, digest
from subtitles import Cue, parse, serialize

PROVENANCE = 'headless-file-readback'


def rate_of(snapshot):
    return Fraction(snapshot['settings']['timelineFrameRate'])


def track_meta():
    return {kind: [{'index': i, 'name': prefix + str(i), 'subtype': subtype}
                   for i in range(1, n+1)]
            for kind, prefix, n, subtype in [('video', 'V', 4, None),
                ('audio', 'A', 2, 'stereo'), ('subtitle', 'S', 1, None)]}


def media_row(path, a, b, src, track):
    return {'path': str(Path(path).resolve()), 'name': Path(path).name,
            'start': a, 'end': b, 'src': src, 'track': track}


def rebind(snapshot):
    paths = {r['path'] for rows in snapshot['tracks'].values() for r in rows if r.get('path')}
    for path in paths:
        actual = source_identity(path)
        require(path not in snapshot['sources'] or snapshot['sources'][path] == actual,
                'Source changed during processing: ' + path)
        snapshot['sources'][path] = actual
    snapshot['fingerprint'] = fingerprint(snapshot)
    validate(snapshot)
    return snapshot


def validate(snapshot):
    require(snapshot['provenance'] == PROVENANCE and snapshot['start'] == 0, 'Invalid headless timeline')
    end = snapshot['main_frames']
    require(0 < end <= snapshot['end'], 'Invalid main extent')
    for kind, rows in snapshot['tracks'].items():
        for track in {r['track'] for r in rows}:
            chosen = sorted((r for r in rows if r['track'] == track), key=lambda r: r['start'])
            require(all(0 <= r['start'] < r['end'] <= snapshot['end'] for r in chosen),
                    'Invalid %s%d range' % (kind, track))
            require(all(a['end'] <= b['start'] for a, b in zip(chosen, chosen[1:])), 'Overlapping track items')
            if kind in ('video', 'audio') and track == 1:
                outro = snapshot.get('dedication_outro')
                track_end = (outro['frames_range'][1] if isinstance(outro, dict)
                             and isinstance(outro.get('frames_range'), list)
                             and len(outro['frames_range']) == 2
                             and outro['frames_range'][0] == end
                             else end)
                require(chosen[0]['start'] == 0 and chosen[-1]['end'] == track_end and
                        all(a['end'] == b['start'] for a, b in zip(chosen, chosen[1:])), 'Main track has gaps')
            if kind == 'subtitle':
                require(all(r['end'] <= end for r in chosen), 'Caption spills into reserve material')
    require(all(any(r['track'] == 1 for r in snapshot['tracks'][k]) for k in ('video','audio')), 'Missing main AV')
    return snapshot


def assemble(run, handoff, course, source_reference, *, subtitle_selection=None):
    from fine_source_reference import comparison_clips
    rate, placements_rows, captions, end = placements(run, handoff, course, subtitle_selection=subtitle_selection)
    tracks = {'video': [], 'audio': [], 'subtitle': []}
    target_counts = {}
    adopted = (load(adopted_subtitle_dir(run, handoff) / 'alignment.json') if subtitle_selection is None
               else subtitle_selection)
    for place, segment, aligned in zip(placements_rows, handoff['segments'], adopted['segments'], strict=True):
        path = bound_file(place['media'])
        base, stop = place['range']
        parts = [0, *place['cuts'], stop-base]
        for a, b in zip(parts, parts[1:]):
            row = media_row(path, base+a, base+b, a, 1)
            tracks['video'].append({**row, 'audio_links': [[base+a, base+b]]})
            tracks['audio'].append(audio_row(row))
        counts = segment['target_line_counts']
        if aligned.get('source_ids_by_sentence'):
            # Sentence review carries the exact target/source line partition.
            from fine_sentence_alignment import sentence_input
            review = load(bound_file(load(run/'sentence-adoption.json')['review']))
            _, counts, _, _ = sentence_input(bound_file(segment['srt']).read_bytes(), segment,
                                              review['segments'][str(segment['ordinal'])])
        target_counts.update({new: counts[old] for old,new in place['caption_ids'].items()})
    for clip in comparison_clips(source_reference, handoff, rate):
        row = media_row(clip['path'], clip['start'], clip['end'], clip['src'], 2)
        tracks['video'].append({**row, 'audio_links': [[clip['start'], clip['end']]]})
        tracks['audio'].append(audio_row(row))
    for a,b,cue in frame_cues(captions, rate, end):
        tracks['subtitle'].append({'track': 1, 'start': a, 'end': b, 'src': None, 'path': None,
                                   'name': '\n'.join(cue.lines), 'cue_id': cue.id})
    if subtitle_selection is None:
        from fine_headless_integrity import build_speech_ledger
        ledger = load(build_speech_ledger(run, handoff))
        clamp_subtitles_to_ledger_edges(tracks['subtitle'], ledger, placements_rows)
    tail = end
    for asset in handoff['audience']:
        a,b = asset['source_frames']
        require(Fraction(asset['source_rate']) == rate, 'Audience reserve rate differs')
        x,y = asset.get('asset_frames',[0,b-a])
        tracks['video'].append(media_row(bound_file(asset['media']), tail, tail+y-x, x, 3))
        tail += y-x
    for rows in tracks.values():
        rows.sort(key=lambda r: (r['start'], r['track'], r['end']))
    width,height = course['resolution']
    snapshot = {'schema': 2, 'provenance': PROVENANCE, 'project_id': handoff['binding']['project_id'],
                'project_name': course['project'], 'timeline_id': digest([handoff['handoff_id'], str(run)]),
                'name': process_title(course, handoff['language']), 'start': 0, 'end': tail, 'main_frames': end,
                'settings': {'timelineFrameRate': str(rate), 'timelineResolutionWidth': str(width),
                             'timelineResolutionHeight': str(height)}, 'track_meta': track_meta(),
                'tracks': tracks, 'sources': {}, 'markers': {}, 'target_line_counts': target_counts}
    return rebind(snapshot), placements_rows


def clamp_subtitles_to_ledger_edges(subtitles, ledger, placements_rows):
    """Synchronize 5.2 assembled subtitle edges with dead-silence-trimmed ledger spans.

    Only retracts cues whose CTC raw edges drifted across >= 1s dead silence (recorded
    in ledger inputs[].trimmed_dead_silence_edges). Interior pauses inside merged
    subtitle groups are never touched.
    """
    trimmed_by_sid = {}
    for inp in ledger.get('inputs') or ():
        for row in inp.get('trimmed_dead_silence_edges') or ():
            trimmed_by_sid[row['span_id']] = row
    if not trimmed_by_sid:
        return 0
    spans = ledger.get('spans') or []
    if len(spans) != len(subtitles):
        return 0
    base_by_ordinal = {
        int(place.get('ordinal', i)): int(place['range'][0])
        for i, place in enumerate(placements_rows, 1)
    }
    adjusted = 0
    for sub, span in zip(subtitles, spans, strict=True):
        edge = trimmed_by_sid.get(span['span_id'])
        if not edge:
            continue
        base = base_by_ordinal.get(int(span['ordinal']))
        if base is None:
            continue
        ta, tb = base + int(edge['trimmed_src'][0]), base + int(edge['trimmed_src'][1])
        changed = False
        if edge.get('removed_head_frames', 0) > 0 and sub['start'] < ta < sub['end']:
            sub['start'] = ta
            changed = True
        if edge.get('removed_tail_frames', 0) > 0 and sub['start'] < tb < sub['end']:
            sub['end'] = tb
            changed = True
        if changed:
            adjusted += 1
    return adjusted


def audio_row(row):
    return {**row, 'gain_db': 0,
            'channel_mapping': {'track_mapping': {'1': {'channel_idx': [1,2], 'mute': False}}}}


def captions_data(snapshot):
    rate = rate_of(snapshot)
    return serialize([Cue(str(r.get('cue_id', i)), frame_ms(r['start'],rate), frame_ms(r['end'],rate),
                          tuple(r['name'].split('\n'))) for i,r in enumerate(snapshot['tracks']['subtitle'],1)])


def apply_blue(snapshot, plan):
    if not plan['remove_frames']:
        return snapshot
    groups = plan['checks']['rough_cue_audio']
    require(groups, '缺少粗剪字幕音频保护清单')
    cuts = plan['remove_frames']
    require(all(0 <= a < b <= snapshot['main_frames'] for a, b in cuts)
            and all(left[1] <= right[0] for left, right in zip(cuts, cuts[1:])),
            '静音删除区间越界、重叠或乱序')
    cursor = 0
    for group in sorted(groups, key=lambda row: row['frames'][0]):
        a, b = group['frames']
        while cursor < len(cuts) and cuts[cursor][1] <= a:
            cursor += 1
        require(cursor == len(cuts) or cuts[cursor][0] >= b,
                f"删除范围侵入粗剪字幕 {group['cue_id']} 的音频 {a}:{b}")
    after = {**deepcopy(snapshot), **plan['predicted']}
    after['main_frames'] = snapshot['main_frames'] - sum(b-a for a,b in plan['remove_frames'])
    return rebind(after)


def contained_audio_links(video_row, audio_rows):
    """Link only audio clips fully contained within a video clip on the same track.

    When a continuous audio-only clip (e.g., 5.7 restored applause) spans across a V1
    camera cut, leaving it unlinked keeps continuous fades/keyframes intact and avoids
    cross-cut clipped span mismatches in Resolve import.
    """
    return sorted(
        [a['start'], a['end']]
        for a in audio_rows
        if a['track'] == video_row['track']
        and video_row['start'] <= a['start'] < a['end'] <= video_row['end']
    )


def apply_inserts(snapshot, change):
    after = deepcopy(change['after'])
    after['main_frames'] = snapshot['main_frames'] + after['end'] - snapshot['end']
    for row in after['tracks']['audio']:
        row.setdefault('gain_db',0)
        row.setdefault('channel_mapping',{'track_mapping':{'1':{'channel_idx':[1,2],'mute':False}}})
    for row in after['tracks']['video']:
        if row['track'] in (1,2):
            row['audio_links'] = contained_audio_links(row, after['tracks']['audio'])
    return rebind(after)


def _segment_path_map(handoff=None, source_reference=None):
    mapping = {}
    for seg in (handoff or {}).get('segments') or []:
        ord_val = seg.get('ordinal')
        p = (seg.get('video') or {}).get('path')
        if ord_val is not None and p:
            try:
                mapping[str(Path(p).resolve()).casefold()] = int(ord_val)
            except OSError:
                mapping[str(p).casefold()] = int(ord_val)
    for ord_key, entry in (((source_reference or {}).get('original') or {}).get('segments') or {}).items():
        if isinstance(entry, dict) and entry.get('path'):
            try:
                mapping[str(Path(entry['path']).resolve()).casefold()] = int(ord_key)
            except (OSError, TypeError, ValueError):
                pass
    return mapping


def detect_duplicate_source_overlap(left_clip, right_clip, *, path_to_segment=None):
    """Return duplicate-overlap metadata when right_clip repeats source frames from left_clip."""
    try:
        pa = str(Path(left_clip['path']).resolve()).casefold()
        pb = str(Path(right_clip['path']).resolve()).casefold()
    except OSError:
        pa = str(left_clip['path']).casefold()
        pb = str(right_clip['path']).casefold()
    same_segment = (pa == pb)
    if not same_segment and path_to_segment:
        sa, sb = path_to_segment.get(pa), path_to_segment.get(pb)
        same_segment = (sa is not None and sa == sb)
    if not same_segment:
        return None
    a_src_end = left_clip['src'] + (left_clip['end'] - left_clip['start'])
    b_src_start = right_clip['src']
    b_src_end = right_clip['src'] + (right_clip['end'] - right_clip['start'])
    if b_src_start >= a_src_end:
        return None
    ov_lo = max(left_clip['src'], b_src_start)
    ov_hi = min(a_src_end, b_src_end)
    ov = ov_hi - ov_lo
    if ov <= 0:
        return None
    return {
        'frames': [right_clip['start'], min(right_clip['end'], right_clip['start'] + ov)],
        'source_frames': [ov_lo, ov_hi],
        'overlap_frames': ov,
    }


def cut_items(snapshot, short_shots=(), *, handoff=None, source_reference=None):
    video = [r for r in snapshot['tracks']['video'] if r['track']==1]
    seg_map = _segment_path_map(handoff, source_reference)
    rows = []
    for a, b in zip(video, video[1:]):
        if a['path'] != b['path'] or a['src'] + a['end'] - a['start'] != b['src']:
            row = {'id': f'cut-{a["end"]}', 'frame': a['end'], 'kind': 'join',
                   'left': a['path'], 'right': b['path']}
            dup = detect_duplicate_source_overlap(a, b, path_to_segment=seg_map)
            if dup:
                row['duplicate_overlap'] = dup
                row['duplicate_range'] = dup['frames']
            rows.append(row)
    rows.extend({'id': f'short-{r["frames"][0]}', 'range': r['frames'], 'kind': 'short-shot'}
                for r in short_shots)
    return rows


def _placement_scene_maps(process, handoff=None):
    cuts_by_path = {}
    end_by_path = {}
    for row in (process or {}).get('placements', []):
        media = row.get('media', {})
        if media.get('path'):
            p = str(Path(media['path']).resolve())
            cuts_by_path[p] = sorted(set(row.get('cuts', [])))
            if row.get('range'):
                end_by_path[p] = row['range'][1] - row['range'][0]
    for seg in (handoff or {}).get('segments', []):
        media = seg.get('video', {})
        if media.get('path') and seg.get('video_frames') is not None:
            p = str(Path(media['path']).resolve())
            end_by_path[p] = seg['video_frames']
    return cuts_by_path, end_by_path


def is_untouched_native_short_shot(shot, cuts_by_path, end_by_path, rate):
    """True when a <3s shot is a complete original scene untouched by 5.6/5.7 edits and >=0.5s."""
    min_frames = max(1, round(rate / 2))
    if shot.get('duration_frames', 0) < min_frames:
        return False
    path = shot.get('path')
    if path not in cuts_by_path:
        return False
    cuts = cuts_by_path[path]
    idx = shot.get('scene')
    if not isinstance(idx, int) or idx < 0:
        return False
    s_lo = cuts[idx - 1] if idx > 0 and idx - 1 < len(cuts) else 0
    s_hi = cuts[idx] if idx < len(cuts) else end_by_path.get(path)
    lo, hi = shot['source_frames']
    return s_hi is not None and lo == s_lo and hi == s_hi


def prefilter_cut_items(snapshot, process, short_shots=(), handoff=None, *, source_reference=None):
    """Split 5.8_cuts items into deterministic auto-keep vs risky items requiring AI visual review.

    Auto-passes:
    - Cross-scene joins (silence deletion spanned an original camera cut, so left & right are different scenes)
    - Untouched native complete short shots (>=0.5s) never sliced by 5.6/5.7 edits

    Keeps for AI review:
    - Same-scene splice joins (jump-cut risk), cross-file joins, and duplicate source-frame overlaps (Sky marker)
    - Short shots truncated/created by 5.6/5.7 edits or flash frames (<0.5s)
    """
    from bisect import bisect_right
    items = cut_items(snapshot, short_shots, handoff=handoff, source_reference=source_reference)
    cuts_by_path, end_by_path = _placement_scene_maps(process, handoff)
    rate = rate_of(snapshot)
    video = sorted((r for r in snapshot['tracks']['video'] if r['track'] == 1), key=lambda r: r['start'])
    join_pairs = {a['end']: (a, b) for a, b in zip(video, video[1:])}
    short_by_start = {r['frames'][0]: r for r in short_shots}

    auto_decisions = {}
    flagged = []
    for item in items:
        if item['kind'] == 'join':
            if item.get('duplicate_overlap'):
                flagged.append({**item, 'flag_reason': 'duplicate-source-overlap'})
                continue
            pair = join_pairs.get(item['frame'])
            if pair is not None:
                a, b = pair
                if a['path'] == b['path'] and a['path'] in cuts_by_path:
                    cuts = cuts_by_path[a['path']]
                    left_src = a['src'] + a['end'] - a['start'] - 1
                    right_src = b['src']
                    left_scene = bisect_right(cuts, left_src)
                    right_scene = bisect_right(cuts, right_src)
                    if right_src > left_src and left_scene != right_scene:
                        auto_decisions[item['id']] = {
                            'decision': 'keep',
                            'source': 'auto-cross-scene-join',
                            'evidence': (
                                f'原生跨场景切换（场景 {left_scene} → {right_scene}，'
                                f'源帧 {left_src} → {right_src}），非同机位动作跳切，自动放行。'
                            ),
                        }
                        continue
            flagged.append(item)
        elif item['kind'] == 'short-shot':
            row = short_by_start.get(item['range'][0])
            if row is not None and is_untouched_native_short_shot(row, cuts_by_path, end_by_path, rate):
                auto_decisions[item['id']] = {
                    'decision': 'keep',
                    'source': 'auto-untouched-native-short',
                    'evidence': (
                        f'原片完整原生镜头（场景 {row["scene"]}，源帧 {row["source_frames"]}，'
                        f'时长 {row["duration_frames"]} 帧），本轮删剪未切碎，自动保留。'
                    ),
                }
                continue
            flagged.append(item)
        else:
            flagged.append(item)
    return items, auto_decisions, flagged


def apply_cut_review(snapshot, review, items, *, auto_decisions=None, flash_alerts=None):
    decisions = dict(auto_decisions or {})
    decisions.update(review.get('decisions', {}))
    require(set(decisions) == {i['id'] for i in items}, 'Cut review incomplete')
    alerts = dict(flash_alerts or {})
    after = deepcopy(snapshot)
    for item in items:
        row = decisions[item['id']]
        require(row['decision'] in ('keep', 'yellow', 'pink', 'sky') and str(row.get('evidence', '')).strip(),
                'Cut evidence missing')
        alert = alerts.get(item['id'])
        if alert is None and item.get('flash_frame_alert'):
            alert = item
        if alert and (alert is True or alert.get('flash_frame_alert', True)):
            meta = alert if isinstance(alert, dict) else item
            rng = meta.get('range') or item.get('range')
            dur_f = meta.get('duration_frames', (rng[1] - rng[0]) if rng else None)
            dur_s = meta.get('duration_seconds')
            in_mae = meta.get('in_mae')
            out_mae = meta.get('out_mae')
            require(
                row['decision'] == 'pink',
                f"5.8_cuts 超短跨机位闪帧硬拦截：{item['id']}（范围 {rng}，时长 {dur_f} 帧"
                + (f" / {dur_s:.3f}s" if isinstance(dur_s, (int, float)) else '')
                + (f"，入切 MAE={in_mae:.2f}、出切 MAE={out_mae:.2f}"
                   if isinstance(in_mae, (int, float)) and isinstance(out_mae, (int, float)) else '')
                + f"）触发 flash_frame_alert，严禁提交 decision={row['decision']!r}，必须标为 'pink'。",
            )
        if row['decision'] != 'keep':
            explicit_range = row.get('range')
            if (isinstance(explicit_range, list) and len(explicit_range) == 2
                    and all(type(x) is int for x in explicit_range) and explicit_range[0] < explicit_range[1]):
                a, b = explicit_range
            elif row['decision'] == 'sky' and item.get('duplicate_range'):
                a, b = item['duplicate_range']
            else:
                a, b = item.get('range', [item.get('frame'), item.get('frame', 0) + 1])
            color = row['decision'].title()
            name = 'duplicate' if row['decision'] == 'sky' else item['kind']
            # A protected existing marker takes priority; retain annotation in the review.
            if not any(int(f)<b and a<int(f)+m['duration'] for f,m in after['markers'].items()):
                after['markers'][str(a)] = {'color': color, 'name': name, 'duration': b-a,
                                             'note': row['evidence'], 'customData': ''}
    require(not review.get('audience_replacements'), 'Use RC19 finishing review for audience cutaways')
    return rebind(after)


def subtitle_items(snapshot):
    rate = rate_of(snapshot)
    cuts = {r['start'] for r in snapshot['tracks']['video'] if r['track']==1 and r['start']>0}
    rows = snapshot['tracks']['subtitle']
    result = []
    for row in rows:
        for edge in ('start','end'):
            candidates = sorted(f for f in cuts if 0 < abs(f-row[edge]) <= Fraction(3,10)*rate)
            if candidates:
                result.append({'id':f'{row["cue_id"]}-{edge}', 'frame':row[edge],
                               'cue_id':row['cue_id'], 'edge':edge, 'cuts':candidates, 'kind':'offset'})
    for a,b in zip(rows, rows[1:]):
        if a['end'] < b['start']:
            candidates = sorted(f for f in cuts if a['end'] <= f <= b['start'])
            if candidates:
                result.append({'id':f'{a["cue_id"]}-gap', 'range':[a['end'],b['start']],
                               'cue_id':a['cue_id'], 'edge':'end', 'cuts':candidates, 'kind':'gap'})
    return result


def auto_subtitle_timing(snapshot, items=None):
    """Split 5.9 subtitle timing items into deterministic auto-keep vs risky items needing review.

    Verified 5.1 acoustic boundaries should not be shifted merely because a picture cut falls
    within 300ms (and all unprotected gaps are deterministically closed in 5.9_final_caption_gaps).
    Only edges/gaps intersecting an unresolved Red (uncertain) marker or invalid cue bounds are
    escalated for AI/human review.
    """
    items = subtitle_items(snapshot) if items is None else items
    rows = {r['cue_id']: r for r in snapshot['tracks']['subtitle']}
    red_markers = [
        (int(f), int(f) + max(1, m.get('duration', 1)))
        for f, m in snapshot.get('markers', {}).items()
        if m.get('color') == 'Red'
    ]
    auto_decisions = {}
    flagged = []
    for item in items:
        row = rows.get(item['cue_id'])
        if item['kind'] == 'gap':
            lo, hi = item['range']
        else:
            lo = min(item['frame'], *item['cuts'])
            hi = max(item['frame'], *item['cuts'])
        touches_red = any(a < hi and lo < b for a, b in red_markers)
        invalid_cue = row is None or row['end'] <= row['start']
        if touches_red or invalid_cue:
            flagged.append({
                **item,
                'flag_reason': 'invalid-cue-duration' if invalid_cue else 'touches-red-marker',
            })
        else:
            dist = min(abs(c - item['frame']) for c in item['cuts']) if item['kind'] == 'offset' else 0
            auto_decisions[item['id']] = {
                'decision': 'keep',
                'source': 'auto-acoustic-preserve',
                'evidence': (
                    f"自动保留已核对的声学边界（距最近画面切口 {dist} 帧，无红标疑点；不因画面切点移动讲话字幕）。"
                    if item['kind'] == 'offset'
                    else "自动保留声学边界并交由 5.9 最终字幕间隙规则处理（无红标疑点）。"
                ),
            }
    return auto_decisions, flagged


def apply_subtitle_review(snapshot, review, *, items=None, auto_decisions=None):
    items = subtitle_items(snapshot) if items is None else items
    decisions = dict(auto_decisions or {})
    decisions.update(review.get('decisions', {}))
    require(set(decisions) == {i['id'] for i in items}, 'Subtitle review incomplete')
    after = deepcopy(snapshot)
    rows = {r['cue_id']:r for r in after['tracks']['subtitle']}
    for item in items:
        decision = decisions[item['id']]
        require(decision['decision'] in ('keep','sand','move') and str(decision.get('evidence','')).strip(),
                'Subtitle decision missing evidence')
        if decision['decision']=='sand':
            a,b = item.get('range', [item.get('frame'),item.get('frame',0)+1])
            if not any(int(f)<b and a<int(f)+m['duration'] for f,m in after['markers'].items()):
                after['markers'][str(a)] = {'color':'Sand','name':'字幕待核','duration':b-a,
                                             'note':decision['evidence'],'customData':''}
        if decision['decision']=='move':
            target = decision['frame']
            require(len(item['cuts'])==1 and target==item['cuts'][0] and
                    decision.get('same_acoustic_valley') is True and decision.get('speech_preserved') is True,
                    'Move must have unique cut and actual same-valley speech evidence')
            # Moving an acoustic onset requires the original rule's point-specific listening review.
            require(item['edge']!='start' or decision.get('onset_verified') is True, 'Opening needs local listening proof')
            row = rows[item['cue_id']]
            a,b = sorted([row[item['edge']], target])
            require(not any(int(f)<b and a<int(f)+m['duration'] and m['color'] in ('Red','Green')
                            for f,m in after['markers'].items()), 'Move crosses protected sound')
            row[item['edge']] = target
    return rebind(after)


def wrap_caption(snapshot, language_code):
    after = deepcopy(snapshot)
    if language_code in ('id', 'ta'):
        max_units = 50 if language_code == 'ta' else 55
        for row in after['tracks']['subtitle']:
            cue_id = str(row['cue_id'])
            source_count = after['target_line_counts'][cue_id]
            lines = row['name'].splitlines()
            target = target_lines(lines[:source_count], language_code, MIN_TARGET_FIRST_LINE_WORDS,
                                  len, lambda line: len(line) <= max_units)
            if target is None:
                continue  # The overlay stage checks actual glyph width and reports an infeasible cue.
            after['target_line_counts'][cue_id] = len(target)
            row['name'] = '\n'.join([*target, *lines[source_count:]])
    return rebind(after), captions_data(after)
