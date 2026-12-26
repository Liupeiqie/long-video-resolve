#!/usr/bin/env python3
"""Fit editable left title blocks to their actual native glyph bounds.

The approved corner badge and text are never changed. This is typography, not a
translation or a character-count estimate. A course fit is bound to its text.
"""
from argparse import ArgumentParser
from copy import deepcopy
from pathlib import Path
import json
import math
import subprocess
import time

import fine_flying_titles as f
from resolve_revision import digest
from delivery_plan import record, bound_file

POLICY = 'native-left-rectangle-v3-cn-standard'
TEST_FOLDER = '精剪模板测试（归档）'
TEST_PROJECT = '精剪测试_左中排版'


def layout_test_project(manager):
    f.require(manager.GetCurrentFolder()==TEST_FOLDER,
              '请先进入项目管理器「精剪模板测试（归档）」并打开独立测试工程；排版入口不在顶层新增测试项目')
    project=manager.LoadProject(TEST_PROJECT) or manager.CreateProject(TEST_PROJECT)
    f.require(project,'无法打开隔离排版工程')
    return project


def visible_edges(path, boxes, line_counts, raster, *, require_equal=True):
    """Check every rendered line, including gapless-script title lines.

    The full-frame isolated preview is white text on black. Native DataWindow
    alone encloses the longest line and cannot prove that shorter lines fit.
    """
    w,h=raster
    data=subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(path),'-frames:v','1',
                         '-f','rawvideo','-pix_fmt','rgb24','-'],capture_output=True,check=True,timeout=25).stdout
    f.require(len(data)==w*h*3,'原生预览像素不完整')
    lines=[]
    for box,count in zip(boxes,line_counts,strict=True):
        top,bottom=max(0,box[1]),min(h,box[3]);ys={}
        for y in range(top,bottom):
            xs=[x for x in range(max(round(w*.02),box[0]-2),min(w//2,box[2]+2))
                if max(data[(y*w+x)*3:(y*w+x)*3+3])>32]
            if xs:ys[y]=(min(xs),max(xs)+1)
        f.require(ys,'原生预览没有可见文字')
        splits=[]
        if count==2:
            gap,a,z=max((z-a,a,z) for a,z in zip(ys,list(ys)[1:]))
            f.require(gap>=3 and top+(bottom-top)*.2<a<top+(bottom-top)*.8,'无法可靠区分两行实际字形')
            splits=[a+1]
        cuts=[top,*splits,bottom]
        for a,z in zip(cuts,cuts[1:]):
            values=[v for y,v in ys.items() if a<=y<z]
            lines.append([min(v[0] for v in values),max(v[1] for v in values)])
    delta=[max(x[i] for x in lines)-min(x[i] for x in lines) for i in (0,1)]
    if require_equal:
        f.require(max(delta)<=4, '实际可见行仍有突出边缘；按原文主题择要或调整语义换行后重测，不以整体文本框冒充等宽')
    return {'visible_fill_x':lines,'left_difference_px':delta[0],'right_difference_px':delta[1],'fill_threshold':32}


def normalized_text(text):
    from datetime import date
    import re
    result=deepcopy(text)
    value=result['chinese_course']['date']
    m=re.fullmatch(r'(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})日?',value)
    f.require(m,'中文日期须为明确日历日期')
    result['chinese_course']['date']=date(*map(int,m.groups())).strftime('%Y/%m/%d')
    return result


def bounds(node, frame, height):
    image=node.FindMainOutput(1).GetValue(frame)
    f.require(image,'原生文字未渲染，不能凭字数排矩形')
    b=image.DataWindow
    value=[int(b[1]),height-int(b[4]),int(b[3]),height-int(b[2])]
    f.require(0<value[2]-value[0]<10000 and value[3]>value[1],'文字为空或原生边界无效')
    return value


def set_input(node, key, value):
    f.require(node.SetInput(key,value,0),'无法设置原生文字参数：'+key)


def fit_size(node, width, frame, raster, limits):
    for _ in range(8):
        box=bounds(node,frame,raster[1]);current=box[2]-box[0]
        if abs(current-width)<=1:return box
        size=float(node.GetInput('Size',0))*width/current
        f.require(limits[0]<=size<=limits[1], '原文在可读字号内不能配齐，请按主题择要规则处理本字段')
        set_input(node,'Size',size)
    f.require(abs(current-width)<=2,'原生文字宽度未收敛，不能报矩形通过')
    return bounds(node,frame,raster[1])


def align_left(node, left, frame, raster):
    for _ in range(3):
        b=bounds(node,frame,raster[1])
        if b[0]==left:return b
        c=node.GetInput('Center',0)
        set_input(node,'Center',{1:float(c[1])+(left-b[0])/raster[0],2:float(c[2])})
    return bounds(node,frame,raster[1])


def fit_tracking(node, target, frame, raster):
    """Widen a short Chinese heading without touching its font or size."""
    for _ in range(6):
        b=bounds(node,frame,raster[1]);width=b[2]-b[0]
        if abs(width-target)<=1:return
        old=float(node.GetInput('CharacterSpacing',0))
        set_input(node,'CharacterSpacing',old+.05)
        b=bounds(node,frame,raster[1]);slope=((b[2]-b[0])-width)/.05
        f.require(slope>0,'中文短课名字距不能稳定适配，保留固定字号核准布局')
        value=old+(target-width)/slope
        f.require(1<=value<=3,'中文课名字距超出可读范围，按原文核准场地或布局，不改字号')
        set_input(node,'CharacterSpacing',value)
    b=bounds(node,frame,raster[1]);f.require(abs((b[2]-b[0])-target)<=2,'中文课名字距未收敛')


def fit_native(comp, kind, *, frame=60, raster=(1920,1080), layout_policy=None):
    """Mutate only the left fields of an isolated or explicitly authorized comp."""
    layout_policy=layout_policy or {}
    single_speaker=kind=='speaker' and layout_policy.get('speaker_target_lines')==1
    nodes=[comp.FindTool('Text'+str(i)) for i in range(1,len(f.KINDS[kind][2])+1)]
    from fine_chinese_style import fixed_roles
    for key,fixed in fixed_roles(kind).items():
        node=nodes[f.KINDS[kind][2].index(key)]
        mapping={'font':'Font','style':'Style','size':'Size','tracking':'CharacterSpacing','word_spacing':'WordSpacing','h_justify':'HorizontallyJustified'}
        for name,value in fixed.items():f.require(node.GetInput(mapping[name],0)==value,'中文固定样式未正确载入：'+key+'/'+name)
    before=[bounds(n,frame,raster[1]) if n.GetInput('StyledText',0) else None for n in nodes]
    # Point-layout justification evens explicit title lines without wrapping,
    # changing punctuation or splitting a Myanmar combining cluster.
    if kind!='chinese_course':set_input(nodes[0],'HorizontallyJustified',1)
    active=[n for n in nodes if n.GetInput('StyledText',0)]
    boxes=[bounds(n,frame,raster[1]) for n in active]
    scale=raster[0]/1920;left=round(48*scale);gap=round(24*scale)
    wraps={}
    if single_speaker:
        # User-fixed bilingual card: one complete foreign line plus one Chinese
        # line. Preserve its font size instead of forcing a third line for width.
        foreign,chinese=nodes
        name=foreign.GetInput('StyledText',0)
        single=' '.join(name.split())
        f.require(single,'外语讲者不能为空')
        if single!=name:
            set_input(foreign,'StyledText',single);wraps['target_name']=single
        set_input(foreign,'HorizontallyJustified',0)
        for n in nodes:align_left(n,left,frame,raster)
        cb=bounds(chinese,frame,raster[1]);fb=bounds(foreign,frame,raster[1])
        f.require(max(cb[2]-cb[0],fb[2]-fb[0])<=raster[0]/3,
                  '单行完整讲者超画宽三分之一，核准本课布局；不自动拆成第三行')
        c=foreign.GetInput('Center',0)
        set_input(foreign,'Center',{1:c[1],2:c[2]-(cb[1]-round(12*scale)-fb[3])/raster[1]})
        rows=[bounds(n,frame,raster[1]) for n in nodes]
        target=max(b[2]-b[0] for b in rows)
    elif kind=='speaker':
        # The Chinese fixed style is the anchor. Only the foreign line may resize.
        chinese=nodes[1];foreign=nodes[0]
        target=bounds(chinese,frame,raster[1])[2]-bounds(chinese,frame,raster[1])[0]
        f.require(target<=raster[0]/3,'固定中文讲者行超画宽三分之一，核准该课布局，不自动缩字')
        width=boxes[0][2]-boxes[0][0]
        wanted=float(foreign.GetInput('Size',0))*target/width
        if not .014<=wanted<=.045:
            name=foreign.GetInput('StyledText',0);words=name.split(' ');candidates=[]
            for i in range(1,len(words)):
                lines=[' '.join(words[:i]),' '.join(words[i:])]
                if not all(lines):continue
                ws=[]
                for line in lines:
                    set_input(foreign,'StyledText',line);b=bounds(foreign,frame,raster[1]);ws.append(b[2]-b[0])
                candidates.append((max(ws),abs(ws[0]-ws[1]),'\n'.join(lines)))
            f.require(candidates,'外语讲者缺自然换行点，不能改中文字号凑等宽')
            wrapped=min(candidates)[2];set_input(foreign,'StyledText',wrapped);wraps['target_name']=wrapped
        fit_size(foreign,target,frame,raster,(.014,.045))
        for n in active:align_left(n,left,frame,raster)
        cb=bounds(chinese,frame,raster[1]);fb=bounds(foreign,frame,raster[1]);c=foreign.GetInput('Center',0)
        desired_bottom=cb[1]-round(12*scale)
        set_input(foreign,'Center',{1:c[1],2:c[2]-(desired_bottom-fb[3])/raster[1]})
        rows=[bounds(n,frame,raster[1]) for n in active]
    elif kind=='chinese_course':
        # Chinese font and size stay fixed; a short heading may widen its tracking.
        title,venue,date=nodes;gap=round(12*scale)
        target=boxes[0][2]-boxes[0][0]
        f.require(target<=raster[0]/3,'中文课名超画宽三分之一；保留固定字号并按主题择要，不自动缩字')
        vw=boxes[1][2]-boxes[1][0];dw=boxes[2][2]-boxes[2][0]
        if vw+dw+gap>target:
            target=vw+dw+gap
            f.require(target<=raster[0]/3,'中文固定字号下场地日期过长；按来源精简附加地名或核准布局')
            fit_tracking(title,target,frame,raster)
        align_left(title,left,frame,raster);align_left(venue,left,frame,raster);align_left(date,left+target-dw,frame,raster)
        mb=[bounds(n,frame,raster[1]) for n in (venue,date)]
        rows=[bounds(title,frame,raster[1]),[min(b[0] for b in mb),min(b[1] for b in mb),max(b[2] for b in mb),max(b[3] for b in mb)]]
    else:
        title=nodes[0];meta=active[1:]
        tw=boxes[0][2]-boxes[0][0];ts=float(title.GetInput('Size',0))
        widths=[b[2]-b[0] for b in boxes[1:]]
        mins=[w*.0125/float(n.GetInput('Size',0)) for n,w in zip(meta,widths)]
        maxs=[w*min(.035,float(n.GetInput('Size',0))*1.5)/float(n.GetInput('Size',0)) for n,w in zip(meta,widths)]
        low=max(tw*.020/ts,sum(mins)+(gap if len(meta)==2 else 0))
        high=min(raster[0]/3,tw*.058/ts,sum(maxs)+(64*scale if len(meta)==2 else 0))
        f.require(low<=high,'课程标题和场地日期无法在可读字号内配齐，请按主题择要规则处理')
        f.require(high-low>=12,'课程可读字号余量不足，须核准该课布局')
        target=round(max(math.ceil(low)+6,min(math.floor(high)-6,tw)))
        fit_size(title,target,frame,raster,(.020,.058));align_left(title,left,frame,raster)
        if len(meta)==1:
            fit_size(meta[0],target,frame,raster,(.0125,.035));align_left(meta[0],left,frame,raster)
        else:
            factor=(target-gap)/sum(widths)
            for n,w in zip(meta,widths):fit_size(n,round(w*factor),frame,raster,(.0125,.035))
            ratio=layout_policy.get('metadata_date_to_venue_size_ratio')
            if ratio is not None:
                # Myanmar full glyph bounds include tall combining marks. Match
                # the date to the body text scale, not the total mark envelope.
                venue,date=meta
                size=float(venue.GetInput('Size',0))*ratio
                f.require(.0125<=size<=.035,'日期与场地比例超出可读范围，核准本课布局')
                set_input(date,'Size',size)
            align_left(meta[0],left,frame,raster)
            # Anchor the actual date's right ink edge to the title edge.
            db=bounds(meta[1],frame,raster[1]);align_left(meta[1],left+target-(db[2]-db[0]),frame,raster)
        rows=[bounds(title,frame,raster[1])]
        mb=[bounds(n,frame,raster[1]) for n in meta]
        # A single adopted theme must not retain the empty second-title row.
        # Keep the title and metadata as one compact block after fitting.
        desired_bottom=min(b[1] for b in mb)-round(12*scale)
        tb=rows[0];c=title.GetInput('Center',0)
        set_input(title,'Center',{1:c[1],2:c[2]-(desired_bottom-tb[3])/raster[1]})
        rows=[bounds(title,frame,raster[1])]
        rows.append([min(b[0] for b in mb),min(b[1] for b in mb),max(b[2] for b in mb),max(b[3] for b in mb)])
        if len(meta)==2:f.require(mb[1][0]-mb[0][2]>=gap-3,'场地日期相撞')
    f.require(max(b[0] for b in rows)-min(b[0] for b in rows)<=2
              and (single_speaker or max(b[2] for b in rows)-min(b[2] for b in rows)<=2),f'左中各行仍有突出边缘：{kind} {rows}')
    f.require(all(rows[i][3]+4*scale<=rows[i+1][1] for i in range(len(rows)-1)),'左中文字行相撞，须核准垂直布局')
    f.require(max(b[3] for b in rows)<=raster[1]*.79,'左中飞标侵入三行字幕安全区')
    bar=comp.FindTool('BarMask');top=min(b[1] for b in rows)-4*scale;bottom=max(b[3] for b in rows)+4*scale
    bar_x=(left-16*scale)/raster[0]
    set_input(bar,'Center',{1:bar_x,2:1-(top+bottom)/2/raster[1]})
    set_input(bar,'Height',(bottom-top)/raster[1])
    styles={}
    for key,node in zip(f.KINDS[kind][2],nodes):
        c=node.GetInput('Center',0)
        styles[key]={'font':node.GetInput('Font',0),'style':node.GetInput('Style',0),'size':node.GetInput('Size',0),
                     'tracking':node.GetInput('CharacterSpacing',0),'word_spacing':node.GetInput('WordSpacing',0),'h_justify':node.GetInput('HorizontallyJustified',0),
                     'center_x':c[1],'center_y':c[2]}
    return {'policy':POLICY,'kind':kind,'before':before,'rows':rows,'width_px':target,'styles':styles,'wraps':wraps,
            'bar':{'center_x':bar_x,'center_y':1-(top+bottom)/2/raster[1],'height':(bottom-top)/raster[1]}}


def requires_left_fit(profile):
    required=profile.get('layout',{}).get('left_block_required')
    pack=profile.get('locale_pack')
    if pack:
        manifest=json.loads((f.ASSETS/pack['locale']/'pack.json').read_text(encoding='utf-8'))
        required=required or manifest.get('layout',{}).get('left_block_required')
    return bool(required)


def validate_fit(profile, text):
    if not requires_left_fit(profile):
        return
    proof=profile['layout'].get('native_left_fit')
    f.require(proof,'先用 fine_title_layout.py fit 按本课文字核定左中矩形；不能沿用占位符或旧课宽度')
    receipt=json.loads(bound_file(proof).read_text(encoding='utf-8'))
    f.require(receipt.get('policy')==POLICY and receipt.get('text_sha256')==digest(normalized_text(text))
              and receipt.get('locale_pack')==profile['locale_pack'] and receipt.get('styles')==profile['styles']
              and receipt.get('bars')==profile['layout']['left_bar']
              and receipt.get('field_wraps')==profile['layout']['field_wraps'], '左中排版证据与本课文字、模板或字号不符，请重新适配')
    for row in receipt['rows'].values():
        bound_file(row['native_comp']);bound_file(row['preview'])


def fit_course(locale, text_path, output):
    from fine_title_pack import load_profile, check_fonts
    profile=load_profile(locale);payload=json.loads(Path(text_path).read_text(encoding='utf-8'));texts=normalized_text(payload.get('text',payload))
    output=Path(output).resolve()
    if output.exists():
        prior_profile=output/'profile.json'
        f.require(prior_profile.is_file(),'已有未完成排版目录，保留现场并使用新的版本目录')
        prior=json.loads(prior_profile.read_text(encoding='utf-8'))
        f.require(prior.get('locale_pack')==profile['locale_pack'],'已有排版属于旧模板版本，请使用新的版本目录')
        validate_fit(prior,texts)
        return {'profile':str(prior_profile),'receipt':prior['layout']['native_left_fit']['path'],'reused':True}
    originals=f.templates_for({'language':profile['language'],'language_code':locale},profile)
    profile['layout'].pop('metadata_alignment',None)
    compositions=f.editable_compositions(profile,texts,originals)
    output.mkdir(parents=True,exist_ok=False)
    with f.sdk_lock():
        api=f.sdk();pm=api.GetProjectManager();prior=pm.GetCurrentProject();oldname=prior.GetName() if prior else None
        oldtl=prior.GetCurrentTimeline() if prior else None;oldid=oldtl.GetUniqueId() if oldtl else None
        oldsnapshot=f.collect(prior,oldtl) if oldtl else None
        f.require(oldname!='Untitled Project' or not prior.GetTimelineCount(),'请先保存当前未命名项目')
        f.require(not prior or oldname=='Untitled Project' or oldname.startswith('精剪测试_'),
                  '当前为课程工程；本排版入口不保存或关闭正式工程，请先切到独立模板测试工程')
        f.require(not check_fonts(profile,api)['missing'],'缺本语种指定字体，不能用替代字体校准')
        project=layout_test_project(pm)
        try:
            for k,v in {'timelineFrameRate':'50','timelineResolutionWidth':str(profile['raster'][0]),'timelineResolutionHeight':str(profile['raster'][1])}.items():project.SetSetting(k,v)
            pool=project.GetMediaPool();tl=pool.CreateEmptyTimeline('左中排版_'+str(time.time_ns()));project.SetCurrentTimeline(tl)
            for _ in range(3):tl.AddTrack('video')
            carrier=output/'carrier.png';carrier.write_bytes(f.transparent_png(*profile['raster']));media=pool.ImportMedia([str(carrier)])[0]
            rows={};bars={};proofs={};wraps={}
            for i,(kind,source) in enumerate(compositions.items()):
                path=output/(kind+'.comp');path.write_text(source)
                a=tl.GetStartFrame()+i*120;clip=pool.AppendToTimeline([{'mediaPoolItem':media,'mediaType':1,'trackIndex':4,'recordFrame':a,'startFrame':0,'endFrame':119}])[0]
                f.trim_carrier(clip,a,a+120);comp=clip.ImportFusionComp(str(path));f.verify_live_output(comp,kind,connect=True)
                row=fit_native(comp,kind,raster=profile['raster'],layout_policy=profile.get('layout'));rows[kind]=row['styles'];bars[kind]=row['bar'];wraps[kind]=row['wraps']
                export=output/(kind+'-fitted.comp');f.require(clip.ExportFusionComp(str(export),1),'原生排版导出失败')
                seconds,fr=divmod(a+60,50);mi,se=divmod(seconds,60);hr,mi=divmod(mi,60);tl.SetCurrentTimecode(f'{hr:02}:{mi:02}:{se:02}:{fr:02}')
                png=output/(kind+'.png');f.require(project.ExportCurrentFrameAsStill(str(png)),'原生排版预览失败')
                counts=[len((row['wraps'].get('target_name') or texts[kind].get('topic','')).splitlines()),1]
                if kind=='speaker' and not row['wraps']:counts=[1,1]
                natural_speaker=kind=='speaker' and profile.get('layout',{}).get('speaker_target_lines')==1
                row['visible_edges']=visible_edges(png,row['rows'],counts,profile['raster'],require_equal=not natural_speaker)
                if natural_speaker:row['layout_acceptance']='two complete single lines; left aligned; natural widths'
                row['native_comp']=record(export);row['preview']=record(png);row['clip_id']=clip.GetUniqueId();proofs[kind]=row
            profile['styles']=rows
            for key in ('two_line_topic_center_y','two_line_bar'):profile['layout'].pop(key,None)
            profile['layout']['left_bar']=bars
            profile['layout']['field_wraps']=wraps
            project_name=project.GetName();f.require(pm.SaveProject(),'排版测试工程未保存')
            f.require(pm.CloseProject(project),'排版测试工程无法关闭');project=pm.LoadProject(project_name)
            f.require(project,'排版测试工程无法重开');tl=project.GetCurrentTimeline()
            for kind,row in proofs.items():
                clip=next(c for c in tl.GetItemListInTrack('video',4) if c.GetUniqueId()==row['clip_id'])
                comp=clip.GetFusionCompByIndex(1);f.verify_live_output(comp,kind)
                f.require(clip.ExportFusionComp(row['native_comp']['path'],1),'重开后无法回读排版合成')
                row['native_comp']=record(Path(row['native_comp']['path']))
            receipt={'policy':POLICY,'text_sha256':digest(texts),'locale_pack':profile['locale_pack'],'styles':rows,'bars':bars,'field_wraps':wraps,
                     'rows':proofs,'project':project.GetName(),'timeline_id':tl.GetUniqueId(),'saved_reopened':True,
                     'scope':'native left text bounds; actual course subtitle visibility still required'}
            rp=output/'left-fit.json';rp.write_text(json.dumps(receipt,ensure_ascii=False,indent=2)+'\n');profile['layout']['native_left_fit']=record(rp)
            # Rebuild through the normal planner and compare native serialization.
            generated=f.editable_compositions(profile,texts,originals)
            for kind in generated:f.verify_composition(kind,Path(proofs[kind]['native_comp']['path']).read_text(),generated[kind],originals[kind],resolve_export=True)
            f.require(pm.SaveProject(),'排版测试工程未保存')
            pp=output/'profile.json';pp.write_text(json.dumps(profile,ensure_ascii=False,indent=2)+'\n')
        finally:
            pm.CloseProject(project)
            if oldname and oldname!='Untitled Project':
                restored=pm.LoadProject(oldname);f.require(restored,'原项目恢复失败')
                if oldid:
                    t=next(restored.GetTimelineByIndex(i) for i in range(1,restored.GetTimelineCount()+1) if restored.GetTimelineByIndex(i).GetUniqueId()==oldid)
                    restored.SetCurrentTimeline(t);f.require(f.collect(restored,t)['fingerprint']==oldsnapshot['fingerprint'],'原项目指纹变化')
    return {'profile':str(pp),'receipt':str(rp)}


def main():
    p=ArgumentParser(description=__doc__);p.add_argument('action',choices=['fit']);p.add_argument('--locale',required=True)
    p.add_argument('--text',required=True,type=Path);p.add_argument('--output',required=True,type=Path);a=p.parse_args()
    print(json.dumps(fit_course(a.locale,a.text,a.output),ensure_ascii=False))

if __name__=='__main__':main()
