#!/usr/bin/env python3
"""Prepare subtitles and frame-bound export plans for original and black groups."""
import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import replace
from fractions import Fraction
from frame_rates import resolve_rate
from pathlib import Path
import json
import math
import os
import socket
import sys
import time

from course_plan import DeletedFrameMap, course_temporary_path, load, mapped, publish, require, safe, sha, delivery_name, language_label, merge_ranges
from deliver_settings import MOV, MOV_MIME
from merge_policy import checked_ranges, expected_duration, interaction_segment_errors, language_policy, verify_rate_floor, rate_failures
from borrow_timing import planned_rate_windows, resolve_no_black_escalation, coalesce_reviewed_groups
from resolve_revision import fingerprint, remaining
from resolve_safety import user_marker
from rough_feedback import region_spans
from subtitles import count_units, merge, parse, partition, recitation_windows, serialize, translate, stamp

MAX_SECONDS = 20 * 60
TARGET_SECONDS = 15 * 60
MAX_BYTES = 2_000_000_000


def merged_caption_path(manifest, language, version, ordinal=None):
    key = (manifest['content'], safe(language))
    if ordinal is None:
        return course_temporary_path(manifest,'合并字幕',*key,'整条',safe(version),'merged.srt')
    require(type(ordinal) is int and ordinal > 0, '上传视频段号须为正整数')
    return course_temporary_path(manifest,'合并字幕',*key,f'{ordinal:02d}',safe(version),'merged.srt')


def mov_plan_path(run, *, base=None, language=None):
    routing=run/'base-groups.json'
    if routing.is_file():
        groups=load(routing)['groups']
        if language is not None:
            matches=[k for k,g in groups.items() if language in g['languages']]
            require(len(matches)==1, '语种未对应唯一底板组')
            base=matches[0]
        if base is None:
            present=[k for k,g in groups.items() if g['languages']]
            require(len(present)==1, '本片有原版和补黑版两组；请指定 --base original 或 padded')
            base=present[0]
        require(base in groups and groups[base]['languages'], '底板组为空或未知')
        require(groups[base].get('plan'), '该底板组尚未完成分段')
        return bound_file(groups[base]['plan'])
    require(base in (None,'original','padded'), '未知底板组')
    active=run/'active-shared-plan.json'
    if active.is_file():
        item=load(active);path=bound_file(item)
        require(path.parent==run.resolve() and path.name.startswith('shared-segments.padding-'),'共同底板当前指针越界')
        return path
    old = run/'shared-segments.json'
    if old.is_file():
        suffixes = {Path(r['video']).suffix.lower() for r in load(old)['segments']}
        require(suffixes in ({MOV}, {'.mp4'}), '已有底板计划格式混用，须核对原计划')
        if suffixes == {'.mp4'}:
            return run/'shared-segments.mov.json'
    return old


def segment_receipt(directory, stem, shared_plan):
    if shared_plan.name.startswith('shared-segments.padding-'):
        return directory/(stem+'.'+shared_plan.stem.split('.',1)[1]+'.json')
    return directory/(stem+'.mov.json' if shared_plan.name=='shared-segments.mov.json' else stem+'.json')


def bottom_plate(course, segment):
    if segment.get('naming_policy'):
        require(segment['stem']==delivery_name(course,ordinal=segment['ordinal']), '正式视频分段名称不符')
    root=Path(course['root'])/'临时'
    if segment.get('base_revision'):root=root/'共用底板'/safe(segment['base_revision'])
    path = root/(safe(segment['stem'])+MOV)
    require(segment['video']==str(path), f'底板归位路径应为 {path}，实际 {segment["video"]}')
    return path


def record(path, checksum=None):
    return {'path': str(path.resolve()), 'sha256': checksum or sha(path)}


def bound_file(item):
    path = Path(item['path']).resolve(strict=True)
    from scene_detection import identity, same_identity
    if not item.get('identity') or not same_identity(identity(path), item['identity']):
        require(sha(path) == item['sha256'], f'文件版本不符：{path}')
    return path


