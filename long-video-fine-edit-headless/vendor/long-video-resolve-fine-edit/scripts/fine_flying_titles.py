#!/usr/bin/env python3
"""Plan one language's editable V4 titles, then apply with a bound local Resolve journal."""
from argparse import ArgumentParser
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import math
import re
import struct
import sys
import unicodedata
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import course_temporary_path, load, require, require_no_symlinks, sha
from course_runner import run_lock
from course_workflow import write
from delivery_plan import bound_file, record
from resolve_course import all_items, box, require_writable, save_current, sdk, sdk_lock
from fine_work_media import internal_media
from resolve_revision import collect, digest, fingerprint

ASSETS = Path(__file__).resolve().parents[1]/'assets'/'flying-titles'
KINDS = {
    'target_course': ('01', 'FeibiaoCourseID', ('topic', 'venue', 'date'), 6, 300),
    'speaker': ('02', 'FeibiaoSpeaker', ('target_name', 'chinese_name'), 5, 60),
    'chinese_course': ('03', 'FeibiaoCourseZH', ('topic', 'venue', 'date'), 5, 120),
}
SETTING_HASH = {
    '01': '987b06ab67d26b1ecf01f0de7193dc548e05284e0c1cd5587e4a7e7cf3f4b09b',
    '02': '7fee3246d50a0ce6f89f3fccd626950fde79d434562a6ca45c64045aa7652136',
    '03': '6c0c12e0ae67ba7a4b87495d479b35db349c618e53492de1addf0113020c3d16',
}
STRING = r'"(?:[^"\\]|\\.)*"'
NUM = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'
FIELDS = {'text':('StyledText', STRING), 'font':('Font', STRING), 'style':('Style', STRING),
          'size':('Size', NUM), 'tracking':('CharacterSpacing', NUM),
          'center':('Center', rf'\{{\s*{NUM}\s*,\s*{NUM}\s*\}}'),
          'h_justify':('HorizontallyJustified',NUM)}
FORMAT = {'font','style','size','tracking','word_spacing','center_x','center_y','h_justify'}
ROLE_SCHEMA = 'fine-flying-titles-v1'


def single_line(value):
    return isinstance(value,str) and bool(value.strip()) and value==value.strip() and not any(
        ord(c)<32 or ord(c)==127 or c in '\u2028\u2029' for c in value)


def valid_title_text(field, value):
    if field != 'topic':
        return single_line(value)
    return isinstance(value,str) and 1<=len(value.split('\n'))<=2 and all(
        single_line(line) for line in value.split('\n'))


def kind_blocks(source):
    pattern = re.compile(r'^(\s*Text([1-9][0-9]*)\s*=\s*TextPlus\s*\{)(.*?)(?=^\s*ViewInfo\s*=)', re.M|re.S)
    blocks = {}
    for m in pattern.finditer(source):
        i = int(m[2])
        require(i not in blocks,'Fusion 重复 Text+ 节点，不能自动采用')
        blocks[i] = (m.start(3),m.end(3),m[3])
    return blocks


def read_inputs(block, *, resolve_export=False):
    values = {}
    for key,(prop,value) in FIELDS.items():
        m = re.search(rf'\b{prop}\s*=\s*Input\s*\{{\s*Value\s*=\s*({value})',block)
        if not m and key=='h_justify':
            values[key]=0.0
            continue
        if not m and resolve_export and key=='tracking':
            values[key]=1.0 # Resolve omits this Text+ default when exporting a composition.
            continue
        if not m and resolve_export and key=='text':
            values[key]='' # An intentionally unused date node exports with the empty default omitted.
            continue
        require(m,f'Fusion 缺少可回读的 {prop} 参数')
        v = m[1]
        values[key] = json.loads(v) if v.startswith('"') else (
            [float(x) for x in re.findall(NUM,v)] if v.startswith('{') else float(v))
    return values


def native_templates():
    result = {}
    for kind,(prefix,macro,slots,n,_) in KINDS.items():
        files = list(ASSETS.glob(f'飞标 {prefix} *.setting'))
        require(len(files)==1 and sha(files[0])==SETTING_HASH[prefix],f'{kind} 原始飞标模板或校验值不符')
        origin = files[0].read_text(encoding='utf-8')
        require(re.search(rf'(?m)^\s+{macro}\s*=\s*MacroOperator\b',origin)
                and set(kind_blocks(origin))==set(range(1,n+1)),f'{kind} 模板结构不可识别')
        result[kind] = origin
    return result


class LocaleTemplatePending(ValueError):
    pass


def template_shape(source):
    """Compare known text and bar layouts while preserving the node graph."""
    blocks = kind_blocks(source)
    from fine_title_effects import strip as strip_effects
    keys = (*FIELDS.values(),('HorizontalLeftCenterRight',NUM),('VerticalJustificationNew',NUM))
    for start,end,block in sorted(blocks.values(),reverse=True):
        block=strip_effects(block)
        # WordSpacing is an optional native Text+ input; default 1 is omitted
        # by the source templates and by Resolve exports.
        for prop in ('WordSpacing','HorizontalJustificationNew','HorizontallyJustified','LineSpacing'):
            block=re.sub(r'\b'+prop+r'\s*=\s*Input\s*\{\s*Value\s*=\s*'+NUM+r'\s*,?\s*\}\s*,?', '',block)
        for prop,pattern in keys:
            block = re.sub(rf'(\b{prop}\s*=\s*Input\s*\{{\s*Value\s*=\s*)({pattern})',
                           lambda m:m[1]+'__VALUE__',block)
        source = source[:start]+block+source[end:]
    # A locale may place the existing white bar beside a two-line title.
    # Only this existing mask's numeric layout can vary, not its node type or links.
    mask = re.search(r'(\bBarMask\s*=\s*RectangleMask\s*\{)(.*?)(\n\s*\},)',source,re.S)
    if mask:
        body = mask[2]
        for prop,pattern in (('Center',FIELDS['center'][1]),('Width',NUM),('Height',NUM)):
            body = re.sub(rf'(\b{prop}\s*=\s*Input\s*\{{\s*Value\s*=\s*)({pattern})',
                          lambda m:m[1]+'__VALUE__',body)
        source = source[:mask.start(2)]+body+source[mask.end(2):]
    source = re.sub(rf'(\bName\s*=\s*){STRING}',lambda m:m[1]+'__LABEL__',source)
    return re.sub(r'\s+','',source)


