"""Literal, pinned Text+ stroke/shadow inputs from supplied title resources."""
import json
import math
import re

SCALARS=('Enabled2','Enabled3','Opacity2','Opacity3','Thickness2','Red2','Green2','Blue2','Alpha2',
         'Red3','Green3','Blue3','Alpha3','ElementShape2','ElementShape3','Softness2','Softness3','SoftnessX2','SoftnessY2','SoftnessX3','SoftnessY3')
VECTORS=('Offset2','Offset3')


def patterns():
    from fine_flying_titles import NUM
    return {**{k:NUM for k in SCALARS},**{k:rf'\{{\s*{NUM}\s*,\s*{NUM}\s*\}}' for k in VECTORS}}


def read(block):
    from fine_flying_titles import NUM, require
    out={}
    for key,pattern in patterns().items():
        if not re.search(r'\b'+key+r'\s*=\s*Input\b',block):continue
        hit=re.search(r'\b'+key+r'\s*=\s*Input\s*\{\s*Value\s*=\s*('+pattern+r')\s*,?\s*\}',block)
        require(hit,'文字描边／阴影须为明确数值：'+key)
        value=[float(x) for x in re.findall(NUM,hit[1])] if key in VECTORS else float(hit[1])
        require(all(math.isfinite(x) and abs(x)<=100 for x in (value if isinstance(value,list) else [value])),'文字效果数值超出模板范围')
        out[key]=value
    return out


def apply(block, values):
    for key,value in values.items():
        if key not in patterns():raise ValueError('不支持的文字效果字段')
        literal='{ '+', '.join(map(str,value))+' }' if isinstance(value,list) else str(value)
        block,n=re.subn(r'(\b'+key+r'\s*=\s*Input\s*\{\s*Value\s*=\s*)'+patterns()[key],lambda m:m[1]+literal,block)
        if not n:block=block.replace('Inputs = {','Inputs = {\n'+key+' = Input { Value = '+literal+' },',1)
    return block


def strip(block):
    for key,pattern in patterns().items():
        block=re.sub(r'\b'+key+r'\s*=\s*Input\s*\{\s*Value\s*=\s*'+pattern+r'\s*,?\s*\}\s*,?', '',block)
    return block


def verify(actual,expected):
    from fine_flying_titles import require
    got,want=read(actual),read(expected)
    # Explicit source values must survive. This remains strict when a native
    # exporter omits a value whose effective default has not been verified.
    require(set(got)==set(want),'文字描边／阴影字段与采用模板不符')
    for key,value in want.items():
        a,b=got[key],value
        equal=all(math.isclose(x,y,abs_tol=1e-7) for x,y in zip(a,b)) if isinstance(value,list) else math.isclose(a,b,abs_tol=1e-7)
        require(equal,'文字描边／阴影回读不符：'+key)
