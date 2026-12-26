"""Local AudioSet event scores; proposals only, never verified deletion decisions."""
from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from fractions import Fraction
import hashlib
import json
import subprocess
import sys
import wave

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import load,require
from delivery_plan import bound_file,record


def classify(request, model_dir, *, ffmpeg='ffmpeg'):
    import numpy as np
    import onnxruntime as ort
    from transformers import ASTFeatureExtractor
    folder=Path(model_dir);receipt=load(folder/'cache-receipt.json')
    for name,entry in receipt['files'].items():
        require(Path(name).name==name,'分类模型缓存文件越界')
        require(hashlib.sha256((folder/name).read_bytes()).hexdigest()==entry['sha256'],'分类模型缓存校验失败')
    labels=load(folder/'config.json')['id2label']
    extractor=ASTFeatureExtractor.from_pretrained(str(folder),local_files_only=True)
    options=ort.SessionOptions();options.intra_op_num_threads=2;options.inter_op_num_threads=1
    session=ort.InferenceSession(str(folder/'model_quantized.onnx'),sess_options=options,providers=['CPUExecutionProvider'])
    require([x.name for x in session.get_inputs()]==['input_values'],'分类模型输入结构不符')
    rate=Fraction(str(request['frame_rate']).split()[0]);regions=[]
    for label,track in request['tracks'].items():
        pcm=bound_file(track['pcm']);main=track['frames']
        for a,b in request['analysis_regions']:
            require(type(a) is int and type(b) is int and main[0]<=a<b<=main[1],'声音分类候选越过当前实际轨道')
            # Ten-second non-overlapping windows bound inference cost on long waits.
            step=max(1,int(rate*10))
            for left in range(a,b,step):
                right=min(b,left+step);duration=float(Fraction(right-left,rate))
                with TemporaryDirectory() as tmp:
                    output=Path(tmp)/'region.wav'
                    proc=subprocess.run([ffmpeg,'-v','error','-nostdin','-ss',str(float(Fraction(left-main[0],rate))),
                        '-i',str(pcm),'-t',str(duration),'-ar','16000','-ac','1','-c:a','pcm_s16le',str(output)],
                        capture_output=True,timeout=120)
                    require(proc.returncode==0,'声音分类局部解码失败')
                    with wave.open(str(output),'rb') as stream:
                        audio=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2').astype(np.float32)/32768
                require(len(audio)>0,'声音分类候选没有实际采样')
                if len(audio)<400:audio=np.pad(audio,(0,400-len(audio)))
                features=extractor(audio,sampling_rate=16000,return_tensors='np')['input_values'].astype(np.float32)
                logits=session.run(None,{'input_values':features})[0][0]
                scores=1/(1+np.exp(-np.clip(logits,-50,50)))
                top=np.argsort(scores)[-8:][::-1]
                focused={name:float(scores[int(i)]) for i,name in labels.items()
                         if name in {'Speech','Male speech, man speaking','Female speech, woman speaking',
                                     'Child speech, kid speaking','Speech synthesizer','Breathing',
                                     'Laughter','Applause','Chant','Gasp','Crying, sobbing','Sigh'}}
                regions.append({'track':label,'frames':[left,right],
                    'top_events':[{'label':labels[str(int(i))],'score':float(scores[i])} for i in top],
                    'focused_scores':focused,'audio_class':None,
                    'status':'scored-pending-content-review','short_window':duration<1})
    return {'policy':'fine-ast-events-v1','binding':request['binding'],
            'tracks':{k:v['pcm'] for k,v in request['tracks'].items()},'regions':regions,
            'model_cache':record(folder/'cache-receipt.json'),'status':'classifier-ran-pending-local-validation',
            'speech_boundary_checked':False,'deletion_authorized':False,
            'note':'Multi-label scores are not calibrated probabilities or deletion authority. Short windows need surrounding content evidence.'}


def main():
    p=ArgumentParser(description=__doc__);p.add_argument('--input',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--model-dir',type=Path,required=True)
    p.add_argument('--ffmpeg',default='ffmpeg');a=p.parse_args()
    result=classify(load(a.input),a.model_dir,ffmpeg=a.ffmpeg)
    a.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':main()
