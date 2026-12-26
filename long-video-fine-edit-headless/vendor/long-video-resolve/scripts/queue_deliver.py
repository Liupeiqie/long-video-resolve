#!/usr/bin/env python3
"""Queue one authorized common bottom plate with a locally verified Resolve preset."""
import argparse
from fractions import Fraction
import json
from pathlib import Path

from course_plan import load, require, sha
from course_workflow import activate
from deliver_settings import confirmed_preset, queue_mov
from delivery_plan import MAX_SECONDS, authorized, bottom_plate, bound_file, context, mov_plan_path, record, segment_receipt
from resolve_course import get_timeline, require_writable, sdk_lock
from resolve_revision import read_live


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('course','run','approval'):
        p.add_argument('--'+key,type=Path,required=True)
    p.add_argument('--segment',type=int,required=True)
    p.add_argument('--preset',required=True)
    p.add_argument('--format',default='mov',choices=('mov',))
    p.add_argument('--codec')
    p.add_argument('--preset-evidence',type=Path,required=True)
    p.add_argument('--base',choices=('original','padded'))
    a = p.parse_args()
    manifest, _, edit, _, _, binding = context(a.course,a.run)
    path = mov_plan_path(a.run,base=a.base)
    require(path.is_file(), '缺少 MOV 共用底板计划，先生成本版分段')
    plan = load(path)
    require(plan['binding']==binding, '分段不是本轮二号轴')
    padding = None
    if plan.get('padding_plan'):
        from shared_padding import validate_plan
        padding = validate_plan(load(bound_file(plan['padding_plan'])), binding)
        require(padding['source_frames']==edit['frames'] and padding['frames']==plan['frames']
                and Fraction(padding['rate'])==Fraction(plan['rate']), '共用补黑底板与原二号或派生总帧不符')
    else:
        require(plan['frames']==edit['frames'], '分段不是本轮二号轴')
    auth = authorized(a.approval,binding,'shared-base-export',path)
    preset = confirmed_preset(a.preset_evidence,a.preset)
    require(a.segment in auth['segments'] and auth['preset']==a.preset and auth['preset_evidence']==preset['record']
            and auth['format']==a.format and auth['codec']==preset['codec']
            and (a.codec is None or a.codec==preset['codec']), '所选分段、MOV 编码或预设凭据未获本轮授权')
    segment, = [r for r in plan['segments'] if r['ordinal']==a.segment]
    start,end = segment['frames']
    require(0 <= start < end <= plan['frames'] and end-start <= Fraction(plan['rate'])*MAX_SECONDS,
            '导出范围超出正片或时长上限')
    video = bottom_plate(manifest,segment)
    if padding:video.parent.mkdir(parents=True,exist_ok=True)
    require(video.parent.is_dir(),'缺少既有课程临时目录')
    basis = {'plan_sha256':sha(path),'approval_sha256':sha(a.approval),'ordinal':a.segment,
             'range':[start,end],'output':str(video),'preset':preset,'timeline':manifest['timelines']['02'],
             'resolution':manifest['resolution'],'rate':plan['rate'],'burn':False}
    with sdk_lock(wait=True):
        manager, project = activate(manifest)
        require_writable(project)
        live = read_live(binding['project_id'],binding['timeline_id'])
        require(live['fingerprint']==binding['fingerprint'], '现场不是已验收版本')
        timeline = get_timeline(project, manifest['timelines']['02'])
        require(timeline and timeline.GetUniqueId()==binding['timeline_id'], '不能定位采用的二号轴')
        if padding:
            from shared_base import ensure_shared_base
            base = ensure_shared_base(manager,project,timeline,manifest,a.run,binding,
                                      export_plan_path=path,approval_path=a.approval,preset_name=a.preset,
                                      preset_evidence=a.preset_evidence)
            timeline = base['timeline']
            basis.update(timeline=timeline.GetName(), shared_base=record(base['receipt_path']),
                         original_timeline_id=binding['timeline_id'], original_fingerprint=binding['fingerprint'])
        require(project.SetCurrentTimeline(timeline), '不能选择本版共用底板时间线')
        queue_path = segment_receipt(a.run/'export-queue',f'{a.segment:02d}',path)
        job = queue_mov(project,queue_path,basis)
    print(json.dumps({'status':'queued','job_id':job['job_id'],'frames':[start,end],'file':str(video),
                      'readback':job['readback'],'plan_sha256':basis['plan_sha256']},ensure_ascii=False))


if __name__ == '__main__':
    main()
