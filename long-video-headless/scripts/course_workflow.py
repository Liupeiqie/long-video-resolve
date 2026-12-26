#!/usr/bin/env python3
"""Built-in local rough-cut stages. Semantic inputs are produced by the active Agent."""
from argparse import ArgumentParser, Namespace
from fractions import Fraction
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time

from course_plan import (check_source, compile_edit, load, mapped, require,
                         require_course_run_directory, require_no_symlinks, scene_plan, sha)
from resolve_revision import collect, digest, fingerprint, predicted, remaining, validate
from subtitles import merge, parse
import resolve_course as resolve


def profile(course, interpretation, batch_size=1, environment=None, *, picture_repair=False, video_category=None, video_subprofile=None, render_review_mp4=None):
    require(interpretation in ('absent', 'present', 'unknown'), 'Declare interpretation as absent, present or unknown')
    manifest = load(course)
    environment = environment or {}
    from category_router import resolve_profile
    from content_contract import resolve_content_route, canonical_category
    explicit_routing = bool(video_category or video_subprofile or manifest.get('video_category') or manifest.get('video_subprofile') or manifest.get('content_route'))
    declared = interpretation
    # Historical graph-only callers can request a conservative unknown graph.
    # Production startup requires explicit source-bound fields before persisting it.
    if (not explicit_routing and interpretation == 'unknown' and not manifest.get('interpretation')
            and canonical_category(manifest.get('content') or manifest.get('course')) in ('speech', 'qa')):
        declared = 'present'
    route = resolve_content_route(manifest, video_category=video_category,
                                  video_subprofile=video_subprofile, interpretation=declared)
    routed = resolve_profile({'content_route': route})
    interpretation = route['interpretation']
    speech = route['allow_interpretation_cuts']
    from scene_detection import worker_budget,worker_allocations
    scene_limit=worker_budget(environment)

    def stage(name, outputs, needs=(), *, reviews=(), inputs=(), evidence=(), kind='file'):
        argv = ['{python}', '{scripts}/course_workflow.py', name, '--course', '{course}', '--run', '{run}']
        paths = ['{run}/'+p for p in reviews]
        step = {'id': name, 'kind': kind, 'needs': list(needs), 'argv': argv,
                'inputs': paths + ['{run}/'+p for p in inputs],
                'review_inputs': paths, 'evidence_inputs': ['{run}/'+p for p in evidence],
                'outputs': ['{run}/'+p for p in outputs], 'attempts': 1}
        if kind == 'sdk':
            step['kind'] = 'file'
            step['code_inputs'] = ['{scripts}/headless_timeline.py']
        return step

    scan = stage('scene_scan', ['scan.json'], kind='analysis')
    scan['argv'] = ['{python}', '{scripts}/scene_detection.py', 'scan', manifest['source']['path'],
                    '--report', '{run}/scan.json', '--checkpoint-dir', '{run}/scene-blocks',
                    '--workers', str(worker_allocations(batch_size,scene_limit)[0]),
                    '--timings','{run}/scene-timings.json','--replace-report']
    scan['resource']='scene-scan'
    scene_evidence=stage('scene_evidence',['scene-evidence.json'],['scene_scan'])
    scene_evidence['prepared_media']=True
    steps = [scan,scene_evidence]
    if speech:
        audio=stage('audio_analysis', ['speech.json'], kind='analysis')
        audio['binding_scope']='source-audio'
        steps.append(audio)
        steps.append(stage('interpretation_candidates', ['interpretation-candidates.json'],
                           ['audio_analysis','scenes']))
        evidence=stage('interpretation_evidence',['evidence-windows.json','source-languages.json'],
                       ['interpretation_candidates','resolve_01'])
        evidence['optional_inputs']=['{run}/reviews/languages.json','{run}/reviews/decisions.json','{run}/scope.json']
        evidence['optional_evidence_inputs']=['{run}/reviews/decisions.json','{run}/scope.json']
        evidence['prepared_media']=True
        steps.append(evidence)
    steps += [
        stage('scenes', ['scenes.json'], ['scene_scan','scene_evidence'], reviews=['reviews/scenes.json']),
        stage('resolve_01', ['01.sdk.json','01.otio'], ['scenes'], kind='sdk'),
        stage('source_cleanup_scan', ['source-cleanup.json'], ['resolve_01'], kind='analysis'),
        stage('decisions', ['edit.json', 'edited.srt', 'scope.json'],
              ['resolve_01', 'scenes', 'source_cleanup_scan'] + (['interpretation_candidates','interpretation_evidence'] if speech else []),
              reviews=['reviews/decisions.json'], evidence=['reviews/decisions.json']),
        stage('resolve_02', ['02.sdk.json','02-owner.json','02-unanchored.otio'], ['decisions', 'scenes', 'resolve_01'], kind='sdk'),
        stage('anchor_plan', ['anchors.json', 'anchor-scope.json'], ['resolve_02', 'decisions','scenes'],
              reviews=['reviews/anchors.json'], evidence=['reviews/anchors.json']),
        stage('anchors', ['anchor-report.json', 'anchored.sdk.json','02.otio'], ['anchor_plan', 'resolve_02'], kind='sdk'),
        stage('readback', ['source-readback.json'], ['anchors', 'resolve_02', 'resolve_01', 'decisions'], kind='sdk'),
        stage('picture_plan', ['picture-plan.json'], ['readback','anchors','scenes','decisions'],
              reviews=['reviews/picture.json'] if picture_repair else (),
              evidence=['reviews/picture.json'] if picture_repair else ()),
        stage('picture_cleanup', ['picture-final.sdk.json'], ['picture_plan','readback','anchors'], kind='sdk'),
        stage('cleanup_scan', ['cleanup.json'], ['picture_cleanup','source_cleanup_scan','scenes'], kind='analysis'),
        stage('finish_evidence', ['finish-evidence.json'], ['cleanup_scan','decisions','picture_cleanup']),
        stage('finish_check', ['finish-report.json'], ['readback', 'cleanup_scan', 'decisions', 'anchors','scenes','picture_cleanup','finish_evidence'],
              reviews=['reviews/finish.json'], evidence=['reviews/finish.json'], kind='sdk'),
        stage('rough_delivery', ['rough-delivery.json'], ['finish_check', 'anchors', 'decisions']),
        stage('resolve_03', ['03.receipt.json'], ['rough_delivery', 'scenes', 'resolve_01'],
              inputs=['edit.json'], kind='sdk'),
    ]
    next(s for s in steps if s['id']=='finish_evidence')['prepared_media']=True
    next(s for s in steps if s['id']=='finish_evidence')['code_inputs']=['{scripts}/media_engine.py']
    want_preview = (
        render_review_mp4 if render_review_mp4 is not None
        else (routed.get('default_render_review_mp4', True) if explicit_routing else True)
    )
    if want_preview:
        preview=stage('review_preview',['review-ready.json','02-review.mp4'],['resolve_03','rough_delivery'])
        preview['timeout']=7200
        preview['code_inputs']=['{scripts}/media_engine.py']
        steps.append(preview)
    if speech:
        steps += [
            stage('residual_candidates', ['residual-candidates.json'],
                  ['resolve_02','decisions','interpretation_candidates']),
            stage('residual_evidence',['residual-evidence-windows.json'],['residual_candidates','decisions','interpretation_evidence']),
            stage('residual_review', ['residual-report.json'], ['residual_candidates','residual_evidence','decisions','resolve_01'],
                  reviews=['reviews/residual.json'], evidence=['reviews/residual.json']),
        ]
        residual_evidence=next(step for step in steps if step['id']=='residual_evidence')
        residual_evidence['prepared_media']=True
        residual_evidence['optional_inputs']=['{run}/reviews/residual.json']
        residual_evidence['optional_evidence_inputs']=['{run}/reviews/residual.json']
        for name in ('anchor_plan','finish_check','rough_delivery'):
            next(step for step in steps if step['id']==name)['needs'].append('residual_review')
        delivery = next(step for step in steps if step['id']=='rough_delivery')
        delivery['argv'].append('--require-residual')
    for name in ('picture_plan','cleanup_scan','finish_check','rough_delivery'):
        step = next(step for step in steps if step['id']==name)
        step['argv'].append('--picture-repair')
        if 'reconcile_argv' in step:
            step['reconcile_argv'].append('--picture-repair')
    next(step for step in steps if step['id']=='decisions')['optional_inputs']=['{run}/decision-evidence-windows.json']
    if not speech:
        next(step for step in steps if step['id']=='decisions')['argv'].append('--no-interpretation')
    return {'workflow':'rough-cut', 'interpretation':interpretation, 'python':environment.get('python', os.sys.executable),
            'video_category': routed['category'], 'video_subprofile': routed['subprofile'],
            'difficulty_tier': routed['difficulty_tier'], 'profile_config': routed, 'content_route': route,
            'render_review_mp4': render_review_mp4,
            'required_modules':['numpy', 'scenedetect', 'opentimelineio'] + (['faster_whisper'] if speech else []),
            'models':[], 'workers':2,'scene_process_budget':scene_limit, 'stages':steps}


