"""Exact native-clip ripple execution in an isolated test project, with full readback.

The general partial-clip writer is not certified. Never round an approved range to
clip edges or claim that a plan was applied when the SDK cannot execute it intact.
"""
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import load, require, sha
from course_workflow import write
from delivery_plan import bound_file, record
from resolve_revision import collect, hit
from resolve_course import all_items, sdk, sdk_lock


def execute(root, handoff, plan_path, approval_path):
    from fine_silence import make_plan
    plan_path=Path(plan_path);plan=load(plan_path);approval=load(approval_path)
    require(approval.get('purpose')=='isolated-cleanup-test' and approval.get('approved') is True
            and approval.get('plan_sha256')==sha(plan_path)
            and approval.get('project_id')==plan['binding']['project_id']
            and approval.get('timeline_id')==plan['binding']['timeline_id'], '缺已授权的独立测试轴和确切计划绑定')
    inputs=plan['inputs'];before=load(bound_file(inputs['snapshot']));review=load(bound_file(inputs['review']))
    process=load(bound_file(inputs['process']))
    fresh=make_plan(handoff,process,before,review)
    require(fresh=={k:v for k,v in plan.items() if k!='inputs'} and fresh.get('predicted'), '计划或实际声画依据变化，先重算')
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    journal=root/f'apply-{sha(plan_path)[:16]}.json'
    with sdk_lock():
        api=sdk();manager=api.GetProjectManager();project=manager.GetCurrentProject()
        require(project and project.GetUniqueId()==plan['binding']['project_id']
                and project.GetName().startswith('精剪测试_'), '本入口仅用于精剪测试_工程，不操作正式课程')
        timeline=project.GetCurrentTimeline()
        require(timeline and timeline.GetUniqueId()==plan['binding']['timeline_id'], '当前独立测试轴不符')
        current=collect(project,timeline)
        def matches(expected):return all(current.get(k)==v for k,v in expected.items())
        if journal.exists():
            receipt=load(journal)
            require(receipt.get('status')=='applied-sdk-readback' and matches(plan['predicted']),
                    '上次执行未完成或现场变化，须按备份核对，不重复提交')
            return receipt
        require(current['fingerprint']==before['fingerprint'],'时间线已变化，不能落旧刀口')
        require(not any(hit(c['start'],c['end'],a,b) for c in before['tracks']['subtitle'] for a,b in plan['remove_frames']),
                '当前执行器须先完成跨删区字幕修边，不能丢失正文或猜显示边界')
        require(all(callable(getattr(timeline,name,None)) for name in
                    ('MoveItems','GetMarkers','DeleteMarkerAtFrame','AddMarker')), 'SDK 缺字幕或标记同步接口')
        selected=[]
        for kind in ('video','audio'):
            for _,clip in all_items(timeline,kind):
                a,b=round(clip.GetStart()),round(clip.GetEnd())
                if not any(hit(a,b,x,y) for x,y in plan['remove_frames']):continue
                require(any(x<=a<b<=y for x,y in plan['remove_frames']),
                        '该删区需要精确拆夹；通用拆夹执行器仍待实测，不能扩大删区或报已删')
                if kind=='video':require(clip.GetFusionCompCount()==0,'删除目标含 Fusion 合成，须先核准')
                selected.append(clip)
        require(selected,'没有实际可删片段')
        backup=root/f'before-{sha(plan_path)[:16]}.drt'
        require(not backup.exists() and timeline.Export(str(backup),api.EXPORT_DRT) and backup.is_file(), '实际删前备份失败')
        write(journal,{'status':'executing-readback-required','backup':record(backup),'plan':record(plan_path)})
        require(timeline.DeleteClips(selected,True),'SDK 未确认批量波纹删除，按备份核查，不重试盲删')
        # Resolve's ripple behavior depends on track/marker settings. Apply the
        # explicit expected caption positions and marker map, then read all back.
        actual_captions=sorted(all_items(timeline,'subtitle'),key=lambda x:(round(x[1].GetStart()),x[0],round(x[1].GetEnd())))
        expected_captions=sorted(plan['predicted']['tracks']['subtitle'],key=lambda x:(x['start'],x['track'],x['end']))
        require(len(actual_captions)==len(expected_captions),'删后字幕条数变化，按备份核查')
        for (track,clip),expected in zip(actual_captions,expected_captions):
            require(track==expected['track'] and clip.GetName()==expected['name']
                    and round(clip.GetEnd()-clip.GetStart())==expected['end']-expected['start'], '删后字幕正文、轨道或时长变化')
            if round(clip.GetStart())!=expected['start']:
                require(timeline.MoveItems([clip],{'trackType':'subtitle','trackIndex':track,'startFrame':expected['start']},False),
                        '字幕同步移动失败，不能报已完成')
        markers=collect(project,timeline)['markers']
        wanted=plan['predicted']['markers']
        if markers!=wanted:
            known=[*before['markers'].values(),*wanted.values()]
            require(all(any(all(row.get(k,'')==old.get(k,'') for k in ('name','note','color','customData'))
                            for old in known) for row in markers.values()),'删后出现未登记标记，不覆盖用户变化')
            for key in markers:require(timeline.DeleteMarkerAtFrame(int(key)),'无法重定位原有标记')
            for key,row in wanted.items():
                require(timeline.AddMarker(int(key),row['color'],row.get('name',''),row.get('note',''),
                                           row['duration'],row.get('customData','')),'实际删除后标记写回失败')
        after=collect(project,timeline)
        snapshot=root/f'after-{sha(plan_path)[:16]}.json';write(snapshot,after)
        require(all(after.get(k)==v for k,v in plan['predicted'].items()),
                '实际音画、字幕、标记或长度与计划不符；保留备份和现场，不标通过')
        require(manager.SaveProject(),'测试轴保存失败')
        receipt={'status':'applied-sdk-readback','plan':record(plan_path),'post_edit_snapshot':record(snapshot),
                 'backup':record(backup),'timeline_revision':after['fingerprint']}
        write(journal,receipt)
        return receipt