def templates_for(handoff, profile):
    from fine_title_pack import canonical_locale
    code=canonical_locale(handoff.get('language_code') or handoff['language'])
    require(canonical_locale(handoff['language'])==code,'回片语种名称与代码不符，不能混用模板')
    pack=profile.get('locale_pack')
    if pack:
        require(pack.get('locale')==code,'飞标语言包与本次回片语种不符')
        manifest=ASSETS/code/'pack.json'
        require(manifest.is_file() and pack.get('sha256')==sha(manifest),'语言包版本已变化，重新匹配当前采用版')
    originals = native_templates()
    template_refs = profile.get('templates')
    language = handoff['language'].casefold()
    language_code = handoff.get('language_code','').casefold()
    indonesian = (language in {'印尼语','印度尼西亚语','id','id-id','indonesian'}
                  and (not language_code or language_code in {'id','id-id'}))
    if template_refs is None:
        if not indonesian:
            raise LocaleTemplatePending('此语种缺经核准的三种 .setting 飞标，不能套用印尼语角标')
        return originals
    require(isinstance(template_refs,dict) and set(template_refs)==set(KINDS),
            '语种飞标须声明三款模板及各自的哈希')
    selected = {}
    for kind,entry in template_refs.items():
        require(isinstance(entry,dict) and Path(entry.get('path','')).is_absolute()
                and re.fullmatch(r'[0-9a-f]{64}',str(entry.get('sha256',''))),
                f'{kind} 模板缺少绝对路径或校验值')
        path = bound_file(entry)
        require(path.suffix=='.setting' and path.stat().st_size<=200_000 and sha(path)==entry['sha256'],
                f'{kind} 模板格式或哈希不符')
        raw = path.read_text(encoding='utf-8-sig')
        require(template_shape(raw)==template_shape(originals[kind]),
                f'{kind} 非兼容的可编辑飞标结构；不得猜测映射或执行陌生节点')
        if not indonesian and kind in ('target_course','speaker'):
            slots = len(KINDS[kind][2])
            def badge_text(template):
                nodes=kind_blocks(template)
                return [read_inputs(nodes[idx][2])['text'] for idx in sorted(nodes) if idx>slots]
            require(badge_text(raw)!=badge_text(originals[kind]),
                    f'{kind} 仍是内置印尼语角标，需核实该外语模板自己的角标')
        selected[kind] = raw
    return selected


def validate_profile(profile, language, dimensions):
    pack=profile.get('locale_pack')
    if pack and json.loads((ASSETS/pack['locale']/'pack.json').read_text(encoding='utf-8')).get('layout',{}).get('fixed_chinese'):
        from fine_chinese_style import validate_fixed
        validate_fixed(profile)
    from fine_title_pack import same_language
    require(profile['schema']==1 and same_language(profile['language'],language) and single_line(profile['version'])
            and single_line(profile['evidence']) and profile['raster']==list(dimensions),
            '飞标缺少本语种/画幅已核布局版本')
    require(profile.get('text_direction') in ('ltr','rtl'), '飞标须声明文字方向')
    rows = profile['styles']
    require(set(rows)==set(KINDS),'须核定三类飞标各自的字体版式')
    for kind,(_,_,keys,_,_) in KINDS.items():
        require(set(rows[kind])==set(keys),'模板可改字段不得含角标')
        for style in rows[kind].values():
            require(set(style)<=FORMAT and all(single_line(style.get(k)) for k in ('font','style')),
                    '每个翻译可变字段须明确填写已验证字体与字重，禁止修改角标')
            for k in set(style)&{'size','tracking','word_spacing','center_x','center_y','h_justify'}:
                v = style[k]
                require(type(v) in (float,int) and math.isfinite(v) and
                        {'size':0 < v <= 1,'tracking':0.01 <= v <= 10,'word_spacing':0.01 <= v <= 10,
                         'center_x':0 <= v <= 1,'center_y':0 <= v <= 1,'h_justify':0 <= v <= 1}[k],
                        f'飞标 {k} 不在有效版式范围')
    multiline=profile.get('layout',{}).get('two_line_topic_center_y',{})
    require(isinstance(multiline,dict) and set(multiline)<= {'target_course','chinese_course'} and
            all(type(v) in (int,float) and math.isfinite(v) and 0<=v<=1 for v in multiline.values()),
            '两行课程标题位置必须是已核布局内的有效 Y 坐标')
    bars=profile.get('layout',{}).get('two_line_bar',{})
    require(isinstance(bars,dict) and set(bars)<= {'target_course','chinese_course'} and all(
        isinstance(v,dict) and set(v)=={'center_y','height'} and all(type(x) in (int,float) and
        math.isfinite(x) and 0<x<=1 for x in v.values()) for v in bars.values()),'两行标题白条缺已核几何参数')
    return rows


def copy_fit_matches(review, field, before, after):
    """Allow a recorded display-only reduction under the user's block rule.

    The workbook remains intact. Theme selection still needs a content-based
    reason; this string check never certifies semantic correctness by itself.
    """
    records=review.get('copy_fit',{})
    require(isinstance(records,dict),'飞标择要记录格式不符')
    record=records.get(field)
    if not isinstance(record,dict):return False
    require(field in ('topic','venue') and isinstance(before,str) and isinstance(after,str)
            and record.get('before')==before and record.get('after')==after
            and single_line(record.get('reason')) and single_line(record.get('content_evidence')),
            '飞标择要缺少原文、采用文案或课程依据')
    action=record.get('action')
    if field=='venue':
        name=record.get('university_name')
        require(action=='drop-extra-location' and single_line(name) and name in before and name in after
                and after in before and len(after)<len(before),
                '地点精简须保留大学正式名称，只去除附加地名')
    else:
        if action=='select-theme-clause':
            require(after in before and len(after)<len(before),
                    '主题择要须保留原题中体现本课主题的完整部分')
        elif action=='compact-whitespace':
            require(' '.join(before.split())==' '.join(after.split()),'空白整理不能更改主题文字或合并自然词边界')
        else:
            require(False,'不支持的飞标主题择要动作')
    return True


def word_spacing(block):
    value=re.search(r'\bWordSpacing\s*=\s*Input\s*\{\s*Value\s*=\s*('+NUM+')',block)
    return float(value[1]) if value else 1.0