def write(path, value):
    """Publish generated outputs atomically. Review inputs are always separate."""
    raw = value if isinstance(value, bytes) else (json.dumps(value, ensure_ascii=False, indent=2)+'\n').encode()
    if path.is_file() and path.read_bytes() == raw:
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(raw)
        name = Path(f.name)
    try:
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def archive_edit_dependents(run, old_edit_sha, new_edit_sha):
    """Keep source/Stage 2 evidence; archive only products bound to a changed 02 edit."""
    if not old_edit_sha or old_edit_sha == new_edit_sha:
        review_path = run / 'reviews/anchors.json'
        review_sha = load(review_path).get('edit_sha256') if review_path.is_file() else None
        if not review_sha or review_sha == new_edit_sha:
            return None
        old_edit_sha = review_sha
    import shutil
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    dest = run / 'history' / f'edit-{old_edit_sha[:12]}-{stamp}'
    names = [
        'reviews/anchors.json', 'reviews/picture.json', 'reviews/finish.json', 'reviews/residual.json',
        'evidence/anchors', 'evidence/join-review', 'evidence/residual',
        'reviews/anchor-evidence', 'reviews/finish-evidence',
        'anchors.json', 'anchor-scope.json', 'anchor-report.json', 'anchor-insert-pending.json',
        'anchored.sdk.json', '02.otio', '02-owner.json', 'source-readback.json',
        'picture-plan.json', 'short-picture-pending.json', 'picture-final.sdk.json', 'cleanup.json',
        'finish-evidence.json', 'finish-report.json', 'rough-delivery.json',
        '03.otio', '03.snapshot.json', '03.receipt.json', 'protected-inserts.json',
        'residual-candidates.json', 'residual-evidence-windows.json', 'residual-report.json',
        'review-ready.json', '02-review.mp4', 'review-summary-report.json',
        'review-summary-report.md', 'review-summary-report.html',
    ]
    names.extend(f'evidence/subscription-plan/{st}{suffix}' for st in ('stage3', 'stage4', 'stage6')
                 for suffix in ('.json', '-batches'))
    moved = []
    for name in names:
        source = run / name
        if source.exists():
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            moved.append(name)
    if moved:
        write(dest / 'archive.json', {'reason': 'edit_changed', 'old_edit_sha256': old_edit_sha,
              'edit_sha256': new_edit_sha, 'paths': moved, 'auto_continue': True})
        return dest
    return None


def bind(snapshot_path):
    before = load(snapshot_path)
    return {'coordinate_system':'baseline_timeline_frames',
            'project_id':before['project_id'], 'baseline_fingerprint':before['fingerprint'],
            'baseline_snapshot_sha256':sha(snapshot_path), 'baseline_timeline_id':before['timeline_id'],
            'parent_timeline_id':before['timeline_id']}


def decision_pending(course,run,before,pending,review=None):
    from speech_evidence import language_context,prepare_windows
    unique={json.dumps(row,sort_keys=True,ensure_ascii=False):row for row in pending}
    rows=list(unique.values());candidates=[]
    for i,row in enumerate(rows):
        span=row.get('source_frames')
        if span and len(span)==2 and all(type(f) is int for f in span) and 0<=span[0]<span[1]<=before['end']:
            candidates.append({'id':f'pending:{i}','source_frames':span,'reasons':[row.get('kind','decision_conflict')]})
    report={'baseline_fingerprint':before['fingerprint'],'candidates':rows,'owner':'agent','terminal':False}
    if candidates:
        context=language_context(course,run/'reviews/languages.json')
        index={'course_sha256':sha(course),'candidates':candidates}
        try:
            bundles=[]
            if review is not None:
                bundles=[{**review,'local_review_pending':[
                    *review.get('local_review_pending',[]),
                    *[row for row in rows if row.get('kind')=='local_result']]}]
            source_index=run/'interpretation-candidates.json'
            prepared=prepare_windows(course,run,index,before,context,bundles,
                                     materialize=os.environ.get('LV_ROUGH_OFFLINE_FIXTURE')!='1',with_picture=True,
                                     current_index_sha256=sha(source_index) if source_index.is_file() else None)
            path=run/'decision-evidence-windows.json';write(path,prepared)
            report['prepared_evidence']=str(path)
        except (ValueError,KeyError,TypeError,OSError) as exc:
            report['preparation_error']=str(exc)
    write(run/'gap-pending.json',report)
    raise SystemExit(76)


