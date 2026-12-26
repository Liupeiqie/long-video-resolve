"""Deterministic content routing. No SDK, LLM, network or implicit lecture fallback."""
from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import json
import re

POLICY = Path(__file__).resolve().parents[1] / 'assets/content-categories.json'


def policy():
    return json.loads(POLICY.read_text(encoding='utf-8'))


def signature():
    return sha256(POLICY.read_bytes()).hexdigest()


ROUTE_CATEGORY_MAP = {'speech': 'lecture', 'qa': 'qa', 'course': 'course'}
ROUGH_CONTRACT_ALIASES = {
    'speech': 'lecture', '讲座': 'lecture', '公开演讲': 'lecture', '大学演讲': 'lecture', '开示演讲': 'lecture',
    '答疑': 'qa', '现场问答': 'qa', '互动问答': 'qa',
    'class': 'course', '系统课': 'course', '系统课程': 'course', '讲课': 'course', '经堂课': 'course',
}


def _route_category(value):
    if isinstance(value, dict):
        vcat = str(value.get('video_category') or '').strip().casefold()
        sub = str(value.get('video_subprofile') or '').strip().casefold()
        if vcat not in ROUTE_CATEGORY_MAP:
            return None
        if sub and sub.split('.', 1)[0] != vcat:
            return None
        return ROUTE_CATEGORY_MAP[vcat]
    if isinstance(value, str):
        return ROUTE_CATEGORY_MAP.get(value.strip().casefold())
    return None


def canonical(value):
    if not isinstance(value, str): return None
    value=value.strip().casefold()
    numbered=re.fullmatch(r'(演讲|问答|课程)[ _-]*(?:第)?\d+[课讲集]?',value)
    if numbered:value=numbered[1]
    if re.fullmatch(r'第\d+[课讲集]', value):
        return 'course'
    for key, spec in policy()['categories'].items():
        if value == key or value in spec['aliases']: return key
    return ROUGH_CONTRACT_ALIASES.get(value)


def resolve(handoff, course=None, *, required=False):
    """Explicit category declarations must agree, including known course series and locked content_route."""
    route_declarations=[]
    for name, data in [('handoff', handoff), ('binding', handoff.get('binding', {})), ('course', course or {})]:
        if not isinstance(data, dict):
            continue
        if data.get('content_route') is not None:
            raw = data['content_route']
            label = raw.get('video_subprofile') or raw.get('video_category') if isinstance(raw, dict) else raw
            route_declarations.append((name+'.content_route', _route_category(raw), label))
        elif data.get('video_category'):
            route_declarations.append((name+'.video_category', _route_category(data['video_category']), data['video_category']))
    field_declarations=[]
    for name, data in [('handoff', handoff), ('binding', handoff.get('binding', {})), ('course', course or {})]:
        if not isinstance(data, dict):
            continue
        for key in ('content_category', 'content'):
            if data.get(key): field_declarations.append((name+'.'+key, canonical(data[key]), data[key]))
    for name, data in [('handoff', handoff), ('course', course or {})]:
        if not isinstance(data, dict):
            continue
        for key in ('series', 'course', 'chinese_title'):
            value=data.get(key, '')
            if isinstance(value,str):
                titles=[value.strip('《》【】 '), *re.findall(r'[《【]([^》】]+)[》】]',value)]
                for series in policy()['known_course_series']:
                    if any(re.fullmatch(re.escape(series)+r'(?:[\s_－-]*(?:第?\d+[课讲集]?|[（(]第?\d+[课讲集]?[）)]))?',t) for t in titles):
                        field_declarations.append((name+'.'+key,'course',series))
    if route_declarations:
        declarations = route_declarations + [d for d in field_declarations if d[1] is not None]
    else:
        declarations = field_declarations
    categories={x[1] for x in declarations}
    category=next(iter(categories)) if len(categories)==1 and None not in categories else None
    status=('ready' if category in ('lecture','qa','course') else
            'needs-category-profile' if category=='other' else
            'needs-segment-categories' if category=='mixed' else
            'category-conflict' if len(categories)>1 else 'needs-category')
    result={'status':status, 'category':category, 'policy_sha256':signature(),
            'evidence':[{'field':a,'category':b,'value':c} for a,b,c in declarations],
            'common_checks':policy()['common_checks'],
            'conditional_checks':{k:v for k,v in policy()['conditional_checks'].items() if handoff.get(k)}}
    if category: result['template']=policy()['categories'][category]
    if required and status!='ready':
        raise ValueError(status+'：请明确该视频类别；其他类型补专用模板，混合内容按段分类，不默认套演讲')
    return result