def adopt(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    publish(path, value)


def frame_ms(frame, rate):
    return round(Fraction(frame, rate) * 1000)


def context(course, run):
    manifest = load(course)
    from content_contract import resolve_content_route, validate_edit_contract
    route = resolve_content_route(manifest, required=False)
    rough_path = run/'rough-delivery.json'
    rough = load(rough_path)
    edit_path = run/'edit.json'
    edit = load(edit_path)
    validate_edit_contract(route, edit)
    if route and manifest.get('content_route'):
        require(rough.get('content_route') == route, 'Delivery content_route mismatch; recompile rough delivery')
        if route['allow_interpretation_cuts']:
            require(load(run/'residual-report.json').get('content_route') == route, 'Residual policy_digest mismatch')
            require(rough.get('residual_review_sha256') == sha(run/'residual-report.json'), 'Interpreted delivery requires current residual receipt')
    snapshot = load(rough['anchor_snapshot'])
    anchors = load(run/'anchor-report.json')
    finish = load(run/'finish-report.json')
    chinese = bound_file({'path':rough['chinese_srt'], 'sha256':rough['chinese_srt_sha256']})
    require(rough['project'] == manifest['project'] and rough['timeline'] == manifest['timelines']['02']
            and edit['course_sha256'] == sha(course) and edit['srt_sha256'] == rough['chinese_srt_sha256']
            and rough['timeline_id'] == snapshot['timeline_id'] == finish['timeline_id'] == anchors['timeline_id']
            and rough['candidate_fingerprint'] == finish['candidate_fingerprint']
            and snapshot['fingerprint'] == fingerprint(snapshot) == anchors['candidate_fingerprint']
            and anchors['anchors_verified'] is True and finish['finish_pass'] is True
            and finish.get('actual_listening_pass') is not False and finish.get('completion_state') != 'needs-listening'
            and finish.get('editorial_qc_pass') is not False
            and rough.get('editorial_qc_pass') is not False
            and (rough.get('completion_state') is None or rough.get('completion_state') == 'autonomous-pass')
            and finish['live_readback_verified'] is True and finish['edit_sha256'] == sha(edit_path)
            and rough.get('insert_boundaries', []) == (load(run/'anchors.json').get('insert_boundaries',edit.get('insert_boundaries', [])) if (run/'anchors.json').is_file() else edit.get('insert_boundaries', [])), '粗剪、字幕或锚点版本不符')
    qc_sha = finish.get('editorial_qc_sha256') or rough.get('editorial_qc_sha256')
    if qc_sha:
        qc_path = run / 'evidence' / 'join-review' / 'editorial-qc.json'
        require(qc_path.is_file() and sha(qc_path) == qc_sha, 'editorial-qc.json 缺失或哈希不符')
        qc_doc = load(qc_path)
        require(qc_doc.get('p0_pass') is True and int(qc_doc.get('p0_defect_count') or 0) == 0,
                'P0 剪辑门禁未通过，禁止继续交付/合并')
        if qc_doc.get('edit_sha256') is not None:
            require(qc_doc['edit_sha256'] == sha(edit_path), 'editorial-qc.json 与当前 edit.json 不匹配')
    gaps = edit.get('no_dub_gaps', [])
    require(rough.get('no_dub_gaps', [])==gaps and all(
        r['timeline_frames'] in region_spans(snapshot['markers'])
        and str(r['timeline_frames'][1]) in snapshot['markers'] for r in gaps),
        '不配音区间或实际开口锚点与二号轴不符')
    binding = {'project':manifest['project'], 'content':manifest['content'],
               'timeline_id':rough['timeline_id'], 'fingerprint':rough['candidate_fingerprint'],
               'project_id':snapshot['project_id'], 'source_srt_sha256':rough['chinese_srt_sha256']}
    if route:
        binding['content_route'] = route
        binding['policy_digest'] = route['policy_digest']
    if snapshot.get('provenance')=='headless-otio-readback':
        from resolve_revision import read_live
        require(read_live(binding['project_id'],binding['timeline_id'])['fingerprint']==binding['fingerprint'],
                '采用版 OTIO 或引用的字幕、源媒体已经变化')
    return manifest, rough, edit, snapshot, chinese, binding


def _filtered_marker_regions(markers, *, ignore_pre_speech_gaps=False):
    if not ignore_pre_speech_gaps:
        return region_spans(markers)
    filtered = {}
    for frame, mark in (markers or {}).items():
        cdata = str(mark.get('customData', ''))
        name = str(mark.get('name', ''))
        if ':no-dub-' in cdata or name.startswith('开口前空档'):
            continue
        filtered[frame] = mark
    return region_spans(filtered)


def _recitation_cues(a, b, overlaps, fps, trims, locked_starts):
    """Trim only a neighbour's short overhang beside a clearly covered chant cue."""
    if len(overlaps) < 2:
        return overlaps
    main = [(s, e) for s, e in overlaps if 2 * (min(b, e) - max(a, s)) >= e - s]
    if not main:
        return overlaps
    first, last = overlaps[0], overlaps[-1]
    s, e = first
    if s < a < e <= main[0][0] and 2 * (e - a) < min(fps, e - s):
        trims.setdefault(first, [s, e])[1] = a
        overlaps = overlaps[1:]
    s, e = last
    if s not in locked_starts and main[-1][1] <= s < b < e and 2 * (b - s) < min(fps, e - s):
        trims.setdefault(last, [s, e])[0] = b
        overlaps = overlaps[:-1]
    return overlaps


def subtitle_boundaries(run, edit, snapshot, insert_boundaries, *, ignore_pre_speech_gaps=False,
                        cue_trims=None):
    scope = load(run/'scope.json')
    excluded_purposes = ('speech', 'lecture', 'pre_speech_gap') if ignore_pre_speech_gaps else ('speech', 'lecture')
    turns = [r for r in scope['turns'] if r['action'] != 'delete'
             and (r.get('interaction') or r.get('action')=='review'
                  or (r.get('protected') and r.get('purpose') not in excluded_purposes))]
    sub_rows_all = (snapshot.get('tracks') or {}).get('subtitle') or []
    sub_spans = sorted((int(sr['start']), int(sr['end'])) for sr in sub_rows_all if int(sr['start']) < int(sr['end']))
    fps = resolve_rate((snapshot.get('settings') or {}).get('timelineFrameRate', '50'))
    require(fps is not None, '二号时间线帧率无效')
    trims = {}
    at = {boundary[k]['frame'] for boundary in insert_boundaries for k in ('before','after')}
    locked_starts = at | {int(f) for f in snapshot['markers']}
    protected = []
    subtitled_isolation_edges = set()
    for turn in turns:
        a,b=mapped(turn['start'],edit['deleted']),mapped(turn['end'],edit['deleted'])
        if a>=b:continue
        subtitled_original=(turn.get('purpose') in ('mantra','tibetan_recitation')
                            or turn.get('restore_mode')=='replace_av_keep_subtitle')
        overlapping = [(sa, sb) for sa, sb in sub_spans if a < sb and sa < b] if subtitled_original else []
        if not overlapping:
            protected.append((a, b))
        else:
            # Subtitled protected audio (e.g. replace_av_keep_subtitle mantra/recitation):
            # isolate at enclosing cue boundaries so the cue stays standalone without creating
            # mathematically unsatisfiable intra-cue crossings; fine-edit AV replacement still
            # reads exact source frames from scope/anchors/protected_audio_events.
            if (turn.get('protected') and turn.get('action') != 'review' and not turn.get('interaction')
                    and turn.get('has_subtitle') is not False and turn.get('restore_mode') != 'restore_av_no_dub'):
                overlapping = _recitation_cues(a, b, overlapping, fps, trims, locked_starts)
            protected.extend(remaining(a, b, overlapping))
            for sa,sb in overlapping:
                subtitled_isolation_edges.update((sa,sb))
    from resolve_course import load_protected_chanting_actions
    frozen = load_protected_chanting_actions(run, mode='frozen', edit=edit)
    if frozen:
        # The reviewed frozen boundaries have already been subtitle-trimmed.
        protected = [p for p in protected if not any(a<=p[0] and p[1]<=b for a,b in
                     [(mapped(t['start'],edit['deleted']),mapped(t['end'],edit['deleted']))
                      for t in turns if t.get('purpose') in ('mantra','tibetan_recitation')])]
        protected.extend(tuple(r['axis02_frames']) for r in frozen)
    protected=[tuple(r) for r in merge_ranges(protected)]
    protected += [tuple(r) for r in _filtered_marker_regions(snapshot['markers'], ignore_pre_speech_gaps=ignore_pre_speech_gaps)]
    at.update(subtitled_isolation_edges)
    visual_only_anchor_ids = set()
    for anc_path in (run/'reviews'/'anchors.json', run/'anchors.json'):
        if anc_path.is_file():
            try:
                anc_doc = load(anc_path)
                for row in anc_doc.get('anchors', []):
                    if isinstance(row, dict) and row.get('kind') in ('display', 'specific_gesture') and row.get('event_id'):
                        visual_only_anchor_ids.add(str(row['event_id']))
            except (OSError, ValueError, TypeError):
                pass
            break
    for frame, row in snapshot['markers'].items():
        cdata = str(row.get('customData') or '')
        m_name = str(row.get('name') or '')
        if ignore_pre_speech_gaps and (':no-dub-' in cdata or m_name.startswith('开口前空档')):
            continue
        if user_marker(row):
            at.add(int(frame))
            continue
        if cdata.startswith('long-video-resolve:anchor:'):
            ev_id = cdata[len('long-video-resolve:anchor:'):]
            if ev_id in visual_only_anchor_ids or row.get('color') == 'Purple':
                continue
            if ignore_pre_speech_gaps and (
                ev_id.startswith('no-dub-')
                or (row.get('color') == 'Pink' and (ev_id.endswith('-onset') or '开口' in str(row.get('name', ''))))
            ):
                continue
            at.add(int(frame))
    if ignore_pre_speech_gaps:
        # Prevent mathematical infeasibility when multiple burst/backchannel anchors land strictly
        # inside the exact same single subtitle cue:
        # 1) If multiple interior points fall in one cue, keep only the one nearest an edge.
        # 2) If a mid-cue backchannel (>0.25s after cue start) sits inside a cue while the next cue
        #    already has its own true boundary anchor in [sb, next_sa + 0.25s], drop the mid-cue blip.
        sub_rows = (snapshot.get('tracks') or {}).get('subtitle') or []
        protected_edges = {frame for pair in protected for frame in pair}
        fps_approx = float(fps)
        edge_tol_f = max(1, int(round(0.25 * fps_approx)))
        for idx_sr, sr in enumerate(sub_rows):
            sa, sb = int(sr['start']), int(sr['end'])
            interior = sorted(f for f in at if sa < f < sb and f not in protected_edges)
            if len(interior) > 1:
                keep_f = min(interior, key=lambda f: min(f - sa, sb - f))
                for drop_f in interior:
                    if drop_f != keep_f:
                        at.discard(drop_f)
                interior = [keep_f]
            if len(interior) == 1 and (interior[0] - sa) > edge_tol_f and idx_sr + 1 < len(sub_rows):
                next_sa = int(sub_rows[idx_sr + 1]['start'])
                if any(sb <= f2 <= next_sa + edge_tol_f for f2 in at):
                    at.discard(interior[0])
    at.update(frame for pair in protected for frame in pair)
    report=load(run/'anchor-report.json')
    dialogue=report.get('dialogue_boundary_frames', [])
    require(isinstance(dialogue,list) and all(type(frame) is int and str(frame) in snapshot['markers'] for frame in dialogue)
            and (not dialogue or report.get('dialogue_mode_coverage_verified') is True),
            '玩笑与讲法的切换锚点未与二号轴同版回读')
    at.update(dialogue)
    # These are audio limits, never the disposable interior marker hints above.
    for (s, e), (lo, hi) in trims.items():
        require(lo < hi, '念诵两侧没有可用的讲解时窗')
        if lo != s:
            at.add(lo)
        if hi != e:
            at.add(hi)
    if cue_trims is not None:
        cue_trims.extend([s, e, lo, hi] for (s, e), (lo, hi) in sorted(trims.items()))
    return sorted(at), sorted(set(protected))


def _mark_original_audio_adjustments(adjustments,scope,edit):
    """Distinguish original-audio restoration from real dubbing-rate warnings."""
    deleted=edit.get('deleted',[])
    spans=merge_ranges([(mapped(r['start'],deleted),mapped(r['end'],deleted))
                        for r in scope.get('turns',[]) if r.get('action')!='delete' and r.get('protected')
                        and (r.get('purpose') in ('mantra','tibetan_recitation')
                             or r.get('restore_mode')=='replace_av_keep_subtitle')])
    for adj in adjustments:
        a,b=adj['frames'];overlap=[(max(a,s),min(b,e)) for s,e in spans if a<e and s<b]
        if not overlap:continue
        adj.update(original_audio_frames=[list(r) for r in overlap],requires_original_av_restore=True)
        if sum(e-s for s,e in overlap)==b-a:
            adj.update(tier='original_audio',audio_handling='replace_av_keep_subtitle',
                       dubbing_rate_exempt=True,needs_fine_edit_review=False,
                       resolve_clip_color=None,resolve_marker_color=None)
        else:
            adj.update(audio_handling='mixed_original_and_dub',original_audio_overlap_requires_review=True)


def _covers(ranges, start, end):
    cursor = start
    for left, right in sorted(ranges):
        if left > cursor:
            break
        if right > cursor:
            cursor = right
        if cursor >= end:
            return True
    return False


def _merge_intervals(ranges):
    ordered = sorted((a, b) for a, b in ranges if a < b)
    if not ordered:
        return [], []
    merged = [[ordered[0][0], ordered[0][1]]]
    for a, b in ordered[1:]:
        if a <= merged[-1][1]:
            if b > merged[-1][1]:
                merged[-1][1] = b
        else:
            merged.append([a, b])
    return merged, [a for a, _ in merged]


def _covers_merged(merged, starts, start, end):
    if not merged:
        return False
    if start >= end:
        return _covers(merged, start, end)
    idx = bisect_right(starts, start) - 1
    return idx >= 0 and merged[idx][1] >= end


def _intersect_sorted_ranges(left, right):
    """Two-pointer intersection of two sorted (a, b) interval lists in O(N + M)."""
    out = []
    i = j = 0
    n_left, n_right = len(left), len(right)
    while i < n_left and j < n_right:
        a1, b1 = left[i]
        a2, b2 = right[j]
        lo = a1 if a1 >= a2 else a2
        hi = b1 if b1 <= b2 else b2
        if lo < hi:
            out.append((lo, hi))
        if b1 < b2:
            i += 1
        elif b2 < b1:
            j += 1
        else:
            i += 1
            j += 1
    return out


def _build_span_overlap_index(spans):
    ordered = sorted((a, b) for a, b in spans if a < b)
    starts = []
    max_ends = []
    cur_max = None
    for a, b in ordered:
        starts.append(a)
        if cur_max is None or b > cur_max:
            cur_max = b
        max_ends.append(cur_max)
    return ordered, starts, max_ends


def _has_span_overlap(index_tuple, start, end):
    ordered, starts, max_ends = index_tuple
    if not ordered or start >= end:
        return False
    hi = bisect_left(starts, end)
    lo = bisect_right(max_ends, start, 0, hi)
    return any(ordered[i][1] > start for i in range(lo, hi))


def _grouping_speech(run, edit, snapshot, source, speakers, constraints, fps):
    """Confirm rough semantic events; a display/ordinary camera cut is not a speech event."""
    scope = load(run/'scope.json')
    rows = [r for r in scope['turns'] if r['action'] != 'delete']
    actual = {}
    overlapping_roles = {cue.id:set() for cue in source}
    protected = set()
    for r in rows:
        left,right = [frame_ms(mapped(r[k],edit['deleted']),fps) for k in ('start','end')]
        roles = tuple(r.get('actual_speakers', []))
        qualified = r.get('role_confirmed') is True and len(roles)==1 and roles[0] not in ('unknown','none','multiple')
        for cue in source:
            if qualified and max(left,cue.start)<min(right,cue.end):
                overlapping_roles[cue.id].add(roles[0])
                if left <= cue.start < cue.end <= right:
                    actual[cue.id]=roles[0]
            if (qualified and roles==('lecturer',) and r.get('interaction') and
                    r.get('meaningful') is not False and r.get('purpose') not in ('laughter','applause','interpretation_coordination')
                    and max(left,cue.start)<min(right,cue.end)):
                protected.add(cue.id)
    for cid, roles in overlapping_roles.items():
        require(len(roles)<=1, f'字幕 {cid} 横跨两位已核实说话人；先按实际发声及定稿拆分，不能合并')
    for cid, role in actual.items():
        require(speakers.get(cid)==role, f'字幕 {cid} 所填说话人与粗剪原声角色不同')
    extras = constraints.get('single_sentence_turns', [])
    require(isinstance(extras,list), '逐句事件须为列表')
    for event in extras:
        require(isinstance(event,dict) and event.get('kind') in
                ('valid_interaction','playing_presentation_supplement') and event.get('confirmed') is True
                and event.get('evidence') and event.get('evidence_ref') in scope.get('evidence_files', {}),
                '逐句事件须有证据绑定的真实互动或播放中补充发言')
        left,right = checked_ranges([event.get('source_frames')], '逐句源帧')[0]
        ev = scope['evidence_files'][event['evidence_ref']]
        proof = load(bound_file(ev))
        require(proof.get('confirmed') is True
                and proof.get('baseline_fingerprint') == scope.get('baseline_fingerprint')
                and ev.get('baseline_fingerprint') == scope.get('baseline_fingerprint')
                and _covers([proof['reviewed_range']],left,right), '逐句源证据无法覆盖发言或版本不符')
        require(any(r['start']<=left<right<=r['end'] and r.get('role_confirmed') is True
                    and r.get('actual_speakers')==['lecturer'] and
                    (event['kind']=='playing_presentation_supplement' or r.get('interaction'))
                    for r in rows), '逐句事件未绑定真实讲者和同段粗剪发言')
        require(all(right <= a or b <= left for a,b in edit['deleted']), '逐句事件跨过已删原声')
        if event['kind']=='playing_presentation_supplement':
            shots = load(run/'scenes.json')['shots']
            require(proof.get('presentation_playback_verified') is True and
                    _covers([(q['start'],q['end']) for q in shots if q['class']=='insert'],left,right),
                    '只有核实正在播放的PPT/视频上、讲者真的补充讲话才逐句，不用普通换镜')
        m0,m1=[frame_ms(mapped(x,edit['deleted']),fps) for x in (left,right)]
        matched = [c.id for c in source if m0<c.end and c.start<m1]
        require(matched and all(speakers.get(cid)=='lecturer' for cid in matched), '逐句事件未对应讲者字幕')
        protected.update(matched)
    for cid in protected:
        require(speakers.get(cid)=='lecturer', f'逐句字幕 {cid} 需确认实际堪布发言，不得用画面猜身份')
    return rows, sorted(protected)


def _borrow_guard(run, course, edit, snapshot, fps, constraints, rough_turns, protected, group_rows, anchors, *, evidence_cache=None):
    """Build an on-demand guard; share physical evidence only within one fixed context."""
    evidence_cache = {} if evidence_cache is None else evidence_cache
    slot = evidence_cache.setdefault('borrow_guard', {})
    context_key = (str(Path(run).resolve()), str(Path(course).resolve()), str(fps),
                   id(edit), id(snapshot), id(rough_turns))
    if slot.get('context_key') != context_key:
        slot.clear()
        slot.update(context_key=context_key, context_objects=(edit, snapshot, rough_turns))
    cached = slot.setdefault('source', {})
    allowed_by_role = slot.setdefault('allowed_by_role', {})
    deleted_map = slot.get('deleted_map')
    if deleted_map is None:
        deleted_map = DeletedFrameMap(edit['deleted'])
        slot['deleted_map'] = deleted_map
    nominal = slot.get('nominal')
    if nominal is None:
        nominal = sorted((a, b) for a, b, _, track in edit['retained'] if track == 1)
        slot['nominal'] = nominal
    prot_points = sorted(protected['points'])
    prot_regions_idx = _build_span_overlap_index(protected['regions'])
    def check(index, start, old, proposal):
        group = group_rows[index]
        role = group['role']
        if group['cue_ids'][0] in anchors:
            return '此组从固定或人工确认的原声锚点开始，不得挪动。'
        # Check whether any protected point p satisfies start < p <= old.
        if prot_points:
            p_idx = bisect_right(prot_points, start)
            if p_idx < len(prot_points) and prot_points[p_idx] <= old:
                return '拟借区间跨固定锚点或说话人交接。'
        if _has_span_overlap(prot_regions_idx, start, old):
            return '拟借区间穿过已保护的声画、互动或不配音窗口。'
        borrow_windows = constraints.get('borrow_picture_windows_by_role') or constraints.get('picture_windows_by_role') or {}
        policy = borrow_windows.get(role, {})
        if not (policy.get('mode')=='on_screen' and policy.get('evidence_ref')
                and _covers(checked_ranges(policy.get('allowed_ranges_ms',[]), '已核画面'),start,old)
                and not any(start < b and a < old for a,b in
                            checked_ranges(policy.get('forbidden_ranges_ms',[]), '禁借画面'))):
            return '没有经核的该说话人在画说话时段，或包含禁借画面。'
        if slot.get('source_failure'):
            return slot['source_failure']
        if not cached:
            try:
                shots = load(run/'scenes.json')
                signal = load(run/'speech.json')
                manifest=load(course)
                source=manifest['source']
                course_hash=sha(course)
                if shots['course_sha256'] != course_hash:
                    slot['source_failure'] = '该语种没有同版粗剪源镜头、原声活动记录或说话人证据。'
                    return slot['source_failure']
                # Physical PCM/VAD belongs to the source audio, not the current
                # subtitle/course manifest. Keep the shared validator's legacy
                # course-hash fallback for caches lacking audio_binding.
                from interpretation_review import voiced_windows
                voiced_windows(signal, manifest, course_hash)
                # Full input frames are converted conservatively so a sub-frame silence edge never qualifies.
                sr = signal['sample_rate']
                def ceil_frame(samples):return math.ceil(Fraction(samples)*fps/sr)
                def floor_frame(samples):return math.floor(Fraction(samples)*fps/sr)
                voice=[(ceil_frame(a),floor_frame(b)) for a,b in signal['channels']['mix']['interval_samples']]
                lecturer_shots, _ = _merge_intervals(
                    (s['start'], s['end']) for s in shots['shots'] if s['class'] == 'lecturer'
                )
                voice_merged, _ = _merge_intervals(voice)
                cached.update(
                    voice=voice,
                    voice_merged=voice_merged,
                    shots=shots['shots'],
                    lecturer_shots=lecturer_shots,
                    source_path=str(Path(source['path']).resolve()),
                )
            except (OSError,KeyError,TypeError,ValueError,ZeroDivisionError):
                slot['source_failure'] = '缺少当前粗剪同源原声/V1 证据，不猜可借位置。'
                return slot['source_failure']
        if role not in allowed_by_role:
            role_turns, _ = _merge_intervals(
                (turn['start'], turn['end'])
                for turn in rough_turns
                if (turn.get('role_confirmed') is True
                    and turn.get('actual_speakers') == [role]
                    and not any(turn.get(k) for k in ('interaction', 'overlap', 'conflict', 'protected'))
                    and turn.get('action') == 'keep'
                    and turn.get('purpose') in ('speech', 'lecture'))
            )
            inter = _intersect_sorted_ranges(nominal, cached['lecturer_shots'])
            inter = _intersect_sorted_ranges(inter, role_turns)
            inter = _intersect_sorted_ranges(inter, cached['voice_merged'])
            allowed = [
                (frame_ms(deleted_map.map(x), fps), frame_ms(deleted_map.map(y), fps))
                for x, y in inter
            ]
            allowed_by_role[role] = _merge_intervals(allowed)
        if not _covers_merged(allowed_by_role[role][0], allowed_by_role[role][1], start, old):
            return '拟借区间并非连续同一实音说话人讲法镜头，或包含观众、PPT/中插、静默或保护片段。'
        tracks_cov = slot.get('tracks_coverage')
        if tracks_cov is None:
            source_path = cached['source_path']
            def verified_media(row):
                if row.get('path') != source_path or type(row.get('src')) is not int:
                    return False
                src = row['src']
                width = row['end'] - row['start']
                return (deleted_map.map(src) == row['start']
                        and deleted_map.map(src + width) == row['end']
                        and not deleted_map.overlaps_any(src, src + width))
            tracks = snapshot['tracks']
            video_cov = _merge_intervals(
                (frame_ms(q['start'], fps), frame_ms(q['end'], fps))
                for q in tracks.get('video', [])
                if q.get('track') == 1 and verified_media(q)
            )
            audio_cov = _merge_intervals(
                (frame_ms(q['start'], fps), frame_ms(q['end'], fps))
                for q in tracks.get('audio', [])
                if q.get('track') == 1 and verified_media(q)
            )
            v2_idx = _build_span_overlap_index(
                (frame_ms(row['start'], fps), frame_ms(row['end'], fps))
                for row in tracks.get('video', [])
                if row.get('track') == 2
            )
            tracks_cov = (video_cov, audio_cov, v2_idx)
            slot['tracks_coverage'] = tracks_cov
        video_cov, audio_cov, v2_idx = tracks_cov
        if not (_covers_merged(video_cov[0], video_cov[1], start, old)
                and _covers_merged(audio_cov[0], audio_cov[1], start, old)):
            return '二号实际画面或同期音轨未证实为同一原片的连续镜头，可能有补修或错位，不借时。'
        if _has_span_overlap(v2_idx, start, old):
            return '实际二号画面有 V2 观众/其他覆盖，不得借时。'
        return None
    return check


def _padded_trims(trims, padding_map):
    return [[padding_map.map_frame(a), padding_map.map_frame(b, side='before'),
             padding_map.map_frame(lo), padding_map.map_frame(hi, side='before')]
            for a, b, lo, hi in trims]


def padding_constraints(constraints,padding):
    """Map picture evidence without granting black frames to unrelated roles."""
    import copy
    from shared_padding import compile_padding_map
    pm = compile_padding_map(padding)
    fps = pm.rate
    out = copy.deepcopy(constraints)
    out['protected_ranges_ms'] = [[pm.map_ms(a), pm.map_ms(b, side='before')]
                                  for a, b in out.get('protected_ranges_ms', [])]
    entry_before_ms = [frame_ms(e['before_frame'], fps) for e in padding['entries']]
    safe_point_roles = {p['id']: p['role'] for p in padding['safe_points']}
    role_derived = defaultdict(list)
    for e in padding['entries']:
        derived_ms = [frame_ms(f, fps) for f in e['derived_frames']]
        seen_roles = set()
        for pid in e['safe_point_ids']:
            r = safe_point_roles.get(pid)
            if r is not None and r not in seen_roles:
                seen_roles.add(r)
                role_derived[r].append(derived_ms)
    for win_field in ('picture_windows_by_role', 'borrow_picture_windows_by_role'):
        for role, window in out.get(win_field, {}).items():
            for key in ('allowed_ranges_ms', 'forbidden_ranges_ms'):
                ranges = []
                for a, b in window.get(key, []):
                    lo = bisect_right(entry_before_ms, a)
                    hi = bisect_left(entry_before_ms, b)
                    cuts = entry_before_ms[lo:hi]
                    for left, right in zip([a, *cuts], [*cuts, b]):
                        ranges.append([pm.map_ms(left), pm.map_ms(right, side='before')])
                window[key] = ranges
            if role in role_derived:
                for span in role_derived[role]:
                    window['allowed_ranges_ms'].append(list(span))
            window['allowed_ranges_ms'].sort()
    return out


def team_merge(course, run, team_path, review_path, *, library_root=None, language_code=None, team_version=None, language_profiles=None, subtitle_archive=None, archive_course_key=None, padding_plan_path=None, timing_mode=None, moderate_max_ratio=None, master_groups_path=None):
    manifest, rough, edit, snapshot, chinese, binding = context(course, run)
    review = load(review_path)
    require(sum(item is not None for item in (team_path,library_root,subtitle_archive))==1,
            '团队定稿文件、库或字幕 ZIP 入口须三选一')
    original = chinese.read_bytes()
    original_cues=parse(original).cues
    padding=None
    padding_map=None
    if padding_plan_path is not None:
        from shared_padding import compile_padding_map,validate_plan
        padding=validate_plan(load(padding_plan_path),binding)
        require(padding['source_frames']==edit['frames'] and Fraction(padding['rate'])==Fraction(manifest['source']['rate']),
                '共同补黑与本版二号帧数/帧率不符')
        padding_map=compile_padding_map(padding,binding)
    if subtitle_archive is not None:
        from subtitle_archive import select
        team = select(subtitle_archive, archive_course_key, language_code, original, binding, team_version)
        provenance = team['archive_selection']
        checksum = provenance['sha256']
    elif library_root is not None:
        from translation_library import select
        team = select(library_root, binding, language_code, team_version)
        provenance = team['library_manifest']
        checksum = provenance['sha256']
    else:
        team, checksum = load(team_path), sha(team_path)
        provenance = record(team_path,checksum)
    require(team.get('binding') == binding and team.get('status') == 'approved-final'
            and team.get('version') and review.get('team_manifest_sha256') == checksum, '团队定稿来源或审定版本无效')
    language, code = safe(team['language']), team['language_code']
    if padding is not None:
        routing=load(run/'base-groups.json')
        require(routing['binding']==binding and routing['padding_plan']==record(padding_plan_path)
                and code in routing['groups']['padded']['language_codes'],
                '只有缺时语种可使用本批唯一补黑映射')
    source = original_cues
    target = team['target'] if subtitle_archive is not None else parse(bound_file(team['srt']).read_bytes()).cues
    ids = team.get('target_ids_by_source', {c.id:c.id for c in source})
    require(set(ids) == {c.id for c in source} and [ids[c.id] for c in source] == [c.id for c in target],
            '外部逐条定稿与原中文编号、顺序或覆盖不符')
    if source and target:
        dup_zh = sum(
            1 for s, t in zip(source, target)
            if len(t.lines) > len(s.lines)
            and [' '.join(x.split()) for x in t.lines[-len(s.lines):]] == [' '.join(x.split()) for x in s.lines]
        )
        require(
            dup_zh < max(1, int(len(source) * 0.5)),
            f'目标语输入疑似双语 SRT（{dup_zh}/{len(source)} 条尾部重复包含中文原句），会导致中文双写且语速虚高；'
            f'请传入纯目标语 SRT 或改用 batch_merge.py 自动剥离中文行',
        )
    if padding is not None:
        original=padding_map.remap_srt(original)
        source=parse(original).cues
    bilingual, layout = translate(original, {
        'source_sha256':__import__('hashlib').sha256(original).hexdigest(), 'source_language':'zh', 'target_language':code,
        'translations':{c.id:list(t.lines) for c,t in zip(source,target)}})
    _bilingual_cache = {}
    def _bilingual_parsed():
        if 'cues' not in _bilingual_cache:
            cues_b = recitation_windows(parse(bilingual['bilingual']).cues, trims, fps, fixed_ms)
            _bilingual_cache['cues'] = cues_b
            _bilingual_cache['targets'] = {c.id: c for c in cues_b}
        return _bilingual_cache['cues'], _bilingual_cache['targets']
    fps = Fraction(manifest['source']['rate'])
    early_timing_mode = timing_mode or review.get('timing_mode') or 'shared-padding'
    trims = []
    fixed, _ = subtitle_boundaries(
        run, edit, snapshot, rough.get('insert_boundaries', []),
        ignore_pre_speech_gaps=(padding is None and early_timing_mode == 'no-black-escalate'),
        cue_trims=trims,
    )
    fixed_ms = [frame_ms(f,fps) for f in fixed]
    original_cues = recitation_windows(original_cues, trims, fps, fixed_ms)
    if padding is None:
        source = original_cues
    elif trims:
        trims = _padded_trims(trims, padding_map)
        source = recitation_windows(source, trims, fps, [frame_ms(padding_map.map_frame(f), fps) for f in fixed])
    regions = [[frame_ms(a,fps),frame_ms(b,fps)] for a,b in _filtered_marker_regions(
        snapshot['markers'], ignore_pre_speech_gaps=(padding is None and early_timing_mode == 'no-black-escalate'))]
    if master_groups_path is not None:
        mg_doc = load(Path(master_groups_path))
        mg_rows = mg_doc.get('groups') if isinstance(mg_doc, dict) else mg_doc
        require(isinstance(mg_rows, list) and mg_rows, '中文主块文件缺少有效 groups 列表')
        # Verify Chinese-master binding & ST1 start-frame vector BEFORE per-language delivery (fail fast!)
        if isinstance(mg_doc, dict):
            mg_bind = mg_doc.get('binding') if isinstance(mg_doc.get('binding'), dict) else {}
            if mg_bind.get('edit_sha256') and (run / 'edit.json').is_file():
                require(
                    mg_bind['edit_sha256'] == sha(run / 'edit.json'),
                    f'中文主块 edit_sha256 版本漂移：{mg_bind["edit_sha256"]} != {sha(run / "edit.json")}',
                )
            cur_orig_sha = __import__('hashlib').sha256(original).hexdigest()
            if mg_bind.get('source_srt_sha256') and padding is None:
                require(
                    mg_bind['source_srt_sha256'] == cur_orig_sha,
                    f'中文主块 ST1 源字幕哈希漂移：{mg_bind["source_srt_sha256"]} != {cur_orig_sha}',
                )
            if isinstance(mg_doc.get('st1_start_frames'), list) and padding is None:
                source_by_id_chk = {str(c.id): c for c in source}
                cur_vec = [
                    round(Fraction(source_by_id_chk[str(g['cue_ids'][0])].start) * fps / 1000)
                    for g in mg_rows
                    if g.get('cue_ids') and str(g['cue_ids'][0]) in source_by_id_chk
                ]
                require(
                    len(cur_vec) == len(mg_doc['st1_start_frames'])
                    and all(abs(int(a) - int(b)) <= 1 for a, b in zip(cur_vec, mg_doc['st1_start_frames'])),
                    '中文主块 ST1 起帧向量与当前中文源字幕不一致，禁止错位套用',
                )
        source_by_id_mg = {str(c.id): c for c in source}
        for idx_mg, g in enumerate(mg_rows):
            require(
                g.get('sentence_reviewed') is not False and not g.get('review_issues'),
                f'中文主块第 {idx_mg + 1} 块未通过句尾/边界校验（review_issues={g.get("review_issues")}），拒绝自动放行',
            )
            if padding is None and g.get('start_ms') is not None and g.get('cue_ids'):
                first_cid = str(g['cue_ids'][0])
                if first_cid in source_by_id_mg:
                    mg_f = round(Fraction(int(g['start_ms'])) * fps / 1000)
                    src_f = round(Fraction(source_by_id_mg[first_cid].start) * fps / 1000)
                    require(
                        abs(mg_f - src_f) <= 2,
                        f'中文主块第 {idx_mg + 1} 块起帧({mg_f})与当前 ST1 首字幕({src_f})偏差超限',
                    )
        review = dict(review)
        review['groups'] = [
            {
                'cue_ids': list(g['cue_ids']),
                'sentence_reviewed': True,
                'evidence': g.get('evidence') or '按中文主块完整句尾对齐跟随。',
                **({'duration_exception_reason': g['duration_exception_reason']} if g.get('duration_exception_reason') else {}),
            }
            for g in mg_rows
        ]
        review['lock_master_groups'] = True
        review['coalesce_paragraphs'] = False
    adopted_version=safe(team['version']+('-base-'+padding['plan_sha256'][:12] if padding is not None else ''))
    directory = run/'languages'/language/adopted_version

    policy=None
    def warn(rows, inherited=None):
        if inherited is not None:
            from resolve_revision import digest
            adopt(directory/f'inherit-preview-{sha(review_path)}-{digest(inherited.decode("utf-8"))}.srt', inherited)
        known={c.id:c for c in source}
        targets=None
        for row in rows:
            row['language'],row['language_code']=language,code
            selected=[known[cid] for cid in row.get('source_cue_ids',[]) if cid in known]
            if selected and not row.get('timecode'):
                row.update(start_ms=selected[0].start,end_ms=selected[-1].end,
                           timecode=stamp(selected[0].start),end_timecode=stamp(selected[-1].end))
            if selected and policy is not None and 'actual_rate' not in row:
                from subtitles import count_units,partition
                if targets is None:
                    _, targets = _bilingual_parsed()
                units=sum(count_units(partition(targets[c.id],layout['layout'])[0],policy['counter']) for c in selected)
                a,b=row.get('start_ms',selected[0].start),row.get('end_ms',selected[-1].end)
                frames=round(Fraction(b)*fps/1000)-round(Fraction(a)*fps/1000)
                row.update(units=units,minimum_rate=policy['rate'],actual_rate=float(Fraction(units*60)*fps/frames) if frames>0 else 0)
            when = row.get('timecode') or '分组配置'
            if row.get('end_timecode'):
                when += ' 至 ' + row['end_timecode']
            row['message']=f"{language} {when}：{row['reason']}"
            if 'actual_rate' in row:row['message']+=f"；实际 {row['actual_rate']:.3f}，最低 {row['minimum_rate']} 有效单位/分钟"
        from resolve_revision import digest
        out=directory/f'merge-warnings-{sha(review_path)}-{digest(rows)}.json'
        adopt(out,{'status':'needs-review','must_notify_user':True,'binding':binding,'language':language,
                   'language_code':code,'warnings':rows,'approved_merge_ready':False})
        return {'path':str(out),'status':'needs-review','must_notify_user':True,'warnings':rows}
    if load(run/'anchor-report.json').get('dialogue_mode_coverage_verified') is not True:
        return warn([{'code':'dialogue_boundary_review','reason':'二号缺少同版原声＋画面语境的玩笑／正式讲法切换审查，先补锚点回执再进行新分组'}])
    try:
        profile_path = language_profiles or course_temporary_path(manifest,'合并字幕','language-profiles.json')
        configured = review.get('language_policy')
        if language_profiles is not None or profile_path.is_file():
            profiles = load(profile_path)
            require(isinstance(profiles,dict), '多语种配置表须按语种代码分项')
            stored = profiles.get(code.lower())
            if stored is not None:
                require(configured is None or language_policy(code,configured)==language_policy(code,stored),
                        '本轮配置和项目已确认语种配置冲突')
                configured = stored
        policy = language_policy(code, configured)
    except (OSError,ValueError,ZeroDivisionError) as exc:
        return warn([{'code':'language_policy','reason':str(exc)}])
    require(all('start_ms' not in g for g in review['groups']), '组首调整须登记在本语种借时计划')
    constraints = dict(review['merge_constraints'], protected_ranges_ms=regions)
    rough_turns, mandatory = _grouping_speech(run,edit,snapshot,original_cues,constraints.get('speakers_by_cue',{}),constraints,fps)
    constraints['single_sentence_cue_ids']=mandatory
    from merge_policy import resolve_acoustic_anchor_bindings
    raw_acoustic_bindings = review.get('acoustic_anchor_bindings', [])
    orig_ac = resolve_acoustic_anchor_bindings(original_cues, raw_acoustic_bindings, str(fps))
    orig_onset_by_cue = (
        orig_ac['onset_by_cue']
        if not orig_ac['errors']
        else {
            row['cue_id']: int(row['onset_ms'])
            for row in (raw_acoustic_bindings or [])
            if isinstance(row, dict) and isinstance(row.get('cue_id'), str) and type(row.get('onset_ms')) is int
        }
    )
    guard_constraints=constraints;guard_points=set(fixed_ms)|set(review.get('anchors_ms',{}).values())|set(orig_onset_by_cue.values())
    guard_points.update(orig_onset_by_cue.get(c.id, c.start) for i,c in enumerate(original_cues) if not i or
                        constraints['speakers_by_cue'][c.id]!=constraints['speakers_by_cue'][original_cues[i-1].id])
    orig_cues_by_frame = defaultdict(list)
    for c in original_cues:
        orig_cues_by_frame[round(Fraction(c.start)*fps/1000)].append(c)
    original_anchor_bindings=[{'cue_id':c.id,'frame':frame} for frame in fixed for c in orig_cues_by_frame.get(frame, ())]
    if padding is not None:
        fixed=[padding_map.map_frame(f) for f in fixed];fixed_ms=[frame_ms(f,fps) for f in fixed]
        regions=[[padding_map.map_ms(a),padding_map.map_ms(b,side='before')] for a,b in regions]
        constraints=padding_constraints(constraints,padding)
    acoustic_anchor_bindings = review.get('acoustic_anchor_bindings', [])
    if padding is not None and acoustic_anchor_bindings:
        acoustic_anchor_bindings = [
            {**row, 'axis02_frame': padding_map.map_frame(row['axis02_frame']),
             'onset_ms': frame_ms(padding_map.map_frame(row['axis02_frame']), fps)}
            if isinstance(row, dict) and type(row.get('axis02_frame')) is int else row
            for row in acoustic_anchor_bindings
        ]
    acoustic_bound_cues = {
        row['cue_id'] for row in acoustic_anchor_bindings
        if isinstance(row, dict) and isinstance(row.get('cue_id'), str)
    }
    source_cues_by_frame = orig_cues_by_frame if padding is None else defaultdict(list)
    if padding is not None:
        for cue in source:
            source_cues_by_frame[round(Fraction(cue.start)*fps/1000)].append(cue)
    anchor_bindings=[]
    for frame in fixed:
        matches=source_cues_by_frame.get(frame, ())
        if len(matches)>1:
            return warn([{'code':'ambiguous_anchor_cue','source_cue_ids':[c.id for c in matches],
                          'anchor_frame':frame,'reason':'同版二号锚点对应多条同帧起声字幕；Agent须先核准具体句子，不按行号猜绑定。'}])
        if matches and matches[0].id not in acoustic_bound_cues:
            anchor_bindings.append({'cue_id':matches[0].id,'frame':frame,'event_id':f'axis02:{frame}'})
    common = {'source_sha256':layout['output_sha256']['bilingual'], 'target_language':code,
              'layout':layout['layout'], 'language_policy':policy,
              'groups':review['groups'], 'anchors_ms':({cid:padding_map.map_ms(value) for cid,value in review.get('anchors_ms',{}).items()}
                                                     if padding is not None else review.get('anchors_ms', {})),
              'fixed_anchor_points_ms':fixed_ms, 'anchor_bindings':anchor_bindings,
              **({'recitation_trims': trims} if trims else {}),
              'acoustic_anchor_bindings':acoustic_anchor_bindings,
              'merge_constraints':constraints,'frame_rate':str(fps)}
    from regroup import regroup_failed
    from resolve_revision import digest
    original_groups=common['groups']
    common['regroup_boundaries']=review.get('regroup_boundaries',[])
    end_limit=frame_ms(padding['frames'] if padding is not None else edit['frames'],fps)
    seams=review.get('required_gaps_after_source_cue',{})
    borrow_input=review.get('borrow_by_group',{})
    require(isinstance(seams,dict) and isinstance(borrow_input,dict),'组间距/借时须为对象')
    require(not review.get('minimum_gap_ms') or seams,'旧全局组间距须改成按本语种列出指定组尾')
    require(set(seams)<={g['cue_ids'][-1] for g in original_groups[:-1]},'期望组间距只能落在非末组结束字幕')
    for value in seams.values():
        require(isinstance(value,dict) and type(value.get('minimum_gap_ms')) is int and value['minimum_gap_ms']>0
                and isinstance(value.get('evidence'),str) and value['evidence'].strip(),'指定组间距须有正整数毫秒和依据')
    # Proposals are identified by their source cues, never by new output row numbers.
    proposed={tuple(original_groups[int(k)-1]['cue_ids']):value for k,value in borrow_input.items()
              if k.isdigit() and 0<int(k)<=len(original_groups)}
    require(len(proposed)==len(borrow_input),'未知借时组')
    if padding is not None:
        # Reviewed proposals refer to original 02, just like anchors. Move their
        # window through the common map once; never reinterpret old ms as new.
        import copy
        proposed=copy.deepcopy(proposed)
        for proposal in proposed.values():
            if not isinstance(proposal,dict):continue
            if type(proposal.get('start_ms')) is int:proposal['start_ms']=padding_map.map_ms(proposal['start_ms'])
            window=proposal.get('available_picture_ms')
            if isinstance(window,list) and len(window)==2 and all(type(v) is int for v in window):
                proposal['available_picture_ms']=[padding_map.map_ms(v) for v in window]
    cur_ac = resolve_acoustic_anchor_bindings(source, acoustic_anchor_bindings, str(fps))
    cur_onset_by_cue = (
        cur_ac['onset_by_cue']
        if not cur_ac['errors']
        else {
            row['cue_id']: int(row['onset_ms'])
            for row in (acoustic_anchor_bindings or [])
            if isinstance(row, dict) and isinstance(row.get('cue_id'), str) and type(row.get('onset_ms')) is int
        }
    )
    points=set(fixed_ms)|set(common['anchors_ms'].values())|set(cur_onset_by_cue.values())
    points.update(cur_onset_by_cue.get(c.id, c.start) for i,c in enumerate(source) if not i or
                  constraints['speakers_by_cue'][c.id]!=constraints['speakers_by_cue'][source[i-1].id])
    protected_context={'points':points,'regions':regions};evidence_cache={}
    padding_derived_idx = (
        _build_span_overlap_index(
            (frame_ms(addition['derived_frames'][0], fps), frame_ms(addition['derived_frames'][1], fps))
            for addition in padding['entries']
        )
        if padding is not None else None
    )
    def joint_guard(group,start,old,proposal):
        row={'role':constraints['speakers_by_cue'][group['cue_ids'][0]],'cue_ids':group['cue_ids']}
        if padding is not None:
            if _has_span_overlap(padding_derived_idx, start, old):
                return '借时不能把配音提前进补画或黑屏段；新增时长只承接已核定句子。'
            start,old=padding_map.inverse_ms(start),padding_map.inverse_ms(old)
        guard=_borrow_guard(run,course,edit,snapshot,fps,guard_constraints,rough_turns,
                            {'points':guard_points,'regions':guard_constraints['protected_ranges_ms']},[row],review.get('anchors_ms',{}),evidence_cache=evidence_cache)
        return guard(0,start,old,proposal)
    # Bind local timing reuse to physical evidence and actual adopted-axis context.
    # These are small metadata files; never decode or hash the source movie here.
    evidence_files={}
    for name in ('scenes.json','speech.json','scope.json','anchor-report.json'):
        path=run/name
        evidence_files[name]=sha(path) if path.is_file() else None
    scope_path=run/'scope.json'
    if scope_path.is_file():
        for name,ref in load(scope_path).get('evidence_files',{}).items():
            if not isinstance(ref,dict) or not ref.get('path'):continue
            path=Path(ref['path']);info=path.stat() if path.is_file() else None
            evidence_files['scope:'+name]={'reference':ref,'file_identity':
                [info.st_size,info.st_mtime_ns] if info else None}
    resolved_timing_mode = timing_mode or review.get('timing_mode') or 'shared-padding'
    require(resolved_timing_mode in ('no-black-escalate', 'shared-padding'), '未知调时模式；仅支持 no-black-escalate 或 shared-padding')
    eff_moderate_max_ratio = float(moderate_max_ratio if moderate_max_ratio is not None else review.get('moderate_max_ratio', 1.25))
    require(eff_moderate_max_ratio >= 1.0, '适度提速上限倍率须大于等于 1.0')
    lock_master_groups = bool(review.get('lock_master_groups', False))
    if padding is None and resolved_timing_mode == 'no-black-escalate' and review.get('coalesce_paragraphs', True) and not lock_master_groups:
        from merge_policy import resolve_acoustic_anchor_bindings
        _b_cues, _b_targets = _bilingual_parsed()
        _ac_res = resolve_acoustic_anchor_bindings(_b_cues, acoustic_anchor_bindings, common.get('frame_rate'))
        if not _ac_res['errors']:
            def _coal_guard(role_i, s_ms, e_ms, g_obj):
                return not interaction_segment_errors(role_i, s_ms, e_ms, g_obj.get('voice_track'), g_obj.get('lip_sync_subject'), constraints)
            common['groups'] = coalesce_reviewed_groups(
                common['groups'], _b_targets, layout['layout'], policy,
                constraints['speakers_by_cue'], points, regions,
                seams=seams, mandatory_ids=mandatory, acoustic=_ac_res, window_guard=_coal_guard,
            )
    regroup_key=digest({'review':sha(review_path),'input':layout['output_sha256']['bilingual'],
                        'policy':policy,'context':common,'end_limit':end_limit,'seams':seams,
                        'timing_mode':resolved_timing_mode,'moderate_max_ratio':eff_moderate_max_ratio,
                        'lock_master_groups':lock_master_groups,
                        'evidence':evidence_files,'axis':snapshot,'edit':edit,'rough_turns':rough_turns,
                        'code':{name:sha(Path(__file__).with_name(name)) for name in
                                ('regroup.py','borrow_timing.py','delivery_plan.py','merge_policy.py','subtitles.py',
                                 'interpretation_review.py','speech_evidence.py')}})
    regroup_path=directory/f'auto-regroup-{regroup_key}.json'
    if lock_master_groups:
        regroup_report={'failed_groups':[],'unresolved':[],'borrow_applied':[]}
    elif regroup_path.is_file():
        saved=load(regroup_path)
        require(saved['key']==regroup_key,'重分组缓存版本不符')
        common['groups'],regroup_report=saved['groups'],saved['audit']
    else:
        common['groups'],regroup_report=regroup_failed(bilingual['bilingual'],common,policy,seams,end_limit,
                                                       safety_check=joint_guard,movable=proposed)
        if regroup_report['failed_groups']:
            adopt(regroup_path,{'key':regroup_key,'groups':common['groups'],'audit':regroup_report})
    try:
        inherited, notes = merge(bilingual['bilingual'], {**common, 'mode':'inherit'})
    except ValueError as exc:
        # An inherited-window preview is not the target-language timing verdict.
        # The final rate-mode merge below still applies every semantic/protection gate.
        inherited=None;_,targets=_bilingual_parsed()
        rows=[{'cue_ids':g['cue_ids'],'start_ms':g.get('start_ms',common['anchors_ms'].get(g['cue_ids'][0],cur_onset_by_cue.get(g['cue_ids'][0],targets[g['cue_ids'][0]].start))),
               'units':sum(count_units(partition(targets[cid],layout['layout'])[0],policy['counter']) for cid in g['cue_ids'])}
              for g in common['groups']]
    else:rows=notes['groups']
    borrow={str(i+1):proposed[tuple(g['cue_ids'])] for i,g in enumerate(common['groups']) if tuple(g['cue_ids']) in proposed}
    end_limit = frame_ms(padding['frames'] if padding is not None else edit['frames'], fps)
    seams=review.get('required_gaps_after_source_cue', {})
    require(isinstance(seams,dict) and isinstance(borrow,dict), '组间距/借时须为对象')
    # A blanket old gap threshold cannot designate where a pause is needed.
    group_ends={r['cue_ids'][-1]:i for i,r in enumerate(rows[:-1])}
    require(set(seams)<=set(group_ends), '期望组间距只能落在非末组结束字幕')
    gap_by_index={}
    for cid,v in seams.items():
        gap_by_index[group_ends[cid]]=v['minimum_gap_ms']
    require(set(borrow)<={str(i+1) for i in range(len(rows))}, '未知借时组')
    for r in rows:
        r['role']=constraints['speakers_by_cue'][r['cue_ids'][0]]
        r['rate']=policy['rate']
    guard = (lambda i,a,b,p:joint_guard(common['groups'][i],a,b,p)) if padding is not None else _borrow_guard(
        run,course,edit,snapshot,fps,constraints,rough_turns,protected_context,rows,common['anchors_ms'],evidence_cache=evidence_cache)
    if lock_master_groups and padding is None and resolved_timing_mode == 'no-black-escalate':
        starts = [r['start_ms'] for r in rows]
        used, warnings = [], []
        for i, r in enumerate(rows):
            end_i = starts[i] + expected_duration(r['units'], policy['rate'])
            nxt_i = starts[i + 1] - gap_by_index.get(i, 0) if i + 1 < len(rows) else end_limit
            hard_hi_i = min([end_limit, *[p for p in points if p > starts[i]], *[a for a, _ in regions if a > starts[i]]])
            if end_i > min(nxt_i, hard_hi_i):
                warnings.append({'group': str(i + 1), 'source_cue_ids': r['cue_ids'], 'timecode': stamp(starts[i]),
                                 'start_ms': starts[i], 'end_ms': end_i, 'end_timecode': stamp(end_i),
                                 'code': 'borrow_insufficient', 'reason': '按中文主块锁起点，该块需提速塞回本块时窗。'})
    else:
        starts, used, warnings = planned_rate_windows(rows,gap_by_index,borrow,points,end_limit,guard,auto=True)
    used=regroup_report.get('borrow_applied',[])+used
    for i,r in enumerate(rows):
        end=starts[i]+expected_duration(r['units'],policy['rate'])
        g=common['groups'][i]
        # Check fitted production windows against the restrictions beyond the scene cut.
        issues=interaction_segment_errors(r['role'],starts[i],end,g.get('voice_track'),g.get('lip_sync_subject'),constraints)
        if any(starts[i] < right and left < end for left,right in regions):
            issues.append('拟配音范围触及不配音或需保护的互动原声')
        if end-starts[i]>policy['check_duration_ms'] and not g.get('duration_exception_reason'):
            issues.append('按本语种语速计算超过本语种分组时长')
        if issues and not any(x['group']==str(i+1) for x in warnings):
            warnings.append({'group':str(i+1),'source_cue_ids':r['cue_ids'],'timecode':stamp(r['start_ms']),
                             'start_ms':r['start_ms'],'end_ms':end,'end_timecode':stamp(end),'code':'fitted_group_protection', 'reason':'；'.join(issues)})
    effective_rates = [None] * len(rows)
    rate_tiers = [None] * len(rows)
    rate_adjustments = []
    if warnings:
        for row in warnings:
            recovery=[r for r in regroup_report['unresolved'] if set(row.get('source_cue_ids',[])) & set(r['source_cue_ids'])]
            if recovery:row['local_recovery']=recovery
        # A measured, semantically checked proposal is distinct from a passed merge.
        # It lets the supervisor collect every language before making one common base.
        def _is_measured_padding_warning(w):
            if w.get('code') in ('borrow_insufficient','unusable_rate_window','gap_still_tight','borrow_missing'):
                return True
            if lock_master_groups and w.get('code') == 'fitted_group_protection':
                return True
            if w.get('code') == 'borrow_unsafe' and w.get('failure_kind') == 'fixed_boundary':
                rec = w.get('local_recovery') or []
                w_cues = w.get('source_cue_ids') or []
                if (rec and w_cues and all(
                        r.get('code') == 'fixed_rate_interval_capacity'
                        and set(w_cues) <= set(r.get('source_cue_ids') or [])
                        and (
                            (r.get('source_cue_ids') or []) == w_cues
                            or (isinstance(r.get('boundary_ms'), list) and len(r['boundary_ms']) == 2 and r['boundary_ms'][1] < end_limit)
                        )
                        for r in rec)):
                    return True
            return False
        if padding is None and resolved_timing_mode == 'no-black-escalate' and all(_is_measured_padding_warning(w) for w in warnings):
            def _esc_window_guard(idx, s_ms, e_ms):
                g_i = common['groups'][idx]
                r_i = rows[idx]
                return not interaction_segment_errors(r_i['role'], s_ms, e_ms, g_i.get('voice_track'), g_i.get('lip_sync_subject'), constraints)
            try:
                starts, effective_rates, rate_tiers, rate_adjustments = resolve_no_black_escalation(
                    rows, starts, gap_by_index, points, regions, end_limit, fps,
                    moderate_max_ratio=eff_moderate_max_ratio, window_guard=_esc_window_guard,
                    lock_starts=lock_master_groups)
                for adj in rate_adjustments:
                    adj['frames'] = [round(Fraction(adj['start_ms']) * fps / 1000), round(Fraction(adj['end_ms']) * fps / 1000)]
                warnings = []
            except ValueError as exc:
                return warn([{'code':'no_black_escalation_failed','reason':str(exc)}], inherited)
    if warnings:
        result=warn(warnings,inherited)
        if padding is None and all(_is_measured_padding_warning(w) for w in warnings):
            from merge_policy import boundary_errors,validate_sentence_groups,resolve_acoustic_anchor_bindings
            parsed_cues, targets = _bilingual_parsed()
            resolved_ac=resolve_acoustic_anchor_bindings(parsed_cues,acoustic_anchor_bindings,common.get('frame_rate'))
            try:
                require(not resolved_ac['errors'],'声学锚点绑定无效')
                validate_sentence_groups(common['groups'],targets,mandatory,constraints.get('sentence_ids_by_cue',{}))
                proposed_groups=[]
                for g in common['groups']:
                    cs=[targets[c] for c in g['cue_ids']]
                    start=resolved_ac['onset_by_cue'].get(cs[0].id,cs[0].start)
                    end=resolved_ac['tail_clamps'].get(cs[-1].id,cs[-1].end)
                    require(not boundary_errors(g['cue_ids'],start,end,targets,constraints['speakers_by_cue'],points,regions,acoustic=resolved_ac),'分组语义或保护边界未结清')
                    lines=[line for c in cs for line in partition(c,layout['layout'])[0]]
                    units=count_units(lines,policy['counter']);need=expected_duration(units,policy['rate'])
                    require(need<=policy['check_duration_ms'] or g.get('duration_exception_reason'),'先按完整句核准分组，不用补黑绕过120秒')
                    proposed_groups.append(dict(g,start_ms=g.get('start_ms',start),end_ms=end,units=units,required_ms=need,target_lines=lines))
                bilingual_path=directory/('measured-'+layout['output_sha256']['bilingual']+'.srt')
                adopt(bilingual_path,bilingual['bilingual'])
                measurement={'status':'needs-shared-padding','approved_merge_ready':False,'validated_grouping':True,
                    'binding':binding,'language':language,'language_code':code,'speech_policy':policy,'team_version':team['version'],
                    'groups':proposed_groups,'group_review':record(review_path),'team_manifest':provenance,
                    'fixed_anchor_points_ms':fixed_ms,'source':record(chinese),'warnings':warnings,
                    **({'acoustic_anchor_bindings':acoustic_anchor_bindings} if acoustic_anchor_bindings else {}),
                    'bilingual_sha256':layout['output_sha256']['bilingual'],'bilingual_source':record(bilingual_path),
                    'target_line_counts':layout['layout']['target_line_counts']}
                target=directory/('padding-measurement-'+digest(measurement)+'.json');adopt(target,measurement)
                return {**result,'status':'needs-shared-padding','measurement':record(target),**measurement,'path':str(target)}
            except ValueError:pass
        return result
    groups=[dict(g,role=r['role'],
                 **({'start_ms':starts[i]} if starts[i]!=r['start_ms'] else {}),
                 **({'effective_rate':effective_rates[i],'rate_tier':rate_tiers[i]} if effective_rates[i] is not None else {}))
            for i,(g,r) in enumerate(zip(common['groups'],rows))]
    try:
        result, report = merge(bilingual['bilingual'], {**common, **policy, 'mode':'rate', 'groups':groups,
                                                        'end_limit_ms':end_limit})
    except ValueError as exc:
        return warn([{'source_cue_ids':g['cue_ids'],'reason':str(exc),'code':'final_group_timing'} for g in groups],inherited)
    cues = parse(result).cues
    failures=rate_failures(cues,policy,report['layout']['target_line_counts'],fps,language)
    if failures:return warn(failures,inherited)
    for cue,group in zip(cues,report['groups'],strict=True):
        frames=[round(Fraction(cue.start)*fps/1000),round(Fraction(cue.end)*fps/1000)]
        group.update(frames=frames,actual_frame_rate=float(Fraction(group['units']*60)*fps/(frames[1]-frames[0])))
    if rate_adjustments:
        by_gid={c.id:(c,g) for c,g in zip(cues,report['groups'],strict=True)}
        for adj in rate_adjustments:
            c_obj, g_obj = by_gid[adj['group']]
            adj['start_ms'] = c_obj.start
            adj['end_ms'] = c_obj.end
            adj['timecode'] = stamp(c_obj.start)
            adj['end_timecode'] = stamp(c_obj.end)
            adj['frames'] = g_obj['frames']
            adj['actual_frame_rate'] = round(g_obj['actual_frame_rate'], 3)
            adj['actual_speedup_ratio'] = round(g_obj['actual_frame_rate'] / float(policy['rate']), 4)
            if adj['tier'] in ('moderate_rate_up', 'forced_fit_for_fine_edit'):
                if adj['actual_speedup_ratio'] > eff_moderate_max_ratio + 1e-9:
                    adj['tier'] = 'forced_fit_for_fine_edit'
                    adj['needs_fine_edit_review'] = True
                    adj['resolve_clip_color'] = 'Chocolate'
                    adj['resolve_marker_color'] = None
        if padding is None and (run/'scope.json').is_file():
            _mark_original_audio_adjustments(rate_adjustments,load(run/'scope.json'),edit)
            for adj in rate_adjustments:
                if adj.get('audio_handling'):
                    by_gid[adj['group']][1]['audio_handling']=adj['audio_handling']
    require(all(cues[i+1].start-cues[i].end >= gap for i,gap in gap_by_index.items()), '采用时间窗低于指定组间距')
    output = merged_caption_path(manifest,language,adopted_version)
    if inherited is not None:adopt(directory/'inherit.srt', inherited)
    adopt(output, result)
    receipt = {'binding':binding,'language':language,'language_code':code,'team_version':adopted_version,
               'srt':record(output, report['output_sha256']['output']), 'groups':report['groups'],
               'target_line_counts':report['layout']['target_line_counts'],
               'fixed_anchor_points_ms':fixed_ms,'anchor_bindings':anchor_bindings,'acoustic_anchor_bindings':acoustic_anchor_bindings,
               'team_manifest':provenance, 'group_review':record(review_path),
               'rate_floor_verified':True,'frame_rate':str(fps),'regroup_audit':record(regroup_path) if regroup_path.is_file() else None,
               'speech_policy':policy,'language_profiles':record(profile_path) if profile_path.is_file() else None,'borrow_applied':used,'designated_source_seams':seams}
    if resolved_timing_mode == 'no-black-escalate' or rate_adjustments:
        receipt['timing_policy'] = {
            'mode': resolved_timing_mode,
            'moderate_max_ratio': eff_moderate_max_ratio,
            'black_padding_disabled': resolved_timing_mode == 'no-black-escalate',
            'video_slowdown_disabled': True,
            'translation_text_immutable': True,
        }
        receipt['rate_adjustments'] = rate_adjustments
        receipt['rate_adjustment_summary'] = {
            'total': len(rate_adjustments),
            'gap_compressed': sum(1 for a in rate_adjustments if a['tier'] == 'gap_compressed'),
            'moderate_rate_up': sum(1 for a in rate_adjustments if a['tier'] == 'moderate_rate_up'),
            'forced_fit_for_fine_edit': sum(1 for a in rate_adjustments if a['tier'] == 'forced_fit_for_fine_edit'),
            'max_speedup_ratio': max((a.get('actual_speedup_ratio', a['speedup_ratio']) for a in rate_adjustments
                                     if not a.get('dubbing_rate_exempt')), default=1.0),
        }
        if any(a.get('requires_original_av_restore') for a in rate_adjustments):
            receipt['rate_adjustment_summary'].update(
                original_audio=sum(a['tier']=='original_audio' for a in rate_adjustments),
                mixed_original_and_dub=sum(a.get('audio_handling')=='mixed_original_and_dub' for a in rate_adjustments))
    if trims:
        receipt['recitation_trims'] = trims
    if padding is not None:
        comparison=directory/('source-'+padding['plan_sha256']+'.srt');adopt(comparison,original)
        receipt.update(padding_plan=record(padding_plan_path),comparison_source=record(comparison),translation_version=team['version'],
                       original_anchor_bindings=original_anchor_bindings)
    from merged_workbook import companion
    xlsx_layout = {'mode':'bilingual','target_line_counts':receipt['target_line_counts'],
                   **({'rate_adjustments':rate_adjustments} if rate_adjustments else {})}
    receipt['xlsx'] = companion(output, xlsx_layout)
    receipt_path=directory/'merge.json'
    if receipt_path.is_file() and load(receipt_path)!=receipt:
        previous=load(receipt_path)
        old_groups=previous.get('groups',[])
        old_groups=[dict(g,role=current['role']) if g.get('role') is None else g
                    for g,current in zip(old_groups,receipt['groups'])] if len(old_groups)==len(receipt['groups']) else old_groups
        require(old_groups==receipt['groups'] and all(previous.get(k)==receipt.get(k) for k in ('binding','srt','speech_policy')),
                '已有采用稿与本次分组、正文或时码不同；保留原版，须使用新的定稿版本')
        # Fresh evidence/code can revalidate identical adopted subtitles. Preserve
        # existing handoff hashes and store the new proof under its own identity.
        receipt_path=directory/f'merge-validation-{regroup_key}.json'
    adopt(receipt_path, receipt)
    return receipt_path


def prepare_shared_padding(course,run,review_path,merge_paths):
    """Measure all requested languages, then publish one common frame map."""
    from shared_padding import build_plan
    manifest,rough,edit,snapshot,chinese,binding=context(course,run)
    review=load(review_path);fps=Fraction(manifest['source']['rate'])
    require(not {'base_policy','picture_reviews','retime_exclusions'}.intersection(review), '旧底板策略参数已停用，仅支持原版组和补黑组')
    require(review.get('binding')==binding and review.get('safe_points') is not None,'缺少本版共同补黑切点审查')
    receipts=[load(p) for p in merge_paths]
    codes=[r['language_code'] for r in receipts]
    require(codes and len(codes)==len(set(codes)) and set(codes)==set(review['languages']),
            '共同底板必须收齐本次全部语种测时结果，不以蒙古语打样代替整批')
    trims = []
    fixed,protected=subtitle_boundaries(run,edit,snapshot,rough.get('insert_boundaries',[]), cue_trims=trims)
    source = {c.id: c for c in recitation_windows(parse(chinese.read_bytes()).cues, trims, fps,
                                                  [frame_ms(f, fps) for f in fixed])}
    inserts=[(i['before']['frame'],i['after']['frame']) for i in rough.get('insert_boundaries',[])]
    requests=[];roles=None
    for receipt in receipts:
        require(receipt['binding']==binding and not receipt.get('padding_plan'),'不能用其他版本或已映射的测时结果重新累加补黑')
        policy=language_policy(receipt['language_code'],receipt.get('speech_policy'))
        rows=receipt['groups'];require([cid for g in rows for cid in g['cue_ids']]==list(source),'测时结果原cue覆盖不完整')
        reviewed=load(bound_file(receipt['group_review']))
        provenance=receipt['team_manifest']
        if 'member' in provenance:
            from subtitle_archive import select
            actual=select(Path(provenance['path']),provenance['course_key'],receipt['language_code'],chinese.read_bytes(),binding,
                          receipt.get('translation_version',receipt['team_version']))
            require(actual['archive_selection']==provenance,'共同底板所用ZIP定稿已变化')
        elif 'path' in provenance:
            team=load(bound_file(provenance))
            require(team.get('status')=='approved-final','共同底板团队稿未审定')
            bound_file(team['srt'])
        elif 'archive' in provenance:
            archive=provenance['archive']
            if isinstance(archive,dict):bound_file(archive)
        own_roles=reviewed['merge_constraints']['speakers_by_cue']
        require(set(own_roles)==set(source) and (roles is None or own_roles==roles),'共同底板各语种实际说话人记录不一致')
        roles=own_roles
        if receipt.get('status')=='needs-shared-padding':
            require(receipt.get('validated_grouping') is True,'待补黑组尚未核准语义')
            original_review=load(bound_file(receipt['group_review']))
            target={c.id:c for c in parse(bound_file(receipt['bilingual_source']).read_bytes()).cues}
            require(list(target)==list(source),'测时定稿编号与原中文不符')
            lines={}
            for cid,cue in target.items():
                translated,original=partition(cue,{'mode':'bilingual','target_line_counts':receipt['target_line_counts']})
                require(original==source[cid].lines,'测时定稿原中文对应不符')
                lines[cid]=list(translated)
        else:
            adopted=parse(bound_file(receipt['srt']).read_bytes()).cues
            lines={}
            for cue,g in zip(adopted,rows,strict=True):
                # Passed groups need no black; retain zero-demand records only for completeness.
                for cid in g['cue_ids']:lines[cid]=[]
        warned_cues={cid for w in (receipt.get('warnings') or []) for cid in (w.get('source_cue_ids') or [])}
        ac_onset_frame={}
        for row in (receipt.get('acoustic_anchor_bindings') or reviewed.get('acoustic_anchor_bindings') or []):
            if isinstance(row,dict) and isinstance(row.get('cue_id'),str) and type(row.get('axis02_frame')) is int:
                ac_onset_frame[row['cue_id']]=row['axis02_frame']
        consumed_until=-1
        for index,g in enumerate(rows):
            if index<=consumed_until:continue
            start=round(Fraction(g['start_ms'])*fps/1000)
            hard_hi=min([edit['frames'],*[f for f in fixed if f>start]])
            right=min([hard_hi,
                       *([round(Fraction(rows[index+1]['start_ms'])*fps/1000)] if index+1<len(rows) else [])])
            if receipt.get('status')!='needs-shared-padding':continue
            if warned_cues and not (set(g['cue_ids']) & warned_cues):continue
            text=[line for cid in g['cue_ids'] for line in lines[cid]]
            gap=original_review.get('required_gaps_after_source_cue',{}).get(g['cue_ids'][-1],{}).get('minimum_gap_ms',0)
            need=math.ceil(Fraction(expected_duration(count_units(text,policy['counter']),policy['rate'])+gap)*fps/1000)
            if need<=right-start:continue
            points=[p for p in review['safe_points'] if g['cue_ids'][-1] in p.get('source_cue_ids',[]) and start<p['frame']<=right]
            if points:
                point=min(points,key=lambda p:abs(p['frame']-right))
                hi=max(right,round(Fraction(source[g['cue_ids'][-1]].end)*fps/1000),point['frame'])
                if hi<=hard_hi:
                    requests.append({'binding':binding,'language_code':receipt['language_code'],'language_policy':policy,
                        'interval_frames':[start,hi],'safe_point_id':point['id'],
                        'groups':[{'source_cue_ids':g['cue_ids'],'target_lines':text,'start_frame':start,
                                   'gap_after_ms':gap,**({'duration_exception_reason':g['duration_exception_reason']} if g.get('duration_exception_reason') else {})}]})
                    consumed_until=index
                    continue
            # Mid-sentence group without a confirmed sentence-end safe_point: expand forward within the same
            # hard-bounded same-speaker interval to the first confirmed lecture_sentence_end safe_point.
            base_role=roles[g['cue_ids'][0]]
            chosen_end=None; chosen_point=None
            for end_idx in range(index, len(rows)):
                eg=rows[end_idx]
                if any(roles[cid]!=base_role for cid in eg['cue_ids']):break
                eg_end_f=round(Fraction(source[eg['cue_ids'][-1]].end)*fps/1000)
                if eg_end_f>hard_hi:break
                cand_pts=[p for p in review['safe_points'] if eg['cue_ids'][-1] in p.get('source_cue_ids',[]) and start<p['frame']<=hard_hi]
                if cand_pts:
                    chosen_end=end_idx
                    chosen_point=min(cand_pts,key=lambda p:abs(p['frame']-eg_end_f))
                    break
            if chosen_point is None:
                return {'status':'needs-padding-cut-review','language_code':receipt['language_code'],
                        'source_cue_ids':g['cue_ids'],'source_frames':[start,hard_hi],
                        'reason':'Agent须核准该句尾共同补黑位置及角色；不扫描全片、不要求精简译文'}
            # Include any remaining contiguous groups up to hard_hi? Only up to chosen_end so padding goes right at the sentence end!
            next_start_f=round(Fraction(rows[chosen_end+1]['start_ms'])*fps/1000) if chosen_end+1<len(rows) else hard_hi
            last_cue_end_f=round(Fraction(source[rows[chosen_end]['cue_ids'][-1]].end)*fps/1000)
            hi=min(hard_hi,max(last_cue_end_f,chosen_point['frame'],min(hard_hi,next_start_f)))
            req_groups=[]
            for gi in range(index, chosen_end+1):
                rg=rows[gi]
                rg_start=round(Fraction(rg['start_ms'])*fps/1000)
                rg_text=[line for cid in rg['cue_ids'] for line in lines[cid]]
                rg_gap=original_review.get('required_gaps_after_source_cue',{}).get(rg['cue_ids'][-1],{}).get('minimum_gap_ms',0)
                req_groups.append({'source_cue_ids':rg['cue_ids'],'target_lines':rg_text,'start_frame':rg_start,
                                   'gap_after_ms':rg_gap,**({'duration_exception_reason':rg['duration_exception_reason']} if rg.get('duration_exception_reason') else {})})
            requests.append({'binding':binding,'language_code':receipt['language_code'],'language_policy':policy,
                'interval_frames':[start,hi],'safe_point_id':chosen_point['id'],'groups':req_groups})
            consumed_until=chosen_end
    all_ac_onsets={}
    for receipt in receipts:
        rev_doc=load(bound_file(receipt['group_review']))
        for row in (receipt.get('acoustic_anchor_bindings') or rev_doc.get('acoustic_anchor_bindings') or []):
            if isinstance(row,dict) and isinstance(row.get('cue_id'),str) and type(row.get('axis02_frame')) is int and row.get('relation')=='late_onset_preroll':
                all_ac_onsets[row['cue_id']]=row['axis02_frame']
    plan=build_plan(binding,str(fps),edit['frames'],requests,safe_points=review['safe_points'],anchors=fixed,
                    cue_ranges=[{'cue_id':cid,'role':roles[cid],'frames':[max(round(Fraction(c.start)*fps/1000),all_ac_onsets.get(cid,0)),round(Fraction(c.end)*fps/1000)]} for cid,c in source.items()],
                    protected_ranges=protected,insert_ranges=inserts)
    path=run/'shared-padding'/('plan-'+plan['plan_sha256']+'.json');adopt(path,plan)
    coverage=path.with_name('coverage-'+plan['plan_sha256']+'.json')
    from course_workflow import write
    affected=sorted({r['language_code'] for r in plan['requests'] if r['deficit_frames']>0})
    groups={name:{'language_codes':[c for c in codes if (c in affected)==(name=='padded')],
                  'languages':[r['language'] for r in receipts if (r['language_code'] in affected)==(name=='padded')]}
            for name in ('original','padded')}
    routing={'binding':binding,'policy':'two-base-groups-v1','padding_plan':record(path),'groups':groups}
    route_path=run/'base-groups.json'
    from course_runner import run_lock
    with run_lock(run/'.base-groups.lock',wait=True):
        if route_path.is_file():
            previous=load(route_path)
            require(previous['binding']==binding and previous['padding_plan']==routing['padding_plan']
                    and all(previous['groups'][k]['language_codes']==g['language_codes'] for k,g in groups.items()),
                    '已有底板分组或补黑版本不同，须另存版本，保留已上传结果')
            routing=previous
        write(route_path,routing)
    coverage_data={'binding':binding,'languages':codes,'measurements':[record(p) for p in merge_paths],
                   'plan':record(path),'group_policy':'two-base-groups-v1','padding_languages':affected}
    adopt(coverage,coverage_data)
    warnings=[{'kind':'padding-group-black','language_codes':r['languages'],
               'original_frame':r['before_frame'],'derived_frames':r['derived_frames'],
               'frames':r['frames'],'reason':'本组在现有语速和保护边界内缺时，完整讲解句末补足组内最大缺口'}
              for r in plan['entries']]
    return {'status':'shared-padding-planned' if plan['entries'] else 'no-shared-padding-needed','plan':record(path),'coverage':record(coverage),
            'source_frames':edit['frames'],'frames':plan['frames'],'warnings':warnings,
            'must_notify_user':bool(warnings),'base_change_required':bool(plan['entries']),
            'base_groups':groups}


def choose_boundaries(frames, rate, permitted):
    """Minimize deviation from the normal duration using only reviewed candidate frames."""
    points = [0,*sorted(set(permitted)),frames]
    limit = math.floor(rate * MAX_SECONDS)
    desired = rate * TARGET_SECONDS
    if frames <= desired:
        return [0, frames]
    best = {0:(0, [0])}
    for j, end in enumerate(points[1:], 1):
        previous = points[bisect_left(points, end-limit, 0, j):j]
        options = [(best[start][0]+(end-start-desired)**2, best[start][1]+[end])
                   for start in previous if start in best]
        if options:
            best[end] = min(options)
    require(frames in best, '20 分钟以内没有可用的共同自然断点')
    return best[frames][1]


def split_document(document, segments, rate):
    pieces = [[] for _ in segments]
    boundaries = [frame_ms(r['frames'][1],rate) for r in segments]
    for cue in document:
        j = bisect_left(boundaries, cue.end)
        require(j < len(boundaries) and frame_ms(segments[j]['frames'][0],rate) <= cue.start,
                f'字幕 {cue.id} 跨共同段界或超出底板')
        start = frame_ms(segments[j]['frames'][0],rate)
        pieces[j].append(replace(cue,start=cue.start-start,end=cue.end-start))
    require(all(pieces), '有分段缺少对应字幕')
    return pieces


def prepare_source_merge(course, run, review_path):
    """Prepare reviewed Chinese source groups before any HeyGen project exists."""
    manifest, rough, edit, snapshot, chinese, binding = context(course,run)
    review = load(review_path)
    require(review.get('binding')==binding and review.get('timing_reviewed') is True
            and isinstance(review.get('evidence'),str) and review['evidence'].strip(),
            '初次上传须有同版中文合并调时依据')
    speakers = review['speakers_by_cue']
    require(all(isinstance(role,str) and role.strip() for role in speakers.values())
            and all(len(g['cue_ids'])==1 or not any(speakers.get(cid) in ('unknown','multiple')
                    for cid in g['cue_ids']) for g in review['groups']), '未知说话人不得合并跨条字幕')
    trims = []
    fixed,_ = subtitle_boundaries(run,edit,snapshot,rough.get('insert_boundaries',[]), cue_trims=trims)
    protected = region_spans(snapshot['markers'])
    fps = Fraction(manifest['source']['rate'])
    acoustic_anchor_bindings = list(review.get('acoustic_anchor_bindings') or [])
    plan = {'source_sha256':sha(chinese),'mode':'source-inherit','layout':{'mode':'mono'},
            'frame_rate':str(manifest['source']['rate']),
            'groups':review['groups'],'max_duration_ms':review['max_duration_ms'],
            'fixed_anchor_points_ms':[frame_ms(f,fps) for f in fixed],
            **({'recitation_trims': trims} if trims else {}),
            **({'acoustic_anchor_bindings':acoustic_anchor_bindings} if acoustic_anchor_bindings else {}),
            'merge_constraints':{'speakers_by_cue':review['speakers_by_cue'],
                'protected_ranges_ms':[[frame_ms(a,fps),frame_ms(b,fps)] for a,b in protected]}}
    output,audit = merge(chinese.read_bytes(),plan)
    version = 'source-'+sha(review_path)[:16]
    path = merged_caption_path(manifest,'中文',version)
    receipt = {'binding':binding,'language':'中文','language_code':'zh','team_version':version,
               'timing':'reviewed-source-inherit','srt':record(chinese),'review':record(review_path),
               'groups':audit['groups'],'plan':plan,'timing_reviewed':True,
               **({'acoustic_anchor_bindings':acoustic_anchor_bindings} if acoustic_anchor_bindings else {})}
    receipt['original_srt'] = receipt.pop('srt')
    adopt(path,output)
    receipt['srt'] = record(path)
    from merged_workbook import companion
    receipt['xlsx'] = companion(path)
    target = run/'languages'/'中文'/version/'merge.json'
    adopt(target,receipt)
    return target


def checked_source_merge(path, binding, chinese):
    require(path is not None, '须先 source-merge 准备合并调时中文稿，并用 --source-merge 指定；不回退逐条稿')
    receipt = load(path)
    require(receipt.get('binding')==binding and receipt.get('language_code')=='zh'
            and receipt.get('timing')=='reviewed-source-inherit' and receipt.get('timing_reviewed') is True
            and bound_file(receipt['original_srt'])==chinese.resolve(), '中文合并调时稿串版')
    review = load(bound_file(receipt['review']))
    require(review.get('binding')==binding and review.get('timing_reviewed') is True
            and review.get('evidence'), '中文合并调时复核依据无效')
    require(receipt['plan']['groups']==review['groups']
            and receipt['plan']['merge_constraints']['speakers_by_cue']==review['speakers_by_cue']
            and receipt['plan']['max_duration_ms']==review['max_duration_ms'], '中文合并计划与已复核分组不符')
    output,audit = merge(chinese.read_bytes(),receipt['plan'])
    require(output==bound_file(receipt['srt']).read_bytes() and audit['groups']==receipt['groups'],
            '中文合并稿与原文、编号映射或继承时窗不符')
    return receipt,parse(output).cues


def padded_source(plan,receipt,raw):
    """Split only at already approved padding sentence ends, then map Chinese."""
    from shared_padding import remap_srt
    fps = Fraction(plan['rate'])
    timing = receipt.get('plan', {})
    lookup = {c.id: c for c in recitation_windows(parse(raw).cues, timing.get('recitation_trims'),
                                                  fps, timing.get('fixed_anchor_points_ms', []))}
    points={e['before_frame'] for e in plan['entries']};cues=[];groups=[]
    for group in receipt['groups']:
        chunk=[]
        for cid in group['cue_ids']:
            chunk.append(cid)
            if round(Fraction(lookup[cid].end)*fps/1000) in points or cid==group['cue_ids'][-1]:
                cues.append(type(lookup[cid])(str(len(cues)+1),lookup[chunk[0]].start,lookup[cid].end,
                    tuple(line for key in chunk for line in lookup[key].lines)))
                groups.append({'cue_ids':chunk});chunk=[]
    return {**receipt,'groups':groups},parse(remap_srt(plan,serialize(cues))).cues


def prepare_segments(course, run, review_path, merge_paths, source_merge_path=None, padding_plan_path=None):
    manifest, rough, edit, snapshot, chinese, binding = context(course, run)
    routing_path=run/'base-groups.json'
    routing=load(routing_path) if routing_path.is_file() else None
    selected='padded' if padding_plan_path is not None else 'original'
    expected_codes=routing['groups'][selected]['language_codes'] if routing else None
    if routing:
        require(routing['binding']==binding, '底板分组属于其他粗剪版本')
        require(expected_codes and sorted(load(p)['language_code'] for p in merge_paths)==sorted(expected_codes),
                '分段须包含本底板组全部语种，禁止混入另一组或遗漏')
    jobs_path = Path(run) / 'merge-jobs.json'
    if jobs_path.is_file():
        progress = merge_jobs_status(course, run)
        requested=expected_codes or load(jobs_path)['request']['requested_languages']
        require(all(progress['languages'][c]=='complete' for c in requested), '本底板组指定语种尚未全部通过')
        supplied=[load(p)['language_code'] for p in merge_paths]
        require(len(supplied)==len(requested) and set(supplied)==set(requested), '分段语种与本组清单不符，不能遗漏或重复')
    fps = Fraction(manifest['source']['rate'])
    source_receipt,chinese_cues = checked_source_merge(source_merge_path,binding,chinese)
    padding=None
    if padding_plan_path is not None:
        from shared_padding import validate_plan,remap_srt,map_frame,map_ms
        padding=validate_plan(load(padding_plan_path),binding)
        if routing:require(record(padding_plan_path)==routing['padding_plan'], '分段使用了另一份补黑组映射')
        require(padding['source_frames']==edit['frames'],'共同补黑源长度不符')
        source_receipt,chinese_cues=padded_source(padding,source_receipt,chinese.read_bytes())
    languages = []; rejected=[]; rejected_names=[]
    for path in merge_paths:
        receipt = load(path)
        require(receipt['binding'] == binding, '分段稿不属于同一粗剪版本')
        require((receipt.get('padding_plan',{}).get('sha256')==sha(padding_plan_path)) if padding is not None else not receipt.get('padding_plan'),
                '全部语种必须使用同一补黑映射，不能混用原底板')
        rows=parse(bound_file(receipt['srt']).read_bytes()).cues
        try:
            policy=language_policy(receipt['language_code'],receipt.get('speech_policy'))
            failures=rate_failures(rows,policy,receipt['target_line_counts'],fps,receipt['language'])
        except ValueError as exc:
            failures=[{'language':receipt['language'],'reason':str(exc),'code':'language_policy'}]
        if failures:
            rejected.extend(failures);rejected_names.append(receipt['language']);continue
        languages.append((receipt,rows))
    if rejected:
        from resolve_revision import digest
        warning_path=run/('segment-rate-warnings-'+digest(rejected)+'.json')
        adopt(warning_path,{'status':'needs-review','must_notify_user':True,'warnings':rejected,
                            'excluded_languages':rejected_names})
        print(json.dumps({'must_notify_user':True,'warnings':rejected,'report':str(warning_path)},ensure_ascii=False),file=__import__('sys').stderr)
        if not languages:return {'status':'needs-review','must_notify_user':True,'warnings':rejected,'path':str(warning_path)}
    names = [safe(r['language']) for r,_ in languages]
    require(names and len({n.casefold() for n in names}) == len(names) and '中文' not in names, '语种重复或为空')
    _, protected = subtitle_boundaries(run, edit, snapshot, rough.get('insert_boundaries', []))
    linked_cues = {cue.id:cue for cue in parse(chinese.read_bytes()).cues}
    fps_src = Fraction(manifest['source']['rate'])
    insert_windows = []
    from aux_media import protected_insert_rows
    for row in protected_insert_rows(run, snapshot):
        protected.append(tuple(row.get('axis02_frames') or row['timeline_range']))
    for ins in rough.get('insert_boundaries', []):
        b_cid = (ins.get('before') or {}).get('cue_id')
        a_cid = (ins.get('after') or {}).get('cue_id')
        start_ms = linked_cues[b_cid].end if (b_cid and b_cid in linked_cues) else frame_ms(int((ins.get('before') or {})['frame']), fps_src)
        end_ms = linked_cues[a_cid].start if (a_cid and a_cid in linked_cues) else frame_ms(int((ins.get('after') or {})['frame']), fps_src)
        insert_windows.append((start_ms, end_ms))
    if padding is not None:
        protected=[(map_frame(padding,a),map_frame(padding,b,side='before')) for a,b in protected]
        insert_windows=[(map_ms(padding,a),map_ms(padding,b,side='before')) for a,b in insert_windows]
    total_frames=padding['frames'] if padding is not None else edit['frames']
    documents = [chinese_cues, *(rows for _,rows in languages)]

    def allowed(f):
        ms = frame_ms(f,fps)
        return not any(a <= ms <= b for a,b in insert_windows) and not any(a <= f <= b for a,b in protected) and not any(
            c.start < ms < c.end for rows in documents for c in rows)

    path = run/('shared-segments.padding-'+padding['plan_sha256'][:12]+'.json') if padding is not None else (run/'shared-segments.json' if routing else mov_plan_path(run))
    inherited_plan = path if padding is not None or path.is_file() else run/'shared-segments.json'
    root = Path(manifest['root'])/'临时'
    if padding is not None:root=root/'共用底板'/padding['plan_sha256'][:12]
    if inherited_plan.is_file():
        shared = load(inherited_plan)
        require(shared['binding'] == binding, '已定段界属于其他版本')
        segments = shared['segments']
        for segment in segments[:-1]:
            require(allowed(segment['frames'][1]), f"新增语种与已定段界冲突：{segment['frames'][1]} 帧")
        if inherited_plan != path:
            segments = [{**s,'video':str(root/(safe(s['stem'])+MOV))} for s in segments]
            shared = {**shared,'segments':segments}
    else:
        review = load(review_path)
        require(review.get('binding') == binding, '自然断点依据属于其他粗剪版本')
        require((set(names)|set(rejected_names))<=set(review['languages']) if routing else set(review['languages'])==set(names)|set(rejected_names), '本批约定语种的定稿尚未全部合并或明确记录失败')
        candidates = [r['frame'] for r in review['natural_breaks'] if r.get('evidence')]
        require(all(type(f) is int and 0 < f < edit['frames'] for f in candidates), '候选段界超出正片')
        if padding is not None:candidates=[map_frame(padding,f) for f in candidates]
        edges = choose_boundaries(total_frames, fps, [f for f in candidates if allowed(f)])
        segments = []
        for i,(a,b) in enumerate(zip(edges,edges[1:]),1):
            stem = delivery_name(manifest,ordinal=i)
            segments.append({'ordinal':i,'frames':[a,b],'stem':stem,'video':str(root/(stem+MOV)),'naming_policy':'course-content-part-language-v1'})
            if padding is not None:segments[-1]['base_revision']=padding['plan_sha256'][:12]
        shared = {'binding':binding,'rate':str(fps),'frames':total_frames,'segments':segments,'naming_policy':'course-content-part-language-v1'}
        if padding is not None:shared.update(padding_plan=record(padding_plan_path),source_frames=edit['frames'])
    require([r['ordinal'] for r in segments] == list(range(1,len(segments)+1))
            and segments[0]['frames'][0] == 0 and segments[-1]['frames'][1] == total_frames
            and all(0 < b-a <= fps*MAX_SECONDS for a,b in (r['frames'] for r in segments))
            and all(x['frames'][1] == y['frames'][0] for x,y in zip(segments,segments[1:])), '共用分段覆盖或时长异常')
    for segment in segments:
        bottom_plate(manifest,segment)
    sliced = [split_document(doc, segments, fps) for doc in documents]
    shared['base_group']=selected if routing else ('padded' if padding is not None else 'original')
    adopt(path, shared)
    source_version=source_receipt['team_version']+('-base-'+padding['plan_sha256'][:12] if padding is not None else '')
    for n,(language,pieces) in enumerate(zip(['中文',*names],sliced)):
        own = []
        for segment,cues in zip(segments,pieces):
            srt = (merged_caption_path(manifest,language,languages[n-1][0]['team_version'],segment['ordinal'])
                   if n else merged_caption_path(manifest,'中文',source_version,segment['ordinal']))
            adopt(srt, serialize(cues))
            item = {'ordinal':segment['ordinal'],'frames':segment['frames'],'srt':record(srt)}
            seg_adjustments = []
            if n:
                receipt, merged_cues = languages[n-1]
                groups = {c.id:g['cue_ids'] for c,g in zip(merged_cues,receipt['groups'],strict=True)}
                item['source_ids_by_cue'] = {c.id:groups[c.id] for c in cues}
                item['target_line_counts'] = {c.id:receipt['target_line_counts'][c.id] for c in cues}
                seg_start_ms = frame_ms(segment['frames'][0], fps)
                seg_cue_ids = {c.id for c in cues}
                for adj in receipt.get('rate_adjustments') or []:
                    if str(adj.get('group')) in seg_cue_ids:
                        s_rel = adj['start_ms'] - seg_start_ms
                        e_rel = adj['end_ms'] - seg_start_ms
                        seg_adjustments.append({
                            **adj,
                            'ordinal': segment['ordinal'],
                            'segment_start_ms': s_rel,
                            'segment_end_ms': e_rel,
                            'segment_timecode': stamp(max(0, s_rel)),
                            'segment_end_timecode': stamp(max(0, e_rel)),
                        })
                if seg_adjustments or receipt.get('timing_policy'):
                    item['rate_adjustments'] = seg_adjustments
            else:
                groups = {c.id:g['cue_ids'] for c,g in zip(chinese_cues,source_receipt['groups'],strict=True)}
                item['source_ids_by_cue'] = {c.id:groups[c.id] for c in cues}
            from merged_workbook import companion
            seg_xlsx_layout = ({'mode':'bilingual','target_line_counts':item['target_line_counts'],
                                **({'rate_adjustments':seg_adjustments} if seg_adjustments else {})} if n else None)
            item['xlsx'] = companion(srt, seg_xlsx_layout)
            if shared.get('naming_policy'):
                folders=['字幕']+([padding['plan_sha256'][:12]] if padding is not None else [])
                named=course_temporary_path(manifest,*folders,delivery_name(manifest,ordinal=segment['ordinal'],language=language,extension='.srt'))
                adopt(named,srt.read_bytes())
                adopt(named.with_suffix('.xlsx'),Path(item['xlsx']['path']).read_bytes())
                item['delivery_srt']=record(named)
                item['delivery_xlsx']=record(named.with_suffix('.xlsx'))
            own.append(item)
        data = {'binding':binding,'language':language,'shared_plan':record(path),'segments':own}
        if n:
            receipt_n = languages[n-1][0]
            data.update(language_code=receipt_n['language_code'],
                        team_version=receipt_n['team_version'], frame_rate=str(fps),
                        speech_policy=language_policy(receipt_n['language_code'],receipt_n.get('speech_policy')))
            if receipt_n.get('timing_policy') or receipt_n.get('rate_adjustments'):
                all_seg_adj = [adj for seg_item in own for adj in (seg_item.get('rate_adjustments') or [])]
                data['timing_policy'] = receipt_n.get('timing_policy')
                data['rate_adjustments'] = all_seg_adj
                data['rate_adjustment_summary'] = receipt_n.get('rate_adjustment_summary')
        else:
            data.update(source_merge=record(source_merge_path),timing='reviewed-source-inherit',
                        team_version=source_version)
        directory = run/'languages'/language
        if n:
            directory /= safe(data['team_version'])
        # Retain legacy unmerged Chinese receipts without overwriting them.
        adopt(segment_receipt(directory,'segments' if n else 'source-segments',path), data)
    if routing:
        from course_workflow import write
        from course_runner import run_lock
        with run_lock(run/'.base-groups.lock',wait=True):
            routing=load(routing_path)
            routing['groups'][selected]['plan']=record(path)
            write(routing_path,routing)
    elif padding is not None:
        from course_workflow import write
        write(run/'active-shared-plan.json',record(path))
    return path


def authorized(path, binding, purpose, plan_path):
    auth = load(path)
    require(auth.get('binding') == binding and auth.get('purpose') == purpose
            and auth.get('plan_sha256') == sha(plan_path) and auth.get('approved') is True
            and auth.get('human_reviewed') is True and auth.get('evidence'), '缺少对应版本、范围及人工验收的明确授权')
    return auth


def upload_packet(course, run, approval, language, version, ordinal, workbook_bundle=None):
    manifest,rough,_,_,chinese,binding = context(course,run)
    require(all(r.get('mode')!='insert' for r in rough.get('insert_catalog',[])),
            '上传底板须保留中插声画；仍有已抽出中插，Agent先按原声画和对应关系恢复并重新核准底板')
    path = mov_plan_path(run,language=safe(language))
    plan = load(path)
    auth = authorized(approval,binding,'heygen-upload',path)
    require(plan['binding']==binding and ordinal in auth['segments'] and auth.get('account')
            and auth.get('workspace') and auth.get('route')=='heygen-oauth-proofread',
            '缺少本段、HeyGen OAuth 账户和工作区的上传授权')
    language,version = safe(language),safe(version)
    segment, = [r for r in plan['segments'] if r['ordinal']==ordinal]
    video = bottom_plate(manifest,segment)
    delivered = load(segment_receipt(run/'verified-exports',f'{ordinal:02d}',path))
    require(delivered.get('status')=='file-checks-passed' and delivered['binding']==binding
            and delivered['frames']==segment['frames'] and delivered.get('plan_sha256')==sha(path)
            and delivered.get('media',{}).get('mime_type')==MOV_MIME
            and delivered['media']['video']['codec']=='hevc' and Path(delivered['video']['path']).resolve()==video.resolve()
            and delivered.get('picture_without_subtitles') is True
            and 0<delivered['bytes']<MAX_BYTES, '缺少已核定的同段无字幕 MOV 底板')
    bound_file(delivered['video'])

    def caption(directory, is_target=False):
        receipt_path = segment_receipt(directory,'segments' if is_target else 'source-segments',path)
        require(receipt_path.is_file(),f'缺少本版合并字幕分段回执：{receipt_path}；先准备合并调时稿及 segments')
        receipt = load(receipt_path)
        require(receipt['binding']==binding and bound_file(receipt['shared_plan'])==path.resolve(),
                '字幕不属于本轮 MOV 底板计划')
        row, = [r for r in receipt['segments'] if r['ordinal']==ordinal]
        require(row['frames']==segment['frames'],'底板与字幕段界不符')
        srt = bound_file(row['srt'])
        expected = (srt == merged_caption_path(manifest,language,version,ordinal) if is_target
                    else srt == merged_caption_path(manifest,'中文',receipt['team_version'],ordinal))
        require(srt.suffix=='.srt' and expected,
                f'分段字幕归位错误：{srt}')
        if is_target:
            cues = parse(srt.read_bytes()).cues
            verify_rate_floor(cues,language_policy(receipt['language_code'],receipt.get('speech_policy')),
                              row['target_line_counts'],Fraction(plan['rate']),language)
            target = serialize([replace(c,lines=partition(c,{'mode':'bilingual',
                                'target_line_counts':row['target_line_counts']})[0]) for c in cues])
            pure = srt.with_name('merged.target.srt')
            adopt(pure,target)
            return {'srt':record(pure),'bilingual_srt':row['srt'],
                    'source_ids_by_cue':row['source_ids_by_cue']}
        require(receipt.get('timing')=='reviewed-source-inherit', '初次上传禁止使用未合并中文稿')
        source_receipt,source_cues = checked_source_merge(bound_file(receipt['source_merge']),binding,chinese)
        if plan.get('padding_plan'):
            from shared_padding import remap_srt,validate_plan
            _,source_cues=padded_source(validate_plan(load(bound_file(plan['padding_plan'])),binding),source_receipt,chinese.read_bytes())
        expected_data = serialize(split_document(source_cues,plan['segments'],Fraction(plan['rate']))[ordinal-1])
        require(srt.read_bytes()==expected_data,'中文分段稿不符本版合并调时时窗')
        out_cap = {'srt':row['srt'],'merge':receipt['source_merge']}
        if row.get('delivery_srt'):
            bound_file(row['delivery_srt'])
            out_cap['delivery_srt'] = row['delivery_srt']
        return out_cap

    source = caption(run/'languages'/'中文')
    target = caption(run/'languages'/language/version,True)
    from workspace_guard import require_clean_workspace, verify_export_and_upload_names
    upload_video_filename = delivery_name(manifest, ordinal=ordinal, extension=MOV)
    upload_srt_filename = delivery_name(manifest, ordinal=ordinal, language='中文', extension='.srt')
    heygen_title = delivery_name(manifest, ordinal=ordinal)
    verify_export_and_upload_names(
        manifest,
        ordinal=ordinal,
        video_path=video,
        upload_video_filename=upload_video_filename,
        upload_srt_filename=upload_srt_filename,
        heygen_title=heygen_title,
    )
    if any((Path(manifest['root']) / d).exists() for d in ('xx资料', 'xx视频素材', 'xx音频素材', 'xx模版文件', 'xx经堂场景')):
        require_clean_workspace(manifest)
    payload = {'binding':binding,'shared_plan':record(path),'ordinal':ordinal,'frames':segment['frames'],
            'account':auth['account'],'workspace':auth['workspace'],'route':auth['route'],
            'video':{**delivered['video'],'size_bytes':delivered['bytes'],'content_type':MOV_MIME,
                     'codec':'hevc','profile':delivered['media']['video']['profile']},
            'source_srt':source['srt'],'source_merge':source['merge'],
            **({'delivery_source_srt': source['delivery_srt']} if source.get('delivery_srt') else {}),
            'upload_video_filename':upload_video_filename,
            'upload_srt_filename':upload_srt_filename,
            'heygen_title':heygen_title,
            'companion_srt':target['srt'],'final_srt':target['bilingual_srt'],'workbook_bundle':workbook_bundle,
            'source_ids_by_cue':target['source_ids_by_cue'],'language':language,'team_version':version}
    from heygen_upload import plan_upload, proofread_contract
    payload.update(proofread_contract())
    return plan_upload(manifest,payload)


def merge_group_policy():
    """Single default dispatch policy; scripts never pretend to spawn agents."""
    path = Path(__file__).resolve().parents[1]/'assets/merge-groups.json'
    policy = load(path)
    groups = [dict(id=policy['pilot_group'], languages=[policy['pilot_language']]),
              *policy['parallel_groups']]
    codes = [code for group in groups for code in group['languages']]
    require(len(codes)==len(set(codes)) and len({g['id'] for g in groups})==len(groups),
            '默认字幕派单分组重复')
    return policy,groups,record(path)


def _merge_jobs_path(run, jobs=None):
    path = Path(jobs).resolve() if jobs is not None else Path(run).resolve()/'merge-jobs.json'
    require(path.is_relative_to(Path(run).resolve()), '字幕派单记录须位于本片现有运行目录')
    return path


def _merge_jobs_lock(path):
    from contextlib import contextmanager
    import os
    @contextmanager
    def hold():
        path.parent.mkdir(parents=True,exist_ok=True)
        lock_path=path.with_name(path.name+'.lock')
        if os.name=='nt':
            import msvcrt
            with lock_path.open('a+b') as stream:
                stream.seek(0,os.SEEK_END)
                if stream.tell()==0:
                    stream.write(b'\0');stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(),msvcrt.LK_LOCK,1)
                try:yield
                finally:
                    stream.seek(0)
                    try:msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
                    except OSError:pass
        else:
            import fcntl
            with lock_path.open('a+') as stream:
                fcntl.flock(stream.fileno(),fcntl.LOCK_EX)
                try:yield
                finally:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)
    return hold()


