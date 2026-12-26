"""Adopt the user's ZIPs as data; keep original DRT/settings and explicit locale provenance."""
from pathlib import Path
import hashlib
import json
import re
import shutil
import zipfile

import fine_flying_titles as f


def adopt_zip(source, locale, language, *, assets=None, text_direction="ltr"):
    source=Path(source).resolve(strict=True);folder=Path(assets or f.ASSETS)/locale
    f.require(not folder.exists(),'新语种目录已存在，核查版本后再采用，不覆盖')
    f.require(text_direction in ('ltr','rtl'),'文字方向无效')
    originals={};members={};drt=None;source_pack=None
    with zipfile.ZipFile(source) as archive:
        f.require(sum(i.file_size for i in archive.infolist())<32_000_000,'模板 ZIP 超出预期大小')
        for item in archive.infolist():
            f.require(not Path(item.filename).is_absolute() and '..' not in Path(item.filename).parts,'ZIP 路径越界')
            if item.filename.endswith('/assets/'+locale+'/pack.json'):
                source_pack=json.loads(archive.read(item))
            if item.filename.endswith('.setting'):f.require(item.file_size<=200_000,'单个设置超出已知结构预算')
            if item.filename.endswith('.drt'):
                f.require(drt is None,'DRT 不唯一');drt=archive.read(item)
            if not item.filename.endswith('.setting'):continue
            numbered=re.match(r'^(?:飞标[ _-]*)?(0[123])[ _-]',Path(item.filename).name)
            kinds=[k for k,v in f.KINDS.items() if f' {v[0]} ' in item.filename or numbered and numbered[1]==v[0]]
            f.require(len(kinds)==1 and kinds[0] not in originals,'三款模板编号缺失或重复')
            kind=kinds[0];originals[kind]=archive.read(item);members[kind]=item.filename
    f.require(set(originals)==set(f.KINDS) and drt,'ZIP 缺三款设置或 DRT')
    if source_pack:
        f.require(source_pack.get('schema')=='he-flying-title-pack-v1' and source_pack.get('locale')==locale and source_pack.get('direction')==text_direction,'源包身份或文字方向不符')
        f.require(source_pack.get('raster')==[1920,1080] and source_pack.get('fps')==50,'源包画幅或帧率须单独适配')
        for kind,raw in originals.items():
            f.require(hashlib.sha256(raw).hexdigest()==source_pack['roles'][kind]['sha256'],'源包模板校验值不符')
    folder.mkdir(parents=True);(folder/'source').mkdir()
    shutil.copy2(source,folder/'source/source.zip')
    (folder/'source/original.drt').write_bytes(drt)
    profile={'schema':1,'locale':locale,'language':language,'version':locale+'-user-source-20261127-v2',
             'raster':[1920,1080],'text_direction':text_direction,'status':'offline-adapted-pending-resolve',
             'evidence':'validation.json','templates':{},'styles':{},'layout':{'combined_metadata':{},'fixed_chinese':True,'left_block_required':True},
             'source_zip':{'path':'source/source.zip','sha256':f.sha(source)},'provenance':{}}
    from fine_chinese_style import fixed_roles, fixed_spec
    common=f.ASSETS.parent/'language-styles/zh'
    notice=json.loads((common/'ai-notice.json').read_text())
    native=f.native_templates()
    for kind,rawbytes in originals.items():
        (folder/'source'/f'{kind}.setting').write_bytes(rawbytes)
        raw=rawbytes.decode('utf-8-sig');nodes=f.kind_blocks(raw)
        f.require(set(nodes)==set(range(1,f.KINDS[kind][3]+1)),'源模板 Text+ 数量不符')
        values={}
        for i,(_,_,block) in nodes.items():
            if not re.search(r'\bStyledText\s*=\s*Input',block):
                block=block.replace('Inputs = {','Inputs = { StyledText = Input { Value = "" },',1)
            values[i]=f.read_inputs(block,resolve_export=True)
        combined=kind=='target_course' and not values[3]['text']
        if combined:
            spaces=re.findall(r' {2,}',values[2]['text'])
            profile['layout']['combined_metadata'][kind]=max(spaces,key=len) if spaces else '    '
        # Use the known editable graph. Copy only native text/geometry values;
        # never execute code or translate/rewrite the supplied fixed corner.
        text=native[kind]
        slots=f.KINDS[kind][2];profile['styles'][kind]={}
        for i,(a,b,block) in sorted(f.kind_blocks(text).items(),reverse=True):
            source_values=values[i]
            changes=dict(source_values)
            changes['word_spacing']=f.word_spacing(nodes[i][2])
            if i<=len(slots):
                changes.update(fixed_roles(kind).get(slots[i-1],{}))
            elif kind=='chinese_course':
                row=notice['rows'][i-len(slots)-1];changes.update(row);changes['h_justify']=0;changes['word_spacing']=1
            if i<=len(slots):
                key=slots[i-1]
                changes['text']='{{'+kind+'.'+key+'}}'
                if combined and key=='venue':changes['text']='{{venue}}'+profile['layout']['combined_metadata'][kind]+'{{date}}'
                if combined and key=='date':changes['text']=''
                profile['styles'][kind][key]={k:v for k,v in changes.items() if k not in {'text','center'}}|{
                    'center_x':changes['center'][0],'center_y':changes['center'][1]}
            for key,value in changes.items():
                prop,pattern=('WordSpacing',f.NUM) if key=='word_spacing' else f.FIELDS[key]
                value=json.dumps(value,ensure_ascii=False) if key!='center' else '{ '+', '.join(map(str,value))+' }'
                block,count=re.subn(rf'(\b{prop}\s*=\s*Input\s*\{{\s*Value\s*=\s*)({pattern})',lambda m:m[1]+value,block)
                if not count and key in ('h_justify','word_spacing'):
                    block,count=re.subn(r'(\bCharacterSpacing\s*=\s*Input\s*\{[^}]*\}\s*,)',lambda m:m[1]+'\n'+prop+' = Input { Value = '+value+' },',block)
                f.require(count==1,'已知模板字段不唯一：'+key)
            for prop in ('HorizontalLeftCenterRight','VerticalJustificationNew','HorizontalJustificationNew'):
                found=re.search(r'\b'+prop+r'\s*=\s*Input\s*\{\s*Value\s*=\s*('+f.NUM+')',nodes[i][2])
                if not found:continue
                block,count=re.subn(r'(\b'+prop+r'\s*=\s*Input\s*\{\s*Value\s*=\s*)'+f.NUM,lambda m:m[1]+found[1],block)
                if not count:block=block.replace('Inputs = {','Inputs = { '+prop+' = Input { Value = '+found[1]+' },',1)
            if kind!='chinese_course' and not (kind=='speaker' and i==2):
                from fine_title_effects import read as read_effects, apply as apply_effects
                block=apply_effects(block,read_effects(nodes[i][2]))
            text=text[:a]+block+text[b:]
        for prop,pattern in (('Center',f.FIELDS['center'][1]),('Width',f.NUM),('Height',f.NUM)):
            mask=re.search(r'BarMask\s*=\s*RectangleMask\s*\{(.*?)\n\s*\},',raw,re.S)
            value=re.search(r'\b'+prop+r'\s*=\s*Input\s*\{\s*Value\s*=\s*('+pattern+')',mask[1]) if mask else None
            if value:text=re.sub(r'(BarMask\s*=\s*RectangleMask\s*\{.*?\b'+prop+r'\s*=\s*Input\s*\{\s*Value\s*=\s*)'+pattern,lambda m:m[1]+value[1],text,count=1,flags=re.S)
        text=re.sub(r'\bName\s*=\s*'+f.STRING,lambda m:m[0].replace('印尼语',language),text)
        f.require(f.template_shape(text)==f.template_shape(native[kind]),'适配图结构不符')
        name=f.KINDS[kind][0]+'-'+kind+'.setting';(folder/name).write_text(text)
        profile['templates'][kind]={'path':name,'sha256':f.sha(folder/name)}
        profile['provenance'][kind]={'zip_member':members[kind],'source_sha256':hashlib.sha256(rawbytes).hexdigest(),
            'source_macro':re.findall(r'(\w+)\s*=\s*MacroOperator',raw),'badge':
            [values[i]['text'] for i in range(len(slots)+1,len(values)+1)]}
    shutil.copy2(common/'ai-notice.setting',folder/'05-chinese-corner-badge.setting')
    shutil.copy2(common/'ai-notice.json',folder/'chinese-corner-badge.json')
    if source_pack:
        (folder/'source/source-pack.json').write_text(json.dumps(source_pack,ensure_ascii=False,indent=2)+'\n')
    if text_direction=='rtl':
        profile.update(rtl_verified=False,rtl_layout_evidence='pending: author evidence retained as provenance, not local verification')
    profile['left_block_policy']=__import__('fine_title_layout').POLICY
    profile['corner_badges']={'chinese':{'spec':'chinese-corner-badge.json','spec_sha256':f.sha(folder/'chinese-corner-badge.json'),'template':'05-chinese-corner-badge.setting','template_sha256':f.sha(folder/'05-chinese-corner-badge.setting'),'macro':'CornerBadgeZH','embedded_in':['chinese_course']}}
    with zipfile.ZipFile(source) as archive:
        for item in archive.infolist():
            if item.filename.endswith('.drp'):(folder/'source/original.drp').write_bytes(archive.read(item))
            if Path(item.filename).name in ('模板说明.json','使用说明.md'):(folder/'source'/Path(item.filename).name).write_bytes(archive.read(item))
    (folder/'pack.json').write_text(json.dumps(profile,ensure_ascii=False,indent=2)+'\n')
    (folder/'validation.json').write_text(json.dumps({'status':'offline-adapted-pending-resolve',
        'source_hashes_checked':True,'neutral_fields':True,'fixed_corner_text_preserved':True,
        'resolve_render_verified':False,'font_and_glyph_validation':'pending',
        'adaptation':'Known macro graph; supplied native text/font/layout values. Original bytes and DRT remain under source/.'},indent=2)+'\n')
    (folder/'README.md').write_text('# '+language+'飞标语言包\n\n来源为用户提供 ZIP，原始设置和 DRT 在 source/，可调用适配版在本目录。\n'
        '课程字段已替换为占位符，目标语右下角保留本语言原字与字体；中文采用共同固定标准。只匹配 '+locale+'；不回退其他语言。\n'
        '当前为离线结构和来源检查通过，Resolve 实画、字形、长标题及保存重开待测；不能报告为本机已实测。\n')
    return folder
