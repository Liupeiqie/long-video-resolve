"""Fill a simple user-provided HeyGen XLSX template; no upload or default speaker."""
import argparse
from decimal import Decimal
import io
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile
from subtitles import parse, partition, sha, require, publish, json_bytes, stamp
from xlsx_io import read_xlsx, worksheet_path

NS='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
def q(name): return '{'+NS+'}'+name


def build(source, template, plan):
    require(plan.get('source_sha256')==sha(source),'字幕版本已变化')
    require(plan.get('template_sha256')==sha(template),'模板版本已变化')
    require(plan.get('time_format') in ['seconds','hh:mm:ss.mmm'],'须明确模板时间格式')
    columns=plan.get('columns',{})
    require(set(columns)-{'track','voice'}=={'speaker','start','end','original','translated','notes'},'须明确模板角色列')
    require(len(set(columns.values()))==len(columns) and all(re.fullmatch('[A-Z]+',c) for c in columns.values()),'列映射重复或无效')
    doc=parse(source)
    with zipfile.ZipFile(io.BytesIO(template)) as z:
        names=z.namelist()
        require(len(names)==len(set(names)),'模板有重复文件')
        require(not any(n.startswith(('xl/tables/','xl/externalLinks/')) or n.endswith('vbaProject.bin') for n in names),'不支持表对象、外链或宏模板，请使用平台简单模板')
        require(plan.get('sheet'), '缺少明确目标工作表')
        path, _, _ = worksheet_path(z,plan['sheet'])
        xml=ET.fromstring(z.read(path))
        require(xml.find(q('mergeCells')) is None,'不支持合并单元格模板')
        require(xml.find('.//'+q('f')) is None,'不支持公式模板')
        shared=[]
        if 'xl/sharedStrings.xml' in names:
            shared=[''.join(t.text or '' for t in item.iter(q('t'))) for item in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        def value(cell):
            if cell is None:return ''
            if cell.get('t')=='s':return shared[int(cell.findtext(q('v')))]
            return ''.join(t.text or '' for t in cell.iter(q('t'))) if cell.get('t')=='inlineStr' else cell.findtext(q('v'),'')
        rows=xml.find(q('sheetData'))
        require(rows is not None,'模板没有sheetData')
        header=rows.find(q('row')+"[@r='1']")
        sample=rows.find(q('row')+"[@r='2']")
        require(header is not None and sample is not None,'模板须有第1行表头及第2行Speaker样例')
        headers={re.sub(r'\d+$','',c.get('r')):value(c) for c in header}
        require(plan.get('expected_headers')=={role:headers.get(col) for role,col in columns.items()} and all(headers.get(c) for c in columns.values()),'表头映射不匹配')
        known=set(columns.values())
        require(all(re.sub(r'\d+$','',c.get('r')) in known or not value(c) for row in rows for c in row),'模板存在未映射的非空列')
        data_rows = {}
        for row in rows:
            if row is header or not any(value(cell) for cell in row):
                continue
            row_number = int(row.get('r'))
            require(row_number not in data_rows, '模板行号重复')
            data_rows[row_number] = {re.sub(r'\d+$', '', c.get('r')): c for c in row}
        if plan.get('draft_roles') is True and 2 not in data_rows:
            data_rows[2]={}
        require(2 in data_rows, '模板Speaker样例为空')
        multiple_rows = len(data_rows) > 1
        if multiple_rows:
            require(set(data_rows) == set(range(2, len(doc.cues) + 2)), '校对模板组数与字幕不同')
        def time(ms):
            return f'{ms//1000}.{ms%1000:03d}' if plan['time_format']=='seconds' else stamp(ms).replace(',','.')
        def matches_time(raw, ms):
            if plan['time_format'] == 'seconds':
                try:
                    return Decimal(raw) == Decimal(ms) / 1000
                except ArithmeticError:
                    return False
            return raw == time(ms)
        for row in list(rows):
            if row is not header:rows.remove(row)
        checks=[]
        for number,cue in enumerate(doc.cues,2):
            sample_cells = data_rows[number if multiple_rows else 2]
            speaker = value(sample_cells.get(columns['speaker']))
            require(speaker.strip() or plan.get('draft_roles') is True, f'模板第 {number} 行 Speaker 为空')
            if multiple_rows:
                require(
                    matches_time(value(sample_cells.get(columns['start'])), cue.start)
                    and matches_time(value(sample_cells.get(columns['end'])), cue.end),
                    f'模板第 {number} 行时码与双语字幕不符',
                )
            target_lines,original=partition(cue,plan.get('layout'))
            require(original,'HeyGen表格须提供明确双语字幕')
            values={'speaker':speaker,'start':time(cue.start),'end':time(cue.end),'original':'\n'.join(original),'translated':'\n'.join(target_lines),'notes':''}
            for role in ('track','voice'):
                if role in columns:
                    values[role] = value(sample_cells.get(columns[role]))
            row=ET.SubElement(rows,q('row'),{'r':str(number)})
            for role,col in columns.items():
                base=sample_cells.get(col)
                cell=ET.SubElement(row,q('c'),{'r':f'{col}{number}','t':'inlineStr',**({'s':base.get('s')} if base is not None and base.get('s') else {})})
                node=ET.SubElement(ET.SubElement(cell,q('is')),q('t'),{'{http://www.w3.org/XML/1998/namespace}space':'preserve'})
                node.text=values[role]
                checks.append((f'{col}{number}',values[role]))
        for tag in ['dimension','autoFilter','dataValidations','conditionalFormatting']:
            for child in list(xml.findall(q(tag))):xml.remove(child)
        output=io.BytesIO()
        with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as out:
            for name in names:out.writestr(name,ET.tostring(xml,encoding='utf-8',xml_declaration=True) if name==path else z.read(name))
    result=output.getvalue()
    with zipfile.ZipFile(io.BytesIO(result)) as z:
        checked=ET.fromstring(z.read(path))
        cells={c.get('r'):''.join(t.text or '' for t in c.iter(q('t'))) for c in checked.iter(q('c')) if c.get('t')=='inlineStr'}
        require(all(cells.get(address)==v for address,v in checks),'表格回读失败')
    return result,{'source_sha256':sha(source),'template_sha256':sha(template),'output_sha256':sha(result),'rows':len(doc.cues),'heygen_import_verified':False}


def matched_rows(raw, spec, ordinal, *, enforce_rate=False):
    from delivery_plan import bound_file
    from course_plan import load
    from proofread_revision import time_ms

    require(spec['xlsx_sha256']==sha(raw), '工作簿版本变化')
    manifest = load(bound_file(spec['segments']))
    segment, = [r for r in manifest['segments'] if r['ordinal']==ordinal]
    doc = parse(bound_file(segment['srt']).read_bytes())
    if enforce_rate:
        from merge_policy import language_policy,verify_rate_floor
        code=manifest.get('language_code')
        require(code and manifest.get('frame_rate'),'缺少语种及实际帧率，须重新核准本语种合并回执')
        policy=language_policy(code,manifest.get('speech_policy'))
        verify_rate_floor(doc.cues,policy,segment['target_line_counts'],manifest['frame_rate'],manifest['language'])
    book = read_xlsx(io.BytesIO(raw),spec['sheet'])
    require(not book['formulas'] and not book['merged_ranges'], '不能写公式或合并单元格')
    cols = spec['columns']
    require({'speaker','start','end','original','translated'} <= set(cols)
            and not set(cols)-{'speaker','track','voice','start','end','original','translated','notes'}
            and len(set(cols.values()))==len(cols)
            and all(re.fullmatch('[A-Z]+',c) for c in cols.values())
            and {k:book['cells'].get(c+'1') for k,c in cols.items()}==spec['expected_headers'], '表头与实际模板不一致')
    cues = {}
    for cue in doc.cues:
        if manifest.get('language')=='中文' and manifest.get('timing')=='reviewed-source-inherit':
            target, original = (), cue.lines
        else:
            target, original = partition(cue,{'mode':'bilingual','target_line_counts':segment['target_line_counts']})
        key = (cue.start,cue.end,'\n'.join(original),'\n'.join(target))
        require(key not in cues,'采用字幕出现无法唯一识别的组')
        cues[key] = segment['source_ids_by_cue'][cue.id]
    order = list(cues)
    rows = {}
    numbers = {int(re.search(r'\d+$',a)[0]) for a,v in book['cells'].items() if v and a not in {c+'1' for c in cols.values()}}
    require(all(int(re.search(r'\d+$',a)[0]) > 1 for a,v in book['cells'].items() if v and a not in {c+'1' for c in cols.values()}), '表头存在未声明的非空字段')
    require(len(numbers)==len(order) and sorted(numbers)==list(range(2,2+len(order))), '上传表行数或顺序异常')
    for index, number in enumerate(sorted(numbers)):
        values = {k:book['cells'].get(c+str(number),'') for k,c in cols.items()}
        key = (time_ms(values['start'],spec['time_format']),time_ms(values['end'],spec['time_format']),
               values['original'],values['translated'])
        require(key == order[index], f'第 {number} 行正文、时码或顺序与该语种定稿不一致')
        rows[number] = cues.pop(key)
    require(not cues and rows, '工作簿字幕覆盖不完整')
    return manifest, rows, book


def transfer_speakers(reference, target, plan):
    # Both workbooks are matched against their own timeline/text before copying roles.
    require(plan.get('reference_reviewed') is True and plan.get('evidence') and plan.get('proofread_project_id'),
            '缺少首语种 Speaker / Track / Voice 验收依据')
    left, right = plan['reference'],plan['target']
    ordinal = plan['ordinal']
    reference_manifest, original, preset = matched_rows(reference,left,ordinal)
    target_manifest, rows, before = matched_rows(target,right,ordinal,enforce_rate=True)
    require(reference_manifest['binding']==target_manifest['binding']
            and reference_manifest['shared_plan']==target_manifest['shared_plan']
            and reference_manifest['language']!=target_manifest['language'], '两份表格未绑定同一个底板分段')
    settings = {}
    if any(k not in left['columns'] or k not in right['columns'] for k in ('track','voice')):
        from delivery_plan import bound_file
        from course_plan import load
        snapshot=load(bound_file(plan['reference_snapshot']))
        require(snapshot.get('roles_reviewed') is True and snapshot.get('binding',{}).get('proofread_project_id')==plan['proofread_project_id']
                and snapshot['binding'].get('ordinal')==ordinal
                and snapshot.get('excel_sha256')==sha(reference), '参考声音设置与已校对表不符')
        for item in snapshot['settings']:
            require(all(isinstance(item.get(k),str) and item[k].strip() for k in ('speaker','track','voice')), '页面缺少实际声音或轨道')
            require(item['speaker'] not in settings, '同一角色的声音轨道不唯一')
            settings[item['speaker']]=item
    by_source = {}
    for number, ids in original.items():
        speaker = preset['cells'].get(left['columns']['speaker']+str(number),'')
        values = tuple((preset['cells'].get(left['columns'][key]+str(number),''),
                        'n' if preset['types'].get(left['columns'][key]+str(number))=='n' else 'inlineStr')
                       if key in left['columns'] else (settings.get(speaker,{}).get(key,''),'inlineStr')
                       for key in ('speaker','track','voice'))
        require(all(v.strip() for v,_ in values), '首语种有未核准的 Speaker / Track / Voice')
        for cid in ids:
            require(by_source.setdefault(cid,values)==values, '同一发言有冲突的已核准轨道')
    changes = {}; expected_settings=[]
    for number, ids in rows.items():
        values = {by_source.get(cid) for cid in ids}
        if len(values)!=1 or None in values:
            start=before['cells'].get(right['columns']['start']+str(number),'?')
            end=before['cells'].get(right['columns']['end']+str(number),'?')
            raise ValueError(f"{target_manifest['language']} {start}–{end}：原句映射缺失或 Speaker / Track / Voice 不一致")
        selected=values.pop()
        expected_settings.append(dict(zip(('speaker','track','voice'),[v for v,_ in selected])))
        for key,value in zip(('speaker','track','voice'),selected,strict=True):
            if key in right['columns']:changes[right['columns'][key]+str(number)] = value
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(target)) as source, zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as dest:
        path, _, _ = worksheet_path(source,right['sheet'])
        xml = ET.fromstring(source.read(path))
        for row in xml.findall(q('sheetData')+'/'+q('row')):
            number = int(row.get('r'))
            if number not in rows:
                continue
            for role in ('speaker','track','voice'):
                if role not in right['columns']:continue
                address = right['columns'][role]+str(number)
                cell = row.find(q('c')+f"[@r='{address}']")
                if cell is None:
                    cell = ET.SubElement(row,q('c'),{'r':address})
                for child in list(cell):
                    if child.tag in (q('is'),q('v')):
                        cell.remove(child)
                value, kind = changes[address]
                cell.set('t',kind)
                if kind=='n':
                    ET.SubElement(cell,q('v')).text=value
                else:
                    node = ET.SubElement(ET.SubElement(cell,q('is')),q('t'),
                                         {'{http://www.w3.org/XML/1998/namespace}space':'preserve'})
                    node.text=value
            # If a column had no cell, insert it in Excel address order.
            cells = list(row.findall(q('c')))
            for cell in cells:
                row.remove(cell)
            row[0:0] = sorted(cells,key=lambda c:(len(re.sub(r'\d+$','',c.get('r'))),c.get('r')))
        for name in source.namelist():
            dest.writestr(name,ET.tostring(xml,encoding='utf-8',xml_declaration=True) if name==path else source.read(name))
    result = output.getvalue()
    _, verified_rows, actual = matched_rows(result,{**right, 'xlsx_sha256':sha(result)},ordinal,enforce_rate=True)
    require(verified_rows==rows, '最终上传表的原句对应关系发生变化')
    require(actual['cells']=={**before['cells'],**{a:v for a,(v,_) in changes.items()}}
            and actual['types']=={**before['types'],**{a:k for a,(_,k) in changes.items()}},
            'Speaker / Track / Voice 以外的单元格发生变化')
    return result, {'rows':len(rows),'changed_columns':['Speaker','Track','Voice'],'input_sha256':sha(target),
                    'output_sha256':sha(result),'reference_sha256':sha(reference),'ordinal':ordinal,
                    'reference_plan_sha256':left['segments']['sha256'],'target_plan_sha256':right['segments']['sha256'],
                    'status':'workbook-verified','heygen_import_verified':False,
                    'expected_settings':expected_settings}