def _merge_jobs_write(path, state):
    import os
    import tempfile
    from datetime import datetime,timezone
    state['updated_at']=datetime.now(timezone.utc).isoformat()
    with tempfile.NamedTemporaryFile('w',dir=path.parent,prefix=path.name+'.',suffix='.tmp',
                                     encoding='utf-8',delete=False) as stream:
        temporary=Path(stream.name)
        try:
            json.dump(state,stream,ensure_ascii=False,sort_keys=True,indent=2)
            stream.write('\n');stream.flush();os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)


def _merge_jobs_inputs(course, run, review_path, languages=None):
    """Bind every requested language to its actual reviewed input and team file.

    Dispatch review: {binding, languages: {code: {review:{path,sha256},
    team:{path,sha256}, language_policy?:{...}}}}. A worker may produce a new
    review file, but must retain merge_job.input_review_sha256 and jobs_id in it.
    """
    manifest,rough,edit,snapshot,chinese,binding=context(course,run)
    policy,groups,policy_ref=merge_group_policy()
    default=[code for group in groups for code in group['languages']]
    requested=list(default if languages is None else languages)
    require(requested and len(requested)==len(set(requested)) and set(requested)<=set(default),
            '字幕派单语种为空、重复或不在默认已确认分组中')
    require(policy['pilot_language'] in requested, '字幕批次须包含蒙古语打样，不可跳过参考阶段')
    plan=load(review_path)
    require(plan.get('binding')==binding and isinstance(plan.get('languages'),dict),
            '多语种派单清单未绑定当前粗剪版本')
    require(set(plan['languages'])==set(requested), '本批指定语种须逐一完整提供输入，不能少语种报完成')
    workers=plan.get('parallel_workers',3)
    require(type(workers) is int and workers in (1,2,3),'Supervisor可用并发须为1、2或3')
    if workers!=3:
        remaining=[code for code in default if code!=policy['pilot_language'] and code in requested]
        size,extra=divmod(len(remaining),workers);offset=0
        groups=[dict(id=policy['pilot_group'],languages=[policy['pilot_language']])]
        for index in range(workers):
            count=size+(index<extra)
            groups.append({'id':f'group-{index+1}','languages':remaining[offset:offset+count]})
            offset+=count
    source=parse(chinese.read_bytes()).cues
    source_ids=[cue.id for cue in source]
    inputs={}
    for code in requested:
        spec=plan['languages'][code]
        require(isinstance(spec,dict), f'{code} 派单输入须为对象')
        review=bound_file(spec['review']);team_path=bound_file(spec['team'])
        team=load(team_path);review_data=load(review)
        require(team.get('binding')==binding and team.get('language_code')==code and
                team.get('status')=='approved-final' and team.get('version') and team.get('language'),
                f'{code} 团队定稿来源、语种或审定状态不符')
        require(review_data.get('team_manifest_sha256')==sha(team_path),
                f'{code} 分组输入没有绑定该语种同版团队定稿')
        target=bound_file(team['srt']);target_cues=parse(target.read_bytes()).cues
        mapping=team.get('target_ids_by_source',{cid:cid for cid in source_ids})
        require(set(mapping)==set(source_ids) and [mapping[cid] for cid in source_ids]==[c.id for c in target_cues],
                f'{code} 原cue与目标语逐条对应不完整')
        configured=spec.get('language_policy',review_data.get('language_policy'))
        speech=language_policy(code,configured)
        inputs[code]={'review':record(review),'team':record(team_path),'target_srt':record(target),
                      'language':team['language'],'team_version':team['version'],
                      'speech_policy':speech,'target_ids_by_source':mapping}
    request={'course':record(Path(course)),'run':str(Path(run).resolve()),'binding':binding,'source_srt':record(chinese),
             'source_cue_ids':source_ids,'review':record(Path(review_path)),
             'requested_languages':requested,'dispatch_policy':policy_ref,
             'parallel_workers':workers,
             'actual_groups':[{'id':g['id'],'languages':[c for c in g['languages'] if c in requested]} for g in groups],
             'language_rates':record(Path(__file__).resolve().parents[1]/'assets/language-rates.json'),
             'languages':inputs}
    return request,(manifest,rough,edit,snapshot,chinese,binding),policy,groups


