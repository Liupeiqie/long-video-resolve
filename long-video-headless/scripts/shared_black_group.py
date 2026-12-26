"""One native duplicate for the padding group, reusing one black/stereo asset."""
from pathlib import Path

from course_plan import load, require, sha
from course_workflow import write
from delivery_plan import adopt, record
from resolve_course import all_items, get_timeline, save_current, work_dependencies, PRE_TRANSLATION_BIN
from resolve_revision import collect, fingerprint
from timeline_delta import replacement_plan, apply as apply_delta, state


def make_change(before, padding, asset):
    """Insert only at native cuts so existing graded/effected clips are moved intact."""
    points=[r['before_frame'] for r in padding['entries']]
    conflicts=[{'frame':p,'kind':kind,'track':r['track'],'clip_frames':[r['start'],r['end']]}
               for kind in ('video','audio','subtitle') for r in before['tracks'][kind]
               for p in points if r['start']<p<r['end']]
    require(not conflicts, '补黑点需要在新增副本上先作原生分刀，保留效果及源范围；Agent处理这些局部后续跑：'+str(conflicts))
    entries=[{'frame':r['before_frame'],'end':r['before_frame'],'asset_frames':[0,r['frames']],
              'components':['video','audio'],'media':asset} for r in padding['entries']]
    change=replacement_plan(before,entries)
    shift=0
    for i,row in enumerate(padding['entries'],1):
        at=row['before_frame']+shift;key=str(at)
        require(key not in change['after']['markers'],'补黑范围与原标记重合，须局部核准')
        change['after']['markers'][key]={'color':'Red','name':f'补黑{i:03d}',
            'note':'需补时语种共用黑屏，原二号锚点身份保留并按共同映射定位',
            'duration':row['frames'],'customData':'long-video-resolve:padding:black'}
        shift+=row['frames']
    change['after']['fingerprint']=fingerprint(change['after'])
    from timeline_delta import plan
    return plan(before,change['after'])


def source_coverage(snapshot):
    result={}
    for kind in ('video','audio','subtitle'):
        rows=[]
        for r in sorted(snapshot['tracks'][kind],key=lambda r:(r['track'],r['start'])):
            row={k:r[k] for k in ('track','start','end','src','path','name')}
            if (kind!='subtitle' and rows
                    and all(row[k]==rows[-1][k] for k in ('track','path'))
                    and row['start']==rows[-1]['end']
                    and row['src']==rows[-1]['src']+rows[-1]['end']-rows[-1]['start']):
                rows[-1]['end']=row['end']
            else:rows.append(row)
        result[kind]=rows
    return result


def ensure(manager, project, source, manifest, run, binding, padding):
    from shared_base import black_dependency, _display, _track_states, _same_av, _folder
    key=padding['plan_sha256'][:12]
    directory=Path(run)/'shared-base'/key
    receipt_path=directory/'receipt.json'
    basis={'binding':binding,'padding_sha256':padding['plan_sha256'],'policy':'single-native-black-group-v1'}
    old=load(receipt_path) if receipt_path.is_file() else {}
    require(not old or old['basis']==basis,'补黑轴记录版本不符')
    title=manifest['timelines']['02']+'｜补黑共用｜'+key
    target=get_timeline(project,title)
    require(old or not target,'同名补黑轴缺接管依据，保留现场')
    directory.mkdir(parents=True,exist_ok=True)
    if not old:
        old={'basis':basis,'status':'preparing','timeline_name':title}
        write(receipt_path,old)
    if not target:
        target=source.DuplicateTimeline(title)
        require(target and target.GetUniqueId()!=source.GetUniqueId(),'无法建立独立补黑副本')
    require(target.GetName()==title and target.GetUniqueId()!=source.GetUniqueId(), '补黑轴身份不符')
    require(not old.get('timeline_id') or old['timeline_id']==target.GetUniqueId(),'已登记补黑轴身份变化')
    old['timeline_id']=target.GetUniqueId();write(receipt_path,old)
    _display(target,manifest)
    require(_same_av(_track_states(source),_track_states(target)),'补黑副本音画轨启用状态变化')
    original=collect(project,source)
    require(original['fingerprint']==binding['fingerprint'],'采用二号发生变化')
    change_path=directory/'change.json'
    if change_path.exists():
        change=load(change_path)
        require(old.get('change')==record(change_path), '补黑续跑计划发生变化')
        asset=old['black_asset']
        require(Path(asset['path']).is_file() and sha(asset['path'])==asset['sha256'], '共用黑场依赖丢失或变化')
    else:
        before=collect(project,target)
        require(source_coverage(before)==source_coverage(original) and before['markers']==original['markers']
                and before['end']==original['end'], '补黑副本源内容不符，不接管其他版本')
        # Fail locally before generating media if a native split is still needed.
        make_change(before,padding,{'path':str(directory/'black-placeholder.mov'),'sha256':'pending'})
        black=black_dependency(directory/'black',max(r['frames'] for r in padding['entries']),
                               padding['rate'],manifest['resolution'])
        change=make_change(before,padding,record(black))
        adopt(change_path,change)
        old.update(change=record(change_path),black_asset=record(black))
        write(receipt_path,old)
    expected=change['after']
    if old.get('status')=='structure-verified':
        observed=collect(project,target)
        require(state(observed)==state(expected) and observed['end']==expected['end'],'补黑轴现场变化')
    else:
        pool=project.GetMediaPool();folder=work_dependencies(pool,_folder(_folder(pool.GetRootFolder(),manifest['course']),PRE_TRANSLATION_BIN))
        observed=apply_delta(change,target,project,folder,directory/'progress.json',directory)
    require(observed['end']==padding['frames'] and state(observed)==state(expected),'补黑轴写后帧位或源范围不符')
    asset=old['black_asset']
    audio=[r for r in observed['tracks']['audio'] if r['path']==asset['path']]
    require(len(audio)==len(padding['entries']), '补黑原声轨素材数量不符')
    require(all(r.get('channel_mapping',{}).get('track_mapping',{}).get('1',{}).get('channel_idx')==[1,2]
                and r['channel_mapping']['track_mapping']['1'].get('mute') is False for r in audio),
            '黑场须为双声道零音，不改变既有中插原声')
    for n in range(1,target.GetTrackCount('subtitle')+1):
        if target.GetIsTrackEnabled('subtitle',n):require(target.SetTrackEnable('subtitle',n,False),'补黑轴字幕禁用失败')
        require(target.GetIsTrackEnabled('subtitle',n) is False,'补黑轴字幕禁用未回读')
    require(_same_av(_track_states(source),_track_states(target)),'补黑时音画轨状态改变')
    save_current(manager,project)
    write(receipt_path,{**old,'status':'structure-verified','fingerprint':observed['fingerprint'],
                        'change':record(change_path),'timeline_id':target.GetUniqueId()})
    return {'timeline':target,'receipt_path':receipt_path,'receipt':load(receipt_path)}