def compile_decisions(course, run, no_interpretation, *, require_languages=False):
    request = run/'reviews/decisions.json'
    review = load(request)
    from boundary_review import apply_reviews, onset_requests, BoundaryPending
    before_for_local=load(run/'01.sdk.json')
    pending=[];proof_cache={};hash_cache={}
    if require_languages and not no_interpretation:
        from speech_evidence import language_context,language_conflicts
        context=language_context(course,run/'reviews/languages.json')
        pending.extend(context['pending'])
        review={**review,'source_languages':context['languages'],'source_languages_signature':context['signature']}
    if pending and not before_for_local.get('settings'):decision_pending(course,run,before_for_local,pending,review)
    if require_languages and review.get('local_review_results'):
        from speech_evidence import ingest_reviews
        packet=run/'decision-evidence-windows.json'
        if not packet.is_file():packet=run/'evidence-windows.json'
        review,issues=ingest_reviews(course,run,review,packet);pending.extend(issues)
    cues=check_source(load(course))
    try:
        review=apply_reviews(review,cues,before_for_local['settings']['timelineFrameRate'],before_for_local)
    except (ValueError,KeyError,TypeError,OSError) as exc:
        from speech_junctions import artifact
        found=[]
        for item in review.get('local_boundary_reviews',[]):
            try:
                apply_reviews({**review,'local_boundary_reviews':[item]},cues,before_for_local['settings']['timelineFrameRate'],before_for_local)
            except (ValueError,KeyError,TypeError,OSError) as local_error:
                span=item.get('source_frames')
                if span is None:
                    try:span=artifact(review,item['evidence_ref'],'local_boundary_review').get('source_frames')
                    except (ValueError,KeyError,TypeError,OSError):pass
                found.append({'kind':'local_boundary','source_frames':span,'evidence_ref':item.get('evidence_ref'),'reason':str(local_error)})
        pending.extend(found or [{'kind':'local_boundary','reason':str(exc)}])
    if require_languages:
        from interpretation_review import role_pending,local_audio_proof
        from speech_junctions import artifact
        pending.extend(role_pending(review,before_for_local))
        if not no_interpretation:
            try:pending.extend(language_conflicts(review,context))
            except (ValueError,KeyError,TypeError,OSError) as exc:
                pending.append({'kind':'language_evidence','reason':str(exc)})
        for finding in review.get('findings',[]):
            for part in finding.get('parts',[]):
                if part.get('outcome')=='uncertain':continue
                try:
                    ref=part['audio_ref']
                    key=(ref,'raw_audio_analysis')
                    if key not in proof_cache:proof_cache[key]=artifact(review,ref,'raw_audio_analysis')
                    proof=proof_cache[key]
                    local_audio_proof(proof,part['source_frames'],hash_cache=hash_cache)
                    a,b=part['source_frames']
                    require(not proof.get('actual_speaker') or all(
                        t.get('speaker')==proof['actual_speaker'] for t in review['turns']
                        if t['start']<b and a<t['end'] and t.get('role_confirmed')), '局部原声角色与取舍记录冲突')
                except (ValueError,KeyError,TypeError,OSError) as exc:
                    pending.append({'source_frames':part['source_frames'],'kind':'local_audio','reason':str(exc)})
    pending.extend(onset_requests(review,before_for_local['settings']['timelineFrameRate']))
    from interpretation_review import caption_gaps,gap_retention
    gaps=caption_gaps([(c['start'],c['end']) for c in before_for_local.get('tracks',{}).get('subtitle',[])],before_for_local['end'])
    gap_rows=[]
    for span in gaps:
        try:gap_rows.extend(gap_retention({'subtitle_gaps':[span]},review,artifact_cache=proof_cache)['retained'])
        except (ValueError,KeyError,OSError,TypeError) as exc:
            pending.append({'kind':'subtitle_gap','source_frames':span,'reason':str(exc)})
    if require_languages and not no_interpretation and (run/'interpretation-candidates.json').is_file():
        from interpretation_review import dispositions
        index=load(run/'interpretation-candidates.json')
        by_id={r['id']:r for r in review.get('findings',[])}
        for candidate in index['candidates']:
            try:
                require(candidate['id'] in by_id,'候选缺少逐项取舍')
                dispositions({**index,'candidates':[candidate]},
                             {**review,'findings':[by_id[candidate['id']]]},audit_turns=False,
                             artifact_cache=proof_cache,dependency_cache=hash_cache)
            except (ValueError,KeyError,TypeError,OSError) as exc:
                pending.append({'kind':'candidate_evidence','candidate_id':candidate['id'],
                                'source_frames':candidate['source_frames'],'reason':str(exc)})
    if pending:decision_pending(course,run,before_for_local,pending,review)
    gap_audit={'policy':'subtitle-gap-cleanup-v1','gap_count':len(gaps),'retained':gap_rows}
    from short_shots import TRIM
    require(not any(r.get('purpose')==TRIM for r in review['turns']), '自动短镜头由脚本计算')
    require(review.get('review_mode') == 'machine', 'Course entry requires joint machine evidence')
    if no_interpretation:
        require(not any(r['action']=='delete' and (r.get('purpose') in
                    ('repeat_interpretation', 'interpretation_coordination', 'post_lecture_tail')
                    or 'interpreter' in r.get('actual_speakers', [])) for r in review['turns']),
                'No-interpretation course contains an interpretation deletion')
    before_path = run/'01.sdk.json'
    before = load(before_path)
    gap_pending=run/'gap-pending.json'
    if gap_pending.is_file():
        write(gap_pending, {'baseline_fingerprint':before['fingerprint'], 'candidates':[]})
    coverage = None
    if not no_interpretation:
        from interpretation_review import dispositions
        index_path = run/'interpretation-candidates.json'
        index = load(index_path)
        require(index['course_sha256']==sha(course) and review.get('index_sha256')==sha(index_path)
                and review['baseline_fingerprint']==before['fingerprint'],
                '口译取舍须绑定本轮并行候选和一号底稿')
        findings = dispositions(index,review,artifact_cache=proof_cache,dependency_cache=hash_cache)
        coverage = {'index_sha256':sha(index_path),'reviewed_candidates':len(index['candidates']),
                    'reviewed_parts':len(findings)}
    with TemporaryDirectory(dir=run) as tmp:
        base = Path(tmp)
        owner_path = run/'02-owner.json'
        old_trims = load(owner_path).get('automatic_short_trims', []) if owner_path.is_file() else []
        try:
            review = compile_edit(Namespace(course=course, scenes=run/'scenes.json', snapshot=before_path, decisions=request,
                                            caption=base/'edited.srt', output=base/'edit.json', automatic_shorts=True,
                                            previous_short_trims=old_trims,decision_bundle=review))
        except BoundaryPending as exc:
            decision_pending(course,run,before,exc.candidates,review)
        edit = load(base/'edit.json')
        captions = (base/'edited.srt').read_bytes()
        deleted = edit['deleted']
        protected = [[r['start'], r['end']] for r in review['turns'] if r['action'] == 'review' or r['protected']]
        scope = {**review, **bind(before_path), 'deleted_ranges':deleted,
                 'authorized_ranges':review.get('authorized_ranges', [[before['start'], before['end']]]),
                 'protected_ranges':protected+review.get('protected_ranges', []), 'operation':'rough-cut'}
        scope['gap_audit'] = gap_audit
        if coverage is not None:
            scope['candidate_coverage'] = coverage
        if edit.get('insert_extractions'):
            scope['insert_extractions'] = edit['insert_extractions']
        archived = {str(r['cue_id']) for r in edit['archived_deleted_cues']}
        if archived or edit['source_fades'] or edit.get('caption_overhangs') or edit.get('caption_head_overhangs') or edit.get('no_dub_gaps') or any(
                           r.get('purpose') in ('subtitle_silent_tail', 'interpretation_coordination')
                           and r['action'] == 'delete' for r in review['turns']):
            original = check_source(load(course))
            new = parse(captions).cues
            groups, allowed, rows = [], [], []
            for i, (cue, old) in enumerate(zip(original, before['tracks']['subtitle'])):
                output_indices, segments = [], []
                if cue.id in archived:
                    allowed.append(i)
                else:
                    kept = new[len(rows)]
                    output_indices = [len(rows)]
                    spans = remaining(old['start'], old['end'], deleted)
                    if not edit['source_fades']:
                        segments = [{'baseline_range': list(spans[0])}] if len(spans)==1 else [
                            {'baseline_ranges':[list(x) for x in spans]}]
                    rows.append({**old, 'start':round(Fraction(kept.start)*Fraction(before['settings']['timelineFrameRate'])/1000),
                                 'end':round(Fraction(kept.end)*Fraction(before['settings']['timelineFrameRate'])/1000)})
                groups.append({'source_indices':[i], 'output_indices':output_indices,
                               'source_joiners':[], 'output_joiners':[], 'segments':segments})
            scope.update(allowed_caption_indices=allowed, candidate_subtitles=rows)
            if not edit['source_fades']:
                scope['caption_groups'] = groups
            if edit.get('caption_overhangs') or edit.get('caption_head_overhangs'):
                scope['source_cue_ids'] = [str(c.id) for c in original]
        if require_languages:
            gate = validate(before,predicted(before,scope),scope,live_before=before)
            if not gate['mechanical_structure_pass'] or not gate['safe_deletions_verified']:
                write(run/'gap-pending.json',{'baseline_fingerprint':before['fingerprint'],
                    'candidates':[], 'errors':gate['errors'], 'owner':'agent'})
                raise SystemExit(76)
        old_edit_sha = sha(run/'edit.json') if (run/'edit.json').is_file() else None
        for name, data in [('edited.srt', captions), ('edit.json', edit), ('scope.json', scope)]:
            write(run/name, data)
        archive_edit_dependents(run, old_edit_sha, sha(run/'edit.json'))