def _merge_jobs_current(course,run,path):
    require(path.is_file(), '缺少字幕派单清单；先执行 merge-jobs-init')
    state=load(path)
    require(state.get('schema')=='merge-jobs-v1', '字幕派单清单版本不支持')
    request,ctx,policy,groups=_merge_jobs_inputs(course,run,bound_file(state['request']['review']),
                                               state['request']['requested_languages'])
    require(request==state['request'], '字幕派单的课程、源稿、审查、语种集合或参数已变化；保留原记录并新建本版批次')
    require(set(state.get('languages',{}))==set(request['requested_languages']), '字幕派单任务覆盖被改动')
    return state,ctx,policy,groups


def _merge_jobs_group(state,group):
    require(group in state['groups'], '未知字幕工作组')
    return state['groups'][group]


def merge_jobs_init(course,run,review_path,jobs=None,languages=None):
    from resolve_revision import digest
    path=_merge_jobs_path(run,jobs)
    request,_,policy,groups=_merge_jobs_inputs(course,run,review_path,languages)
    jobs_id=digest(request)
    with _merge_jobs_lock(path):
        if path.is_file():
            previous=load(path)
            require(previous.get('jobs_id')==jobs_id and previous.get('request')==request,
                    '已有字幕派单属于不同输入版本；不覆盖检查点，须指定新的 --jobs')
            return _merge_jobs_summary(previous,path)
        selected=set(request['requested_languages'])
        state={'schema':'merge-jobs-v1','jobs_id':jobs_id,'run':str(Path(run).resolve()),'request':request,'pilot_reference':None,
               'groups':{g['id']:{'languages':[c for c in g['languages'] if c in selected],
                                  'claim':None} for g in groups},
               'languages':{c:{'status':'pending','attempts':0,'group':next(g['id'] for g in groups if c in g['languages'])}
                            for c in request['requested_languages']},'history':[]}
        _merge_jobs_write(path,state)
        return _merge_jobs_summary(state,path)


