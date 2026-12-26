"""Verified local adapter selection and version-bound bilingual sentence preparation."""
from dataclasses import replace
import re
import unicodedata
from pathlib import Path

from course_plan import load, require
from delivery_plan import bound_file
from subtitles import parse, partition, serialize

LANGUAGES = ('he','my','mn','ta','uk','fr','it','tr','mg','de','id')


def adapter_config(explicit, registry, code):
    require(not (explicit and registry), '指定独立配置或本机对齐库，不能同时指定')
    if explicit:
        return explicit
    if not registry or not registry.is_file():
        return None
    data=load(registry)
    require(data.get('schema')==1 and isinstance(data.get('languages'),dict),'无效的本机语言对齐库')
    entry=data['languages'].get(code.casefold(),{})
    require(isinstance(entry,dict),'无效的语种项目')
    if entry.get('status')!='verified-local':
        return None
    require(isinstance(entry.get('evidence'),str) and entry['evidence'].strip(),
            '对齐库缺本机语种与工具验证依据')
    cfg=bound_file(entry['config'])
    require(load(cfg).get('language_code','').casefold()==code.casefold(),'对齐库的语种配置不匹配')
    return cfg


def plain(rows):
    return re.sub(r'\s+', '', unicodedata.normalize('NFC',''.join(rows)))


def sentence_input(original, segment, check):
    require(check.get('srt_sha256')==segment['srt']['sha256'] and check.get('video_sha256')==segment['video']['sha256'],
            '逐句依据与本段回片或同版双语输入不符')
    original_cues=parse(original).cues
    proof=check.get('groups',{})
    require(isinstance(proof,dict) and set(proof)=={c.id for c in original_cues},
            '逐句依据必须覆盖全部审定双语组')
    layout={'mode':'bilingual','target_line_counts':segment['target_line_counts']}
    rows=[]; counts={}; source_map={}; reviews={}
    for cue in original_cues:
        target,chinese=partition(cue,layout)
        sentences=proof[cue.id]
        require(isinstance(sentences,list) and sentences,f'双语组 {cue.id} 缺逐句依据')
        sequence=[]; seen_target=[]; seen_chinese=[]; sources=[]
        previous=cue.start
        for sentence in sentences:
            require(isinstance(sentence,dict) and sentence.get('one_sentence') is True
                    and sentence.get('bilingual_match') is True
                    and isinstance(sentence.get('evidence'),str) and sentence['evidence'].strip(),
                    f'双语组 {cue.id} 缺本句对应证据')
            labels = (sentence.get('target'),sentence.get('chinese'))
            require(all(isinstance(lines,list) and lines and all(isinstance(v,str) and v.strip() and '\n' not in v and '\r' not in v
                        for v in lines) for lines in labels),f'双语组 {cue.id} 缺双语正文')
            hint=sentence.get('hint_ms')
            require(isinstance(hint,list) and len(hint)==2 and all(type(v) is int for v in hint)
                    and previous<=hint[0]<hint[1]<=cue.end, f'双语组 {cue.id} 缺顺序有效的句子时间提示')
            previous=hint[1]
            ids=sentence.get('source_ids')
            require(isinstance(ids,list) and ids and all(isinstance(i,str) and i.isdigit() for i in ids),
                    f'双语组 {cue.id} 缺对应的二号字幕条目')
            sources.extend(ids)
            seen_target.extend(labels[0]); seen_chinese.extend(labels[1])
            ident=str(len(rows)+len(sequence)+1)
            sequence.append(replace(cue,id=ident,start=hint[0],end=hint[1],lines=tuple(labels[0]+labels[1])))
            counts[ident]=len(labels[0]); source_map[ident]=ids
            reviews[ident]={key:sentence[key] for key in ('one_sentence','bilingual_match','evidence')}
        require(plain(seen_target)==plain(target) and plain(seen_chinese)==plain(chinese),
                f'双语组 {cue.id} 拆句改变了审定正文或顺序')
        require(sources==segment['source_ids_by_cue'][cue.id],
                f'双语组 {cue.id} 拆句遗漏、重复或错配二号字幕条目')
        rows.extend(sequence)
    return serialize(rows),counts,source_map,reviews