def validate_translation_source(handoff, course, review):
    source = review.get('translation_source')
    if source is None:
        return
    require(isinstance(source,dict) and source.get('status')=='approved-title-row',
            '翻译表飞标条目未确认')
    from fine_title_pack import same_language
    lang = source.get('language')
    require(same_language(lang,handoff['language']),
            '飞标翻译条目的目标语与回片不符')
    title = re.search(r'【([^】]+)】',course['course'])
    metadata = source['course']
    src_title = metadata.get('chinese_title') or ''
    title_ok = bool(title) and (
        src_title == title[1]
        or src_title.endswith('——' + title[1])
        or src_title.endswith('—' + title[1])
    )
    from fine_content_category import canonical as canonical_cat, resolve as resolve_cat
    override_cat = review.get('content_category_override')
    if override_cat:
        require(isinstance(review.get('content_category_override_evidence'), str)
                and review['content_category_override_evidence'].strip(),
                '飞标类别覆盖缺少人工确认依据')
        src_cat = canonical_cat(metadata.get('content'))
        target_cat = canonical_cat(override_cat)
        content_ok = (src_cat == target_cat) or (src_cat is None and target_cat in ('lecture', 'qa', 'course'))
    else:
        route = resolve_cat(handoff, course)
        src_cat = canonical_cat(metadata.get('content'))
        content_ok = (
            metadata.get('content') == handoff['binding'].get('content') == course['content']
            or (route.get('status') == 'ready' and (src_cat == route.get('category') or src_cat is None))
        )
    require(title_ok and content_ok and single_line(metadata.get('session')),
            '飞标翻译条目的课程或内容类型与当前回片不符')
    require(all(re.fullmatch(r'[0-9a-f]{64}',str(source.get(k,'')))
                for k in ('source_sha256','workbook_sha256')), '飞标翻译记录缺少来源与工作簿校验值')
    fields,target = source['fields'],review['text']['target_course']
    heading = fields.get('title')
    require(valid_title_text('topic',heading)
            and (target['venue']==fields.get('venue') or copy_fit_matches(review,'venue',fields.get('venue'),target['venue']))
            and target['date']==fields.get('date') and review['text']['speaker']['target_name']==fields.get('speaker'),
            '本次飞标用词与已批翻译条目不符')
    if target['topic']!=heading:
        subtitle=fields.get('subtitle')
        joined=single_line(subtitle) and single_line(review.get('subtitle_fit_evidence')) and target['topic'] in (heading+'\n'+subtitle,heading+' '+subtitle)
        before=review.get('copy_fit',{}).get('topic',{}).get('before')
        allowed=[heading]
        if single_line(subtitle) and single_line(review.get('subtitle_fit_evidence')):
            allowed.extend((heading+'\n'+subtitle,heading+' '+subtitle))
        fitted=before in allowed and copy_fit_matches(review,'topic',before,target['topic'])
        require(joined or fitted,
                '飞标副标题没有原文匹配和已核版式；主题择要须保留依据')


def editable_compositions(profile, text, originals=None):
    originals = native_templates() if originals is None else originals
    from fine_content_category import visible_roles
    roles = visible_roles(profile)
    require(set(text)==set(roles),'飞标文字与当前类别的左侧角色不符')
    out = {}
    for kind,(_,macro,keys,n,_) in KINDS.items():
        if kind not in roles:
            out[kind] = originals[kind]
            continue
        fields = dict(text[kind])
        if kind=='chinese_course':
            from datetime import date
            value=fields.get('date','')
            matched=re.fullmatch(r'(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})日?',value)
            require(matched,'中文日期须明确为 YYYY/MM/DD，不能从项目名猜日期')
            try:parsed=date(*map(int,matched.groups()))
            except ValueError:raise ValueError('中文日期不是有效日历日期') from None
            fields['date']=parsed.strftime('%Y/%m/%d')
        require(set(fields)==set(keys) and all(valid_title_text(k,v) for k,v in fields.items()),
                f'{kind} 文本缺项或不符行数：主题最多两行，其余字段单行')
        source = originals[kind]
        blocks = kind_blocks(source)
        for idx in range(len(keys),0,-1):
            key = keys[idx-1]
            start,end,block = blocks[idx]
            expected = read_inputs(block)
            style = dict(profile['styles'][kind][key])
            multiline=profile.get('layout',{}).get('two_line_topic_center_y',{})
            if key=='topic' and '\n' in fields[key] and kind in multiline:
                style['center_y']=multiline[kind]
            changes = {k:v for k,v in style.items() if k not in ('center_x','center_y')}
            if {'center_x','center_y'} & set(style):
                changes['center'] = [style.get('center_x',expected['center'][0]),
                                     style.get('center_y',expected['center'][1])]
            combined=profile.get('layout',{}).get('combined_metadata',{}).get(kind)
            changes['text'] = (fields['venue']+combined+fields['date'] if combined and key=='venue'
                               else '' if combined and key=='date' else fields[key])
            wrapped=profile.get('layout',{}).get('field_wraps',{}).get(kind,{}).get(key)
            if wrapped is not None:
                target_lines=profile.get('layout',{}).get('speaker_target_lines',2)
                require(key=='target_name' and kind=='speaker' and isinstance(wrapped,str)
                        and len(wrapped.splitlines())==target_lines and all(single_line(x) for x in wrapped.splitlines())
                        and ' '.join(wrapped.split())==' '.join(fields[key].split()),'讲者换行不得改名、删字或拆组合字')
                changes['text']=wrapped
            for name,v in changes.items():
                prop,pattern=('WordSpacing',NUM) if name=='word_spacing' else FIELDS[name]
                canonical=json.dumps(v,ensure_ascii=False) if name!='center' else '{ '+', '.join(map(str,v))+' }'
                search = re.compile(rf'(\b{prop}\s*=\s*Input\s*\{{\s*Value\s*=\s*)({pattern})')
                block,count = search.subn(lambda m: m[1]+canonical,block)
                if name in ('word_spacing','h_justify') and count==0:
                    block,count=re.subn(r'(\bCharacterSpacing\s*=\s*Input\s*\{[^}]*\}\s*,)',
                        lambda m:m[1]+'\n            '+prop+' = Input { Value = '+canonical+' },',block)
                require(count==1,'模板可编辑字段不唯一')
            source=source[:start]+block+source[end:]
        bar=profile.get('layout',{}).get('two_line_bar',{}).get(kind)
        if bar and '\n' in fields.get('topic',''):
            source=re.sub(r'(BarMask\s*=\s*RectangleMask\s*\{.*?Center\s*=\s*Input\s*\{\s*Value\s*=\s*)\{[^}]+\}',
                          lambda m:m[1]+'{ 0.014, '+str(bar['center_y'])+' }',source,flags=re.S)
            source=re.sub(r'(BarMask\s*=\s*RectangleMask\s*\{.*?Height\s*=\s*Input\s*\{\s*Value\s*=\s*)'+NUM,
                          lambda m:m[1]+str(bar['height']),source,flags=re.S)
        metrics=profile.get('layout',{}).get('metadata_alignment',{}).get(kind)
        if metrics:
            nodes=kind_blocks(source)
            def width(slot):
                metric=metrics[slot]
                style=read_inputs(nodes[{'topic':1,'venue':2,'date':3}[slot]][2])
                require(style['font']==metric['font'] and style['style']==metric['style'] and style['tracking']==1
                        and word_spacing(nodes[{'topic':1,'venue':2,'date':3}[slot]][2])==1,
                        '字体或字距改变，需重新核定文字测量缓存')
                lines=[]
                for line in fields[slot].split('\n'):
                    advances=[]
                    for char in line:
                        advance=metric['advances'].get(str(ord(char)))
                        if advance is None and metric.get('cjk_em') and unicodedata.east_asian_width(char) in ('W','F'):
                            advance=metric['cjk_em']
                        require(type(advance) in (float,int) and math.isfinite(advance) and advance>=0,
                                f'{kind}/{slot} 字符 {char!r} 缺少本字体测量依据')
                        advances.append(advance)
                    lines.append(sum(advances))
                return max(lines)*metric['px_per_em']*style['size']/metric['size']
            raster_width=profile['raster'][0]
            title_left=read_inputs(nodes[1][2])['center'][0]*raster_width
            venue_left=read_inputs(nodes[2][2])['center'][0]*raster_width
            right=max(title_left+width('topic')+metrics['edge_padding_px'],
                      venue_left+width('venue')+metrics['gap_px']+width('date'))
            require(right<=metrics['max_right_px'],'课程文字超出本语种已核安全区；保留译文并核定新布局')
            start,end,block=nodes[3]
            center=read_inputs(block)['center']
            block=re.sub(r'(\bCenter\s*=\s*Input\s*\{\s*Value\s*=\s*)'+FIELDS['center'][1],
                         lambda m:m[1]+'{ '+str(right/raster_width)+', '+str(center[1])+' }',block)
            source=source[:start]+block+source[end:]
        # Wire the original editable macro output to a MediaOut, without flattening the template.
        left_bar=profile.get('layout',{}).get('left_bar',{}).get(kind)
        if left_bar:
            require(set(left_bar)=={'center_x','center_y','height'} and all(type(x) in (int,float) and math.isfinite(x)
                    and 0<x<=1 for x in left_bar.values()),'左中白条参数无效')
            source=re.sub(r'(BarMask\s*=\s*RectangleMask\s*\{.*?Center\s*=\s*Input\s*\{\s*Value\s*=\s*)\{[^}]+\}',
                          lambda m:m[1]+'{ '+str(left_bar['center_x'])+', '+str(left_bar['center_y'])+' }',source,flags=re.S)
            source=re.sub(r'(BarMask\s*=\s*RectangleMask\s*\{.*?Height\s*=\s*Input\s*\{\s*Value\s*=\s*)'+NUM,
                          lambda m:m[1]+str(left_bar['height']),source,flags=re.S)
        marker = r'(?m)^  \},\s*\n  ActiveTool'
        media_out = ('    MediaOut1 = MediaOut { Inputs = { Input = Input { '
                     f'SourceOp = "{macro}", Source = "MainOutput1" '
                     '} } },\n  },\n  ActiveTool')
        source,count = re.subn(marker,lambda m:media_out,source)
        require(count==1,'原飞标宏的合成出口无法稳定连接')
        verify_composition(kind,source,source,originals[kind])
        out[kind] = source
    return out