def _merge_jobs_summary(state,path):
    requested=state['request']['requested_languages']
    require(not state.get('shared_padding') or 'padding_languages' in state, '补黑状态缺少明确语种分组，不能隐式迁移全部语种')
    states={code:state['languages'][code]['status'] for code in requested}
    reference=state.get('pilot_reference')
    bases={state['languages'][code].get('proof',{}).get('base_id','original-axis02')
           for code in requested if states[code]=='complete'}
    return {'path':str(path),'jobs_id':state['jobs_id'],'requested_languages':requested,
            'languages':states,'all_complete':all(states[c]=='complete' for c in requested) and
                all(state['languages'][c].get('proof',{}).get('base_id','original-axis02')==
                    (state['shared_padding']['sha256'] if state.get('shared_padding') and c in state.get('padding_languages',[]) else 'original-axis02')
                    for c in requested),
            'all_measured':all(states[c] in ('complete','needs-shared-padding') or
                               state['languages'][c].get('prior_measurement') is not None for c in requested),
            'shared_base_consistent':all(state['languages'][c].get('proof',{}).get('base_id','original-axis02')==
                (state['shared_padding']['sha256'] if state.get('shared_padding') and c in state.get('padding_languages',[]) else 'original-axis02')
                for c in requested if states[c]=='complete'),'completed_base_ids':sorted(bases),
            'shared_padding':state.get('shared_padding'),'phase':state.get('phase','measurement'),
            'parallel_workers':state['request']['parallel_workers'],
            'actual_groups':state['request']['actual_groups'],
            'pilot_reference_ready':bool(reference),'pilot_reference':reference,
            'groups':state['groups'],'results':state['languages'],'agent_dispatch_required':True,
            'completion_scope':'every-requested-language-objectively-verified-ready'}


