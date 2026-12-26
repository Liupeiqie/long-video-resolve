#!/usr/bin/env python3
"""Verify the actual common bottom plate once per file identity."""
import argparse
from fractions import Fraction
import json
from pathlib import Path
from course_plan import load, require, sha
from course_workflow import write
from deliver_settings import probe_mov
from delivery_plan import MAX_BYTES, MAX_SECONDS, bottom_plate, context, mov_plan_path, record, segment_receipt
from scene_detection import identity


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course',type=Path,required=True)
    p.add_argument('--run',type=Path,required=True)
    p.add_argument('--segment',type=int,required=True)
    p.add_argument('--deliver-settings-evidence',type=Path,required=True)
    p.add_argument('--base',choices=('original','padded'))
    a = p.parse_args()
    course,_,_,_,_,binding = context(a.course,a.run)
    plan_path = mov_plan_path(a.run,base=a.base)
    plan = load(plan_path)
    plan_sha = sha(plan_path)
    require(plan['binding']==binding, '底板约定或导出凭据无效')
    segment, = [r for r in plan['segments'] if r['ordinal']==a.segment]
    video = bottom_plate(course,segment)
    queue_path = segment_receipt(a.run/'export-queue',f'{a.segment:02d}',plan_path)
    job = load(queue_path)
    require(job.get('status')=='queued' and job['basis']['output']==str(video)
            and job['basis']['range']==segment['frames'] and job['basis']['plan_sha256']==plan_sha
            and job['basis']['burn'] is False and job['readback']['differences']==[],
            '底板须对应同版无字幕导出任务')
    path = segment_receipt(a.run/'verified-exports',f'{a.segment:02d}',plan_path)
    file_identity = identity(video)
    frames = segment['frames'][1]-segment['frames'][0]
    rate = Fraction(plan['rate'])
    size = file_identity['size']
    require(0 < frames <= rate*MAX_SECONDS and 0 < size < MAX_BYTES,
            f'第 {a.segment} 段超出时长或体积限制，实际 {size} 字节')
    base = {'binding':binding,'ordinal':a.segment,'frames':segment['frames'],'identity':file_identity,
            'plan_sha256':plan_sha,'queue_sha256':sha(queue_path),
            'deliver_settings_evidence':record(a.deliver_settings_evidence)}
    if path.is_file():
        previous = load(path)
        if previous.get('status')=='file-checks-passed' and all(previous.get(k)==v for k,v in base.items()):
            print(json.dumps({'status':'cached','receipt':str(path)},ensure_ascii=False))
            return
    observed = probe_mov(video,frames,rate,course['resolution'],job['basis']['preset']['profile'])
    evidence = load(a.deliver_settings_evidence)
    video_record = {**record(video),'identity':file_identity}
    require(evidence.get('video_sha256')==video_record['sha256']
            and evidence.get('picture_without_subtitles') is True and evidence.get('evidence'),
            '缺少该 MOV 实际画面无字幕的核验记录')
    require(identity(video)==file_identity, '核验期间文件有变化')
    path.parent.mkdir(parents=True,exist_ok=True)
    write(path,{**base,'status':'file-checks-passed','video':video_record,'bytes':size,'codec':'hevc',
                'media':observed,'picture_without_subtitles':True})
    print(json.dumps({'status':'file-checks-passed','receipt':str(path),'bytes':size},ensure_ascii=False))


if __name__ == '__main__':
    main()