def verify_composition(kind, actual, expected, original, *, resolve_export=False):
    _,macro,keys,n,_ = KINDS[kind]
    want, got, base = map(kind_blocks,(expected,actual,original))
    require(set(want)==set(got)==set(base)==set(range(1,n+1)),'飞标 Text+ 工具列表不符')
    # Read back the macro and its actual MediaOut route. Badge inputs must match the original defaults.
    outlet_type='(?:MediaOut|Saver)' if resolve_export else 'MediaOut'
    route=rf'(?:SourceOp\s*=\s*"{macro}"\s*,\s*Source\s*=\s*"MainOutput1")'
    if resolve_export:
        route+=rf'|(?:SourceOp\s*=\s*"Merge{n}"\s*,\s*Source\s*=\s*"Output")'
    outlet=re.search(rf'\bMediaOut\d*\s*=\s*{outlet_type}\b(.*?)(?=\b(?:Frames|Prefs|ActiveTool)\s*=|\Z)',actual,re.S)
    require(outlet and re.search(route,outlet[1]),
            '飞标未回读到模板连接 MediaOut')
    def bar_values(raw):
        mask=re.search(r'\bBarMask\s*=\s*RectangleMask\s*\{(.*?)(?:\n\s*\},)',raw,re.S)
        require(mask,'飞标缺同课白条布局节点')
        result={}
        for prop,pattern in (('Center',FIELDS['center'][1]),('Width',NUM),('Height',NUM)):
            hit=re.search(r'\b'+prop+r'\s*=\s*Input\s*\{\s*Value\s*=\s*('+pattern+r')',mask[1])
            require(hit,'飞标白条缺可回读几何参数：'+prop)
            result[prop]=[float(v) for v in re.findall(NUM,hit[1])]
        return result
    got_bar,want_bar=bar_values(actual),bar_values(expected)
    require(all(len(got_bar[key])==len(values) and all(math.isclose(a,b,abs_tol=1e-7)
                for a,b in zip(got_bar[key],values)) for key,values in want_bar.items()),
            '飞标实际白条位置/宽高与同课fit几何不符')
    for idx in range(1,n+1):
        observed = read_inputs(got[idx][2],resolve_export=resolve_export)
        desired = read_inputs((want if idx <= len(keys) else base)[idx][2])
        for attr,a in observed.items():
            b = desired[attr]
            if isinstance(a,list):
                equal=all(math.isclose(x,y,abs_tol=1e-7) for x,y in zip(a,b,strict=True))
            elif isinstance(a,float):
                equal=math.isclose(a,b,abs_tol=1e-7)
            else:
                equal=a==b
            require(equal,f'{kind} Text{idx}/{attr} 回读不符')
        from fine_title_effects import verify as verify_effects
        verify_effects(got[idx][2],(want if idx<=len(keys) else base)[idx][2])
        def leading(block):
            m=re.search(r'\bLineSpacing\s*=\s*Input\s*\{\s*Value\s*=\s*('+NUM+')',block)
            return float(m[1]) if m else 1.0
        require(math.isclose(leading(got[idx][2]),leading((want if idx<=len(keys) else base)[idx][2]),abs_tol=1e-7),'飞标行距回读不符')
        require(math.isclose(word_spacing(got[idx][2]),word_spacing((want if idx<=len(keys) else base)[idx][2]),abs_tol=1e-7),
                f'{kind} Text{idx}/word_spacing 回读不符')


