#!/usr/bin/env python3
"""Source-bound join inventory and final in-app handoff gate (never renders)."""
from __future__ import annotations
import argparse
from fractions import Fraction
import json
import math
from pathlib import Path

from course_plan import load, require, sha, publish
from resolve_revision import fingerprint
from speech_junctions import artifact

POLICY = 'edit-finish-v1'


def intro_boundary(turn, bundle):
    """A scene/contact-sheet sample alone cannot certify the packaging end."""
    proof = artifact(bundle, turn.get('intro_boundary_ref'), 'intro_boundary_review')
    end = turn['end']; scope = proof.get('reviewed_range', [])
    require(proof.get('confirmed') is True and proof.get('evidence_ref')
            and len(scope) == 2 and scope[0] == 0 and scope[1] > end
            and proof.get('frame_accurate') is True
            and proof.get('first_retained_frame') == end
            and type(proof.get('last_packaging_frame')) is int
            and 0 <= proof['last_packaging_frame'] < end
            and type(proof.get('first_required_audio_frame')) is int
            and end <= proof['first_required_audio_frame'] < scope[1]
            and proof.get('retained_opening_role') in ('host', 'lecturer', 'audience')
            and proof.get('host_intro_and_gifts_preserved') is True
            and proof.get('packaging_absent_after_cut') is True,
            'intro_boundary_not_frame_verified_or_host_audio_cut')
    return proof


def choose_boundary(release, next_onset, rate, scene_cuts=(), postroll=0, preroll=.15):
    """Use the reviewed content end, with no automatic post-roll. VAD alone is insufficient."""
    import math
    rate = Fraction(rate)
    require(0 <= release < next_onset and postroll >= 0 and preroll >= 0, 'invalid_audio_bounds')
    start = math.ceil((Fraction(str(release)) + Fraction(str(postroll))) * rate)
    end = math.floor((Fraction(str(next_onset)) - Fraction(str(preroll))) * rate)
    # Snap only inside proven non-speech margins; subtitle endpoints never choose a cut.
    safe_start = math.ceil(Fraction(str(release)) * rate)
    candidates = [f for f in scene_cuts if safe_start <= f <= start]
    if candidates:start = max(candidates)
    require(start < end, 'no_safe_delete_window')
    return {'audio_end_frame':safe_start, 'cut_start_frame':start, 'cut_end_frame':end,
            'next_audio_onset_frame':math.floor(Fraction(str(next_onset))*rate)}


def catalog(edit, rate):
    rate = Fraction(rate); spans = edit['retained']
    require(spans and sum(b-a for a,b,o,t in spans) == edit['frames'], 'invalid_retained_coverage')
    require(spans[0][2] == 0 and all(y[2] == x[2]+x[1]-x[0] for x,y in zip(spans,spans[1:])),
            'output_gap_or_overlap')
    short = []
    for i,(a,b,o,t) in enumerate(spans):
        require(0 <= a < b and t in (1,2), 'invalid_span')
        if Fraction(b-a,rate) <= 3:
            short.append({'id':f'short:{o}:{o+b-a}', 'source_range':[a,b], 'output_range':[o,o+b-a],
                          'track':t, 'frames':b-a, 'forced_review':Fraction(b-a,rate)<2,
                          'micro_picture_candidate':Fraction(b-a,rate)<=Fraction(6,25),
                          'previous_source_frame':spans[i-1][1]-1 if i else None})
    return {'policy':POLICY,'frames':edit['frames'],'rate':str(rate),
            'joins':[{'id':f'join:{f}','frame':f} for f in sorted(set(edit['joins']))], 'short_clips':short}


