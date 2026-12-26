"""Select a single verified title translation row from the team's XLSX or delivery ZIP."""
from argparse import ArgumentParser
from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
import json
import re
import sys
import unicodedata
from zipfile import ZipFile

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import require
from xlsx_io import read_xlsx

MAX_SOURCE = 100 * 1024 * 1024
MAX_XLSX = 8 * 1024 * 1024
COLUMNS = {
    'session':'场次', 'language':'语种', 'chinese_title':'中文完整标题',
    'title':'主标题短译', 'subtitle':'副标题译文（可选）', 'venue':'地点短译',
    'date':'日期飞标', 'speaker':'讲者飞标',
}
OPTIONAL_COLUMNS = {'content':'内容类型', 'venue_long':'地点长译', 'chinese_topic':'中文飞标标题',
                    'chinese_venue':'中文地点', 'chinese_date':'中文日期', 'chinese_speaker':'中文讲者'}
CHINESE_KEYS = ('topic', 'venue', 'date', 'speaker')
COPY_POLICY = Path(__file__).resolve().parents[1] / 'assets/title-copy-policy.json'


def normalized(text):
    return unicodedata.normalize('NFC',text).strip()


def speaker_display(value):
    """Apply only a specific user-approved display correction, preserving proof."""
    require(isinstance(value,str) and value.strip(), '中文讲者字段为空')
    policy=json.loads(COPY_POLICY.read_text(encoding='utf-8'))
    require(policy.get('schema')==1, '中文飞标纠正策略版本不符')
    compact=re.sub(r'\s+', '', value)
    for rule in policy['speaker_labels']:
        if compact in rule['match_without_whitespace']:
            result=rule['display']
            if result==value:
                return result, None
            return result, {'field':'speaker.chinese_name', 'before':value, 'after':result,
                            'correction_id':policy['correction_id'], 'policy_revision':policy['revision'],
                            'policy_sha256':sha256(COPY_POLICY.read_bytes()).hexdigest()}
    return value, None


def chinese_date(value):
    from datetime import date
    require(isinstance(value,str), '中文日期字段无效')
    found=re.fullmatch(r'(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})日?', value)
    require(found, '中文日期须为明确日历日期')
    try:
        return date(*map(int, found.groups())).strftime('%Y/%m/%d')
    except ValueError:
        raise ValueError('中文日期不是有效日历日期') from None


def chinese_fields(row, review, *, category_override=None):
    """Read existing finalized Chinese fields; never manufacture an approval."""
    fields=dict(row.get('chinese_fields', {}))
    proof=review.get('chinese_source')
    if proof is not None:
        from delivery_plan import bound_file
        payload=json.loads(bound_file(proof).read_text(encoding='utf-8'))
        require(payload.get('course')==row.get('course'), '中文飞标来源不是同课、同场次或同内容类型')
        supplied=payload.get('fields', {})
        require(isinstance(supplied,dict), '中文来源缺fields')
        for key in CHINESE_KEYS:
            if key in supplied and supplied[key]:
                require(isinstance(supplied[key],str), '中文来源字段须为文字：'+key)
                if fields.get(key):
                    a,b=fields[key],supplied[key]
                    if key=='speaker':a,b=speaker_display(a)[0],speaker_display(b)[0]
                    elif key=='date':a,b=chinese_date(a),chinese_date(b)
                    require(a==b, '中文飞标两个来源冲突：'+key)
                fields[key]=supplied[key]
    from fine_content_category import canonical
    category=canonical(row.get('course',{}).get('content')) or category_override
    required=('speaker',) if category=='course' else ('venue','date','speaker') if category=='qa' else CHINESE_KEYS
    missing=[key for key in required if not isinstance(fields.get(key),str) or not fields[key].strip()]
    return fields, missing


def verify_source_row(row, *, category_override=None):
    """Re-read the unchanged team source before a production plan or write."""
    from delivery_plan import bound_file
    proof=row.get('source_record')
    require(isinstance(proof,dict), 'pending-title-source：缺实际团队飞标文件的path/sha256来源绑定')
    source=bound_file(proof)
    require(proof['sha256']==row.get('source_sha256'), '飞标源记录与审定文件哈希不符')
    metadata=row['course']
    actual=select(source,row['source_sha256'],row['sheet'],metadata['session'],row['language'],
                  metadata['chinese_title'],metadata['content'],row.get('member'),
                  category_override=category_override)
    for key in ('workbook_sha256','sheet','row','member','course','language','fields','chinese_fields'):
        require(actual.get(key)==row.get(key), '团队飞标来源回读不符：'+key)
    return actual