def verify_live_output(comp,kind, *, connect=False):
    """Resolve exports MediaOut as Saver and may unfold a macro output to its final Merge."""
    _,name,_,count,_=KINDS[kind]
    macro,out=comp.FindTool(name),comp.FindTool('MediaOut1')
    require(macro and out and out.GetAttrs().get('TOOLS_RegID')=='MediaOut',
            '实时 Fusion 缺少可编辑宏或真正的 MediaOut')
    inlet,source=out.FindMainInput(1),macro.FindMainOutput(1)
    require(inlet and source,'飞标主输入或宏主输出不存在')
    connected=inlet.GetConnectedOutput()
    if not connected and connect:
        require(inlet.ConnectTo(source),'无法连接飞标到 MediaOut')
        connected=inlet.GetConnectedOutput()
    require(connected,'实时 MediaOut 未连接；导入成功不代表有画面')
    tool=connected.GetTool().GetAttrs()
    output_id=connected.GetAttrs().get('OUTS_ID')
    require((tool.get('TOOLS_Name')==name and output_id==source.GetAttrs().get('OUTS_ID')) or
            (tool.get('TOOLS_Name')==f'Merge{count}' and tool.get('TOOLS_RegID')=='Merge' and output_id=='Output'),
            '实时 MediaOut 连接来源不是该飞标的最终输出')


def trim_carrier(item,start,end):
    require(round(item.GetStart())==start,'飞标载体起点不符')
    if clip_range(item)!=[start,end]:
        setter=getattr(item,'SetRightOffset',None)
        require(callable(setter),'该 Resolve 不能精确调整透明载体长度')
        # Offset is an amount trimmed from the source's right edge, not a duration.
        offset=item.GetRightOffset()+item.GetEnd()-end
        require(setter(offset,False,False),'透明载体长度调整失败')
    require(clip_range(item)==[start,end],'透明载体未对齐计划终点')


def timeline_rate(value):
    nominal = {'23.976':Fraction(24000,1001),'29.97':Fraction(30000,1001),
               '47.952':Fraction(48000,1001),'59.94':Fraction(60000,1001),
               '119.88':Fraction(120000,1001)}
    return nominal.get(str(value),Fraction(value))


def schedule(start, stop, rate, category='lecture'):
    from fine_content_category import seconds
    cadence = seconds(category)
    rate = timeline_rate(rate)
    require(type(start) is int and type(stop) is int and 0 <= start < stop and rate>=Fraction(1,60),
            '飞标帧范围无效')
    output, current, elapsed = [],start,0
    while current<stop:
        for kind, duration in cadence:
            if current==stop:
                break
            elapsed += duration
            target = elapsed*rate
            nearest = (target.numerator*2+target.denominator)//(target.denominator*2)
            edge = min(stop,start+nearest)
            require(edge>current,'飞标的时间区间不足一帧')
            output.append({'kind':kind,'frames':[current,edge]})
            current=edge
    return output


def read_active_captions(timeline):
    tracks=[(n,timeline.GetIsTrackEnabled('subtitle',n))
            for n in range(1,timeline.GetTrackCount('subtitle')+1)]
    require(all(type(enabled) is bool for _,enabled in tracks),'无法读取字幕轨启用状态')
    active=[n for n,enabled in tracks if enabled]
    require(len(active)==1,'铺飞标前须有唯一启用的最终字幕轨')
    bounds=[]
    for n,item in all_items(timeline,'subtitle'):
        if n!=active[0]:
            continue
        enabled=item.GetClipEnabled()
        require(type(enabled) is bool,'无法读取最终字幕条目的启用状态')
        if enabled:
            bounds.append(clip_range(item))
    require(bounds,'最终字幕轨无可用条目')
    return {'track':active[0],'frames':sorted(bounds)}


def caption_aligned_schedule(start, stop, rate, ranges, category='lecture'):
    rate=timeline_rate(rate)
    nominal=schedule(start,stop,rate,category)
    inside=[(a,b) for a,b in ranges if a<stop and start<b]
    require(inside and all(type(a) is int and type(b) is int and a<b for a,b in ranges)
            and all(b<=c for (_,b),(c,_) in zip(inside,inside[1:])),
            '最终字幕帧区间缺失、顺序错误或重叠，不能定飞标切点')
    edges=sorted({f for bounds in inside for f in bounds if start<f<stop})
    window=int(3*rate)
    output, notes, current=[],[],start
    for index,row in enumerate(nominal):
        ideal=row['frames'][1]
        actual=ideal
        if ideal!=stop:
            next_nominal=nominal[index+1]['frames'][1]
            nearby=[f for f in edges if current<f<next_nominal and abs(f-ideal)<=window]
            if nearby:
                actual=min(nearby,key=lambda f:(abs(f-ideal),f>ideal,f))
            notes.append({'nominal_frame':ideal,'actual_frame':actual,
                          'reason':('subtitle-boundary' if nearby else 'no-boundary-within-3s')})
        output.append({'kind':row['kind'],'frames':[current,actual]})
        current=actual
    return output,notes


