"""Transcribe a local prepared audio window as machine evidence, with no implicit model download."""
import argparse
import json
import os
from pathlib import Path
import subprocess

import numpy as np

from course_plan import require,sha
from course_workflow import write

try:
    from ffmpeg_env import ffmpeg_bin as _ffmpeg_bin
except ImportError:
    def _ffmpeg_bin() -> str:
        return (os.environ.get('LV_FFMPEG_BIN') or '').strip() or 'ffmpeg'

_MODEL_CACHE = {}


def find_local_whisper_model():
    """Return an existing local Faster Whisper snapshot directory (never downloads)."""
    hub_roots = []
    if os.environ.get('HF_HUB_CACHE'):
        hub_roots.append(Path(os.environ['HF_HUB_CACHE']))
    if os.environ.get('HF_HOME'):
        hub_roots.append(Path(os.environ['HF_HOME']) / 'hub')
    hub_roots.append(Path.home() / '.cache' / 'huggingface' / 'hub')
    for root in hub_roots:
        if not root.is_dir():
            continue
        for repo in ('models--Systran--faster-whisper-small', 'models--Systran--faster-whisper-base',
                     'models--Systran--faster-whisper-medium', 'models--Systran--faster-whisper-tiny'):
            snaps = root / repo / 'snapshots'
            if not snaps.is_dir():
                continue
            for snap in sorted(snaps.iterdir()):
                if snap.is_dir() and (snap / 'model.bin').exists():
                    return snap.resolve()
    return None


def decode_audio_16k(path):
    """Decode local audio with ffmpeg into 16 kHz mono float32 PCM, avoiding PyAV version drift."""
    raw=subprocess.run(
        [_ffmpeg_bin(),'-nostdin','-v','error','-xerror','-i',str(path),
         '-vn','-sn','-ac','1','-ar','16000','-f','f32le','pipe:1'],
        capture_output=True,check=True,timeout=120
    ).stdout
    samples=np.frombuffer(raw,dtype='<f4').copy()
    require(samples.size>0,'Decoded audio window is empty')
    return samples


def transcribe_audio(audio_path, model_dir, *, language=None, offset_seconds=0.0):
    """Transcribe a local audio file using a cached local Faster Whisper model (offline only)."""
    audio = Path(audio_path).resolve(strict=True)
    model = Path(model_dir).resolve(strict=True)
    require(model.is_dir() and (model / 'model.bin').exists(), 'Provide a local Faster Whisper model directory')
    key = str(model)
    engine = _MODEL_CACHE.get(key)
    if engine is None:
        from faster_whisper import WhisperModel
        engine = WhisperModel(key, device='cpu', compute_type='int8', local_files_only=True)
        _MODEL_CACHE[key] = engine
    samples = decode_audio_16k(audio)
    segments, info = engine.transcribe(samples, language=language, beam_size=3, vad_filter=True)
    rows = [{'start': round(s.start, 3), 'end': round(s.end, 3),
             'start_seconds': round(offset_seconds + s.start, 3),
             'end_seconds': round(offset_seconds + s.end, 3),
             'text': s.text.strip()} for s in segments]
    return {
        'language': info.language,
        'language_probability': round(float(info.language_probability), 4),
        'segments': rows,
    }


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--audio',type=Path,required=True)
    p.add_argument('--model',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--language');p.add_argument('--offset-seconds',type=float,default=0)
    a=p.parse_args();audio=a.audio.resolve(strict=True);model=a.model.resolve(strict=True)
    res=transcribe_audio(audio,model,language=a.language,offset_seconds=a.offset_seconds)
    rows=[{'start_seconds':r['start_seconds'],'end_seconds':r['end_seconds'],'text':r['text']} for r in res['segments']]
    result={'method':'ASR estimate','audio':{'path':str(audio),'sha256':sha(audio)},'model':str(model),
            'language':res['language'],'language_probability':res['language_probability'],'segments':rows,
            'actual_listening_pass':False,'boundary_verified':False}
    a.output.parent.mkdir(parents=True,exist_ok=True)
    write(a.output,result);print(json.dumps(result,ensure_ascii=False))


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'asr_evidence.py')