def verify_upload(actual, reference, template, plan, report):
    expected, fresh = transfer_speakers(reference,template,plan)
    require(report.get('status')=='workbook-verified' and report.get('output_sha256')==sha(actual)
            and all(report.get(k)==v for k,v in fresh.items() if k!='output_sha256'),
            '待上传 Excel 或检查回执与底表、校对表、分段或版本不符')
    sheet = plan['target']['sheet']
    require(read_xlsx(io.BytesIO(actual),sheet)==read_xlsx(io.BytesIO(expected),sheet),
            '待上传 Excel 的正文、时间或 Speaker / Track / Voice 与最终核对不一致')
    return {'status':'workbook-verified','rows':fresh['rows'],'output_sha256':sha(actual),'heygen_import_verified':False}


def course_workbooks(course, language, ordinal):
    """Predict all canonical proofread paths without touching disk."""
    from course_plan import course_temporary_path, safe
    require(type(ordinal) is int and ordinal >= 1, '上传分段编号须为正整数')
    directory = course_temporary_path(course, '合并字幕', safe(course['content']), safe(language), f'{ordinal:02d}')
    paths = {key: directory / name for key,name in (
        ('raw','校对原表.xlsx'), ('template','字幕底表.xlsx'), ('reference','已校对.xlsx'),
        ('output','待上传.xlsx'), ('report','上传表检查.json'))}
    require(all(path.resolve() == path for path in paths.values()), '合并字幕文件不能经符号链接写入')
    return paths