def make_plan(handoff, process, snapshot, profile, review, originals=None, *, require_native_fit=True):
    require(process['handoff_id']==handoff['handoff_id'] and
            snapshot['fingerprint']==fingerprint(snapshot) and
            snapshot['project_id']==process['project_id']==handoff['binding']['project_id'] and
            snapshot['timeline_id']==process['timeline_id'] and '过程' in snapshot['name'],
            '飞标只能用于本课已回读的原过程轴')
    require(review['handoff_id']==handoff['handoff_id']
            and review['timeline_fingerprint']==snapshot['fingerprint']
            and single_line(review['text_evidence']), '飞标文字或本次时间线未经核定')
    require(not any(row['track']==4 for row in snapshot['tracks']['video']),
            'V4 已有片段：保留原状态，不接管、移除或覆盖')
    r = snapshot['settings']
    dimensions = [int(float(r['timelineResolutionWidth'])),int(float(r['timelineResolutionHeight']))]
    rate = timeline_rate(r['timelineFrameRate'])
    validate_profile(profile,handoff['language'],dimensions)
    require(all(1<=v<=8192 for v in dimensions),'时间线画幅超出载体边界')
    start, main_end = review['main_frames']
    require(type(start) is int and type(main_end) is int and snapshot['start']==start
            and start<main_end<=snapshot['end'], '需核定正片范围，不含 V3 备用素材')
    ending = review['ending']
    require(ending['status'] in ('applause','no-applause') and single_line(ending['evidence']),
            '未核定片尾掌声或无掌声')
    stop = ending.get('frame',main_end)
    require(type(stop) is int and start<stop<=main_end
            and (('frame' in ending) if ending['status']=='applause' else stop==main_end),'飞标结束边界不符')
    captions=snapshot.get('active_captions')
    require(captions and review.get('caption_timing_verified') is True,
            '先做完空段处理与最终字幕时序核对，再重新采集唯一启用的最终字幕轨')
    from fine_content_category import profile_category, signature
    category=profile_category(profile)
    clips,cut_notes=caption_aligned_schedule(start,stop,rate,captions['frames'],category)
    originals = templates_for(handoff,profile) if originals is None else originals
    from fine_title_layout import validate_fit
    if require_native_fit:
        validate_fit(profile,review['text'])
    comps = editable_compositions(profile,review['text'],originals)
    rtl_unverified = profile['text_direction']=='rtl' and not (
        profile.get('rtl_verified') is True and single_line(profile.get('rtl_layout_evidence')))
    return {'policy':ROLE_SCHEMA,'binding':{'handoff_id':handoff['handoff_id'],
            'project_id':snapshot['project_id'],'timeline_id':snapshot['timeline_id'],
            'baseline_fingerprint':snapshot['fingerprint'],'language':handoff['language']},
            'dimensions':dimensions,'profile_version':profile['version'],'track':4,
            'profile_check':'needs-rtl-verification' if rtl_unverified else 'profile-reviewed',
            'clips':clips,'cut_notes':cut_notes,'content_category':category,'content_policy_sha256':signature(),
            'template_content_sha256':{k:hashlib.sha256(s.encode()).hexdigest() for k,s in originals.items()},
            'comp_hashes':{k:hashlib.sha256(s.encode()).hexdigest() for k,s in comps.items()}},comps


def transparent_png(width, height):
    def chunk(name,data):
        return struct.pack('>I',len(data))+name+data+struct.pack('>I',zlib.crc32(name+data))
    p=zlib.compressobj(6)
    row=bytes(1+width*4)
    data=b''.join(p.compress(row) for _ in range(height))+p.flush()
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',width,height,8,6,0,0,0))+chunk(b'IDAT',data)+chunk(b'IEND',b'')


def protected_snapshot(snapshot):
    """Exclude only V4 entries and their otherwise unreferenced carrier source."""
    kept_video = [r for r in snapshot['tracks']['video'] if r['track']!=4]
    tracks = {**snapshot['tracks'],'video':kept_video}
    kept_paths = {r['path'] for rows in tracks.values() for r in rows if r.get('path')}
    meta = {**snapshot['track_meta'],'video':[r for r in snapshot['track_meta']['video'] if r['index']!=4]}
    return fingerprint({**snapshot,'tracks':tracks,'track_meta':meta,
                         'sources':{k:v for k,v in snapshot['sources'].items() if k in kept_paths}})


def work_folder(handoff_path):
    from fine_edit import read_handoff
    handoff,course = read_handoff(handoff_path)
    root = course_temporary_path(course,course['content'],'fine-edit',handoff['language'])
    require(Path(handoff_path).resolve() == root/'handoff.json','飞标交接不在本课正式精剪目录')
    path = root/'flying-titles'
    require_no_symlinks(path)
    return handoff,course,root,path


def current_target(process):
    api = sdk()
    manager = api.GetProjectManager()
    require(manager,'Resolve 工程管理器不可用')
    project = manager.GetCurrentProject()
    require(project and project.GetUniqueId()==process['project_id'],
            '当前未打开本课 Resolve 工程；不自动切换')
    timeline = project.GetCurrentTimeline()
    require(timeline and timeline.GetUniqueId()==process['timeline_id'] and '过程' in timeline.GetName(),
            '当前时间线不是本课已登记的精剪过程轴；不自动切换')
    return api,manager,project,timeline


def capture_timeline(project,timeline):
    actual = collect(project,timeline)
    actual['active_captions']=read_active_captions(timeline)
    actual['fingerprint']=fingerprint(actual)
    return actual


def verify_timeline(project,timeline,baseline):
    actual = capture_timeline(project,timeline)
    require(protected_snapshot(actual)==protected_snapshot(baseline),
            'V4 外的媒体、轨道、时长、标记或字幕发生变化，停止写入')
    return standard_revision(actual)


def standard_revision(snapshot):
    standard={k:v for k,v in snapshot.items() if k!='active_captions'}
    standard['fingerprint']=fingerprint(standard)
    return standard


def clip_range(item):
    return [round(item.GetStart()),round(item.GetEnd())]


def item_path(item):
    media = item.GetMediaPoolItem()
    path = media.GetClipProperty('File Path') if media else None
    return Path(path).resolve() if path else None


def verify_item(item, expected, carrier, composition, original, scratch):
    require(clip_range(item)==expected['frames'] and item_path(item)==carrier,
            '飞标位置、时长或透明载体回读不符')
    require(item.GetFusionCompCount()==1,'飞标元素没有且仅有一个可编辑 Fusion 合成')
    verify_live_output(item.GetFusionCompByIndex(1),expected['kind'])
    path = scratch/f'readback-{expected["frames"][0]}.comp'
    path.unlink(missing_ok=True)
    require(item.ExportFusionComp(str(path),1) and path.is_file() and path.stat().st_size,
            'Fusion 合成回读失败')
    verify_composition(expected['kind'],path.read_text(encoding='utf-8-sig'),composition,original,resolve_export=True)