def natural_short_shot(review, ref, target, scenes):
    proof = artifact(review,ref,'natural_short_shot_review')
    require(scenes is not None and proof.get('confirmed') is True and proof.get('evidence_ref')
            and proof.get('output_range')==target['output_range'] and proof.get('source_range')==target['source_range']
            and proof.get('source_transition_natural') is True
            and proof.get('contains_substantive_speech') is True
            and proof.get('actual_speaker') in ('lecturer','host','audience')
            and proof.get('substantive_utterance','').strip(),
            'short_audience_needs_natural_picture_and_substantive_speech:'+target['id'])
    source = target['source_range']
    require(any([r['start'],r['end']]==source and r['class']=='audience' for r in scenes['shots']),
            'short_audience_not_an_intact_source_shot:'+target['id'])
    audio = artifact(review,proof.get('raw_audio_ref'),'raw_audio_analysis')
    scope = audio.get('reviewed_range',[])
    require(audio.get('confirmed') is True and audio.get('evidence_ref') and len(scope)==2
            and scope[0] <= source[0] < source[1] <= scope[1],
            'short_audience_original_audio_evidence_missing:'+target['id'])
    return True


def check_finish(edit_path, snapshot_path, review_path, readback_path, *, picture_plan=None, picture_baseline=None,
                 cleanup_scan=None, scenes_path=None, live=False):
    from rough_feedback import region_spans, require_subtitle_free, short_audience

    edit, snap, review, readback = map(load, (edit_path,snapshot_path,review_path,readback_path))
    require(snap.get('fingerprint') == fingerprint(snap), 'finish_snapshot_fingerprint_invalid')
    require(review.get('policy') == POLICY and review.get('edit_sha256') == sha(edit_path)
            and review.get('candidate_fingerprint') == snap['fingerprint']
            and review.get('baseline_fingerprint') == snap['fingerprint'], 'finish_review_stale')
    require(snap['start']==0 and snap['end']==edit['frames'], 'finish_duration_wrong')
    require(all(readback.get(k) is True for k in ('mechanical_structure_pass','safe_deletions_verified',
            'speech_boundary_policy_verified','live_readback_verified')) and not readback.get('historical_regression'),
            'source_readback_not_passed')
    require(readback.get('project_id')==snap['project_id'] and readback.get('timeline_id')==snap['timeline_id'],
            'finish_wrong_project_or_timeline')
    if picture_plan:
        from picture_cleanup import validate_plan, verify_snapshot
        require(picture_baseline, 'picture_baseline_required')
        base, plan=load(picture_baseline),load(picture_plan)
        validate_plan(base,plan)
        verify_snapshot(base,snap,plan)
        require(readback['candidate_fingerprint']==base['fingerprint'], 'picture_source_readback_stale')
    else:
        require(readback['candidate_fingerprint']==snap['fingerprint'], 'source_readback_stale')
    source_snap=base if picture_plan else snap
    require(edit.get('baseline_fingerprint') and edit['baseline_fingerprint']==readback.get('baseline_fingerprint'),
            'finish_edit_source_baseline_mismatch')
    require(readback.get('content_evidence_pass') is True or
            readback.get('errors',{}).get('content_evidence')==['unresolved_review_turns'],
            'finish_content_evidence_failed')
    expected_video=sorted((o,o+b-a,a,t) for a,b,o,t in edit['retained'])
    actual_video=sorted((r['start'],r['end'],r['src'],r['track']) for r in source_snap['tracks']['video'])
    require(actual_video==expected_video, 'finish_edit_source_frames_mismatch')
    expected_audio=sorted((o,o+b-a,a,1) for a,b,o,t in edit['retained'])
    actual_audio=sorted((r['start'],r['end'],r['src'],r['track']) for r in source_snap['tracks']['audio'])
    require(actual_audio==expected_audio,'finish_edit_audio_frames_mismatch')
    from editorial_qc import analyze_editorial_qc
    run_root = Path(edit_path).resolve().parent
    edited_srt_p = run_root / 'edited.srt'
    approved_dark = (
        [de['range'] for de in (load(cleanup_scan).get('dark_entries') or []) if isinstance(de, dict) and de.get('range')]
        if cleanup_scan else []
    )
    qc_struct = analyze_editorial_qc(
        edit=edit,
        scenes=load(scenes_path) if scenes_path else None,
        snap=source_snap,
        srt_path=edited_srt_p if edited_srt_p.is_file() else None,
        pixel_check=False,
        edit_sha256=sha(edit_path),
        approved_dark_ranges=approved_dark,
    )
    require(qc_struct.get('p0_pass') is True,
            'editorial_qc_p0_failed:' + ';'.join(str(d.get('code')) for d in (qc_struct.get('p0_defects') or [])))
    qc_path = run_root / 'evidence' / 'join-review' / 'editorial-qc.json'
    qc_doc = None
    qc_meta = review.get('editorial_qc')
    if qc_meta is not None or qc_path.is_file():
        require(qc_path.is_file(), f'editorial_qc_missing:{qc_path}')
        qc_doc = load(qc_path)
        require(qc_doc.get('p0_pass') is True and int(qc_doc.get('p0_defect_count') or 0) == 0,
                'editorial_qc_report_not_passed')
        if qc_doc.get('edit_sha256') is not None:
            require(qc_doc.get('edit_sha256') == sha(edit_path), 'editorial_qc_stale_edit_sha256')
        if isinstance(qc_meta, dict):
            require(qc_meta.get('p0_pass') is True and qc_meta.get('edit_sha256') == sha(edit_path)
                    and qc_meta.get('report_sha256') == sha(qc_path),
                    'editorial_qc_review_binding_mismatch')
    items=catalog(edit,snap['settings']['timelineFrameRate'])
    scenes = None
    if scenes_path:
        require(edit.get('scenes_sha256')==sha(scenes_path), 'finish_scene_classification_changed')
        scenes = load(scenes_path)
    automatic = bool(picture_plan and 'retained_short_shots' in plan)
    short_report = None
    if automatic:
        require(scenes is not None and cleanup_scan, '缺少二号短镜头复扫或一号镜头分类')
        # The actual-picture gate replaces the old item-length catalog.
        items['short_clips'] = []
    expected={r['id'] for r in items['joins']+items['short_clips']}
    checks=review.get('checks',[])
    require(len(checks)==len(expected) and {r['id'] for r in checks}==expected, 'finish_checks_not_exhaustive')
    for row in checks:
        require(row.get('decision') in ('keep_verified','cut_corrected'), 'unfinished_edit_issue:'+row['id'])
        evidence=artifact(review,row.get('evidence_ref'),'edit_finish_review')
        require(evidence.get('confirmed') is True and evidence.get('evidence_ref')
                and evidence.get('item_id')==row['id'] and evidence.get('decision')==row['decision']
                and all(evidence.get(k) is True for k in ('speech_release_intact','next_onset_intact',
                    'picture_continuity_checked','subtitle_text_intact','av_subtitles_in_sync')),
                'finish_evidence_incomplete:'+row['id'])
        target=next(r for r in items['joins']+items['short_clips'] if r['id']==row['id'])
        if cleanup_scan and target.get('track') == 2 and target['frames'] < 3 * Fraction(snap['settings']['timelineFrameRate']):
            natural = (row['decision']=='keep_verified' and evidence.get('natural_short_shot_ref')
                       and natural_short_shot(review,evidence['natural_short_shot_ref'],target,scenes))
            require(natural or
                    (evidence.get('required_picture_action') and evidence.get('required_picture_ref')),
                    'short_audience_picture_requires_specific_evidence:'+row['id'])
        scope=evidence.get('reviewed_output_range',[])
        a,b=target.get('output_range',[target.get('frame'),target.get('frame')])
        context=math.ceil(Fraction(snap['settings']['timelineFrameRate'])/2)
        require(len(scope)==2 and 0<=scope[0]<=max(0,a-context)
                and min(snap['end'],b+context)<=scope[1]<=snap['end'], 'finish_context_not_covered')
    require(review.get('repairable_issues_remaining')==[], 'repairable_issues_remain')
    regions = region_spans(snap['markers'])
    require_subtitle_free([(s['start'], s['end']) for s in snap['tracks']['subtitle']], regions, snap['end'])
    if cleanup_scan:
        scan = load(cleanup_scan)
        require(scan['fingerprint'] == snap['fingerprint'] and scan['timeline_id'] == snap['timeline_id']
                and scan['video_items_scanned'] == len(snap['tracks']['video'])
                and scan['short_audience'] == short_audience(snap) and scan['no_subtitle_regions'] == regions,
                'cleanup_scan_stale_or_incomplete')
        decisions = review.get('dark_entry_reviews', [])
        require([r['range'] for r in decisions] == [r['range'] for r in scan['dark_entries']],
                'dark_entry_requires_bright_start_or_specific_scene_evidence')
        for row in decisions:
            evidence = artifact(review, row.get('evidence_ref'), 'natural_light_review')
            require(evidence.get('confirmed') is True and evidence.get('evidence_ref')
                    and evidence.get('output_range') == row['range']
                    and evidence.get('classification') in ('natural_dark_scene', 'normal_exposure_change'),
                    'dark_entry_requires_bright_start')
    current = snap
    if live:
        from resolve_revision import read_live
        current = read_live(snap['project_id'],snap['timeline_id'])
        require(fingerprint(current)==snap['fingerprint'], 'finish_live_changed')
    if automatic:
        from short_shots import verify_short_shots
        short_report = verify_short_shots(current, scenes, plan)
    listening_blocked = (
        review.get('actual_listening_pass') is False
        or review.get('audio_capability') == 'text_only'
    )
    autonomous = (
        bool(cleanup_scan)
        and live
        and readback.get('content_evidence_pass') is True
        and not listening_blocked
    )
    completion = 'needs-listening' if listening_blocked else ('autonomous-pass' if autonomous else 'needs-evidence')
    return {'policy':POLICY,'finish_pass':True,'live_readback_verified':live,
            'actual_listening_pass': not listening_blocked,
            'audio_capability': review.get('audio_capability'),
            'editorial_qc_pass': True,
            'editorial_qc_pixel_checked': bool(qc_doc.get('pixel_checked')) if qc_doc else False,
            'editorial_qc_sha256': sha(qc_path) if qc_path.is_file() else None,
            'candidate_fingerprint':snap['fingerprint'],'project_id':snap['project_id'],'timeline_id':snap['timeline_id'],
            'edit_sha256':sha(edit_path),'review_sha256':sha(review_path),'readback_sha256':sha(readback_path),
            'joins_checked':len(items['joins']),
            'short_clips_checked':len(short_report) if automatic else len(items['short_clips']),
            **({'retained_short_shots':short_report} if automatic else {}),
            'repairable_issues_remaining':[],'no_subtitle_regions':regions,
            'cleanup_scan_sha256':sha(cleanup_scan) if cleanup_scan else None,
            'autonomous_edit_pass':autonomous, 'completion_state':completion,
            'human_review_status':'pending',
            'final_pass':autonomous,'video_exported':False}


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='op',required=True)
    c=sub.add_parser('catalog');c.add_argument('--edit',required=True);c.add_argument('--rate',required=True);c.add_argument('--output',required=True)
    c=sub.add_parser('check')
    for key in ('edit','snapshot','review','readback-report','output'):c.add_argument('--'+key,required=True)
    c.add_argument('--picture-plan');c.add_argument('--picture-baseline');c.add_argument('--cleanup-scan')
    c.add_argument('--scenes')
    c.add_argument('--live',action='store_true')
    a=p.parse_args()
    result=catalog(load(a.edit),a.rate) if a.op=='catalog' else check_finish(a.edit,a.snapshot,a.review,a.readback_report,
        picture_plan=a.picture_plan,picture_baseline=a.picture_baseline,cleanup_scan=a.cleanup_scan,
        scenes_path=a.scenes,live=a.live)
    publish(a.output,result);print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