DEFAULT_CLAIM_TTL_SECONDS = 1800


def _claim_ttl_seconds(override=None):
    if override is not None:
        return float(override)
    raw = os.environ.get('LV_MERGE_CLAIM_TTL_SECONDS')
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return float(DEFAULT_CLAIM_TTL_SECONDS)


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True


def _is_claim_stale(claim, now_epoch, current_host, default_ttl):
    claimed_epoch = claim.get('claimed_epoch')
    ttl = claim.get('lease_ttl_seconds', default_ttl)
    if isinstance(claimed_epoch, (int, float)) and isinstance(ttl, (int, float)) and ttl > 0:
        if (now_epoch - claimed_epoch) >= ttl:
            return True, 'lease-expired'
    if (claim.get('host') == current_host
            and isinstance(claim.get('pid'), int)
            and not _pid_alive(claim['pid'])):
        return True, 'worker-pid-dead'
    return False, None


def merge_jobs_claim(course,run,group,worker,jobs=None,languages=None,*,claim_ttl_seconds=None):
    import uuid
    require(isinstance(worker,str) and worker.strip(), '须登记实际执行Agent的worker标识')
    path=_merge_jobs_path(run,jobs)
    eff_ttl=_claim_ttl_seconds(claim_ttl_seconds)
    current_host=socket.gethostname()
    with _merge_jobs_lock(path):
        state,ctx,policy,_=_merge_jobs_current(course,run,path)
        own=_merge_jobs_group(state,group)
        if group!=policy['pilot_group'] and not state.get('pilot_reference'):
            return {'claimed':False,'reason':'mongolian-reference-required',**_merge_jobs_summary(state,path)}
        if group!=policy['pilot_group']:
            reference=state['pilot_reference'];reference_path=bound_file(reference['merge'])
            if reference.get('reference_only'):
                _merge_jobs_validate_reference(state,policy['pilot_language'],load(reference_path),ctx)
            elif reference['final_timing_passed']:
                _merge_jobs_verify_ready(state,policy['pilot_language'],reference_path,ctx)
            else:
                reference_receipt=load(reference_path)
                require(reference_receipt.get('status')=='needs-shared-padding' and reference_receipt.get('validated_grouping') is True,
                        '蒙古语参考测量回执已变化，须先复核，不重复领取')
                _merge_jobs_validate_reference(state,policy['pilot_language'],reference_receipt,ctx)
        now_epoch=time.time()
        reclaimed_from=None
        if own['claim'] is not None:
            claim=own['claim']
            if claim['worker']!=worker:
                stale,stale_reason=_is_claim_stale(claim,now_epoch,current_host,eff_ttl)
                if not stale:
                    return {'claimed':False,'reason':'group-already-claimed','group':group,'worker':claim['worker']}
                reset_codes=[]
                for code in own['languages']:
                    row=state['languages'][code]
                    if row['status']=='running' and row.get('claim_id')==claim.get('claim_id'):
                        row['status']='pending'
                        row.pop('claim_id',None)
                        reset_codes.append(code)
                reclaimed_from={'previous_worker':claim['worker'],'previous_claim_id':claim.get('claim_id'),
                                'reason':stale_reason,'languages':reset_codes}
                state['history'].append({'event':'claim_reclaimed','group':group,'reclaimed_by':worker,
                                         'epoch':now_epoch,**reclaimed_from})
                own['claim']=None
        if own['claim'] is not None:
            claim=own['claim']
            claim['claimed_epoch']=now_epoch
            claim['lease_ttl_seconds']=eff_ttl
            claim['pid']=os.getpid()
            claim['host']=current_host
            codes=[c for c in own['languages'] if state['languages'][c]['status']=='running']
            _merge_jobs_write(path,state)
        else:
            if languages is None:
                codes=[c for c in own['languages'] if state['languages'][c]['status']=='pending']
            else:
                codes=list(languages)
                require(codes and len(codes)==len(set(codes)) and set(codes)<=set(own['languages']),
                        '返工语种不属于该工作组或重复')
                require(all(state['languages'][c]['status'] in ('pending','needs-review','needs-shared-padding') for c in codes),
                        '返工只允许未完成语种，不能重新领取已通过语种')
            if not codes:
                if reclaimed_from is not None:
                    _merge_jobs_write(path,state)
                return {'claimed':False,'reason':'no-pending-language','group':group}
            own['claim']={'worker':worker,'claim_id':uuid.uuid4().hex,'claimed_epoch':now_epoch,
                          'lease_ttl_seconds':eff_ttl,'pid':os.getpid(),'host':current_host}
            for code in codes:
                state['languages'][code].update(status='running',attempts=state['languages'][code]['attempts']+1,
                                                claim_id=own['claim']['claim_id'])
            state['history'].append({'event':'claimed','group':group,'worker':worker,'languages':codes,
                                     'claim_id':own['claim']['claim_id'],'epoch':now_epoch})
            _merge_jobs_write(path,state)
        claim=own['claim']
        return {'claimed':True,'jobs':str(path),'jobs_id':state['jobs_id'],'group':group,**claim,
                **({'reclaimed_from':reclaimed_from} if reclaimed_from is not None else {}),
                'languages':{c:state['request']['languages'][c] for c in codes},
                'binding':state['request']['binding'],'source_srt':state['request']['source_srt'],
                'pilot_reference':state.get('pilot_reference'),'agent_dispatch_required':True,
                'padding_plan':state.get('shared_padding') if all(c in state.get('padding_languages',[]) for c in codes) else None,
                'padding_plans_by_language':{c:state.get('shared_padding') if c in state.get('padding_languages',[]) else None for c in codes},
                'prior_measurements':{c:state['languages'][c].get('prior_measurement') for c in codes},
                'reuse_translation_and_evidence':bool(state.get('shared_padding')),
                'result_contract':{'actual_merge_receipt_required':True,'no_copied_language_timecodes':True,
                    'new_review_binding':{'merge_job':{'jobs_id':state['jobs_id'],
                        'language_code':'<this-language>','input_review_sha256':'<provided-review-sha256>'}},
                    'changed_grouping_requires':'grouping_difference_reason',
                    'pending_shared_padding_is_not_complete':True}}


