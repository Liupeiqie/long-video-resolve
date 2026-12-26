"""Queue and hand over two authorized renders as three final MOV deliverables."""
from fractions import Fraction
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile

from course_plan import load, require, sha
from course_workflow import activate
from deliver_settings import MOV, confirmed_preset, probe_mov, queue_mov
from delivery_plan import adopt, authorized, bound_file, frame_ms, record
from fine_naming import compatible_delivery_prefixes, fine_prefix
from resolve_course import all_items, require_writable, sdk_lock, verify_display
from resolve_revision import collect, digest
from scene_detection import identity
from subtitles import Cue, parse, serialize


VARIANTS = {'burned':'-烧录', 'external':'-高清版+外挂', 'clean':'-纯净版'}
RENDERS = {'burned':True, 'external':False}


def adopted_state(project, course, process, timeline_id, subtitle_track, extent):
    require(timeline_id != process['timeline_id'], '使用已采用的成品副本，保留过程轴')
    targets = [project.GetTimelineByIndex(i) for i in range(1,project.GetTimelineCount()+1)]
    targets = [t for t in targets if t and t.GetUniqueId()==timeline_id]
    require(len(targets)==1, f'找不到已采用的精剪成品轴：{timeline_id}')
    timeline = targets[0]
    require(timeline.GetName() not in course['timelines'].values(), '成品副本不能采用前期三号中的任何时间线')
    verify_display(timeline,course)
    snapshot = collect(project,timeline)
    start,end = extent
    require(type(start) is int and type(end) is int and snapshot['start']<=start<end<=snapshot['end'],
            '精剪正片帧范围超出已采用时间线')
    tracks = {}
    for kind in ('video','audio','subtitle'):
        states = [timeline.GetIsTrackEnabled(kind,n) for n in range(1,timeline.GetTrackCount(kind)+1)]
        require(all(type(state) is bool for state in states),f'无法读回 {kind} 轨启用状态')
        tracks[kind] = [n for n,enabled in enumerate(states,1) if enabled]
    require(2 not in tracks['video'] and 2 not in tracks['audio'], '成品轴误开 V2/A2 对照轨，不允许导出')
    require(tracks['video'] and tracks['audio'] and tracks['subtitle']==[subtitle_track],
            f'采用轴应启用正片音画和唯一最终字幕轨 {subtitle_track}，实际 {tracks}')
    captions = []
    for n,clip in all_items(timeline,'subtitle'):
        if n!=subtitle_track or clip.GetEnd()<=start or end<=clip.GetStart():
            continue
        enabled = clip.GetClipEnabled()
        require(type(enabled) is bool, '无法读回精剪字幕条目的启用状态')
        if enabled:
            a,b = round(clip.GetStart()),round(clip.GetEnd())
            require(start<=a<b<=end, f'最终字幕跨正片边界：{a}:{b}')
            captions.append((a,b,clip.GetName()))
    require(captions, '采用正片范围内没有启用的最终字幕')
    state = {'project_id':snapshot['project_id'],'timeline_id':timeline_id,'timeline':snapshot['name'],
             'fingerprint':snapshot['fingerprint'],'tracks':tracks,'subtitle_clips':sorted(captions)}
    return timeline,state


def plan_delivery(root, handoff, course, review_path):
    require(review_path, '精剪导出计划缺少已采用成品副本的验收记录')
    review = load(review_path)
    process = load(root/'process.json')
    require(review['handoff_id']==process['handoff_id']==handoff['handoff_id']
            and process['project_id']==handoff['binding']['project_id']
            and review.get('human_reviewed') is True and review.get('online_media') is True
            and review.get('picture_without_baked_subtitles') is True and review.get('evidence'),
            '须核定同一交接的精剪正片、媒体在线及画面原本无烧录字幕')
    with sdk_lock(wait=True):
        _,project = activate(course)
        _,state = adopted_state(project,course,process,review['timeline_id'],review['subtitle_track'],review['frames'])
    require(state['project_id']==process['project_id']
            and state['timeline_id'] not in (handoff['binding']['timeline_id'],handoff['axis03'].get('timeline_id')),
            '成品副本工程与精剪过程轴不一致，或选中了粗剪轴')
    from fine_caption_gaps import check_receipt, captions
    require(review.get('final_caption_receipt'), '成片缺最终字幕收尾回读')
    final_reference=review['final_caption_receipt']
    final_header=load(bound_file(final_reference))
    final=check_receipt(final_reference,handoff,process['timeline_id'],final_header['timeline_revision'])
    final_plan=load(bound_file(final['plan']))
    final_snapshot=load(bound_file(final['snapshot']))
    origin=final_plan['frames'][0]
    source_rows=captions(final_snapshot,final_plan['subtitle_track'],final_plan['frames'])
    adopted_rows=[(a-review['frames'][0],b-review['frames'][0],' '.join(t.split()))
                  for a,b,t in state['subtitle_clips']]
    require(adopted_rows==[(r['start']-origin,r['end']-origin,' '.join(r['name'].split())) for r in source_rows],
            '成片副本字幕与已核准最终显示稿不一致，须回到当前采用版核准')
    rate = Fraction(course['source']['rate'])
    start,_ = review['frames']
    srt = serialize([Cue(str(i),frame_ms(a-start,rate),frame_ms(b-start,rate),tuple(text.split('\n')))
                     for i,(a,b,text) in enumerate(state['subtitle_clips'],1)])
    require(parse(srt).cues, '已采用字幕无有效内容')
    prefix = fine_prefix(course,handoff['language'])
    directory = root/'delivery'
    subtitle = directory/(prefix+VARIANTS['external']+'.srt')
    adopt(subtitle,srt)
    binding = {'handoff_id':handoff['handoff_id'],'language':handoff['language'],
               'project_id':state['project_id'],'timeline_id':state['timeline_id'],'adoption_sha256':digest(state)}
    plan = {'binding':binding,'state_sha256':digest(state),'timeline':state['timeline'],'frames':review['frames'],
            'subtitle_track':review['subtitle_track'],'resolution':course['resolution'],'rate':str(rate),
            'prefix':prefix,'srt':record(subtitle),'review':record(review_path)}
    path = directory/'plan.json'
    adopt(path,plan)
    return {'plan':str(path),'binding':binding}