def prepare_anchors(run):
    request_path = run/'reviews/anchors.json'
    request = load(request_path)
    baseline = run/'02.sdk.json'
    before = load(baseline)
    from content_contract import require_matching_route
    require_matching_route(before, request)
    edit_hash = sha(run/'edit.json')
    require(request['edit_sha256'] == edit_hash and request['baseline_fingerprint'] == before['fingerprint'],
            'Anchor evidence belongs to another rough cut')
    files = dict(request.get('evidence_files', {}))
    edit = load(run/'edit.json')
    from aux_media import insert_catalog, protected_audio_catalog
    from course_plan import frame_cues
    caption_rows = [{'start':a,'end':b,'id':c.id} for a,b,c in
                    frame_cues(parse((run/'edited.srt').read_bytes()).cues,
                               Fraction(before['settings']['timelineFrameRate']),before['end'])]
    pending_path=run/'anchor-insert-pending.json'
    candidates = []
    try:
        require(not any(isinstance(r,dict) and r.get('skip_new_marker') for r in request['anchors']),
                'anchors 不允许携带 skip_new_marker')
        rows = list(request['anchors'])
        catalog, inserts = insert_catalog(load(run/'scenes.json'),edit,caption_rows,request)
        chanting_actions = resolve.load_protected_chanting_actions(run, mode='review', request=request, edit=edit, snapshot=before)
        candidates = resolve.chanting_coverage_gaps(run, chanting_actions, edit=edit, snapshot=before, request=request)
        require(not candidates, '保留无字幕念咒缺同版 P1 保护动作')
        p_catalog, p_inserts, chanting_actions = protected_audio_catalog(
            load(run/'scenes.json'), edit, caption_rows, run, protected_actions=chanting_actions, existing_inserts=inserts)
        from resolve_revision import evidence_ref
        require(all(evidence_ref(r.get('evidence_ref'),request) for r in [*catalog,*p_catalog,*inserts,*p_inserts,*chanting_actions]),
                '中插逐项取舍缺同版取证')
        catalog.extend(p_catalog)
        inserts.extend(p_inserts)
        for records in (catalog,inserts):
            require(len({r['event_id'] for r in records})==len(records),'中插 event_id 重复')
    except ValueError as exc:
        if not candidates:
            candidates=[{**r,'reason':str(exc)} for r in resolve.auxiliary_layout(
                resolve.auxiliary_scene_ranges(load(run/'scenes.json'),edit)) if r['kind']=='insert']
            candidates += [{'kind':'protected_audio','source_frames':r.get('source_frames'),
                            'timeline_frames':r.get('axis02_frames'),'reason':str(exc)}
                           for r in request.get('protected_audio_actions',[])]
        write(pending_path,{'baseline_fingerprint':before['fingerprint'],'candidates':candidates,'reason':str(exc)})
        print(f'中插取舍由 Agent 按 {pending_path} 定点补证并续跑：{exc}',file=sys.stderr)
        raise SystemExit(76)
    if pending_path.is_file():write(pending_path,{'baseline_fingerprint':before['fingerprint'],'candidates':[]})
    from resolve_safety import REGION
    if edit.get('no_dub_gaps'):
        source_evidence = load(run/'scope.json')['evidence_files']
        for gap in edit['no_dub_gaps']:
            start,onset = gap['timeline_frames']
            entry = source_evidence[gap['onset_ref']]
            require(sha(entry['path'])==entry['sha256'],'开口原声取证发生变化')
            ref = f'no-dub-{start}-{onset}'
            path = run/(ref+'.json')
            write(path,{'baseline_fingerprint':before['fingerprint'],'gap':gap,'source_evidence':entry})
            files[ref] = {'path':str(path),'sha256':sha(path),'kind':'no_dub_onset_map',
                          'baseline_fingerprint':before['fingerprint']}
            marked = before['markers'].get(str(start))
            at_start = next((r for r in rows if r['frame']==start),None)
            if marked:
                require(marked.get('customData','').startswith(REGION) and marked['duration']==onset-start,
                        f'不配音区间与已有锚点冲突：{start}')
            elif at_start:
                require(at_start['kind'] in ('no_subtitle_interaction','no_dub_gap')
                        and at_start.get('duration')==onset-start, f'不配音区间与其他锚点冲突：{start}')
            else:
                rows.append({'frame':start,'kind':'no_dub_gap','duration':onset-start,
                             'event_id':ref,'name':'开口前空档（不配音）','color':'Cyan',
                             'evidence_ref':ref,'evidence':'堪布开口前原声停顿，不配音'})
            if str(onset) not in before['markers'] and not any(r['frame']==onset for r in rows):
                rows.append({'frame':onset,'kind':'speaker_boundary','event_id':ref+'-onset',
                             'name':'堪布开口','color':'Pink',
                             'evidence_ref':ref,'evidence':'空档结束，堪布实际发声起点'})
    if inserts:
        from resolve_revision import evidence_ref
        used = {r['frame'] for r in rows} | set(map(int,before['markers']))
        for frame in sorted({r[side]['frame'] for r in inserts for side in ('before','after')}-used):
            at_seam=[r for r in inserts if any(r[side]['frame']==frame for side in ('before','after'))]
            require(all(evidence_ref(r['evidence_ref'],request) for r in at_seam), '中插边界缺同版取证')
            require(0<=frame<=before['end'],'中插边界超出二号')
            if frame==before['end']:
                continue  # The actual program end is the closing boundary.
            ref=f'insert-boundary-{frame}'
            path=run/(ref+'.json')
            write(path,{'baseline_fingerprint':before['fingerprint'],'boundaries':at_seam,
                        'source_evidence':{r['evidence_ref']:files[r['evidence_ref']] for r in at_seam}})
            files[ref]={'path':str(path),'sha256':sha(path),'kind':'insert_boundary_map',
                        'baseline_fingerprint':before['fingerprint']}
            rows.append({'frame':frame,'kind':'insert_boundary','event_id':ref,'name':'中插前后边界',
                         'evidence_ref':ref,'evidence':'；'.join(r['event_id'] for r in at_seam)})
    from anchor_review import dialogue_transitions
    require(request['coverage'].get('dialogue_mode_transitions') is True,
            '须完成真实原声/画面语境的玩笑切换检查；没有切换也登记已查和空列表')
    require('dialogue_transitions' in request,'缺玩笑切换记录；未发现时使用空列表')
    dialogue = dialogue_transitions(before,request,require_markers=False)
    from resolve_revision import evidence_ref
    require(all(evidence_ref(r['evidence_ref'], {**request, 'evidence_files':files}) for r in dialogue),
            '玩笑切换的原声/画面取证文件缺失或版本已变')
    for row in dialogue:
        frame=row['frame']
        if str(frame) not in before['markers'] and not any(r['frame']==frame for r in rows):
            rows.append({'frame':frame,'kind':'dialogue_mode_boundary','event_id':f'dialogue-mode-{frame}',
                         'name':'正式讲法 → 玩笑' if row['mode_after']=='joke' else '玩笑 → 正式讲法',
                         'evidence_ref':row['evidence_ref'],
                         'evidence':f"原声：{row['speech_evidence']}；画面：{row['visual_evidence']}"})
    def _semantic_marker(r):
        m = resolve.anchor_marker(r, before['end'])
        kind = r['kind']
        if kind == 'user_requested':
            m['color'] = 'Cream'
        elif r.get('color') in ('Blue', 'Cyan', 'Pink', 'Purple'):
            m['color'] = r['color']
        elif kind in ('no_dub_gap', 'no_subtitle_interaction'):
            m['color'] = 'Cyan'
        elif kind in ('display', 'specific_gesture'):
            m['color'] = 'Purple'
        else:
            m['color'] = 'Blue'
        return m

    declared = [{'frame':r['frame'], 'baseline_frame':r['frame'], 'event_id':r['event_id'],
                 'purpose':r['kind'], 'evidence_ref':r['evidence_ref'],
                 'marker':_semantic_marker(r)} for r in rows]
    events = [r['event_id'] for r in rows]
    frames = [r['frame'] for r in rows]
    require(len(events)==len(set(events)) and len(frames)==len(set(frames)), 'Repeated anchor frame or event ID')
    from resolve_revision import evidence_ref
    require(all(evidence_ref(r['evidence_ref'], {**request, 'evidence_files':files}) for r in declared),
            'Anchor evidence files missing or stale')
    scope = {**bind(baseline), 'operation':'anchors', 'authorized_ranges':[], 'protected_ranges':[],
             'deleted_ranges':[], 'anchors':declared, 'evidence_files':files,
             'dialogue_transitions':dialogue, 'dialogue_review_sha256':sha(request_path)}
    # Check coverage and region/marker constraints before changing Resolve.
    with TemporaryDirectory(dir=run) as tmp:
        snapshot = Path(tmp)/'predicted.json'
        write(snapshot, predicted(before, scope))
        verify_anchors(run, snapshot, scope)
    write(run/'anchors.json', {**request, 'edit_sha256':edit_hash,'review_sha256':sha(request_path),
        'protected_audio_schema':resolve.PROTECTED_AUDIO_SCHEMA,
        'protected_audio_plan':resolve.protected_audio_plan(load(run/'scenes.json'),edit,chanting_actions),'anchors':rows,'insert_catalog':catalog,'insert_boundaries':inserts,'protected_audio_actions':chanting_actions})
    write(run/'anchor-scope.json', scope)