def checked_workbook(source, expected, member):
    require(source.is_file() and source.stat().st_size <= MAX_SOURCE, '飞标译稿输入不是可读的小型文件')
    raw=source.read_bytes()
    require(len(raw)<=MAX_SOURCE and sha256(raw).hexdigest()==expected, '飞标译稿不是审定版本')
    if source.suffix.lower()=='.zip':
        require(member is not None,'ZIP 内须明确选团队飞标 Excel，不猜文件')
        require(PurePosixPath(member).suffix.lower()=='.xlsx' and
                not PurePosixPath(member).is_absolute() and '..' not in PurePosixPath(member).parts,'飞标 Excel 路径非法')
        with ZipFile(BytesIO(raw),metadata_encoding='utf-8') as z:
            found=[entry for entry in z.infolist() if entry.filename==member]
            require(len(found)==1 and found[0].file_size <= MAX_XLSX,'飞标包内所选 Excel 重复、缺失或太大')
            data=z.read(found[0])
    else:
        require(source.suffix.lower()=='.xlsx' and member is None and len(raw)<=MAX_XLSX,'须用 XLSX 或明确指定 ZIP 中的 XLSX')
        data=raw
    with ZipFile(BytesIO(data)) as z:
        require(len(z.namelist())==len(set(z.namelist())) and
                sum(i.file_size for i in z.infolist())<=64*1024*1024,'飞标表内部结构异常')
    return data


def select(source, expected, sheet, session, language, chinese_title, content, member=None, *, category_override=None):
    require(re.fullmatch('[a-f0-9]{64}',expected) is not None,'须提供已审定译稿 SHA256')
    require(all(normalized(v) for v in (sheet,session,language,chinese_title,content)),'缺课程、内容或语种绑定')
    data=checked_workbook(source,expected,member)
    book=read_xlsx(BytesIO(data),sheet)
    require(not book['formulas'] and not book['merged_ranges'], '飞标译稿必须是无公式/合并单元格的定稿')
    header={}
    for addr,value in book['cells'].items():
        hit=re.fullmatch(r'([A-Z]+)1',addr)
        if hit and value:
            key=normalized(value)
            require(key not in header,'飞标表头重复')
            header[key]=hit[1]
    from fine_content_category import canonical
    raw_category=canonical(content)
    category=raw_category if raw_category is not None else (
        category_override if category_override in ('lecture','qa','course') else None
    )
    require(category in ('lecture','qa','course'),'此类别未配置飞标取稿')
    required_columns=('session','language','chinese_title','speaker') if category=='course' else tuple(k for k in COLUMNS if k != 'subtitle')
    require(all(COLUMNS[k] in header for k in required_columns),'飞标表缺该类别规定列')
    if category!='lecture':require('内容类型' in header,'问答/课程源表须明确内容类型，不能复用旧演讲行')
    schema={**{k:v for k,v in COLUMNS.items() if v in header},**{k:v for k,v in OPTIONAL_COLUMNS.items() if v in header}}
    from fine_title_pack import same_language
    rows=[]
    for addr,value in book['cells'].items():
        m=re.fullmatch(header[COLUMNS['session']]+r'(\d+)',addr)
        if not m or m[1]=='1':
            continue
        col={key:normalized(book['cells'].get(header[title]+m[1],'')) for key,title in schema.items()}
        if (col['session'],col['chinese_title']) != tuple(normalized(v) for v in (session,chinese_title)) or not same_language(col['language'],normalized(language)):
            continue
        # The first team workbook explicitly states all rows are lectures. Do not reuse for Q&A.
        if raw_category is not None:
            if canonical(col.get('content', '演讲'))!=category:
                continue
        else:
            if normalized(col.get('content', ''))!=normalized(content):
                continue
        rows.append((int(m[1]),col))
    require(len(rows)==1,f'未找到唯一审定飞标：{session}/{content}/{language}（{len(rows)} 行）')
    number, values=rows[0]
    required=('speaker',) if category=='course' else ('title','venue','date','speaker')
    require(all(values.get(k) for k in required), '审定飞标行缺该类别必需字段：'+','.join(required))
    fields = {k:values.get(k,'') for k in ('title','subtitle','venue','date','speaker')}
    if category == 'qa' and values.get('venue_long'):
        fields['venue_long'] = values['venue_long']
    chinese={'topic':values.get('chinese_topic') or values['chinese_title']}
    for key in ('venue','date','speaker'):
        if values.get('chinese_'+key):chinese[key]=values['chinese_'+key]
    return {'schema':1,'status':'approved-title-row','source_sha256':expected,
            'workbook_sha256':sha256(data).hexdigest(),'sheet':sheet,'row':number,'member':member,
            'source_record':{'path':str(source.resolve()),'sha256':expected},
            'course':{'session':session,'chinese_title':chinese_title,'content':content},'language':language,
            'fields':fields,
            'chinese_fields':chinese,
            'fixed_badge':'from-original-template-not-translation-row'}