def _merge_jobs_review(state,code,reference):
    path=bound_file(reference);review=load(path);expected=state['request']['languages'][code]
    if reference!=expected['review']:
        require(review.get('merge_job')=={'jobs_id':state['jobs_id'],'language_code':code,
                'input_review_sha256':expected['review']['sha256']},
                '新分组审查未绑定本次派单的原输入，不能用其他课程或语种的审查顶替')
    require(review.get('team_manifest_sha256')==expected['team']['sha256'], '分组审查所用团队稿不符')
    return review


def _merge_jobs_validate_reference(state,code,receipt,ctx):
    """Validate semantic cue grouping even when shared time is still insufficient."""
    from merge_policy import boundary_errors,validate_sentence_groups
    manifest,rough,edit,snapshot,chinese,binding=ctx
    expected=state['request']['languages'][code]
    require(receipt.get('binding')==binding and receipt.get('language_code')==code,
            '实际合并回执的版本或语种不符')
    require(receipt.get('team_manifest')==expected['team'], '实际合并没有使用本次指定的团队定稿')
    review=_merge_jobs_review(state,code,receipt['group_review'])
    require(receipt.get('translation_version',receipt.get('team_version'))==expected['team_version'],
            '实际合并使用的团队译文版本不符')
    declared=receipt.get('speech_policy',receipt.get('policy'))
    require(isinstance(declared,dict),'实际合并回执缺少所用语种参数')
    speech=language_policy(code,declared)
    require(speech==expected['speech_policy'], '实际使用的语种参数不符')
    source=parse(chinese.read_bytes()).cues
    groups=receipt.get('groups',review.get('groups',[]))
    require(groups and [cid for g in groups for cid in g.get('cue_ids',[])]==state['request']['source_cue_ids'],
            '实际分组未逐一完整覆盖本次原cue，不能少语言或漏字幕报完成')
    reviewed=review.get('groups',[])
    require(reviewed and all(g.get('sentence_reviewed') is True for g in reviewed) and
            [cid for g in reviewed for cid in g.get('cue_ids',[])]==state['request']['source_cue_ids'],
            '实际分组缺少完整覆盖的语义句尾核准')
    approved={g['cue_ids'][-1] for g in reviewed}
    approved.update(row['cue_id'] for row in review.get('regroup_boundaries',[])
                    if row.get('sentence_reviewed') is True and row.get('evidence'))
    sentence=review['merge_constraints'].get('sentence_ids_by_cue',{})
    source_ids=state['request']['source_cue_ids']
    approved.update(source_ids[i] for i in range(len(source_ids)-1)
                    if sentence.get(source_ids[i]) and sentence.get(source_ids[i+1]) and
                    sentence[source_ids[i]]!=sentence[source_ids[i+1]])
    require(all(g['cue_ids'][-1] in approved for g in groups),'实际新分组使用了未核准的完整句尾')
    trims = []
    fixed,_=subtitle_boundaries(_merge_jobs_run_context(state),edit,snapshot,rough.get('insert_boundaries',[]),cue_trims=trims)
    fps=Fraction(manifest['source']['rate']);points={frame_ms(f,fps) for f in fixed}|set(review.get('anchors_ms',{}).values())
    source = recitation_windows(source, trims, fps, points)
    lookup = {c.id: c for c in source}
    constraints=dict(review['merge_constraints']);speakers=constraints['speakers_by_cue']
    require(set(speakers)==set(lookup) and all(speakers.values()),'实际分组缺少逐条说话人')
    protected=region_spans(snapshot['markers'])
    protected=[[frame_ms(a,fps),frame_ms(b,fps)] for a,b in protected]
    constraints['protected_ranges_ms']=protected
    _,mandatory=_grouping_speech(_merge_jobs_run_context(state),edit,snapshot,source,speakers,constraints,fps)
    constraints['single_sentence_cue_ids']=mandatory
    from merge_policy import resolve_acoustic_anchor_bindings
    acoustic_bindings=review.get('acoustic_anchor_bindings') or ([] if receipt.get('padding_plan') else (receipt.get('acoustic_anchor_bindings') or []))
    resolved_ac=resolve_acoustic_anchor_bindings(source,acoustic_bindings,manifest['source']['rate'])
    require(not resolved_ac['errors'],'参考分组声学锚点绑定无效：'+';'.join(resolved_ac['errors']))
    validate_sentence_groups(groups,lookup,constraints.get('single_sentence_cue_ids',[]),constraints.get('sentence_ids_by_cue',{}))
    for group in groups:
        ids=group['cue_ids']
        start=resolved_ac['onset_by_cue'].get(ids[0],lookup[ids[0]].start)
        end=resolved_ac['tail_clamps'].get(ids[-1],lookup[ids[-1]].end)
        require(not boundary_errors(ids,start,end,lookup,speakers,points,protected,acoustic=resolved_ac),
                '参考分组跨越固定锚点、说话人或保护边界')
    return review,groups,speech


def _merge_jobs_run_context(state):
    return Path(state['run'])


def _merge_jobs_verify_ready(state,code,receipt_path,ctx):
    receipt=load(receipt_path);review,groups,speech=_merge_jobs_validate_reference(state,code,receipt,ctx)
    if state.get('shared_padding'):
        require(receipt.get('padding_plan')==(state['shared_padding'] if code in state.get('padding_languages',[]) else None),
                '本批已绑定唯一共用底板；不能将旧底板或不同padding计划记为最终完成')
    manifest,rough,edit,snapshot,chinese,binding=ctx
    comparison=chinese;padding=None;fps=Fraction(manifest['source']['rate'])
    if receipt.get('padding_plan'):
        from shared_padding import validate_plan,remap_srt
        padding=validate_plan(load(bound_file(receipt['padding_plan'])),binding=binding)
        require(padding['source_frames']==edit['frames'] and Fraction(padding['rate'])==fps,
                '实际合并的共用padding源帧数或帧率不符本片')
        comparison=bound_file(receipt['comparison_source'])
        require(comparison.read_bytes()==remap_srt(padding,chinese.read_bytes()),
                '映射后原中文字幕与本次共用padding计划不符')
    srt=bound_file(receipt['srt']);cues=parse(srt.read_bytes()).cues
    require(len(cues)==len(groups),'实际SRT条数与回执分组不符')
    target=parse(bound_file(state['request']['languages'][code]['target_srt']).read_bytes()).cues
    chinese_cues=parse(comparison.read_bytes()).cues
    n=receipt.get('target_line_counts',{})
    require(set(n)=={c.id for c in cues} and all(type(n[c.id]) is int and 0<n[c.id]<=len(c.lines) for c in cues),
            '实际目标语行数映射缺失')
    require(tuple(line for c in cues for line in c.lines[:n[c.id]])==tuple(line for c in target for line in c.lines),
            '实际采用稿目标语正文或顺序不符团队定稿')
    require(tuple(line for c in cues for line in c.lines[n[c.id]:])==tuple(line for c in chinese_cues for line in c.lines),
            '实际采用稿对应中文或顺序不符同版原稿')
    verify_rate_floor(cues,speech,n,Fraction(manifest['source']['rate']),code)
    from check_merge_constraints import check
    trims = []
    fixed,_=subtitle_boundaries(_merge_jobs_run_context(state),edit,snapshot,rough.get('insert_boundaries',[]),cue_trims=trims)
    fixed_ms=[frame_ms(f,fps) for f in fixed]
    protected=[[frame_ms(a,fps),frame_ms(b,fps)]
               for a,b in region_spans(snapshot['markers'])]
    import copy
    constraints=copy.deepcopy(review['merge_constraints']);anchors=review.get('anchors_ms',{})
    duration=frame_ms(edit['frames'],fps)
    if padding is not None:
        from shared_padding import compile_padding_map,map_frame,map_ms
        original_source = recitation_windows(parse(chinese.read_bytes()).cues, trims, fps, fixed_ms)
        trims = _padded_trims(trims, compile_padding_map(padding))
        original_bindings=[{'cue_id':c.id,'frame':frame} for frame in fixed for c in original_source
                           if round(Fraction(c.start)*fps/1000)==frame]
        require(receipt.get('original_anchor_bindings')==original_bindings,
                '共用padding没有保留实际二号的原锚点身份及帧位')
        fixed_ms=[frame_ms(map_frame(padding,f),fps) for f in fixed]
        require(receipt.get('fixed_anchor_points_ms')==fixed_ms,'共用padding后锚点时码不符唯一映射')
        protected=[[map_ms(padding,a),map_ms(padding,b,side='before')] for a,b in protected]
        anchors={cid:map_ms(padding,value) for cid,value in anchors.items()}
        constraints=padding_constraints(constraints,padding)
        duration=frame_ms(padding['frames'],fps)
    checked=check(comparison.read_bytes(),srt.read_bytes(),{'source_sha256':sha(comparison),'target_sha256':sha(srt),
        'target_language':code,'language_policy':speech,'groups':groups,
        'speakers_by_cue':constraints['speakers_by_cue'],'anchors_ms':anchors,
        'fixed_anchor_points_ms':fixed_ms,'anchor_bindings':receipt.get('anchor_bindings',[]),
        'recitation_trims':trims,
        'acoustic_anchor_bindings':receipt.get('acoustic_anchor_bindings',[]),
        'protected_ranges_ms':protected,'duration_ms':duration,
        'target_line_counts':n,'frame_rate':manifest['source']['rate'],
        **{k:v for k,v in constraints.items() if k not in ('speakers_by_cue','protected_ranges_ms')}})
    require(checked['status']=='pass','实际合并稿独立复核失败：'+';'.join(checked['errors']))
    return {'merge':record(receipt_path),'srt':record(srt),'source_cue_ids':[cid for g in groups for cid in g['cue_ids']],
            'base_id':receipt['padding_plan']['sha256'] if padding is not None else 'original-axis02',
            'padding_plan':receipt.get('padding_plan'),
            'groups':[g['cue_ids'] for g in groups],'speech_policy':speech,'group_review':receipt['group_review'],
            'checks':{'actual_files':True,'cue_mapping':True,'target_and_chinese_text':True,
                      'language_rate':True,'anchors_and_protection':True,'independent_merge_check':True}}


def merge_jobs_record(course,run,group,worker,code,result_path,merge_path=None,jobs=None,claim_id=None):
    path=_merge_jobs_path(run,jobs);result=load(result_path)
    with _merge_jobs_lock(path):
        state,ctx,policy,_=_merge_jobs_current(course,run,path);own=_merge_jobs_group(state,group)
        claim=own['claim'];token=claim_id or result.get('claim_id')
        require(claim is not None and claim['worker']==worker and claim['claim_id']==token,
                '结果未绑定该组当前实际执行Agent与领取锁')
        require(code in own['languages'] and state['languages'][code]['status']=='running' and
                state['languages'][code]['claim_id']==token,'该语种未在本次领取中或已登记，不能重复接单')
        require(result.get('language_code')==code,'结果声明语种不符')
        status=result.get('status');proof=None
        if status in ('ready','complete'):
            require(merge_path is not None,'完成声明必须提供实际merge回执，不能只报done')
            proof=_merge_jobs_verify_ready(state,code,Path(merge_path),ctx)
            reference=state.get('pilot_reference')
            if code!=policy['pilot_language']:
                require(reference is not None,'其他语种缺少蒙古语参考')
                if proof['groups']!=reference['groups']:
                    require(isinstance(result.get('grouping_difference_reason'),str) and result['grouping_difference_reason'].strip(),
                            '与蒙古语合法cue分组不同须说明本语种完整句或边界依据，不能强套分组')
                    proof['grouping_difference_reason']=result['grouping_difference_reason']
            status='complete'
        elif status=='needs-shared-padding':
            require(merge_path is not None,'缺时测量必须提供实际合并结果回执')
            actual=load(merge_path)
            require(actual.get('status')=='needs-shared-padding' and actual.get('validated_grouping') is True,
                    '缺时测量须来自实际已核准分组结果，不接受自报完成或普通错误')
            require(actual.get('source')==state['request']['source_srt'],'实际缺时测量的原字幕来源不符本批')
            _,groups,speech=_merge_jobs_validate_reference(state,code,actual,ctx)
            target=parse(bound_file(state['request']['languages'][code]['target_srt']).read_bytes()).cues
            source_ids=state['request']['source_cue_ids']
            targets=dict(zip(source_ids,target,strict=True))
            for item in groups:
                lines=[line for cid in item['cue_ids'] for line in targets[cid].lines]
                units=count_units(lines,speech['counter'])
                require(item.get('units')==units and item.get('required_ms')==expected_duration(units,speech['rate']),
                        '实际缺时测量的目标语字符数或所需时长不符')
                require(item.get('target_lines')==lines,'实际缺时测量正文不符同版团队定稿')
            proof={'merge':record(Path(merge_path)),'group_review':actual['group_review'],
                   'groups':[g['cue_ids'] for g in groups],'source_cue_ids':[cid for g in groups for cid in g['cue_ids']],
                   'speech_policy':speech,'checks':{'actual_files':True,'cue_mapping':True,'semantic_reference_only':True,
                                                   'final_timing_passed':False}}
        else:
            require(status=='needs-review' and isinstance(result.get('reason'),str) and result['reason'].strip(),
                    '失败结果须为needs-review并给出具体原因')
        if proof is not None and code!=policy['pilot_language'] and status=='needs-shared-padding':
            reference=state.get('pilot_reference')
            require(reference is not None,'其他语种缺少蒙古语参考')
            if proof['groups']!=reference['groups']:
                require(isinstance(result.get('grouping_difference_reason'),str) and result['grouping_difference_reason'].strip(),
                        '与蒙古语合法cue分组不同须说明本语种完整句或边界依据，不能强套分组')
                proof['grouping_difference_reason']=result['grouping_difference_reason']
        state['languages'][code].update(status=status,result=record(Path(result_path)),proof=proof)
        if code==policy['pilot_language'] and proof is not None:
            state['pilot_reference']={**proof,'language_code':code,'final_timing_passed':status=='complete'}
        elif code==policy['pilot_language'] and not state.get('shared_padding'):state['pilot_reference']=None
        if not any(state['languages'][c]['status']=='running' for c in own['languages']):own['claim']=None
        state['history'].append({'event':'recorded','group':group,'worker':worker,'language_code':code,
                                 'status':status,'claim_id':token})
        _merge_jobs_write(path,state)
        return _merge_jobs_summary(state,path)