def verify_anchors(run, snapshot_path, scope):
    from anchor_review import validate as check_anchors
    snapshot = load(snapshot_path)
    anchor_plan = load(run/'reviews/anchors.json')
    require('dialogue_review_sha256' not in scope or
            (scope['dialogue_review_sha256']==sha(run/'reviews/anchors.json') and
             scope['dialogue_transitions']==anchor_plan.get('dialogue_transitions')),
            '玩笑切换审查与获准锚点计划版本不一致')
    review = {k:anchor_plan[k] for k in ('coverage', 'feedback', 'required_user_anchor_frames')}
    if 'dialogue_review_sha256' not in scope:
        review['coverage']={**review['coverage'], 'dialogue_mode_transitions':False}
    review.update(snapshot_sha256=sha(snapshot_path), timeline_id=snapshot['timeline_id'],
                  dialogue_transitions=scope.get('dialogue_transitions', []),
                  anchors=[{**r, 'evidence': r['marker']['note']} for r in scope['anchors']],
                  zero_anchor_reason=anchor_plan.get('zero_anchor_reason', ''),
                  **({k: anchor_plan[k] for k in ('content_route', 'zero_anchor_evidence') if k in anchor_plan}),
                  feedback_snapshot=str(run/'02.sdk.json'), feedback_snapshot_sha256=sha(run/'02.sdk.json'),
                  feedback_timeline_id=snapshot['timeline_id'])
    # Existing region anchors also constrain the new grouped subtitles.
    from resolve_safety import REGION
    new_frames = {r['frame'] for r in review['anchors']}
    for frame, row in snapshot['markers'].items():
        if int(frame) not in new_frames and row.get('customData', '').startswith(REGION):
            review['anchors'].append({'frame':int(frame), 'purpose':'no_subtitle_interaction',
                                      'evidence':row['note'], 'marker':row})
    with TemporaryDirectory(dir=run) as tmp:
        review_path = Path(tmp)/'review.json'
        write(review_path, review)
        result = check_anchors(snapshot_path, review_path)
    return {**result, 'review_sha256':sha(run/'reviews/anchors.json'), 'candidate_fingerprint':snapshot['fingerprint']}