def apply_row(base_review, row, *, subtitle_as_second_line=False):
    """Merge vetted target words into timing/Chinese fields without touching template badge."""
    from fine_content_category import canonical, apply_category_row
    category=canonical(row.get('course',{}).get('content'))
    if category in ('course','qa'):return apply_category_row(category,base_review,row)
    fields=row['fields']
    topic=fields['title']
    if fields['subtitle']:
        evidence=base_review.get('subtitle_fit_evidence')
        require(subtitle_as_second_line and isinstance(evidence,str) and bool(evidence.strip()) and len(topic.splitlines())==1
                and len(fields['subtitle'].splitlines())==1,
                '任务有副标题：须核实已配置两行飞标版式才可用于第二行')
        topic=topic+'\n'+fields['subtitle']
    text=base_review.get('text',{})
    source_chinese, missing=chinese_fields(row,base_review)
    speaker=dict(text.get('speaker',{}))
    chinese_course=dict(text.get('chinese_course',{}))
    base_correction=speaker_display(speaker['chinese_name'])[1] if speaker.get('chinese_name') else None
    if not missing:
        speaker['chinese_name']=source_chinese['speaker']
        chinese_course={key:source_chinese[key] for key in ('topic','venue','date')}
    require(isinstance(speaker.get('chinese_name'),str) and speaker['chinese_name'].strip()
            and isinstance(chinese_course,dict),'请提供核定的中文讲者和课程字段')
    display, correction=speaker_display(speaker['chinese_name'])
    correction=correction or (base_correction if base_correction and base_correction['after']==display else None)
    prior=[item for item in base_review.get('copy_corrections',[]) if item.get('field')!='speaker.chinese_name']
    if correction is not None:prior.append(correction)
    else:
        prior.extend(item for item in base_review.get('copy_corrections',[]) if item.get('field')=='speaker.chinese_name')
    target={'topic':topic,'venue':fields['venue'],'date':fields['date']}
    # Carry the full approved row unchanged while applying the separately
    # recorded display-only choice under the user's block-layout rule.
    from fine_flying_titles import copy_fit_matches
    for field in ('topic','venue'):
        edit=base_review.get('copy_fit',{}).get(field)
        if edit is not None:
            require(copy_fit_matches({**base_review,'translation_source':row},field,target[field],edit.get('after')),
                    '飞标择要记录与本次取稿不符')
            target[field]=edit['after']
    return {**base_review,'translation_source':row,
            'chinese_source_status':{'status':'pending-chinese-source' if missing else 'source-bound',
                                     'missing_fields':missing},
            'copy_corrections':prior,
            'text_evidence':f"已审定团队飞标表 {row['sheet']} 第 {row['row']} 行，SHA256 {row['source_sha256']}",
            'text':{'target_course':target,
                    'speaker':{'target_name':fields['speaker'],'chinese_name':display},
                    'chinese_course':chinese_course}}


def main():
    p=ArgumentParser(description=__doc__)
    p.add_argument('--source',type=Path,required=True)
    p.add_argument('--sha256',required=True)
    p.add_argument('--sheet',default='55份飞标翻译')
    p.add_argument('--zip-member')
    p.add_argument('--base-review',type=Path)
    p.add_argument('--subtitle-as-second-line',action='store_true')
    for k in ('session','language','chinese-title','content'):p.add_argument('--'+k,required=True)
    a=p.parse_args()
    row=select(a.source,a.sha256,a.sheet,a.session,a.language,a.chinese_title,a.content,a.zip_member)
    if a.base_review is not None:
        from course_plan import load
        row=apply_row(load(a.base_review),row,subtitle_as_second_line=a.subtitle_as_second_line)
    else:
        require(not a.subtitle_as_second_line,'必须有飞标底审记录才可启用副标题第二行')
    print(json.dumps(row,ensure_ascii=False))


if __name__=='__main__':
    main()
