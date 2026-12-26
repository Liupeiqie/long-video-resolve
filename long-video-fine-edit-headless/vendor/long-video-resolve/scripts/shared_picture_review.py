"""Cached silent entry/candidate/exit previews for the few unresolved picture joins."""
from pathlib import Path
from tempfile import TemporaryDirectory
import os

from course_plan import load,require
from delivery_plan import adopt,bound_file,record
from scene_detection import identity,probe,ffmpeg,run
from resolve_revision import digest
from course_runner import run_lock


def basis(context,hint,rate):
    from fractions import Fraction
    width=max(1,round(Fraction(rate)));a,b=hint['scene_frames'];left=hint['left_source_frame']+1;right=hint['right_source_frame']
    return {'policy':'native-picture-join-preview-v1','source_path':context['source_path'],
            'source_identity':context['source_identity'],'rate':str(Fraction(rate)),
            'ranges':[[max(a,left-width),left],hint['source_frames'],[right,min(b,right+width)]]}


def prepare(run_directory,context,hints,rate):
    root=Path(run_directory)/'shared-padding'/'picture-review-media';results=[];source=None
    require(identity(Path(context['source_path']))==context['source_identity'],'原片身份变化，不复用补画审查片')
    for hint in hints:
        key=basis(context,hint,rate);directory=root/digest(key);receipt=directory/'receipt.json'
        directory.mkdir(parents=True,exist_ok=True)
        with run_lock(directory/'.review.lock',wait=True):
            if receipt.is_file():
                saved=load(receipt);require(saved['basis']==key,'补画审查缓存来源冲突')
                video=bound_file(saved['preview'])
            else:
                if source is None:
                    source=probe(Path(context['source_path']))
                    require(source['identity']==context['source_identity'] and source['rate']==key['rate']
                            and source['frames']==context['movie_frames'],'局部补画原片帧网格或缓存身份不符')
                directory.mkdir(parents=True,exist_ok=True)
                with TemporaryDirectory(dir=directory) as temporary:
                    tmp=Path(temporary)
                    for index,(a,b) in enumerate(key['ranges']):
                        require(a<b,'补画接头缺少连续画面，不能用静帧替代')
                        ffmpeg(source,a,b,'scale=960:-2:flags=fast_bilinear,setpts=PTS-STARTPTS',1,
                               ['-an','-sn','-c:v','libx264','-preset','ultrafast','-crf','23','-pix_fmt','yuv420p',str(tmp/f'part{index}.mp4')])
                    listing=tmp/'parts.txt';listing.write_text(''.join(f'file part{i}.mp4\n' for i in range(3)))
                    output=tmp/'preview.mp4'
                    run(['ffmpeg','-v','error','-nostdin','-n','-f','concat','-safe','1','-i',str(listing),
                         '-map','0:v:0','-an','-sn','-c','copy',str(output)],60)
                    video=directory/'preview.mp4'
                    if video.exists():require(video.read_bytes()==output.read_bytes(),'补画审查片并发内容冲突')
                    else:os.link(output,video)
                require(identity(Path(context['source_path']))==context['source_identity'],'准备局部补画期间原片变化')
                adopt(receipt,{'basis':key,'preview':record(video),'audio':False,'full_source_scan':False})
        results.append({**hint,'preview':record(video),'review_media':record(receipt)})
    return results


def validate(plan):
    for entry in plan['entries']:
        for picture in entry['pictures']:
            matches=[r for r in plan['picture_reviews'] if r.get('confirmed') is True and all(
                r.get(k)==picture[k] for k in ('point_id','source_frames','source_path','context_sha256',
                                               'left_source_frame','right_source_frame'))]
            require(len(matches)==1 and matches[0].get('review_media'),'采用补画缺少同版动态接头审查片')
            receipt=load(bound_file(matches[0]['review_media']))
            require(receipt['basis']==basis(plan['context'],picture,plan['rate']) and receipt.get('audio') is False,
                    '补画审查片不是本次同镜头的接入/接出，不能用旧截图或其他片段替代')
            bound_file(receipt['preview'])