def source_merge(run, snapshot_path, plan):
    from rough_feedback import region_spans
    snapshot = load(snapshot_path)
    rate = Fraction(snapshot['settings']['timelineFrameRate'])
    def ms(frame):
        return round(Fraction(frame, rate)*1000)

    caption = run/'edited.srt'
    require(plan['srt_sha256'] == sha(caption) and plan['anchor_review_sha256'] == sha(run/'reviews/anchors.json'),
            'Grouping evidence belongs to another caption or anchor plan')
    speakers = plan['speakers_by_cue']
    require(all(isinstance(role, str) and role.strip() for role in speakers.values()) and
            all(len(group['cue_ids']) == 1 or
                not any(speakers.get(cid) in ('unknown','multiple') for cid in group['cue_ids']) for group in plan['groups']),
            'Uncertain speaker boundaries require separate cues')
    fixed = set(plan.get('fixed_anchor_frames', [])) | {int(f) for f, r in snapshot['markers'].items()
                                               if r.get('customData', '').startswith('long-video-resolve:anchor:') or
                                               r.get('customData', '').startswith('long-video-resolve:user-anchor:')}
    require(fixed <= set(map(int, snapshot['markers'])), 'Subtitle plan references an unverified anchor')
    merge_plan = {'mode':'source-inherit', 'layout':{'mode':'mono'}, 'source_sha256':sha(caption),
                  'groups':plan['groups'], 'max_duration_ms':plan.get('max_duration_ms', 120000),
                  'fixed_anchor_points_ms':[ms(f) for f in sorted(fixed)],
                  'merge_constraints':{'speakers_by_cue':speakers,
                                       'protected_ranges_ms':[[ms(a), ms(b)] for a, b in region_spans(snapshot['markers'])]}}
    output, report = merge(caption.read_bytes(), merge_plan)
    return output, {**report, 'timeline_id':snapshot['timeline_id'],
                    'anchor_fingerprint':snapshot['fingerprint'], 'plan':merge_plan}


def layout_key(edit):
    return digest({k:edit[k] for k in ('retained','deleted','frames','srt_sha256')})


def remember_02(run, actual):
    edit = load(run/'edit.json')
    state = {'timeline_id':actual['timeline_id'],'fingerprint':actual['fingerprint'],
             'layout_key':layout_key(edit),'deleted':edit['deleted'],
             'automatic_short_trims':edit.get('automatic_short_trims', [])}
    write(run/'02-owner.json',state)