def delivery_context(root, handoff, course, approval_path):
    require(approval_path, '需要精剪成品的明确导出授权')
    directory = root/'delivery'
    plan_path = directory/'plan.json'
    plan = load(plan_path)
    binding = plan['binding']
    prefixes = compatible_delivery_prefixes(course,handoff['language'])
    require(binding['handoff_id']==handoff['handoff_id'] and binding['language']==handoff['language']
            and binding['project_id']==handoff['binding']['project_id']
            and plan['prefix'] in prefixes
            and plan['state_sha256']==binding['adoption_sha256'], '成品计划与接单身份不符')
    auth = authorized(approval_path,binding,'fine-final-export',plan_path)
    proof_path = bound_file(auth['preset_evidence'])
    preset = confirmed_preset(proof_path,auth['preset'])
    require(preset['record']==auth['preset_evidence'],'预设凭据与当次授权不符')
    common = {'plan_sha256':sha(plan_path),'approval_sha256':sha(approval_path),'preset':preset,
              'timeline':plan['timeline'],'resolution':plan['resolution'],'rate':plan['rate'],'range':plan['frames']}
    jobs = {variant:{**common,'burn':burn,
                     'output':str(directory/'renders'/(plan['prefix']+VARIANTS[variant]+MOV))}
            for variant,burn in RENDERS.items()}
    return plan,directory,jobs


def queue_delivery(root, handoff, course, approval):
    plan,directory,jobs = delivery_context(root,handoff,course,approval)
    with sdk_lock(wait=True):
        _,project = activate(course)
        require_writable(project)
        timeline,state = adopted_state(project,course,load(root/'process.json'),plan['binding']['timeline_id'],
                                        plan['subtitle_track'],plan['frames'])
        require(digest(state)==plan['state_sha256'], '采用轴或最终字幕在验收之后有变化')
        require(project.SetCurrentTimeline(timeline),'无法选中精剪采用轴')
        (directory/'renders').mkdir(parents=True,exist_ok=True)
        result = {variant:queue_mov(project,directory/f'{variant}.queue.json',basis)
                  for variant,basis in jobs.items()}
    return {'status':'queued','jobs':{variant:info['job_id'] for variant,info in result.items()},
            'readback':{variant:info['readback'] for variant,info in result.items()}}


def registered_job(directory, variant, basis):
    path = directory/f'{variant}.queue.json'
    require(path.is_file(),f'{variant} 尚未入队')
    job = load(path)
    require(job['basis']==basis and job['status']=='queued' and job['readback']['differences']==[],
            f'{variant} 缺少同版已核定的导出任务')
    return job


def render_delivery(root, handoff, course, approval):
    plan,directory,jobs = delivery_context(root,handoff,course,approval)
    with sdk_lock(wait=True):
        _,project = activate(course)
        _,state = adopted_state(project,course,load(root/'process.json'),plan['binding']['timeline_id'],
                                plan['subtitle_track'],plan['frames'])
        require(digest(state)==plan['state_sha256'], '采用轴或最终字幕在验收之后有变化')
        pending, running = [], []
        for variant,basis in jobs.items():
            job = registered_job(directory,variant,basis)
            job_id = job['job_id']
            readback = project.GetRenderJobStatus(job_id) or {}
            status = readback.get('JobStatus')
            if status=='Complete':
                require(Path(basis['output']).is_file(),f'{variant} 标记为已完成但找不到输出')
            elif status=='Rendering':
                running.append(job_id)
            else:
                require(status in ('Ready','Ready for background render'),f'{variant} 渲染任务状态：{readback}')
                require(not Path(basis['output']).exists(),f'{variant} 已有文件，须核对任务状态后续跑')
                queue_mov(project,directory/f'{variant}.queue.json',basis)
                pending.append(job_id)
        if running:
            return {'status':'rendering','jobs':running}
        if not pending:
            return {'status':'rendered'}
        require_writable(project)
        require(project.StartRendering(pending,False),'无法启动已核定的精剪渲染任务')
    return {'status':'rendering','jobs':pending}