def create_plan(handoff_path,snapshot_path,profile_path,review_path,output=None):
    handoff,course,root,folder = work_folder(handoff_path)
    process = load(root/'process.json')
    baseline,profile,review = (load(p) for p in (snapshot_path,profile_path,review_path))
    validate_translation_source(handoff,course,review)
    try:
        plan,_ = make_plan(handoff,process,baseline,profile,review)
    except LocaleTemplatePending as exc:
        return {'status':'needs-locale-template','reason':str(exc)}
    plan['inputs'] = {k:record(p) for k,p in {'snapshot':snapshot_path,'profile':profile_path,'review':review_path}.items()}
    folder.mkdir(exist_ok=True)
    target = Path(output).resolve() if output else folder/f'plan-{digest(plan)[:16]}.json'
    require(target.parent==folder and target.name.startswith('plan-') and target.suffix=='.json',
            '计划输出限本课飞标目录、plan-*.json')
    from delivery_plan import adopt
    adopt(target,plan)
    return {'status':'planned','plan':str(target),'plan_sha256':sha(target),'clips':plan['clips'],
            'profile_check':plan['profile_check'],'cut_notes':plan['cut_notes']}


def approved(approval_path,plan_path,plan):
    approval = load(approval_path)
    require(approval.get('purpose')=='fine-flying-titles' and approval.get('approved') is True
            and approval.get('binding')==plan['binding'] and approval.get('plan_sha256')==sha(plan_path)
            and single_line(approval.get('evidence')), '缺少与本计划哈希、工程和过程轴绑定的明确批准')


