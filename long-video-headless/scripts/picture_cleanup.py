#!/usr/bin/env python3
"""Verify unchanged 02 short picture and report retention; never change timeline media."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from fractions import Fraction
import json
import os
from pathlib import Path
import tempfile

from course_plan import load, publish, require, sha
from resolve_revision import fingerprint
from short_shots import PICTURE_POLICY, classify, picture_join_issues, verify_short_shots, visible_runs


OPERATION = 'verify-original-short-picture'
NO_REPLACEMENT = '二号短镜头禁止相邻画面延伸、借帧、覆盖或定格；请以本版原画重新生成计划'


def atomic(path,data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=path.parent,delete=False) as f:
        json.dump(data,f,ensure_ascii=False,indent=2);f.write('\n');temp=f.name
    os.replace(temp,path)


def validate_review(before,review):
    require(review.get('baseline_fingerprint')==before['fingerprint'], 'picture_review_wrong_baseline')
    require(not review.get('repairs') and not review.get('neighbor_replacements'), NO_REPLACEMENT)


def make_plan(before,review,directory=None,*,scenes=None,scope=None):
    require(before.get('fingerprint')==fingerprint(before),'repair_baseline_invalid')
    validate_review(before,review)
    require((scenes is None)==(scope is None), '短镜头复扫需要同版一号镜头和取舍证据')
    plan={'schema':2,'operation':OPERATION,'short_picture_policy':PICTURE_POLICY,
          'baseline_fingerprint':before['fingerprint'],'project_id':before['project_id'],
          'timeline_id':before['timeline_id'],'repairs':[],'review':review,'video_exported':False}
    if scenes is not None:
        rate = Fraction(before['settings']['timelineFrameRate'])
        plan['retained_short_shots'] = classify(visible_runs(before['tracks']['video'],scenes['shots']),
                                                scenes['shots'],scope,rate,review=review,before=before)
        plan['source_evidence']={k:scope.get(k,{}) for k in ('baseline_fingerprint','evidence_files','boundary_verdicts')}
        verify_short_shots(before,scenes,plan,require_closed=False)
    else:
        require(not review.get('short_picture_keeps'),'原生短镜核验需要一号镜头证据')
    validate_plan(before,plan)
    return plan


def validate_plan(before,plan):
    require(plan.get('repairs')==[] and plan.get('short_picture_policy')==PICTURE_POLICY
            and plan.get('schema')==2 and plan.get('operation')==OPERATION, NO_REPLACEMENT)
    require(before.get('fingerprint')==fingerprint(before)
            and plan.get('baseline_fingerprint')==before['fingerprint'], 'picture_plan_baseline_changed')
    require(plan.get('project_id')==before['project_id'] and plan.get('timeline_id')==before['timeline_id'],
            'picture_plan_wrong_target')
    validate_review(before,plan.get('review',{}))
    issues = picture_join_issues(before['tracks']['video'])
    require(not issues, f'二号源画面重复或回跳：{issues}')
    return True


def verify_snapshot(before,after,plan,*,partial=False,pending=()):
    validate_plan(before,plan)
    require(not pending,'历史补画中断；保留现场，不自动续写或回滚')
    require(after.get('fingerprint')==fingerprint(after)
            and after['fingerprint']==before['fingerprint'],
            '二号源画面、原音、字幕、锚点或工程已变化；不修改现场')
    return True


def unchanged_live(snapshot_path,plan_path,journal_path,output_path,*,lock_held=False):
    from resolve_course import sdk_lock
    from resolve_revision import read_live
    before,plan=load(snapshot_path),load(plan_path)
    validate_plan(before,plan)  # Refuse old/tampered plans before touching the SDK.
    if Path(journal_path).exists():
        state=load(journal_path)
        require(state.get('plan_sha256')==sha(plan_path) and not state.get('pending') and not state.get('completed'),
                '存在历史补画记录；保留现场，不自动续写或回滚')
    with nullcontext() if lock_held else sdk_lock():
        current=read_live(before['project_id'],before['timeline_id'])
        verify_snapshot(before,current,plan)
        if not Path(output_path).exists() or load(output_path).get('fingerprint')!=current['fingerprint']:
            atomic(output_path,current)
    return current


def apply_plan(snapshot_path,plan_path,journal_path,output_path,*,lock_held=False,course_folder=None):
    snapshot=unchanged_live(snapshot_path,plan_path,journal_path,output_path,lock_held=lock_held)
    return {'picture_cleanup_pass':True,'repairs':0,'audio_unchanged':True,'subtitles_unchanged':True,
            'candidate_fingerprint':snapshot['fingerprint'],'video_exported':False}


def reconcile_plan(snapshot_path,plan_path,journal_path,output_path,*,lock_held=False):
    key=os.environ.get('LV_STAGE_FINGERPRINT');require(key,'reconcile_requires_LV_STAGE_FINGERPRINT')
    current=unchanged_live(snapshot_path,plan_path,journal_path,output_path,lock_held=lock_held)
    return {'input_fingerprint':key,'complete':True,'ambiguous':False,'safe_to_apply':False,
            'resume_method':'original_picture_readback','candidate_fingerprint':current['fingerprint']}


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='op',required=True)
    c=sub.add_parser('plan')
    for k in ('snapshot','review','output'):c.add_argument('--'+k,required=True)
    for k in ('assets','scenes','scope'):c.add_argument('--'+k)
    for op in ('apply','reconcile'):
        c=sub.add_parser(op)
        for k in ('snapshot','plan','journal','output'):c.add_argument('--'+k,required=True)
        if op=='apply':
            c.add_argument('--course',required=True)
    a=p.parse_args()
    if a.op=='plan':
        result=make_plan(load(a.snapshot),load(a.review),scenes=load(a.scenes) if a.scenes else None,
                         scope=load(a.scope) if a.scope else None)
        publish(a.output,result)
    elif a.op=='apply':
        from resolve_course import project_identity_path
        course=load(a.course)
        identity=load(project_identity_path(course))
        before=load(a.snapshot)
        require(identity['project_id']==before['project_id'] and identity['project_name']==course['project'],
                '短镜头回读的课程及工程身份不符')
        result=apply_plan(a.snapshot,a.plan,a.journal,a.output)
    else:result=reconcile_plan(a.snapshot,a.plan,a.journal,a.output)
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
