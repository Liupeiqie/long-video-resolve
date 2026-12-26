"""Local speech probabilities plus an optional registered sound-event classifier.

Model execution is never an alignment/content-accuracy pass and never authorizes a cut.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import wave

import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import require, load
from delivery_plan import bound_file, record


def silero_v6(pcm_path, model_path, *, ffmpeg='ffmpeg'):
    import numpy as np
    import onnxruntime as ort
    with TemporaryDirectory() as tmp:
        wav=Path(tmp)/'mono.wav'
        result=subprocess.run([ffmpeg,'-v','error','-nostdin','-i',str(pcm_path),'-vn','-ar','16000',
                               '-ac','1','-c:a','pcm_s16le',str(wav)],capture_output=True,timeout=120)
        require(result.returncode==0,'本机 VAD 音频解码失败：'+result.stderr.decode(errors='replace')[-500:])
        with wave.open(str(wav),'rb') as stream:
            audio=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2').astype(np.float32)/32768
    options=ort.SessionOptions();options.intra_op_num_threads=1;options.inter_op_num_threads=1
    session=ort.InferenceSession(str(model_path),sess_options=options,providers=['CPUExecutionProvider'])
    require({x.name for x in session.get_inputs()}=={'input','h','c'},'仅支持已声明的 Silero v6 本地 ONNX 接口')
    h=np.zeros((1,1,128),dtype=np.float32);c=h.copy();context=np.zeros(64,dtype=np.float32);rows=[]
    for offset in range(0,len(audio),512):
        samples=audio[offset:offset+512];samples=np.pad(samples,(0,512-len(samples)))
        x=np.concatenate((context,samples)).reshape(1,576)
        probs,h,c=session.run(None,{'input':x,'h':h,'c':c});context=samples[-64:]
        rows.append({'start_ms':offset/16,'end_ms':min(offset+512,len(audio))/16,
                     'speech_probability':float(probs.reshape(-1)[0])})
    return rows


def analyze(root, handoff, snapshot, review, config, *, provenance='resolve-sdk-live'):
    from resolve_revision import fingerprint
    require(snapshot.get('provenance')==provenance and snapshot['fingerprint']==fingerprint(snapshot)
            and snapshot['project_id']==handoff['binding']['project_id'],
            '音频分析需要当前时间线快照')
    binding={'handoff_id':handoff['handoff_id'],'language':handoff['language'],'project_id':snapshot['project_id'],
             'timeline_id':snapshot['timeline_id'],'timeline_revision':snapshot['fingerprint']}
    require(review.get('binding')==binding and set(review.get('tracks',{}))=={'A1','A2'},'音频分析轨道或修订不符')
    model=bound_file(config['vad_model']);result={'policy':'fine-audio-evidence-v1','binding':binding,
        'status':'pending-event-classifier','vad_model':record(model),'tracks':{},'deletion_authorized':False,
        'frame_rate':snapshot['settings']['timelineFrameRate'],
        'analysis_regions':review.get('analysis_regions',[review['main_frames']])}
    for label,track in review['tracks'].items():
        require(track.get('source')=='current-timeline-isolated-track','仅分析当前时间线的独立轨道 PCM')
        require(track.get('frames')==review.get('main_frames'),'分析轨道必须覆盖同版正片区间')
        from fractions import Fraction
        with wave.open(str(bound_file(track['pcm'])),'rb') as stream:
            expected=round(Fraction((track['frames'][1]-track['frames'][0])*stream.getframerate(),
                                    Fraction(str(snapshot['settings']['timelineFrameRate']).split()[0])))
            require(abs(stream.getnframes()-expected)<=1,'PCM 时长与当前帧区间不符')
        pcm=bound_file(track['pcm']);rows=silero_v6(pcm,model,ffmpeg=config.get('ffmpeg','ffmpeg'))
        result['tracks'][label]={'pcm':track['pcm'],'frames':track['frames'],'speech_probabilities':rows}
    # This contract accepts existing local sound-event tools without confusing
    # their stdout, confidence or VAD result with verified pronunciation accuracy.
    adapter=config.get('event_adapter')
    if adapter:
        require(isinstance(adapter.get('argv'),list) and adapter['argv'] and Path(adapter['argv'][0]).is_absolute()
                and all(any(token in arg for arg in adapter['argv']) for token in ('{input}','{output}')),
                '声音分类适配器须为本地绝对命令及 input/output 占位符')
        root=Path(root);root.mkdir(parents=True,exist_ok=True)
        request=root/'audio-classifier-input.json';output=root/'audio-classifier-output.json'
        request.write_text(json.dumps(result,ensure_ascii=False))
        argv=[s.replace('{input}',str(request)).replace('{output}',str(output)) for s in adapter['argv']]
        with (root/'audio-classifier.log').open('ab') as log:
            subprocess.run(argv,stdin=subprocess.DEVNULL,stdout=log,stderr=log,timeout=adapter.get('timeout',300),check=True)
        classes=load(output)
        require(classes.get('binding')==binding and classes.get('tracks')=={k:v['pcm'] for k,v in review['tracks'].items()}
                and isinstance(classes.get('regions'),list),'声音分类输出未绑定同版实音轨')
        result['classification']=record(output)
        result['status']='classifier-ran-pending-local-validation'
    result['limitation']='语音概率及分类是线索；呼吸、底噪、笑声、掌声与真实讲话须有同版样例校准及声画内容核查。'
    return result