def apply_plan(handoff_path,plan_path,approval_path):
    handoff,course,root,folder = work_folder(handoff_path)
    plan_path = Path(plan_path).resolve()
    require(plan_path.parent==folder and plan_path.name.startswith('plan-'),'请使用本课正式飞标计划')
    lock = folder/'.lock'
    process = load(root/'process.json')
    with run_lock(lock,wait=True), sdk_lock(wait=True):
        plan = load(plan_path)
        approved(approval_path,plan_path,plan)
        baseline,profile,review = (load(bound_file(plan['inputs'][key])) for key in ('snapshot','profile','review'))
        validate_translation_source(handoff,course,review)
        originals=templates_for(handoff,profile)
        reconstructed,comps = make_plan(handoff,process,baseline,profile,review,originals)
        require(reconstructed=={k:v for k,v in plan.items() if k!='inputs'},'飞标计划与依赖版本不符')
        require(plan['profile_check']=='profile-reviewed','RTL 飞标缺少实际版式验证；仅允许计划，不执行')
        key=sha(plan_path)
        journal_path=folder/f'journal-{key[:16]}.json'
        journal=load(journal_path) if journal_path.is_file() else {
            'plan_sha256':key,'status':'ready','items':{},'pending':None,'backup':None}
        require(journal['plan_sha256']==key,'飞标续跑记录与当前计划不符')
        api,manager,project,timeline=current_target(process)
        if profile.get('locale_pack'):
            from fine_title_pack import check_fonts
            font_check=check_fonts(profile,api)
            require(not font_check['missing'], 'Resolve 缺少语言包所需字体：'+json.dumps(font_check['missing'],ensure_ascii=False))
        require_writable(project)
        actual=verify_timeline(project,timeline,baseline)
        width,height=plan['dimensions']
        used_kinds=set(row['kind'] for row in plan['clips'])
        carrier=(folder/f'透明飞标载体-{width}x{height}.png').resolve()
        data=transparent_png(width,height)
        require(not carrier.exists() or carrier.read_bytes()==data,'透明载体路径被非本流程素材占用')
        require(timeline.GetTrackCount('video')>=3,'过程时间线缺少基本 V1–V3 轨道')
        if timeline.GetTrackCount('video')>=4:
            require(timeline.GetIsTrackEnabled('video',4) is True,'V4 未启用，不改变手动轨道状态')
        clips = {str(row['frames'][0]):row for row in plan['clips']}

        def by_id():
            rows=[item for t,item in all_items(timeline,'video') if t==4]
            registry={item.GetUniqueId():item for item in rows}
            require(len(rows)==len(registry) and all(registry),'V4 素材身份冲突')
            return registry

        def read_owned(scratch):
            present=by_id()
            require(journal['pending'] is None,'存在上次未确认的写入，请只读核对登记刀口后定点恢复')
            require(set(journal['items'])<=set(clips) and set(present)==set(journal['items'].values()),
                    'V4 有未经登记的片段或登记片段丢失，不覆盖、不删除')
            for pos,uid in journal['items'].items():
                row=clips[pos]; kind=row['kind']
                verify_item(present[uid],row,carrier,comps[kind],originals[kind],scratch)
            return present

        with TemporaryDirectory(prefix='.check-',dir=folder) as tmp:
            scratch=Path(tmp)
            read_owned(scratch)
            if journal['status']=='saved':
                require(set(journal['items'])==set(clips) and journal['fingerprint']==actual['fingerprint'],
                        '已交付飞标随后发生变化，不重复写入')
                return {'status':'already-applied','verified_clip_count':len(clips),'journal':str(journal_path)}
            if not journal['items']:
                require(actual['fingerprint']==standard_revision(baseline)['fingerprint'] or journal.get('added_empty_track'),
                        '实际原过程轴与已批准的飞标底稿不一致')
            require(set(journal['items']) != set(clips) or journal['backup'], '完整写入缺少备份绑定')
            if journal['backup']:
                bound_file(journal['backup'])
            else:
                backup=folder/f'V4前-{key[:16]}.drt'
                require(not backup.exists(),'同名工程备份无回执，先核对文件，不覆盖')
                require(timeline.Export(str(backup),api.EXPORT_DRT) and backup.is_file() and backup.stat().st_size,
                        '无法导出写入前 DRT 备份')
                journal['backup']=record(backup)
                write(journal_path,journal)

            if not carrier.exists():
                from delivery_plan import adopt
                adopt(carrier,data)
            comp_paths={}
            for kind in used_kinds:
                path=folder/f'{kind}-{key[:16]}.comp'
                from delivery_plan import adopt
                adopt(path,comps[kind].encode())
                comp_paths[kind]=path
            old_track_count=timeline.GetTrackCount('video')
            pool=project.GetMediaPool()
            prior_folder=pool.GetCurrentFolder()
            created={}
            try:
                if old_track_count==3:
                    require(callable(getattr(timeline,'DeleteTrack',None)),'不能确认可回撤新增 V4 的官方接口')
                    require(timeline.AddTrack('video') and timeline.GetTrackCount('video')==4
                            and timeline.GetIsTrackEnabled('video',4) is True,'无法建立带回读的 V4')
                    journal['added_empty_track']=True
                    write(journal_path,journal)
                if set(journal['items'])!=set(clips):
                    dest=box(pool,box(pool,box(pool,pool.GetRootFolder(),course['course']),'口型翻译'),
                             handoff['language'])
                    media=internal_media(pool,dest,carrier)
                    for pos,row in clips.items():
                        if pos in journal['items']:
                            continue
                        a,b=row['frames']
                        require_writable(project)
                        current_target(process)
                        journal['pending']=pos
                        journal['status']='writing'
                        write(journal_path,journal)
                        inserted=pool.AppendToTimeline([{'mediaPoolItem':media,'mediaType':1,'trackIndex':4,
                                                         'startFrame':0,'endFrame':b-a,'recordFrame':a}])
                        require(inserted and len(inserted)==1,'新增飞标片段结果不明确；不重试')
                        item=inserted[0]
                        uid=item.GetUniqueId()
                        require(uid and uid not in journal['items'].values(),'新增飞标身份不唯一')
                        created[pos]=item
                        require(item.GetStart()==a and item_path(item)==carrier,'新增飞标位置或载体不符')
                        trim_carrier(item,a,b)
                        require(item.ImportFusionComp(str(comp_paths[row['kind']])), '导入可编辑 Fusion 合成失败')
                        verify_live_output(item.GetFusionCompByIndex(1),row['kind'],connect=True)
                        verify_item(item,row,carrier,comps[row['kind']],originals[row['kind']],scratch)
                        journal['items'][pos]=uid
                        journal['pending']=None
                        write(journal_path,journal)
                read_owned(scratch)
                verify_timeline(project,timeline,baseline)
                save_current(manager,project)
                verify_timeline(project,timeline,baseline)
                read_owned(scratch)
                journal.update(status='saved',fingerprint=collect(project,timeline)['fingerprint'],
                               visual_check='pending-render-preview')
                write(journal_path,journal)
            except Exception:
                # Only this invocation's precisely identified V4 entries may be removed.
                try:
                    current_target(process)
                    require_writable(project)
                    actual_ids=by_id()
                    if created:
                        require(all(item.GetUniqueId() in actual_ids and item_path(item)==carrier
                                    for item in created.values()),'不能确认本次待回撤素材身份')
                        require(timeline.DeleteClips(list(created.values()),False),'回撤本次飞标失败')
                        for pos in created:
                            journal['items'].pop(pos,None)
                    if journal.get('pending') in created and set(by_id())==set(journal['items'].values()):
                        journal['pending']=None
                    require(journal['pending'] is None,'存在未确认的 SDK 写入，禁止猜测可能新增的片段')
                    if old_track_count==3 and timeline.GetTrackCount('video')==4 and not by_id():
                        require(timeline.DeleteTrack('video',4) and timeline.GetTrackCount('video')==3,
                                '不能回撤本次新增空轨')
                        journal.pop('added_empty_track',None)
                    verify_timeline(project,timeline,baseline)
                    if created or old_track_count==3:
                        save_current(manager,project)
                    journal['status']='rolled-back-invocation'
                except Exception:
                    journal['status']='needs-readonly-recovery'
                write(journal_path,journal)
                raise
            finally:
                if prior_folder is not None:
                    try:
                        current_target(process)
                        pool.SetCurrentFolder(prior_folder)
                    except Exception:
                        pass  # Do not obscure failures or touch another active project.
    return {'status':'saved-sdk-readback','verified_clip_count':len(clips),
            'visual_check':'pending-render-preview','journal':str(journal_path)}


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('capture','plan','apply','verify-width'))
    parser.add_argument('--handoff',type=Path,required=True)
    for field in ('snapshot','profile','review','output','plan','approval'):
        parser.add_argument('--'+field,type=Path)
    parser.add_argument('--locale',help='Load a portable language pack, e.g. mn; alternative to --profile')
    a=parser.parse_args()
    if a.action=='capture':
        handoff,_,root,folder=work_folder(a.handoff)
        process=load(root/'process.json')
        require(process['handoff_id']==handoff['handoff_id'],'过程轴不属于本交接')
        with sdk_lock(wait=True):
            _,_,project,timeline=current_target(process)
            snapshot=capture_timeline(project,timeline)
        folder.mkdir(exist_ok=True)
        path=folder/f'baseline-{snapshot["fingerprint"][:16]}.json'
        if not path.exists():
            write(path,snapshot)
        result={'status':'readonly-capture','snapshot':str(path)}
    elif a.action=='plan':
        require(not (a.profile and a.locale),'--profile 与 --locale 只能选择一个')
        require(a.snapshot and a.review,'plan 需要 --snapshot --review')
        from fine_title_pack import canonical_locale
        handoff,_,_,_=work_folder(a.handoff)
        expected_locale=canonical_locale(handoff.get('language_code') or handoff['language'])
        if a.locale:require(canonical_locale(a.locale)==expected_locale,'指定模板与当前回片语种不符')
        if not a.profile:a.locale=expected_locale
        if a.profile and (ASSETS/expected_locale/'pack.json').is_file():
            selected=load(a.profile).get('locale_pack',{})
            require(selected.get('locale')==expected_locale and selected.get('sha256')==sha(ASSETS/expected_locale/'pack.json'),
                    '显式 profile 也须绑定当前对应语言包；蒙语和缅甸语使用已采用 v5')
        if a.locale:
            from fine_title_pack import materialize_profile
            _,_,_,folder=work_folder(a.handoff)
            folder.mkdir(exist_ok=True)
            a.profile=materialize_profile(a.locale,folder)
        result=create_plan(a.handoff,a.snapshot,a.profile,a.review,a.output)
    elif a.action=='verify-width':
        from fine_title_width import evaluate_width
        from delivery_plan import adopt
        require(a.plan and a.review,'verify-width 需要 --plan 和实图 --review')
        handoff,_,_,folder=work_folder(a.handoff)
        plan=a.plan.resolve()
        require(plan.parent==folder and plan.name.startswith('plan-'),'须使用本课正式飞标计划')
        journal=folder/f'journal-{sha(plan)[:16]}.json'
        try:
            result=evaluate_width(plan,journal,a.review,expected={'handoff_id':handoff['handoff_id'],'project_id':handoff['binding']['project_id'],
                                                                     'language':handoff['language']})
        except (OSError,ValueError,KeyError,TypeError) as exc:
            result={'status':'blocked','reasons':[f'主标题实图宽度未能核实：{exc}']}
        if result['status']=='blocked':
            result['must_notify_user']=True
        if result['status']=='passed':
            output=folder/f'width-{sha(plan)[:16]}-{sha(a.review)[:16]}.json'
            adopt(output,result)
            result={**result,'receipt':str(output)}
    else:
        require(a.plan and a.approval,'apply 需要 --plan --approval')
        result=apply_plan(a.handoff,a.plan,a.approval)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    main()
