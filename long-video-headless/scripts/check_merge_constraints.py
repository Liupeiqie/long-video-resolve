"""Check explicit source-cue speaker, anchor, protected ranges and per-group rate.

Manifest binds source/target SRT hashes and supplies source cue speaker identities,
group cue_ids, target group ids, anchors_ms, protected_ranges_ms and duration_ms.
This checks declared evidence; it does not establish audiovisual facts.
"""
import argparse
import json
from fractions import Fraction
from pathlib import Path
from subtitles import parse, sha, count_units, recitation_windows
from merge_policy import (language_policy, expected_duration, fixed_boundaries, boundary_errors,
                          interaction_segment_errors, rate_failures, anchor_binding_errors,
                          validate_sentence_groups, resolve_acoustic_anchor_bindings)


def check(source, target, manifest):
    errors = []
    if manifest['source_sha256'] != sha(source) or manifest['target_sha256'] != sha(target):
        errors.append('input_hash_mismatch')
    src, dst = parse(source).cues, parse(target).cues
    src = recitation_windows(src, manifest.get('recitation_trims'), manifest.get('frame_rate'),
                             manifest.get('fixed_anchor_points_ms', []))
    lookup = {c.id: c for c in src}
    groups = manifest['groups']
    policy = language_policy(manifest.get('target_language', 'mn'), manifest.get('language_policy'))
    speakers_map = manifest['speakers_by_cue']
    if set(speakers_map) != set(lookup) or not all(speakers_map.values()):
        errors.append('source_speaker_identities_missing')
    anchors = manifest['anchors_ms']
    values = list(anchors.values()) if isinstance(anchors, dict) else anchors
    acoustic_bindings = manifest.get('acoustic_anchor_bindings', [])
    acoustic = resolve_acoustic_anchor_bindings(src, acoustic_bindings, manifest.get('frame_rate'))
    onset_by_cue = acoustic['onset_by_cue']
    tail_clamps = acoustic['tail_clamps']
    required_starts = fixed_boundaries(src, speakers_map, [], manifest['protected_ranges_ms'], acoustic=acoustic)
    fixed = required_starts | set(values) | set(manifest.get('fixed_anchor_points_ms', []))
    for point in required_starts:
        if point not in {c.start for c in dst}:
            errors.append(f'fixed_boundary_not_group_start:{point}')
    errors.extend(anchor_binding_errors(src, groups, dst, anchors, fixed, manifest.get('frame_rate'),
                                       manifest.get('anchor_bindings', []), acoustic_bindings))
    try:
        validate_sentence_groups(groups, lookup, manifest.get('single_sentence_cue_ids', []),
                                 manifest.get('sentence_ids_by_cue', {}))
    except ValueError as exc:
        errors.append('sentence_group_boundary:' + str(exc))
    if [i for g in groups for i in g['cue_ids']] != [c.id for c in src]:
        errors.append('source_coverage_or_order')
    if len(groups) != len(dst):
        errors.append('group_count')
    rows = []
    for group, cue in zip(groups, dst):
        ids = group['cue_ids']
        speakers = {manifest['speakers_by_cue'].get(i) for i in ids}
        if None in speakers or len(speakers) != 1:
            errors.append(f'{cue.id}:speaker_boundary_or_missing_identity')
        start = onset_by_cue.get(ids[0], lookup[ids[0]].start)
        end = tail_clamps.get(ids[-1], lookup[ids[-1]].end)
        errors.extend(f'{cue.id}:{e}' for e in boundary_errors(ids, cue.start, cue.end, lookup, speakers_map, fixed, manifest['protected_ranges_ms'], acoustic=acoustic))
        if len(speakers) == 1:
            role = next(iter(speakers))
            if group.get('role', role) != role:
                errors.append(f'{cue.id}:declared_role_differs_from_source_speaker')
            errors.extend(f'{cue.id}:{e}' for e in interaction_segment_errors(
                role, cue.start, cue.end, group.get('voice_track'), group.get('lip_sync_subject'), manifest))
        if max(end-start, cue.end-cue.start) > policy['check_duration_ms'] and not group.get('duration_exception_reason'):
            errors.append(f'{cue.id}:over_language_duration_without_reason')
        if cue.start < 0 or cue.end > manifest['duration_ms']:
            errors.append(f'{cue.id}:outside_video')
        n=manifest.get('target_line_counts',{}).get(cue.id,len(cue.lines))
        if type(n) is not int or not 0<n<=len(cue.lines):
            errors.append(f'{cue.id}:target_line_mapping_invalid')
            n=len(cue.lines)
        chars = count_units(cue.lines[:n], policy['counter'])
        eff_rate = group.get('effective_rate')
        if eff_rate is not None:
            try:
                if Fraction(str(eff_rate)) < Fraction(str(policy['rate'])):
                    errors.append(f'{cue.id}:below_confirmed_language_rate')
            except (TypeError, ValueError, ZeroDivisionError):
                errors.append(f'{cue.id}:invalid_effective_rate')
                eff_rate = policy['rate']
        else:
            eff_rate = policy['rate']
        expected = expected_duration(chars, eff_rate)
        if Fraction(chars*60000,cue.end-cue.start)<Fraction(str(policy['rate'])):
            errors.append(f'{cue.id}:below_confirmed_language_rate')
        tolerance=max(1, float(Fraction(1000)/Fraction(manifest['frame_rate']))+1) if manifest.get('frame_rate') else 1
        if abs(cue.end-cue.start-expected) > tolerance:
            errors.append(f'{cue.id}:not_language_rate_timing')
        rows.append({'id':cue.id,'speaker':list(speakers),'characters':chars,
                     'start_ms':cue.start,'end_ms':cue.end,'expected_duration_ms':expected,
                     'rate':chars*60000/(cue.end-cue.start),'unused_original_window_ms':end-cue.end,
                     'gap_to_next_ms': dst[len(rows)+1].start-cue.end if len(rows)+1<len(dst) else manifest['duration_ms']-cue.end})
    if manifest.get('frame_rate'):
        errors.extend(f"{r['group']}:below_confirmed_language_frame_rate" for r in rate_failures(
            dst,policy,{c.id:manifest.get('target_line_counts',{}).get(c.id,len(c.lines)) for c in dst},manifest['frame_rate']))
    return {'status':'pass' if not errors else 'fail','errors':errors,'groups':rows,
            'evidence_scope':'declared source cue identities, anchors and protected ranges; not new full-video listening',
            'language_policy':policy,'gaps_are_errors':False,
            'picture_constraints_checked':bool(manifest.get('interaction') or manifest.get('picture_windows_by_role')),
            'source_sha256':sha(source),'target_sha256':sha(target)}


if __name__ == '__main__':
    p=argparse.ArgumentParser()
    for name in ['source','target','manifest','report']: p.add_argument('--'+name,required=True)
    a=p.parse_args()
    result=check(Path(a.source).read_bytes(),Path(a.target).read_bytes(),json.loads(Path(a.manifest).read_text(encoding='utf-8')))
    out=Path(a.report)
    if out.exists(): raise SystemExit('Refusing to overwrite report')
    out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'status':result['status'],'errors':result['errors'],'groups':len(result['groups'])},ensure_ascii=False))
    raise SystemExit(0 if result['status']=='pass' else 1)