def run_stage(args):
    from content_contract import resolve_content_route, require_stage_allowed, validate_edit_contract
    route = resolve_content_route(load(args.course), required=False)
    if route and args.stage in ('residual_candidates', 'residual_evidence', 'residual_review'):
        require_stage_allowed(route, 'stage3')
    stage = args.stage
    require(stage!='sdk_probe', '本技能不能连接 Resolve SDK')
    isolated = os.environ.get('LV_ROUGH_OFFLINE_FIXTURE') == '1'
    run = Path(args.run).resolve() if isolated else require_course_run_directory(load(args.course), args.run)
    require_no_symlinks(run)
    if stage.startswith('resolve_') or stage in ('anchors','readback','finish_check','picture_cleanup'):
        from headless_timeline import stage as headless_stage
        headless_stage(args, run, load(args.course))
    elif stage == 'finish_evidence':
        from media_engine import finish_evidence
        finish_evidence(args.course,run)
    elif stage == 'review_preview':
        from media_engine import preview
        preview(args.course,run)
    elif stage == 'scene_evidence':
        from speech_evidence import prepare_scene_pictures
        write(run/'scene-evidence.json',prepare_scene_pictures(args.course,run,load(run/'scan.json')))
    elif stage == 'scenes':
        review = run/'reviews/scenes.json'
        with TemporaryDirectory(dir=run) as tmp:
            output = Path(tmp)/'scenes.json'
            scene_plan(Namespace(course=args.course, scan=run/'scan.json', review=review, classes=review, output=output))
            write(run/'scenes.json', output.read_bytes())
    elif stage == 'audio_analysis':
        from speech_evidence import inventory
        path = run/'speech.json'
        if path.is_file():
            from interpretation_review import voiced_windows
            try:
                manifest = load(args.course)
                check_source(manifest)
                voiced_windows(load(path),manifest,sha(args.course))
                return
            except (ValueError,KeyError,TypeError):
                pass
        with TemporaryDirectory(dir=run) as tmp:
            output = Path(tmp)/'speech.json'
            inventory(Namespace(course=args.course, channel=None, voice_windows=None, model=None, output=output,
                                review_audio=run/'evidence-audio/source-original.wav'))
            write(run/'speech.json', output.read_bytes())
    elif stage == 'interpretation_candidates':
        from interpretation_review import candidate_index
        write(run/'interpretation-candidates.json', candidate_index(args.course,run))
    elif stage in ('interpretation_evidence','residual_evidence'):
        from speech_evidence import ingest_reviews,language_context,prepare_windows
        context=language_context(args.course,run/'reviews/languages.json')
        write(run/'source-languages.json',context)
        if stage=='interpretation_evidence':
            index_path=run/'interpretation-candidates.json';index=load(index_path)
            paths=[run/'scope.json',run/'reviews/decisions.json']
            output=run/'evidence-windows.json'
        else:
            index_path=run/'residual-candidates.json';index=load(index_path)
            paths=[run/'reviews/residual.json'];output=run/'residual-evidence-windows.json'
        bundles=[]
        for path in paths:
            if not path.is_file():continue
            bundle=load(path)
            if bundle.get('local_review_results'):
                bundle,pending=ingest_reviews(args.course,run,bundle,output)
                bundle['local_review_pending']=[*bundle.get('local_review_pending',[]),*pending]
            bundles.append(bundle)
        report=prepare_windows(args.course,run,index,load(run/'01.sdk.json'),context,bundles,
                               with_picture=True,current_index_sha256=sha(index_path))
        write(output,report)
        print(json.dumps({'evidence_preparation':report['preparation'],'language_pending':context['pending']},ensure_ascii=False))
    elif stage == 'decisions':
        compile_decisions(args.course, run, args.no_interpretation,require_languages=True)
    elif stage == 'residual_candidates':
        from interpretation_review import residual_index,reusable_findings,review_scope_state,changed_scope_ranges
        from speech_evidence import language_context
        previous = run/'residual-report.json'
        index_path = run/'interpretation-candidates.json'
        prior = load(previous) if previous.is_file() else {}
        if prior.get('source_index_sha256')!=sha(index_path):
            prior = None
        context=language_context(args.course,run/'reviews/languages.json')
        if prior and prior.get('source_languages_signature',context['signature'])!=context['signature']:prior=None
        source=load(index_path)
        scope=load(run/'scope.json');scope_state=review_scope_state(scope)
        changed=changed_scope_ranges((prior or {}).get('source_scope_state'),scope_state)
        seed=reusable_findings(source,scope,load(run/'01.sdk.json')['fingerprint'],context,
                               current_index_sha256=sha(index_path))
        index = residual_index(source,load(run/'02.sdk.json'),load(run/'edit.json'),prior,initial_findings=seed,affected_ranges=changed)
        index['source_scope_state']=scope_state
        index['source_languages_signature']=context['signature']
        write(run/'residual-candidates.json',{**index,'source_index_sha256':sha(index_path)})
    elif stage == 'residual_review':
        from interpretation_review import read_residual
        review=load(run/'reviews/residual.json')
        if review.get('local_review_results'):
            from speech_evidence import ingest_reviews
            review,pending=ingest_reviews(args.course,run,review,run/'residual-evidence-windows.json')
            if pending:
                index=load(run/'residual-candidates.json')
                write(run/'residual-report.json',{**index,'repeat':[],'gap_cleanup':[],
                      'uncertain':pending,'initial_pending':[],'owner':'agent','terminal':False})
                raise SystemExit(76)
        result = read_residual(run/'residual-candidates.json',run/'reviews/residual.json',load(run/'01.sdk.json'),decision_bundle=review)
        if route:
            from content_contract import require_matching_route
            require_matching_route(load(args.course), review)
            result['content_route'] = route
            result['policy_digest'] = route['policy_digest']
        result['source_languages_signature']=load(run/'residual-candidates.json').get('source_languages_signature')
        result['source_scope_state']=load(run/'residual-candidates.json').get('source_scope_state')
        result['initial_pending'] = [
            {'source_frames':[r['start'],r['end']],
             'timeline_frames':[mapped(r[k],result['deleted']) for k in ('start','end')],
             'reason':r['reason']}
            for r in load(run/'scope.json')['turns'] if r['action']=='review']
        write(run/'residual-report.json',result)
        if result['repeat'] or result.get('gap_cleanup'):
            print('二号有已确认残译或无有效内容的空段，按 residual-report.json 补剪源帧后续跑。',file=sys.stderr)
            raise SystemExit(76)
        if result['uncertain'] or result['initial_pending']:
            print('二号保留待核原声画，时码和原因见 residual-report.json。',file=sys.stderr)
            raise SystemExit(76)
    elif stage == 'anchor_plan':
        prepare_anchors(run)
    elif stage == 'subtitle_merge':
        # Explicit legacy adapter; the built-in rough-cut profile never schedules it.
        caption, receipt = source_merge(run, run/'anchored.sdk.json', load(run/'reviews/grouping.json'))
        write(run/'merged.zh.srt', caption)
        write(run/'merge-report.json', receipt)
    elif stage in ('source_cleanup_scan', 'cleanup_scan'):
        from rough_feedback import inspect_timeline
        scan_workers = min(6, max(1, os.cpu_count() or 1))
        if stage == 'source_cleanup_scan':
            path = run/'source-cleanup.json'
            source = load(run/'01.sdk.json')
            previous = load(path) if path.is_file() else None
            if previous and previous.get('fingerprint')==source['fingerprint'] and previous.get('entry_evidence') is not None:
                return
            write(path, inspect_timeline(source, workers=scan_workers, previous=previous))
        else:
            snapshot = run/('picture-final.sdk.json' if args.picture_repair else 'anchored.sdk.json')
            current = load(snapshot)
            merged_evidence = dict(load(run/'source-cleanup.json').get('entry_evidence') or {})
            cleanup_path = run/'cleanup.json'
            if cleanup_path.is_file():
                try:
                    merged_evidence.update(load(cleanup_path).get('entry_evidence') or {})
                except (ValueError, OSError):
                    pass
            report = inspect_timeline(current, workers=scan_workers, previous={'entry_evidence': merged_evidence})
            write(cleanup_path, report)
    elif stage == 'picture_plan':
        from picture_cleanup import make_plan
        before = load(run/'anchored.sdk.json')
        path = run/'reviews/picture.json'
        review = load(path) if path.is_file() else {'baseline_fingerprint':before['fingerprint']}
        automatic = {'scenes':load(run/'scenes.json'),'scope':load(run/'scope.json')} if args.picture_repair else {}
        plan = make_plan(before,review,**automatic)
        write(run/'picture-plan.json',plan)
        pending_records=[r for r in plan.get('retained_short_shots',[]) if r['status']=='needs_local_review']
        if pending_records:
            write(run/'short-picture-pending.json',{'baseline_fingerprint':before['fingerprint'],'candidates':pending_records})
            raise SystemExit(76)
        # Retention is reported in the plan and final receipt, not requeued as missing evidence.
        pending = run/'short-picture-pending.json'
        if pending.is_file():
            write(pending, {'baseline_fingerprint':before['fingerprint'], 'candidates':[]})
    elif stage == 'rough_delivery':
        finish = load(run/'finish-report.json')
        anchor = load(run/'anchor-report.json')
        anchor_path = run/'anchored.sdk.json'
        anchored = load(anchor_path)
        final = load(run/'picture-final.sdk.json') if args.picture_repair else anchored
        caption = run/'edited.srt'
        edit_path = run/'edit.json'
        edit = load(edit_path)
        validate_edit_contract(route, edit)
        caption_hash = sha(caption)
        require(finish['finish_pass'] and finish['live_readback_verified'] and
                anchor['anchors_verified'] and anchor['snapshot_sha256'] == sha(anchor_path) and
                anchor['candidate_fingerprint'] == anchored['fingerprint'] and
                finish['candidate_fingerprint'] == final['fingerprint'] and
                finish['timeline_id'] == final['timeline_id'] == anchored['timeline_id'] == anchor['timeline_id'] and
                finish['project_id'] == final['project_id'] == anchored['project_id'] and
                finish['edit_sha256'] == sha(edit_path) and edit['srt_sha256'] == caption_hash,
                'Rough cut, per-cue Chinese SRT, anchors or finish receipt refer to different versions')
        require(finish.get('autonomous_edit_pass') is True and not edit['pending'],
                '二号未达到粗剪交付门槛，保留工作轴并暂停三号')
        require(finish.get('actual_listening_pass') is not False and finish.get('completion_state') != 'needs-listening',
                '二号缺少真实音频听审通过回执，禁止交付')
        require(finish.get('editorial_qc_pass') is not False, '二号 P0 剪辑质量门禁（editorial_qc）未通过，禁止交付')
        qc_path = run / 'evidence' / 'join-review' / 'editorial-qc.json'
        require_qc_file = (
            finish.get('policy') == 'edit-finish-v1' and finish.get('editorial_qc_sha256') is not None
        ) or (
            os.environ.get('LV_ROUGH_OFFLINE_FIXTURE') != '1'
            and (run / 'evidence' / 'join-review' / 'manifest.json').is_file()
        )
        if finish.get('policy') == 'edit-finish-v1':
            require(finish.get('editorial_qc_pass') is True, '二号缺少 editorial_qc_pass=true 回执，禁止交付')
        if require_qc_file:
            require(qc_path.is_file(), f'缺少 P0 剪辑门禁报告：{qc_path}')
            qc_doc = load(qc_path)
            require(qc_doc.get('p0_pass') is True and int(qc_doc.get('p0_defect_count') or 0) == 0,
                    f'P0 剪辑门禁发现 {qc_doc.get("p0_defect_count")} 项缺陷，禁止交付')
            if finish.get('editorial_qc_sha256') is not None:
                require(finish['editorial_qc_sha256'] == sha(qc_path), 'editorial-qc.json 哈希与 finish-report 不符')
            if qc_doc.get('edit_sha256') is not None:
                require(qc_doc['edit_sha256'] == sha(edit_path), 'editorial-qc.json 对应旧版 edit.json')
        if args.picture_repair:
            require('retained_short_shots' in finish, '缺少写入后二号短镜头复扫')
        if getattr(args,'require_residual',False) or (route and route['allow_interpretation_cuts']):
            residual = load(run/'residual-report.json')
            if route and load(args.course).get('content_route'):
                require(residual.get('content_route') == route, 'Residual receipt content_route mismatch')
            coverage = load(run/'scope.json').get('candidate_coverage',{})
            index_hash = sha(run/'interpretation-candidates.json')
            require(coverage.get('index_sha256')==index_hash,
                    '缺少本轮候选逐项取舍回执')
            require(residual.get('source_index_sha256')==index_hash
                    and residual['timeline_id']==anchored['timeline_id']
                    and residual['candidate_fingerprint']==load(run/'02.sdk.json')['fingerprint']
                    and residual['deleted']==edit['deleted']
                    and not residual['repeat'] and not residual['uncertain'] and not residual.get('gap_cleanup')
                    and residual.get('initial_pending')==[], '缺少本版二号残译复核结论')
            from interpretation_review import GAP_POLICY
            require(residual.get('gap_policy') == GAP_POLICY and isinstance(residual.get('gap_retained'), list),
                    '缺少二号实际保留空段的逐项回查')
        manifest = load(args.course)
        pending = [{'source_frames':[r['start'],r['end']], 'reason':r['reason']}
                   for r in load(run/'scope.json')['turns'] if r['action']=='review']
        delivery = {**({'content_route': route} if route else {}), 'project':manifest['project'], 'timeline':manifest['timelines']['02'],
                    'timeline_id':finish['timeline_id'], 'completion_state':finish['completion_state'],
                    'candidate_fingerprint':finish['candidate_fingerprint'], 'anchor_snapshot':str(anchor_path),
                    'chinese_srt':str(caption), 'chinese_srt_sha256':caption_hash,
                    'retained_review':pending, 'source_frame_rate':manifest['source']['rate'],
                    'editorial_qc_pass': bool(finish.get('editorial_qc_pass', True)),
                    **({'editorial_qc_sha256': finish['editorial_qc_sha256']} if finish.get('editorial_qc_sha256') else {})}
        if 'retained_short_shots' in finish:
            delivery['retained_short_shots'] = finish['retained_short_shots']
        if edit.get('no_dub_gaps'):
            delivery['no_dub_gaps'] = edit['no_dub_gaps']
        prepared=load(run/'anchors.json')
        require(prepared.get('edit_sha256')==sha(run/'edit.json'), '冻结锚点与 edit.json 不符')
        if prepared.get('protected_audio_plan') is not None:
            delivery['protected_audio_plan']=prepared['protected_audio_plan']
        delivery['insert_catalog']=prepared.get('insert_catalog',[])
        delivery['insert_boundaries']=prepared.get('insert_boundaries',edit.get('insert_boundaries',[]))
        if prepared.get('protected_audio_actions'):
            delivery['protected_audio_actions']=prepared['protected_audio_actions']
        if getattr(args,'require_residual',False) or (route and route['allow_interpretation_cuts']):
            delivery['residual_review_sha256'] = sha(run/'residual-report.json')
            delivery['candidate_coverage'] = coverage
        receipt = run/'rough-delivery.json'
        previous = load(receipt) if receipt.is_file() else {}
        elapsed = previous.get('elapsed_seconds')
        if not all(previous.get(k) == v for k, v in delivery.items()) or elapsed is None:
            elapsed = round(time.time()-float(os.environ['LV_RECEIVED_AT_EPOCH']), 3)
        write(receipt, {**delivery, 'elapsed_seconds':elapsed})
    else:
        raise ValueError('Unknown workflow stage: '+stage)


