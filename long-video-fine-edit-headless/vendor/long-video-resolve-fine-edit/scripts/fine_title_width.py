"""Measure visible main-title pixels from a bound full-frame Resolve alpha matte."""
import struct
import subprocess

from course_plan import load, require, sha
from delivery_plan import bound_file, record

COURSE_KINDS = {'target_course','chinese_course'}
MATTE_SOURCE = 'resolve-main-line-only-transparent'


def pixel_width(path, dimensions, split_y=None):
    width,height = dimensions
    with path.open('rb') as f:
        header=f.read(29)
    require(len(header)==29 and header[:16]==b'\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR'
            and struct.unpack('>II',header[16:24])==(width,height)
            and header[24]==8 and header[25] in (4,6), '实图须为时间线全画幅、8-bit 有 Alpha 的 PNG，不能裁切或用扁平截图')
    try:
        result=subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','1','-i',str(path),
                               '-frames:v','1','-f','rawvideo','-pix_fmt','rgba','-'],
                              capture_output=True,check=True,timeout=25)
    except (OSError,subprocess.SubprocessError) as exc:
        raise ValueError('无法通过本机 FFmpeg 读取实际 PNG Alpha；无有效宽度证据') from exc
    require(len(result.stdout)==4*width*height,'无法读出实图的全画幅 Alpha 像素')
    alpha=result.stdout[3::4]
    def band(top,bottom):
        left=width; right=-1
        for y in range(top,bottom):
            row=alpha[y*width:(y+1)*width]
            occupied=row.strip(b'\0')
            if occupied:
                x=len(row)-len(row.lstrip(b'\0'))
                left=min(left,x)
                right=max(right,x+len(occupied)-1)
        require(0<right-left+1<width and alpha.find(b'\0')!=-1,
                '实图没有可测独立标题像素，或包含贯穿全画幅的前景/背景')
        require(left>0 and right<width-1,'主标题触到左右画幅边缘，可能已裁切，不能通过')
        return right-left+1,[left,right+1]
    if split_y is None:
        return band(0,height)
    require(type(split_y) is int and 0<split_y<height-1
            and not alpha[split_y*width:(split_y+1)*width].strip(b'\0'),
            '两行实图须在完整字形之间提供透明分界，不可切开字形')
    return [band(0,split_y),band(split_y+1,height)]


def evaluate_width(plan_path,journal_path,review_path,*, expected=None):
    plan,journal,review=(load(p) for p in (plan_path,journal_path,review_path))
    key=sha(plan_path)
    binding=plan['binding']
    dimensions=plan['dimensions']
    require(isinstance(dimensions,list) and len(dimensions)==2 and
            all(type(x) is int and 1<=x<=8192 for x in dimensions),'飞标画幅无效')
    require(journal.get('status')=='saved' and journal.get('plan_sha256')==key
            and not journal.get('pending') and journal.get('fingerprint')
            and set(journal.get('items',{}))=={str(c['frames'][0]) for c in plan['clips']},
            '缺本次飞标已保存、完整回读的写入记录')
    revision=journal['fingerprint']
    check_binding={'handoff_id':binding['handoff_id'],'timeline_id':binding['timeline_id'],
                   'project_id':binding['project_id'],'language':binding['language'],'timeline_revision':revision,'dimensions':dimensions}
    require(review.get('binding')==check_binding and review.get('plan_sha256')==key,
            '飞标宽度证据未绑定同工程、时间线修订、使用计划和分辨率')
    if expected:
        require(all(check_binding.get(k)==v for k,v in expected.items()),'飞标宽度证据不是当前交付修订')
    kinds={row['kind'] for row in plan['clips']} & COURSE_KINDS
    samples=review.get('samples',{})
    require(kinds and isinstance(samples,dict) and set(samples)==kinds,
            '每个实际出现的课程主标题都须有实际可见像素证据')
    title_texts=load(bound_file(plan['inputs']['review']))['text']
    records={}
    for kind,sample in samples.items():
        frame=sample.get('frame')
        require(sample.get('source')==MATTE_SOURCE and sample.get('comp_sha256')==plan['comp_hashes'][kind]
                and type(frame) is int and any(c['kind']==kind and c['frames'][0]<=frame<c['frames'][1] for c in plan['clips'])
                and sample.get('main_line_only') is True and sample.get('settled_static_layout') is True
                and isinstance(sample.get('evidence'),str) and sample['evidence'].strip(),
                f'{kind} 缺保留原字号/位置、隐藏固定角标及其它层、且该主标题完全展开的实图依据')
        matte=bound_file(sample['matte'])
        line_count=len(title_texts[kind]['topic'].splitlines())
        split=sample.get('line_split_y')
        require((line_count==1 and split is None) or (line_count==2 and type(split) is int),
                f'{kind} 的实图逐行分界与原计划的标题行数不符')
        result=pixel_width(matte,dimensions,split)
        bands=result if line_count==2 else [result]
        lines=[{'line':i,'width_px':width,'visible_x':x,'over_px':max(0,width-dimensions[0]//3),
                'passed':3*width<=dimensions[0]} for i,(width,x) in enumerate(bands,1)]
        largest=max(lines,key=lambda row:row['width_px'])
        records[kind]={'width_px':largest['width_px'],'visible_x':largest['visible_x'],
                       'limit_px':dimensions[0]//3,'lines':lines,
                       'passed':all(line['passed'] for line in lines),'frame':frame,'matte':record(matte)}
    labels={'target_course':'目标语课程飞标','chinese_course':'中文课程飞标'}
    failures=[f"{labels[k]} 第 {l['line']} 行实际可见宽度 {l['width_px']} px，限 {v['limit_px']} px，"
              f"超 {l['over_px']} px。保留随堂译稿提供的飞标文案并报告，不自动缩字或改写。"
              for k,v in records.items() for l in v['lines'] if not l['passed']]
    return {'status':'passed' if not failures else 'blocked','binding':check_binding,
            'plan':record(plan_path,key),'journal':record(journal_path),'review':record(review_path),
            'measured':records,'reasons':failures}


def check_receipt(receipt, expected):
    actual=evaluate_width(*(bound_file(receipt[key]) for key in ('plan','journal','review')),expected=expected)
    require(actual==receipt,'飞标主标题宽度回执与当前可见像素证据不一致')
    require(actual['status']=='passed','；'.join(actual['reasons']) or '飞标实际主标题宽度未通过')