def course_transfer_paths(course, plan):
    from delivery_plan import bound_file
    from course_plan import load
    ordinal = plan['ordinal']
    manifests = {key:load(bound_file(plan[key]['segments'])) for key in ('reference','target')}
    require(all(manifest['binding']['project']==course['project']
                and manifest['binding']['content']==course['content'] for manifest in manifests.values()),
            '表格与本课程、演讲或问答不符')
    ref, target = [course_workbooks(course, manifests[k]['language'], ordinal) for k in ('reference','target')]
    return {**target, 'reference':ref['reference']}


def sanitized_template(raw, receipt):
    """Keep official header, styles and worksheet structure; remove all private payloads."""
    require(receipt.get('provenance')=='ego-browser-download' and receipt.get('excel_sha256')==sha(raw)
            and receipt.get('before_version')==receipt.get('after_version')==receipt.get('version'),
            '样本必须来自同版官方页面实际下载')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names=z.namelist()
        require(len(names)==len(set(names)), '重复 ZIP 路径')
        require(not any(n.startswith(('xl/externalLinks/','xl/embeddings/','xl/tables/','customXml/'))
                or n.endswith('vbaProject.bin') for n in names), '样本含复杂或外部数据，不能通用化')
        books=[n for n in names if re.fullmatch(r'xl/worksheets/sheet\d+\.xml',n)]
        require(len(books)==1,'只支持已核对的单表官方样本')
        shared=[]
        if 'xl/sharedStrings.xml' in names:
            shared=[''.join(t.text or '' for t in item.iter(q('t'))) for item in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        xml=ET.fromstring(z.read(books[0])); rows=xml.find(q('sheetData'))
        require(rows is not None and len(rows)>1 and xml.find('.//'+q('f')) is None,'样本缺数据或含公式')
        header=rows.find(q('row')+"[@r='1']");require(header is not None,'缺表头')
        for cell in header:
            if cell.get('t')=='s':
                value=shared[int(cell.findtext(q('v')))];address=cell.get('r');cell.clear();cell.set('r',address);cell.set('t','inlineStr')
                ET.SubElement(ET.SubElement(cell,q('is')),q('t')).text=value
        for row in list(rows):
            if row is not header:rows.remove(row)
        # Keep one blank style sample, never a real speaker ID.
        ET.SubElement(rows,q('row'),{'r':'2'})
        for tag in ('autoFilter','dataValidations','conditionalFormatting','hyperlinks','drawing','legacyDrawing','extLst','headerFooter'):
            for el in list(xml.findall(q(tag))):xml.remove(el)
        allowed={'[Content_Types].xml','_rels/.rels','xl/workbook.xml','xl/_rels/workbook.xml.rels',books[0],'xl/styles.xml'}
        allowed.update(n for n in names if n.startswith('xl/theme/'))
        output=io.BytesIO()
        with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as out:
            for name in sorted(allowed & set(names)):
                data=z.read(name)
                if name==books[0]:data=ET.tostring(xml,encoding='utf-8',xml_declaration=True)
                elif name=='xl/workbook.xml':
                    w=ET.fromstring(data)
                    for item in list(w):
                        if item.tag!=q('sheets'):w.remove(item)
                    for sheet in w.find(q('sheets')):
                        if not re.fullmatch(r'Sheet[0-9]*',sheet.get('name','')):sheet.set('name','Export')
                    data=ET.tostring(w,encoding='utf-8')
                elif name.endswith('.rels') or name=='[Content_Types].xml':
                    tree=ET.fromstring(data)
                    for item in list(tree):
                        value=item.get('Target','')
                        if name.endswith('.rels'):
                            import posixpath
                            base='xl' if name.startswith('xl/') else ''
                            dest=posixpath.normpath(posixpath.join(base,value)).lstrip('/')
                            if dest not in allowed or item.get('TargetMode')=='External':tree.remove(item)
                        elif item.get('PartName','').lstrip('/') not in allowed and item.tag.endswith('Override'):tree.remove(item)
                    data=ET.tostring(tree,encoding='utf-8')
                info=zipfile.ZipInfo(name,(1980,1,1,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED;out.writestr(info,data)
    return output.getvalue()


def resolve_template(directory, current_export, current_receipt, binding):
    from course_plan import load
    from delivery_plan import bound_file
    from proofread_snapshot import validate_binding
    directory=Path(directory);meta=load(directory/'template.json')
    sample=directory/'official-sanitized.xlsx'
    require(sha(sample.read_bytes())==meta['template_sha256'],'模板哈希变化')
    if meta.get('reusable') is True:
        proof=load(bound_file(meta['evidence']))
        require(proof.get('template_sample_sha256')==meta['template_sha256']
                and proof.get('status')=='saved-readback-verified' and proof.get('network_executed') is True,'模板缺实际回传证明')
        return sample
    receipt=load(current_receipt)
    validate_binding(receipt['binding'],binding)
    require(receipt.get('provenance')=='ego-browser-download'
            and receipt.get('excel_sha256')==sha(Path(current_export).read_bytes()),'待验模板须使用当前页面官方原表')
    return Path(current_export)


def template_cli(argv):
    from course_plan import load
    p=argparse.ArgumentParser(description='官方 Excel 样本脱敏；离线不提升 reusable 状态')
    p.add_argument('action',choices=['template-sample','template-check','template-verify'])
    p.add_argument('--sample',type=Path);p.add_argument('--receipt',type=Path)
    p.add_argument('--directory',type=Path,required=True)
    p.add_argument('--roundtrip',type=Path)
    a=p.parse_args(argv);folder=a.directory
    if a.action=='template-sample':
        require(a.sample and a.receipt,'需要官方下载样本及其快照回执')
        raw=a.sample.read_bytes();result=sanitized_template(raw,load(a.receipt))
        folder.mkdir(parents=True,exist_ok=True)
        publish({folder/'official-sanitized.xlsx':result,folder/'template.json':json_bytes({
            'schema':1,'template_sha256':sha(result),'source_sha256':sha(raw),
            'status':'pending-online-roundtrip','reusable':False,
            'scope':'page-export-required','evidence':None})},[a.sample,a.receipt])
    meta=load(folder/'template.json')
    require(sha((folder/'official-sanitized.xlsx').read_bytes())==meta['template_sha256'],'模板哈希变化')
    if a.action=='template-verify':
        require(a.roundtrip,'需要实际上传保存后的回读回执')
        from delivery_plan import bound_file, record
        proof=load(a.roundtrip)
        require(proof.get('status')=='saved-readback-verified' and proof.get('network_executed') is True
                and proof.get('template_sample_sha256')==meta['template_sha256']
                and proof.get('checks',{}).get('text_times_roles_exact') is True
                and proof.get('checks',{}).get('ui_settings_verified') is True
                and proof.get('observed',{}).get('provenance')=='ego-browser-download', '不能用离线运行或未绑定模板的回读提升可复用状态')
        bound_file(proof['download'])
        meta.update(status='verified-roundtrip',reusable=True,scope='observed-platform-structure',evidence=record(a.roundtrip))
        (folder/'template.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(meta,ensure_ascii=False))


def main():
    import sys
    if len(sys.argv)>1 and sys.argv[1] in ('template-sample','template-check','template-verify'):
        template_cli(sys.argv[1:]);raise SystemExit(0)
    p=argparse.ArgumentParser(description=__doc__)
    for name in ['plan','course']:p.add_argument('--'+name,required=True)
    p.add_argument('--input');p.add_argument('--template');p.add_argument('--reference')
    p.add_argument('--output');p.add_argument('--report');p.add_argument('--print-paths',action='store_true')
    p.add_argument('--verify-upload',action='store_true')
    p.add_argument('--template-directory');p.add_argument('--template-receipt')
    a=p.parse_args()
    plan=json.loads(Path(a.plan).read_text(encoding='utf-8-sig'))
    from course_plan import load
    from delivery_plan import bound_file
    course = load(a.course)
    if 'reference' in plan:
        paths = course_transfer_paths(course,plan)
    else:
        manifest = load(bound_file(plan['segments']))
        require(manifest['binding']['project']==course['project'] and manifest['binding']['content']==course['content'], '字幕与本课程不符')
        paths = course_workbooks(course,manifest['language'],plan['ordinal'])
        segment, = [r for r in manifest['segments'] if r['ordinal']==plan['ordinal']]
        require(a.print_paths or (a.input and Path(a.input).resolve()==bound_file(segment['srt'])), '必须使用本课程本语种的同版分段字幕')
    if a.print_paths:
        print(json.dumps({k:str(v) for k,v in paths.items()},ensure_ascii=False,indent=2)); raise SystemExit(0)
    def check_arg(given, expected):
        require(given is None or Path(given).absolute()==expected, f'合并字幕路径应为 {expected}')
        return expected
    if 'reference' in plan:
        reference=check_arg(a.reference,paths['reference'])
        target=check_arg(a.template,paths['template']).read_bytes()
        a.output=check_arg(a.output,paths['output']); a.report=check_arg(a.report,paths['report'])
        require(not a.input,'现有语种表格只改 Speaker / Track / Voice')
        if a.verify_upload:
            verified=verify_upload(a.output.read_bytes(),reference.read_bytes(),target,plan,load(a.report))
            print(json.dumps(verified,ensure_ascii=False)); raise SystemExit(0)
        result,report=transfer_speakers(reference.read_bytes(),target,plan)
    else:
        require(a.input and a.template and not a.reference and not a.verify_upload,'缺少双语字幕或平台空模板')
        if a.template_directory:
            require(a.template_receipt and plan.get('page_binding'),'模板回退须绑定当前页面原表')
            a.template=str(resolve_template(a.template_directory,a.template,a.template_receipt,plan['page_binding']))
        target=Path(a.template).read_bytes()
        a.output=check_arg(a.output,paths['template']); a.report=check_arg(a.report,paths['report'].with_name('底表检查.json'))
        result,report=build(Path(a.input).read_bytes(),target,plan)
    require(Path(a.output).resolve()!=Path(a.report).resolve(),'报告与表格输出相同')
    Path(a.output).parent.mkdir(parents=True,exist_ok=True)
    publish({a.output:result,a.report:json_bytes(report)},[x for x in (a.input,a.reference,a.template,a.plan) if x])

    if 'reference' in plan:
        from delivery_plan import adopt, record
        bundle=Path(a.output).with_name('upload-bundle.json')
        adopt(bundle,{k:record(Path(v)) for k,v in {'plan':a.plan,'output':a.output,
              'report':a.report,'reference':reference,'template':a.template or paths['template']}.items()})
        print(json.dumps({'workbook_bundle':str(bundle),'network_executed':False},ensure_ascii=False))


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'heygen_xlsx.py')