def activate(m, *, allow_missing=False):
    """Activate registered Resolve project (compatibility helper for Resolve-optional modules)."""
    manager = resolve.sdk_manager()
    identity = resolve.project_identity_path(m)
    if not identity.exists():
        require(allow_missing, 'Resolve project identity missing')
        return manager, None
    expected = load(identity)
    require(m['project']==expected['project_name'],
            f"课程清单工程 {m['project']} 与已登记工程 {expected['project_name']}（{expected['project_id']}）不符")
    if os.environ.get('LV_RESOLVE_RECOVER_READ_ONLY')=='1':
        project = resolve.sdk_call('probe',manager.GetCurrentProject)
        if not project or project.GetUniqueId()!=expected['project_id'] or project.GetName()!=expected['project_name']:
            raise resolve.ResolveWritePaused(f"上次写入结果待回读，当前未打开已登记的工程：{expected['project_name']}")
    else:
        project = resolve.select_project(manager,expected['project_name'],expected['project_id'])
    return manager, project


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('stage')
    parser.add_argument('--course', type=Path, required=True)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--no-interpretation', action='store_true')
    parser.add_argument('--require-residual', action='store_true')
    parser.add_argument('--picture-repair', action='store_true')
    parser.add_argument('--reconcile', action='store_true')
    try:
        args = parser.parse_args()
        from content_contract import require_production_route
        require_production_route(args.course)
        run_stage(args)
    except resolve.ResolveWritePaused as exc:
        print(str(exc),file=sys.stderr)
        raise SystemExit(resolve.SDK_RETRY_EXIT if exc.retryable else resolve.SDK_PAUSED_EXIT)