def profile_category(profile):
    # Bare language profiles are historical lecture templates, never an intake inference.
    category=canonical(profile.get('content_category','lecture'))
    if category not in ('lecture','qa','course'): raise ValueError('无可执行的飞标类别模板')
    return category


def visible_roles(profile):
    return tuple(policy()['categories'][profile_category(profile)]['visible_left_roles'])


def seconds(category):
    category=canonical(category)
    if category not in ('lecture','qa','course'): raise ValueError('未知类别不能排飞标')
    return tuple(tuple(x) for x in policy()['categories'][category]['seconds'])


def variants(originals, category):
    """Reuse adopted native nodes; courses hide the left title and use a Chinese speaker badge."""
    if category!='course': return originals
    import fine_flying_titles as f
    result=dict(originals)
    raw=result['target_course']
    for idx in (3,2,1):
        a,b,block=f.kind_blocks(raw)[idx]
        block,n=re.subn(r'(StyledText\s*=\s*Input\s*\{\s*Value\s*=\s*)'+f.STRING,
                        lambda m:m[1]+'""',block)
        f.require(n==1,'课程空左区节点不唯一')
        raw=raw[:a]+block+raw[b:]
    raw,n=re.subn(r'(BarMask\s*=\s*RectangleMask\s*\{.*?Width\s*=\s*Input\s*\{\s*Value\s*=\s*)'+f.NUM,
                  lambda m:m[1]+'0',raw,count=1,flags=re.S)
    f.require(n==1,'课程空左区缺白条遮罩')
    result['target_course']=raw
    raw=result['speaker']; zh=f.kind_blocks(originals['chinese_course'])
    for idx in (5,4,3):
        a,b,block=f.kind_blocks(raw)[idx]
        if idx==5:
            block=re.sub(r'(StyledText\s*=\s*Input\s*\{\s*Value\s*=\s*)'+f.STRING,lambda m:m[1]+'""',block)
        else: block=zh[idx+1][2]
        raw=raw[:a]+block+raw[b:]
    result['speaker']=raw
    return result


_QA_CHINESE_VENUE_ALIASES = {
    '日本早稻田大学': '早稻田大学',
    '挪威奥斯陆大学': '奥斯陆大学',
    '美国加州大学洛杉矶分校（UCLA）': '加州大学洛杉矶分校（UCLA）',
    '美国加州大学洛杉矶分校': '加州大学洛杉矶分校',
    '美国纽约BSA': '纽约 BSA',
    '英国剑桥大学': '剑桥大学',
}
_QA_COUNTRY_SUFFIXES = {
    'japan', 'japon', 'giappone', 'япон', 'jepang', 'japana', 'יפן', 'ஜப்பான்', 'japonya',
    'ဂျပန်', 'японія', '日本',
    'norway', 'norvège', 'norwegen', 'norvegia', 'норвеги', 'norwegia', 'norvezy', 'נורווגיה',
    'நார்வே', 'norveç', 'နော်ဝေ', 'норвегія', '挪威',
    'united states', 'united states of america', 'usa', 'us', 'états-unis', 'stati uniti', 'ану',
    'as', 'etazonia', 'ארה״ב', 'அமெரிக்கா', 'abd', 'အမေရိကန်', 'сша', '美国',
    'united kingdom', 'uk', 'их британи', 'בריטניה', 'பிரிட்டன்', 'ဗြိတိန်', '英国',
}


def qa_venue_name(value):
    """Extract the venue from the approved Q&A location cell."""
    label = value.strip()
    venue, sep, _ = label.partition(' · ')
    if sep and venue.strip():
        # The approved Q&A workbook places geography after the spaced middle dot.
        return venue.strip()
    name, sep, suffix = label.replace('，', ',').replace('၊', ',').rpartition(',')
    if sep and name.strip() and suffix.strip().casefold() in _QA_COUNTRY_SUFFIXES:
        return name.strip()
    return _QA_CHINESE_VENUE_ALIASES.get(re.sub(r'\s+', '', label), label)


# Localized display forms based on the Los Angeles session subtitles. Use
# the campus qualifier when the full name would exceed the available width.
_UCLA_NAMES = {
    'fr': "Université de Californie à Los Angeles",
    'de': "University of California in Los Angeles",
    'it': "Università della California a Los Angeles",
    'mn': "Калифорнийн их сургууль, Лос Анжелес",
    'id': "Universitas California, Los Angeles",
    'mg': "Oniversiten’i Kalifornia ao Los Angeles",
    'he': "אוניברסיטת קליפורניה בלוס אנג'לס",
    'ta': "லாஸ் ஏஞ்சலஸிலுள்ள கலிபோர்னியா பல்கலைக்கழகம்",
    'tr': "Kaliforniya Üniversitesi Los Angeles kampüsü",
    'my': "ကယ်လီဖိုးနီးယားတက္ကသိုလ် လော့စ်အိန်ဂျလိစ်",
    'uk': "UCLA · Лос-Анджелес",
}


