"""User-standard fixed Chinese typography, shared by every language title pack."""
from pathlib import Path
import json
import math
import hashlib

SPEC=Path(__file__).resolve().parents[1]/'assets/language-styles/zh/flying-title-fixed.json'


def fixed_spec():
    data=json.loads(SPEC.read_text())
    if data.get('policy')!='fixed-chinese-flying-title-v2-user-standard':raise ValueError('中文飞标固定底板版本无效')
    return data


def spec_sha():return hashlib.sha256(SPEC.read_bytes()).hexdigest()


def fixed_roles(kind):
    styles=fixed_spec()['styles']
    if kind=='speaker':return {'chinese_name':styles['speaker']}
    if kind=='chinese_course':return {k:styles[k] for k in ('topic','venue','date')}
    return {}


def validate_fixed(profile):
    from course_plan import require
    require(profile.get('fixed_chinese_style_sha256')==spec_sha(),'中文固定底板版本已变化，重新读取当前模板')
    for kind in ('speaker','chinese_course'):
        for key,fixed in fixed_roles(kind).items():
            actual=profile['styles'][kind][key]
            for name,wanted in fixed.items():
                if kind=='chinese_course' and key=='topic' and name=='tracking':
                    require(type(actual.get(name)) in (int,float) and 1<=actual[name]<=3,
                            '中文课名只可在固定字号下适量调整字距')
                    continue
                value=actual.get(name,1 if name in ('tracking','word_spacing') else 0 if name=='h_justify' else None)
                same=(type(value) in (int,float) and math.isclose(value,wanted,abs_tol=1e-10)) if type(wanted) in (int,float) else value==wanted
                require(same,f'{kind}/{key} 中文 {name} 须按用户固定样式，不能随语种或等宽目标改动')

    # The two Chinese notice rows are immutable template text, not editable profile roles.
    import fine_flying_titles as f
    source=Path(profile['templates']['chinese_course']['path']).read_text()
    for idx in (4,5):
        actual=f.read_inputs(f.kind_blocks(source)[idx][2]);wanted=fixed_spec()['styles']['ai_notice']
        require(actual['font']==wanted['font'] and actual['style']==wanted['style']
                and math.isclose(actual['size'],wanted['size'],abs_tol=1e-10),
                '中文 AI 说明须为微软雅黑 Light 19 的固定模板样式')