def copy_adopted(source, target, checksum):
    if target.exists():
        require(target.is_file() and sha(target)==checksum, f'交付位置已有另一版文件：{target}')
        return
    with NamedTemporaryFile(dir=target.parent,delete=False) as stream:
        temporary = Path(stream.name)
        try:
            with source.open('rb') as incoming:
                shutil.copyfileobj(incoming,stream,1024*1024)
            stream.flush()
            require(sha(temporary)==checksum, f'复制校验失败：{target}')
            os.link(temporary,target)
        finally:
            temporary.unlink(missing_ok=True)


def finalize_delivery(root, handoff, course, approval):
    plan,directory,jobs = delivery_context(root,handoff,course,approval)
    receipt = directory/'delivery.json'
    if receipt.is_file():
        existing = load(receipt)
        require(existing['binding']==plan['binding'] and existing['approval_sha256']==sha(approval),
                '已有另一版精剪交付记录')
        for item in (*existing['videos'].values(),existing['subtitle']):
            bound_file(item)
        return {'status':'awaiting-playback','receipt':str(receipt),**existing}
    source = {}
    for variant,basis in jobs.items():
        job = registered_job(directory,variant,basis)
        path = Path(basis['output'])
        require(path.is_file(),f'待完成的精剪渲染：{path}')
        before = identity(path)
        start,end = basis['range']
        observed = probe_mov(path,end-start,basis['rate'],basis['resolution'],basis['preset']['profile'])
        source[variant] = {**record(path),'media':observed,'job_id':job['job_id']}
        require(identity(path)==before,f'核验期间渲染文件有变化：{path}')
    srt = bound_file(plan['srt'])
    product = Path(course['root'])/'成品'
    target = {variant:product/'视频'/(plan['prefix']+ending+MOV) for variant,ending in VARIANTS.items()}
    srt_target = product/'字幕'/(plan['prefix']+VARIANTS['external']+'.srt')
    expected = {target[variant]:source['external' if variant=='clean' else variant]['sha256'] for variant in target}
    expected[srt_target] = plan['srt']['sha256']
    require(all(not p.exists() or p.is_file() and sha(p)==checksum for p,checksum in expected.items()),
            '已有不同版本的同名成品，须先核对现有交付文件')
    for directory_path in (product/'视频',product/'字幕'):
        directory_path.mkdir(parents=True,exist_ok=True)
    videos = {}
    for variant,path in target.items():
        render = source['external' if variant=='clean' else variant]
        copy_adopted(Path(render['path']),path,render['sha256'])
        videos[variant] = {**record(path,render['sha256']),'identity':identity(path),
                           'job_id':render['job_id'],'media':render['media']}
    copy_adopted(srt,srt_target,plan['srt']['sha256'])
    result = {'binding':plan['binding'],'approval_sha256':sha(approval),'videos':videos,
              'subtitle':{**record(srt_target,plan['srt']['sha256']),'identity':identity(srt_target)},
              'status':'awaiting-playback'}
    adopt(receipt,result)
    return {'receipt':str(receipt),**result}


def accept_delivery(root, handoff, course, approval, review_path):
    require(review_path,'须实际打开三种成品并记录回看结果')
    _,directory,_ = delivery_context(root,handoff,course,approval)
    path = directory/'delivery.json'
    receipt, review = load(path),load(review_path)
    require(receipt['binding']['handoff_id']==handoff['handoff_id']
            and receipt['approval_sha256']==sha(approval)
            and review['delivery_sha256']==sha(path) and set(review['videos'])==set(VARIANTS),
            '成品回看不属于本轮交付')
    for variant,video in receipt['videos'].items():
        bound_file(video)
        check = review['videos'][variant]
        require(check['sha256']==video['sha256'] and check.get('opened') is True
                and check.get('burned_subtitles') is (variant=='burned') and check.get('evidence'),
                f'{variant} 缺少打开实片及字幕显示确认')
    bound_file(receipt['subtitle'])
    require(review.get('srt_sha256')==receipt['subtitle']['sha256'] and review.get('external_sync') is True
            and review.get('external_sync_evidence'), '外挂 SRT 尚未与同版成片实际核对同步')
    output = directory/'accepted.json'
    adopt(output,{'status':'accepted','delivery':record(path),'playback_review':record(review_path)})
    return {'status':'accepted','receipt':str(output)}