def qa_target_venue(fields, chinese, language=None):
    from fine_title_pack import canonical_locale
    raw = fields['venue'].strip()
    short = qa_venue_name(raw)
    if fields.get('venue_long'):
        return qa_venue_name(fields['venue_long'])
    zh = qa_venue_name(chinese['venue'])
    if short == 'UCLA' and '加州大学洛杉矶分校' in zh and language:
        return _UCLA_NAMES.get(canonical_locale(language), short)
    if short == 'BSA' and '纽约' in zh:
        # The workbook identifies the city but does not expand the acronym.
        city = qa_venue_name(raw.partition(' · ')[2])
        if city and city.casefold() not in _QA_COUNTRY_SUFFIXES:
            separator = ' ' if language and canonical_locale(language) == 'my' else ' · '
            return short + separator + city
    return short


def category_text(category, fields, chinese, *, language=None):
    from fine_title_source import speaker_display, chinese_date
    text={'speaker':{'target_name':fields['speaker'], 'chinese_name':speaker_display(chinese['speaker'])[0]}}
    if category=='qa':
        # The approved Q&A title cell carries the localized 现场互动 label.
        text['target_course']={'topic':qa_target_venue(fields, chinese, language),'venue':fields['title'],'date':fields['date']}
        text['chinese_course']={'topic':qa_venue_name(chinese['venue']),'venue':'现场互动','date':chinese_date(chinese['date'])}
    return text


def checked_variants(originals, profile):
    """Actual bundled course .setting files must equal deterministic adopted-node variants."""
    result=variants(originals,profile_category(profile))
    if profile_category(profile)!='course' or not profile.get('locale_pack'):return result
    from course_plan import require
    root=POLICY.parent;index=json.loads((root/'category-template-index.json').read_text())
    require(index['policy_sha256']==signature(),'课程模板类别策略版本不符')
    item=index['languages'][profile['locale_pack']['locale']]
    require(item['base_pack_sha256']==profile['locale_pack']['sha256'],'课程模板不属于当前语种包')
    for kind,entry in item['course'].items():
        rel=Path(entry['path']);require(not rel.is_absolute() and '..' not in rel.parts,'课程模板路径越界')
        raw=(root/rel).read_bytes()
        require(sha256(raw).hexdigest()==entry['sha256'] and raw.decode('utf-8')==result[kind],
                '随包课程模板字节、源模板或生成规则已变化：'+kind)
    return result


def apply_category_row(category, review, row):
    from fine_title_source import chinese_fields, speaker_display
    from course_plan import require
    chinese,missing=chinese_fields(row,review,category_override=category)
    require(not missing,'该类别缺同课中文定稿字段：'+', '.join(missing))
    _,correction=speaker_display(chinese['speaker'])
    edits=[x for x in review.get('copy_corrections',[]) if x.get('field')!='speaker.chinese_name']
    if correction:edits.append(correction)
    return {**review,'content_category':category,'translation_source':row,
            'text':category_text(category,row['fields'],chinese,language=row.get('language')),'copy_corrections':edits,
            'chinese_source_status':{'status':'source-bound','missing_fields':[]},
            'text_evidence':f"同课已审定 {row['sheet']} 第 {row['row']} 行，SHA256 {row['source_sha256']}"}


def validate_category_source(category, source, review, *, require_complete):
    from fine_title_source import chinese_fields, verify_source_row, speaker_display
    from course_plan import require
    if require_complete:verify_source_row(source,category_override=category)
    chinese,missing=chinese_fields(source,review,category_override=category)
    if missing:
        require(not require_complete,'pending-chinese-source：'+', '.join(missing))
        return {'status':'pending-chinese-source','missing':missing}
    expected=category_text(category,source['fields'],chinese,language=source.get('language'))
    require(review['text']==expected,'问答/课程飞标用词与该类别的同课已审定来源不符')
    _,correction=speaker_display(chinese['speaker'])
    if correction:
        require(correction in review.get('copy_corrections',[]),'中文讲者纠正缺同版记录')
    require(review.get('content_category',category)==category,'飞标审查记录类别冲突')
    return {'status':'source-verified' if require_complete else 'fields-checked-offline',
            'content_category':category,'production_ready':require_complete,
            'target_fields_checked':True,'chinese_fields_checked':True}


def main():
    p=ArgumentParser(description=__doc__);p.add_argument('--handoff',type=Path,required=True);p.add_argument('--course',type=Path)
    a=p.parse_args()
    result=resolve(json.loads(a.handoff.read_text()),json.loads(a.course.read_text()) if a.course else None)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__': main()