def merge_jobs_base(course,run,padding_plan_path,jobs=None):
    """Bind one black map to deficient languages after the batch is measured.

    Preserve completed original-base jobs and their proofs. Reuse translation
    and local evidence when the deficient group adopts its shared black map.
    """
    from shared_padding import validate_plan
    path=_merge_jobs_path(run,jobs);plan_path=Path(padding_plan_path).resolve()
    with _merge_jobs_lock(path):
        state,ctx,_,_=_merge_jobs_current(course,run,path)
        manifest,rough,edit,snapshot,chinese,binding=ctx
        plan=validate_plan(load(plan_path),binding=binding);reference=record(plan_path)
        require(plan['source_frames']==edit['frames'] and Fraction(plan['rate'])==Fraction(manifest['source']['rate']),
                '共同底板源帧数或帧率不符本片')
        if state.get('shared_padding'):
            require(state['shared_padding']==reference,'本批已绑定不同共用底板；保留原记录，须使用新jobs或版本')
            bound_file(state['shared_padding_coverage'])
            return _merge_jobs_summary(state,path)
        requested=state['request']['requested_languages']
        require(all(state['languages'][c]['status'] in ('complete','needs-shared-padding') for c in requested),
                '共同底板须收齐本批全部语种的实际测时，不能少语种先绑定')
        require(all(g['claim'] is None for g in state['groups'].values()),'有工作组仍持有领取锁，先登记实际结果')
        coverage_path=plan_path.with_name('coverage-'+plan['plan_sha256']+'.json')
        coverage=load(coverage_path)
        require(coverage.get('binding')==binding and coverage.get('plan')==reference and
                isinstance(coverage.get('languages'),list) and len(coverage['languages'])==len(requested) and
                set(coverage['languages'])==set(requested),'共同底板覆盖清单没有完整绑定本批语种')
        measurements={}
        for ref in coverage.get('measurements',[]):
            actual_path=bound_file(ref);actual=load(actual_path);code=actual.get('language_code')
            require(code in requested and code not in measurements,'共同底板测量来源语种未知或重复')
            require(ref==state['languages'][code]['proof']['merge'],'共同底板使用的测量并非本批已核准采用结果')
            if state['languages'][code]['status']=='complete':_merge_jobs_verify_ready(state,code,actual_path,ctx)
            else:_merge_jobs_validate_reference(state,code,actual,ctx)
            measurements[code]=actual
        require(set(measurements)==set(requested),'共同底板覆盖清单缺实际语种测量文件')
        fps=Fraction(manifest['source']['rate']);source=parse(chinese.read_bytes()).cues
        trims = []
        fixed,_=subtitle_boundaries(_merge_jobs_run_context(state),edit,snapshot,rough.get('insert_boundaries',[]),cue_trims=trims)
        source = recitation_windows(source, trims, fps, [frame_ms(f, fps) for f in fixed])
        all_ac_onsets={}
        for actual in measurements.values():
            rev_doc=load(bound_file(actual['group_review']))
            for row in (actual.get('acoustic_anchor_bindings') or rev_doc.get('acoustic_anchor_bindings') or []):
                if isinstance(row,dict) and isinstance(row.get('cue_id'),str) and type(row.get('axis02_frame')) is int and row.get('relation')=='late_onset_preroll':
                    prev=all_ac_onsets.get(row['cue_id'])
                    require(prev is None or prev==row['axis02_frame'],'各语种 Protocol B late_onset_preroll 起声帧不一致')
                    all_ac_onsets[row['cue_id']]=row['axis02_frame']
        cue_ranges=[{'cue_id':c.id,'frames':[max(round(Fraction(c.start)*fps/1000),all_ac_onsets.get(c.id,0)),round(Fraction(c.end)*fps/1000)]} for c in source]
        require([{k:r[k] for k in ('cue_id','frames')} for r in plan['cue_ranges']]==cue_ranges,
                '共同底板原cue帧表不符本片采用中文')
        roles=load(bound_file(state['request']['languages']['mn']['review']))['merge_constraints']['speakers_by_cue']
        require(all(row.get('role',roles[row['cue_id']])==roles[row['cue_id']] for row in plan['cue_ranges'])
                and all(all(roles[cid]==point['role'] for cid in point['source_cue_ids']) for point in plan['safe_points']),
                '共同底板安全切点的实际说话人不符')
        require(plan['anchors']==sorted(set(fixed)),'共同底板原锚点表不符实际二号')
        for request in plan['requests']:
            code=request['language_code']
            require(code in measurements and measurements[code].get('status')=='needs-shared-padding',
                    '不能替已通过或不在本批的语种虚构补黑需求')
            actual=measurements[code];known={tuple(g['cue_ids']):g for g in actual['groups']}
            speech=state['request']['languages'][code]['speech_policy']
            require(request['speech_policy']==speech,'共同底板需求语种参数不符本批')
            target=parse(bound_file(state['request']['languages'][code]['target_srt']).read_bytes()).cues
            targets=dict(zip(state['request']['source_cue_ids'],target,strict=True))
            from resolve_revision import digest
            review=load(bound_file(actual['group_review']))
            for group in request['groups']:
                key=tuple(group['source_cue_ids']);require(key in known,'共同底板需求改变了已核准测量分组')
                lines=[line for cid in key for line in targets[cid].lines]
                require(group['units']==count_units(lines,speech['counter']) and group['target_sha256']==digest(lines),
                        '共同底板需求正文或计数不符同版定稿')
                gap=review.get('required_gaps_after_source_cue',{}).get(key[-1],{}).get('minimum_gap_ms',0)
                require(group['start_frame']==round(Fraction(known[key]['start_ms'])*fps/1000) and group['gap_after_ms']==gap,
                        '共同底板需求起声或指定间隔不符实际测量')
        state['shared_padding']=reference;state['shared_padding_coverage']=record(coverage_path)
        require(coverage.get('group_policy')=='two-base-groups-v1', '测时覆盖清单须明确原版组和补黑组')
        affected=coverage['padding_languages']
        require(set(affected)<=set(requested), '补黑分组包含未知语种')
        require(set(affected)=={c for c in requested if measurements[c].get('status')=='needs-shared-padding'}, '补黑组与实际缺时测量不一致')
        state['padding_languages']=affected
        state['phase']='shared-base-adoption'
        for code in affected:
            job=state['languages'][code]
            job['prior_measurement']={'status':job['status'],'proof':job['proof'],'result':job['result']}
            job.update(status='pending',proof=None,result=None,dependency_change='one-shared-padding-base')
            job.pop('claim_id',None)
        if state.get('pilot_reference') and 'mn' in affected:
            state['pilot_reference']={**state['pilot_reference'],'reference_only':True,'final_timing_passed':False}
        state['history'].append({'event':'shared-base-bound','padding_plan':reference,
                                 'languages':affected,'reuse_translation_and_evidence':True})
        _merge_jobs_write(path,state)
        return _merge_jobs_summary(state,path)


def merge_jobs_status(course,run,jobs=None):
    path=_merge_jobs_path(run,jobs)
    with _merge_jobs_lock(path):
        state,ctx,_,_=_merge_jobs_current(course,run,path);changed=False
        for code,job in state['languages'].items():
            if job['status'] not in ('complete','needs-shared-padding'):continue
            try:
                bound_file(job['result'])
                proof=job['proof'];receipt_path=bound_file(proof['merge'])
                if job['status']=='complete':_merge_jobs_verify_ready(state,code,receipt_path,ctx)
                else:
                    receipt=load(receipt_path)
                    require(receipt.get('status')=='needs-shared-padding' and receipt.get('validated_grouping') is True,
                            '实际缺时测量回执不符')
                    _merge_jobs_validate_reference(state,code,receipt,ctx)
            except (OSError,ValueError,KeyError,TypeError) as exc:
                job.update(status='needs-review',invalidated_reason=str(exc));changed=True
                if (state.get('pilot_reference') or {}).get('language_code')==code:state['pilot_reference']=None
        if changed:_merge_jobs_write(path,state)
        return _merge_jobs_summary(state,path)


def prepare_chinese_master(course, run, review_path=None, out_path=None, *, max_duration_ms=None):
    """Build balanced Chinese master paragraph blocks (<=120s default) and ST1_中文合并源稿.srt for all target languages to follow."""
    from borrow_timing import build_chinese_master_groups
    if max_duration_ms is None:
        from merge_policy import confirmed_profiles
        max_duration_ms = int(confirmed_profiles().get('check_duration_ms', 120000))
    manifest, rough, edit, snapshot, chinese, binding = context(course, run)
    fps = Fraction(manifest['source']['rate'])
    trims = []
    fixed, _ = subtitle_boundaries(run, edit, snapshot, rough.get('insert_boundaries', []),
                                   ignore_pre_speech_gaps=True, cue_trims=trims)
    fixed_ms = [frame_ms(f, fps) for f in fixed]
    regions = [[frame_ms(a, fps), frame_ms(b, fps)] for a, b in _filtered_marker_regions(snapshot['markers'], ignore_pre_speech_gaps=True)]
    cues = recitation_windows(parse(chinese.read_bytes()).cues, trims, fps, fixed_ms)
    review = load(review_path) if review_path is not None else {}
    speakers = (review.get('merge_constraints') or {}).get('speakers_by_cue') or {}
    if not speakers:
        # Derive speaker per cue from scope.json turns if review not supplied
        scope = load(run / 'scope.json')
        for c in cues:
            mid_f = round(Fraction((c.start + c.end) / 2) * fps / 1000)
            role = 'lecturer'
            for t in scope.get('turns') or []:
                if t.get('action') == 'delete':
                    continue
                ta, tb = mapped(t['start'], edit['deleted']), mapped(t['end'], edit['deleted'])
                if ta <= mid_f < tb and t.get('speaker') in ('lecturer', 'audience', 'host'):
                    role = t['speaker']
                    break
            speakers[str(c.id)] = role
    sent_ends = {
        str(r['cue_id']) for r in (review.get('regroup_boundaries') or [])
        if isinstance(r, dict) and r.get('sentence_reviewed') and r.get('cue_id')
    } or None
    core_ms = {frame_ms(int(f), fps) for f in snapshot['markers'].keys()}
    anc_ms = {
        str(cid): int(ms) for cid, ms in (review.get('anchors_ms') or {}).items()
        if int(ms) in core_ms
    }
    groups = build_chinese_master_groups(
        cues, speakers, fixed_ms, regions,
        sentence_end_ids=sent_ends, max_duration_ms=max_duration_ms, anchors_ms=anc_ms,
    )
    cue_by_id = {str(c.id): c for c in cues}
    srt_lines = []
    for idx, g in enumerate(groups, 1):
        txt = ' '.join(' '.join(cue_by_id[cid].lines) for cid in g['cue_ids'])
        srt_lines.append(f'{idx}\n{stamp(g["start_ms"])} --> {stamp(g["end_ms"])}\n{txt}')
    out_json = Path(out_path) if out_path else (Path(run) / 'chinese-master-groups.json')
    out_srt = out_json.with_name('ST1_中文合并源稿.srt')
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_srt.write_text('\n\n'.join(srt_lines) + '\n', encoding='utf-8')
    doc = {
        'schema': 1,
        'binding': binding,
        'max_duration_ms': max_duration_ms,
        'groups_count': len(groups),
        'st1_chinese_srt': record(out_srt),
        **({'recitation_trims': trims} if trims else {}),
        'groups': groups,
    }
    out_json.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {
        'path': str(out_json),
        'st1_srt': str(out_srt),
        'groups_count': len(groups),
        'pre_merge_review_notice': {
            'stage': 'pre-subtitle-merge',
            'must_notify_user': True,
            'checkpoints_summary': '已完成粗剪准备进入字幕合并；执行前请先向用户汇报粗剪结果并提示 6 大卡点，确认无误后再继续合并与导入达芬奇 04 时间线。',
        },
    }


def verify_retranslation(course, run, language_code, srt_path, *, merge_path=None, language_profiles=None):
    """Verify a re-translated SRT meets the confirmed language rate floor and re-merge gate."""
    manifest, _, _, _, _, binding = context(course, run)
    fps = resolve_rate(manifest['source']['rate'])
    code = str(language_code or '').strip().lower()
    require(code, '重译字幕校验缺少 --language-code')
    srt_file = Path(srt_path).resolve()
    require(srt_file.is_file(), f'重译字幕不存在：{srt_file}')

    merge_doc = None
    if merge_path is not None:
        mp = Path(merge_path).resolve()
        require(mp.is_file(), f'合并回执不存在：{mp}')
        merge_doc = load(mp)

    profile_path = language_profiles or course_temporary_path(manifest, '合并字幕', 'language-profiles.json')
    configured = None
    if language_profiles is not None or profile_path.is_file():
        profiles = load(profile_path)
        require(isinstance(profiles, dict), '多语种配置表须按语种代码分项')
        configured = profiles.get(code)
    if configured is None and isinstance(merge_doc, dict) and isinstance(merge_doc.get('speech_policy'), dict):
        configured = merge_doc['speech_policy']
    policy = language_policy(code, configured)

    cues = parse(srt_file.read_bytes()).cues
    require(cues, f'重译字幕为空：{srt_file}')
    saved_counts = (merge_doc.get('target_line_counts') or {}) if isinstance(merge_doc, dict) else {}
    target_line_counts = {}
    for cue in cues:
        n = saved_counts.get(cue.id)
        if type(n) is int and 0 < n <= len(cue.lines):
            target_line_counts[cue.id] = n
        else:
            target_line_counts[cue.id] = len(cue.lines)

    failures = rate_failures(cues, policy, target_line_counts, fps, language_code)
    rate_pass = len(failures) == 0
    actual_sha = sha(srt_file)
    expected_sha = ((merge_doc or {}).get('srt') or {}).get('sha256') if isinstance(merge_doc, dict) else None
    merge_verified = bool(
        isinstance(merge_doc, dict)
        and merge_doc.get('rate_floor_verified') is True
        and expected_sha
        and expected_sha == actual_sha
    )
    requires_remerge = not merge_verified

    if not rate_pass:
        status = 'rate-floor-failed'
        guidance = (
            f"{language_code} 重译字幕仍有 {len(failures)} 条低于最低语速 {policy['rate']} 有效单位/分钟；"
            '请继续调整译文或安全分组后重跑 verify-retranslation，严禁跳过 merge 直接导入达芬奇。'
        )
    elif requires_remerge:
        status = 'ready-for-remerge'
        guidance = (
            '重译语速已达标，但必须重新执行 delivery_plan.py merge 生成新的合并 SRT 与 merge.json 回执，'
            '并通过 headless_timeline.py import-merged-subtitles 同步回达芬奇 04 时间线。'
        )
    else:
        status = 'verified-for-resolve'
        guidance = '重译字幕与 merge.json 已重新核验通过，可执行 import-merged-subtitles 同步回达芬奇 04 时间线。'

    return {
        'binding': binding,
        'language_code': code,
        'srt_path': str(srt_file),
        'srt_sha256': actual_sha,
        'speech_policy': policy,
        'rate_pass': rate_pass,
        'rate_floor_verified': rate_pass,
        'failures': failures,
        'merge_receipt_matches_srt': merge_verified,
        'requires_remerge': requires_remerge,
        'ready_for_resolve_import': rate_pass and not requires_remerge,
        'status': status,
        'auto_continue': True,
        'requires_user_input': False,
        'recovery_guidance': guidance,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=('binding','archive-selection','chinese-master','merge','source-merge','segments','upload-packet','register-proofread',
                                    'shared-padding','merge-jobs-init','merge-jobs-claim','merge-jobs-record','merge-jobs-status','merge-jobs-base','verify-retranslation'))
    for name in ('course','run','review','team'):
        p.add_argument('--'+name, type=Path, required=name in ('course','run'))
    p.add_argument('--merge', type=Path, action='append', default=[])
    p.add_argument('--library-root',type=Path)
    p.add_argument('--subtitle-archive',type=Path)
    p.add_argument('--archive-course-key')
    p.add_argument('--language-code')
    p.add_argument('--team-version')
    p.add_argument('--language-profiles',type=Path)
    p.add_argument('--approval',type=Path)
    p.add_argument('--language')
    p.add_argument('--version')
    p.add_argument('--segment',type=int)
    p.add_argument('--source-merge',type=Path)
    p.add_argument('--remote-receipt',type=Path)
    p.add_argument('--workbook-bundle',type=Path)
    p.add_argument('--padding-plan',type=Path)
    p.add_argument('--timing-mode',choices=('no-black-escalate','shared-padding'),default='no-black-escalate')
    p.add_argument('--moderate-max-ratio',type=float,default=1.25)
    p.add_argument('--master-groups',type=Path)
    p.add_argument('--out',type=Path)
    p.add_argument('--jobs',type=Path)
    p.add_argument('--languages',nargs='+')
    p.add_argument('--worker')
    p.add_argument('--group')
    p.add_argument('--claim-id')
    p.add_argument('--result',type=Path)
    p.add_argument('--srt',type=Path)
    p.add_argument('--max-duration-ms',type=int,default=None)
    a = p.parse_args()
    if a.stage=='merge-jobs-init':
        require(a.review,'字幕派单须提供 --review 多语种输入清单')
        result=merge_jobs_init(a.course,a.run,a.review,a.jobs,a.languages)
    elif a.stage=='merge-jobs-claim':
        require(a.group and a.worker,'领取须提供 --group 与实际Agent --worker')
        result=merge_jobs_claim(a.course,a.run,a.group,a.worker,a.jobs,a.languages)
    elif a.stage=='merge-jobs-record':
        require(a.group and a.worker and a.language_code and a.result and len(a.merge)<=1,
                '登记须提供 --group --worker --language-code --result，以及至多一份 --merge 实际回执')
        result=merge_jobs_record(a.course,a.run,a.group,a.worker,a.language_code,a.result,
                                 a.merge[0] if a.merge else None,a.jobs,a.claim_id)
    elif a.stage=='merge-jobs-status':
        result=merge_jobs_status(a.course,a.run,a.jobs)
    elif a.stage=='merge-jobs-base':
        require(a.padding_plan,'共同底板迁移须提供 --padding-plan')
        result=merge_jobs_base(a.course,a.run,a.padding_plan,a.jobs)
    elif a.stage=='shared-padding':
        require(a.review and a.merge,'共用padding须提供 --review 与各语种实际测量 --merge')
        result=prepare_shared_padding(a.course,a.run,a.review,a.merge)
    elif a.stage=='binding':
        _,rough,_,_,chinese,binding = context(a.course,a.run)
        result = {'binding':binding,'source_srt':record(chinese,binding['source_srt_sha256']),
                  'anchor_snapshot':rough['anchor_snapshot'],'insert_boundaries':rough.get('insert_boundaries',[])}
    elif a.stage=='archive-selection':
        from subtitle_archive import select
        require(a.subtitle_archive and a.archive_course_key and a.language_code and not (a.library_root or a.team),
                '字幕 ZIP 查询须明确指定归档文件、完整课程键和语种代码')
        _,_,_,_,chinese,binding = context(a.course,a.run)
        match=select(a.subtitle_archive,a.archive_course_key,a.language_code,chinese.read_bytes(),binding,a.team_version)
        result={k:v for k,v in match.items() if k!='target'}
        result['matched_cues']=len(match['target'])
    elif a.stage=='chinese-master':
        result = prepare_chinese_master(a.course, a.run, a.review, a.out, max_duration_ms=a.max_duration_ms)
    elif a.stage=='merge':
        require(a.review and sum(bool(item) for item in (a.team,a.library_root,a.subtitle_archive))==1
                and (not a.team or not (a.language_code or a.team_version))
                and (a.team or a.language_code)
                and bool(a.subtitle_archive)==bool(a.archive_course_key),
                '需要分组审查清单；团队定稿、翻译库+代码或字幕 ZIP+课程键+代码三选一')
        value = team_merge(a.course,a.run,a.team,a.review,library_root=a.library_root,
                           language_code=a.language_code,team_version=a.team_version,language_profiles=a.language_profiles,
                           subtitle_archive=a.subtitle_archive,archive_course_key=a.archive_course_key,padding_plan_path=a.padding_plan,
                           timing_mode=a.timing_mode,moderate_max_ratio=a.moderate_max_ratio,master_groups_path=a.master_groups)
        result = value if isinstance(value,dict) else {'path':str(value),'status':'ready'}
    elif a.stage=='source-merge':
        require(a.review,'中文合并须提供 --review')
        result = {'path':str(prepare_source_merge(a.course,a.run,a.review))}
    elif a.stage=='segments':
        require(a.review or (a.run/'shared-segments.json').is_file(), '初次分段需要自然断点和本批语种清单')
        result = {'path':str(prepare_segments(a.course,a.run,a.review,a.merge,a.source_merge,padding_plan_path=a.padding_plan))}
    elif a.stage=='register-proofread':
        require(a.remote_receipt,'登记已有校对项目须提供 --remote-receipt')
        from heygen_upload import register_proofread
        result = register_proofread(load(a.course),a.remote_receipt)
    elif a.stage=='verify-retranslation':
        require(a.language_code and a.srt,'重译字幕核验须提供 --language-code 与 --srt')
        result = verify_retranslation(
            a.course, a.run, a.language_code, a.srt,
            merge_path=(a.merge[0] if a.merge else None),
            language_profiles=a.language_profiles,
        )
    else:
        require(a.approval and a.language and a.version and a.segment, '上传交接须有授权、语种、定稿版本与段号')
        result = upload_packet(a.course,a.run,a.approval,a.language,a.version,a.segment,a.workbook_bundle)
    print(json.dumps(result,ensure_ascii=False))


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'delivery_plan.py')
