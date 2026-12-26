#!/usr/bin/env python3
"""Collect local audio evidence for the full source, or extract a dynamic review clip."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import wave
import math
import time

from course_plan import check_source, load, publish, require, sha,merge_ranges

try:
    from ffmpeg_env import ffmpeg_bin as _ffmpeg_bin, record_hw_fallback as _record_hw_fallback
except ImportError:
    def _ffmpeg_bin() -> str:
        return (os.environ.get('LV_FFMPEG_BIN') or '').strip() or 'ffmpeg'

    def _record_hw_fallback(kind: str, reason: str, *, emit_stderr: bool = True) -> None:
        if emit_stderr:
            print(f'[speech_evidence] hw_fallback kind={kind} reason={reason}', file=sys.stderr)

RATE = 16000
LANGUAGE_POLICY='separate-source-languages-v1'


def language_code(value):
    aliases={'藏语':'bo','tib':'bo','bod':'bo','英语':'en','中文':'zh','汉语':'zh','普通话':'zh-CN'}
    return aliases.get(value,value).lower().replace('_','-') if isinstance(value,str) else None


def language_context(course,review=None):
    """Target language and script are never evidence of the spoken language."""
    from resolve_revision import digest
    manifest=load(course);declared=manifest.get('source_languages',{})
    override=load(review) if review and review.is_file() else {}
    incoming=override.get('source_languages',override);languages={};pending=[]
    for role in ('lecturer','interpreter','subtitle'):
        def normalize(value,origin):
            if isinstance(value,str):value={'code':value,'confirmed':True,'evidence':origin}
            value=value if isinstance(value,dict) else {}
            code=language_code(value.get('code'))
            return {'code':code,'confirmed':value.get('confirmed') is True and bool(value.get('evidence')) and code not in (None,'unknown','und'),
                    'evidence':value.get('evidence')}
        original=normalize(declared.get(role),'本课程 source_languages 清单')
        chosen=normalize(incoming[role],'本轮局部原声/清单确认') if role in incoming else original
        if (original['confirmed'] and chosen['confirmed'] and original['code']!=chosen['code']
                and not override.get('correction_reason')):
            chosen={**chosen,'confirmed':False}
            pending.append({'kind':'language_conflict','role':role,'reason':'清单与本轮语种冲突，需原声依据及 correction_reason'})
        if not chosen['confirmed']:pending.append({'kind':'source_language','role':role,'reason':'分别确认主讲、口译、原字幕语；不从中文字幕或目标语推断原声'})
        languages[role]=chosen
    facts={role:{k:row[k] for k in ('code','confirmed')} for role,row in languages.items()}
    return {'policy':LANGUAGE_POLICY,'languages':languages,'pending':pending,'signature':digest(facts)}


def language_conflicts(bundle,context):
    """Optional observed audio labels must agree with the actual speaking role."""
    from speech_junctions import artifact
    cache={};pending=[]
    for turn in bundle.get('turns',[]):
        ref=turn.get('evidence',{}).get('audio');role=turn.get('speaker')
        if ref not in bundle.get('evidence_files',{}) or role not in ('lecturer','interpreter'):continue
        if ref not in cache:cache[ref]=artifact(bundle,ref,'raw_audio_analysis')
        actual=cache[ref].get('spoken_language')
        if actual and language_code(actual)!=context['languages'][role]['code']:
            pending.append({'kind':'subtitle_audio_mismatch','source_frames':[turn['start'],turn['end']],
                            'reason':'实际原声语种与该说话人语种记录不一致；不能套用字幕语或目标语'})
    return pending


def _atomic(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as handle:
        temporary=Path(handle.name);handle.write(data)
    try:os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)


def _json(data):return (json.dumps(data,ensure_ascii=False,indent=2)+'\n').encode()


def prepare_pictures(source,run,frames,*,materialize=True):
    """Cache requested native-frame samples only; never scan the whole source."""
    from resolve_revision import digest
    fps=Fraction(source['rate']);frames=sorted(set(frames))
    require(all(type(f) is int and 0<=f<source['frames'] for f in frames),'画面请求超出源帧')
    directory=run/'evidence-picture';pictures={};missing=[];hits=0
    for frame in frames:
        key=digest([source,frame,'frame-sample-480-v2-midpoint-seek']);image=directory/(key+'.jpg');receipt=directory/(key+'.json')
        valid=False
        if image.is_file() and receipt.is_file():
            old=load(receipt);valid=old.get('key')==key and old.get('sha256')==sha(image)
        if valid:
            pictures[frame]={'frame':frame,'path':str(image),'sha256':old['sha256']};hits+=1
        else:missing.append((frame,key,image,receipt))
    # Consecutive frames at a candidate cut share one seek; unrelated windows stay local.
    batches=[]
    for item in missing:
        if batches and item[0]==batches[-1][-1][0]+1 and len(batches[-1])<5:batches[-1].append(item)
        else:batches.append([item])
    if materialize and missing:
        directory.mkdir(parents=True,exist_ok=True)
        use_vt=(sys.platform=='darwin' and os.environ.get('LV_DISABLE_HW_DECODE')!='1'
                and int(source.get('frames',0) or 0)>=1500)
        def _extract_batch(batch):
            out=[]
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                pattern=Path(tmp)/'%03d.jpg'
                seek=str(float(max(Fraction(0),(Fraction(batch[0][0])-Fraction(1,2))/fps)))
                extracted=False
                if use_vt:
                    try:
                        ffmpeg('-hwaccel','videotoolbox','-ss',seek,'-i',source['path'],
                               '-an','-sn','-frames:v',len(batch),'-vf','scale=480:-2','-fps_mode','passthrough',
                               '-start_number',0,pattern,timeout=60)
                        extracted=all((Path(tmp)/f'{i:03d}.jpg').is_file() for i in range(len(batch)))
                    except (subprocess.SubprocessError,OSError) as exc:
                        _record_hw_fallback('vt_decode_prepare_pictures',f'{type(exc).__name__}: {exc}')
                        extracted=False
                if not extracted:
                    ffmpeg('-threads',1,'-ss',seek,'-i',source['path'],
                           '-an','-sn','-threads',1,'-frames:v',len(batch),'-vf','scale=480:-2','-fps_mode','passthrough',
                           '-start_number',0,pattern,timeout=60)
                for i,(frame,key,image,receipt) in enumerate(batch):
                    raw=(Path(tmp)/f'{i:03d}.jpg').read_bytes()
                    require(raw.startswith(b'\xff\xd8') and raw.endswith(b'\xff\xd9'),'局部原画样本缺失或不是JPEG')
                    _atomic(image,raw);checksum=sha(image);_atomic(receipt,_json({'key':key,'sha256':checksum}))
                    out.append((frame,{'frame':frame,'path':str(image),'sha256':checksum}))
            return out
        workers=min(8 if use_vt else 6,len(batches))
        if workers>1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for rows in pool.map(_extract_batch,batches):
                    for frame,entry in rows:pictures[frame]=entry
        else:
            for frame,entry in _extract_batch(batches[0]):pictures[frame]=entry
    return pictures,{'cache_hits':hits,'extracted':len(missing) if materialize else 0,
                     'decode_calls':len(batches) if materialize else 0,'full_source_scan':False}


def prepare_scene_pictures(course,run,scan,*,materialize=True):
    source=load(course)['source'];points=[0,*[r['frame'] for r in scan['candidates']],source['frames']]
    frames=set();rows=[]
    for a,b in zip(points,points[1:]):
        chosen=sorted({max(0,a-1),a,min(source['frames']-1,a+1),(a+b)//2})
        frames.update(chosen);rows.append({'source_frames':[a,b],'candidate_frame':a,'picture_frames':chosen})
    pictures,stats=prepare_pictures(source,run,frames,materialize=materialize)
    for row in rows:row['picture']=[pictures[f] for f in row.pop('picture_frames') if f in pictures]
    return {'course_sha256':sha(course),'scan_sha256':__import__('resolve_revision').digest(scan),
            'windows':rows,'preparation':stats,'scope':'candidate-boundary-and-shot-samples; not continuous-picture approval'}


def prepare_windows(course,run,index,baseline,context,bundles=(),*,materialize=True,with_picture=False,current_index_sha256=None):
    """Batch only unresolved source windows. Does not decide or authorize cuts."""
    from interpretation_review import reusable_findings,covers
    from resolve_revision import digest,remaining
    started=time.monotonic();manifest=load(course);source=manifest['source'];fps=Fraction(source['rate'])
    require(index['course_sha256']==sha(course),'争议窗口来自其他课程')
    if current_index_sha256 is None:
        path=run/'interpretation-candidates.json'
        if path.is_file() and load(path)==index:current_index_sha256=sha(path)
    reused=[];rejected=[];local_pending=[];registered_windows={}
    for bundle in bundles:
        reused.extend(reusable_findings(index,bundle,baseline['fingerprint'],context,rejected=rejected,
                                       current_index_sha256=current_index_sha256))
        local_pending.extend(bundle.get('local_review_pending',[]))
        if (bundle.get('baseline_fingerprint')==baseline['fingerprint'] and not context.get('pending')
                and bundle.get('source_languages_signature',context['signature'])==context['signature']):
            for window in bundle.get('registered_review_windows',[]):
                if (window.get('course_sha256')==sha(course)
                        and window.get('baseline_fingerprint')==baseline['fingerprint']):
                    registered_windows[digest(window)]=window
    unique={(tuple(r['source_frames']),r['outcome'],r.get('verified_speaker')):r for r in reused}
    reused=sorted(unique.values(),key=lambda r:r['source_frames']);conflicts=[];active=[]
    for right in reused:
        active=[r for r in active if r['source_frames'][1]>right['source_frames'][0]]
        for left in active:
            a,b=left['source_frames'];x,y=right['source_frames']
            if a<y and x<b and (left['outcome'],left.get('verified_speaker'))!=(right['outcome'],right.get('verified_speaker')):
                conflicts.append([max(a,x),min(b,y)])
        active.append(right)
    conflicts=merge_ranges(conflicts)
    invalidated=merge_ranges([row['source_frames'] for row in local_pending
        if isinstance(row.get('source_frames'),(list,tuple)) and len(row['source_frames'])==2
        and all(type(f) is int for f in row['source_frames'])
        and 0<=row['source_frames'][0]<row['source_frames'][1]<=source['frames']])
    excluded=merge_ranges([*conflicts,*invalidated]);stable=[]
    for row in reused:
        for a,b in remaining(*row['source_frames'],excluded):
            part={**row,'source_frames':[a,b]}
            if row.get('timeline_frames'):
                delta=row['timeline_frames'][0]-row['source_frames'][0]
                part['timeline_frames']=[a+delta,b+delta]
            stable.append(part)
    reused=stable
    spans=merge_ranges([r['source_frames'] for r in reused])
    protected=[int(f) for f in baseline.get('markers',{})]
    for bundle in bundles:
        protected.extend(f for t in bundle.get('turns',[]) if t.get('protected') or t.get('interaction')
                         or t.get('purpose') in ('laughter','applause') for f in (t['start'],t['end']))
    protected=sorted(set(protected))
    requests=[]
    for candidate in index['candidates']:
        for a,b in remaining(*candidate['source_frames'],spans):
            # These are unresolved leads, not proof that a speaker or subtitle is wrong.
            reasons=list(candidate.get('review_reasons') or candidate.get('reasons') or ['unresolved_candidate'])
            if any(a<y and x<b for x,y in conflicts):reasons.append('evidence_conflict')
            if any(a<y and x<b for x,y in invalidated):reasons.append('local_result_pending')
            at=bisect_left(protected,a-fps)
            if at<len(protected) and protected[at]<=b+fps:reasons.append('protected_boundary')
            requests.append({'source_frames':[a,b],'candidate_ids':[candidate['id']],'reasons':sorted(set(reasons))})
    # Union overlaps/touching context before decoding, then bound each review clip.
    margin=math.ceil(fps);merged=[]
    for row in sorted(requests,key=lambda r:r['source_frames']):
        a,b=row['source_frames'];a,b=max(0,a-margin),min(source['frames'],b+margin)
        if merged and a<=merged[-1]['source_frames'][1]:
            merged[-1]['source_frames'][1]=max(b,merged[-1]['source_frames'][1])
            merged[-1]['review_source_ranges']=merge_ranges([*merged[-1]['review_source_ranges'],row['source_frames']])
            merged[-1]['candidate_ids']=sorted(set(merged[-1]['candidate_ids']+row['candidate_ids']))
            merged[-1]['reasons']=sorted(set(merged[-1]['reasons']+row['reasons']))
        else:merged.append({**row,'source_frames':[a,b],'review_source_ranges':[row['source_frames']]})
    windows=[];limit=math.floor(fps*120)
    for row in merged:
        a,b=row['source_frames']
        for start in range(a,b,limit):
            end=min(b,start+limit)
            review=merge_ranges([[max(start,x),min(end,y)] for x,y in row['review_source_ranges'] if x<end and start<y])
            windows.append({**row,'source_frames':[start,end],'review_source_ranges':review,
                            'context_only_ranges':[list(span) for span in remaining(start,end,review)]})
    cache_dir=run/'evidence-audio';hits=0;extracted=0
    full_audio=None
    speech=run/'speech.json'
    if speech.is_file():
        entry=load(speech).get('review_audio')
        if entry and entry.get('source_identity')==source.get('identity'):
            path=Path(entry['path'])
            if path.is_file():
                from scene_detection import identity
                if (entry.get('identity')==identity(path) or sha(path)==entry['sha256']):full_audio=path
    for row in windows:
        a,b=row['source_frames'];key=digest([source,row['source_frames'],RATE,'stereo-pcm-review-v1'])
        audio=cache_dir/(key+'.wav');receipt=cache_dir/(key+'.json')
        valid=False
        if receipt.is_file() and audio.is_file():
            old=load(receipt);checksum=sha(audio);valid=old.get('key')==key and old.get('sha256')==checksum
        if valid:hits+=1
        elif materialize:
            cache_dir.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(dir=cache_dir) as temp:
                out=Path(temp)/'window.wav'
                if full_audio:
                    with wave.open(str(full_audio),'rb') as src:
                        require((src.getnchannels(),src.getsampwidth(),src.getframerate())==(2,2,RATE),'原声缓存须保留左右声道')
                        src.setpos(math.floor(Fraction(a)*RATE/fps))
                        raw=src.readframes(math.ceil(Fraction(b-a)*RATE/fps))
                    with wave.open(str(out),'wb') as dst:
                        dst.setnchannels(2);dst.setsampwidth(2);dst.setframerate(RATE);dst.writeframes(raw)
                else:
                    ffmpeg('-ss',float(a/fps),'-i',source['path'],'-t',float((b-a)/fps),'-map','0:a:0',
                           '-vn','-sn','-ac',2,'-ar',RATE,'-c:a','pcm_s16le',out,timeout=120)
                with wave.open(str(out),'rb') as wav:
                    require(wav.getnchannels()==2 and wav.getframerate()==RATE and wav.getnframes()>0,'原声窗口提取为空或格式不符')
                os.replace(out,audio)
            checksum=sha(audio);_atomic(receipt,_json({'key':key,'sha256':checksum}));extracted+=1
        if valid or materialize:row['audio']={'path':str(audio),'sha256':checksum,'source_frames':[a,b]}
    picture_stats={'cache_hits':0,'extracted':0,'decode_calls':0,'full_source_scan':False}
    if with_picture:
        frames={f for row in windows for a,b in [row['source_frames']] for f in (a,(a+b)//2,b-1)}
        pictures,picture_stats=prepare_pictures(source,run,frames,materialize=materialize)
        for row in windows:
            a,b=row['source_frames'];row['picture']=[pictures[f] for f in sorted({a,(a+b)//2,b-1}) if f in pictures]
    return {'policy':'local-evidence-windows-v1','course_sha256':sha(course),'baseline_fingerprint':baseline['fingerprint'],
            'source_languages':context,'picture_preparation':picture_stats,'reuse_rejected':rejected,
            'local_review_pending':local_pending,'registered_review_windows':list(registered_windows.values()),
            'reused':reused,'requests':requests,'windows':windows,
            'preparation':{'cache_hits':hits,'extracted':extracted,'reused_findings':len(reused),
                           'seconds':time.monotonic()-started,'full_source_scan':False,'used_decoded_audio_cache':full_audio is not None}}


def ffmpeg(*args, timeout):
    return subprocess.run([_ffmpeg_bin(), "-v", "error", "-nostdin", *map(str, args)],
                          capture_output=True, check=True, timeout=timeout)


def audio_binding(manifest):
    from importlib.metadata import version, PackageNotFoundError
    try: engine = version('faster-whisper')
    except PackageNotFoundError: engine = 'unavailable'
    source=manifest['source']
    return {'source':{k:source.get(k) for k in ('path','identity','rate','frames')},
            'stream':'0:a:0','sample_rate':RATE,'channels':['mix','left','right'],
            'vad':{'engine':engine,'min_silence_duration_ms':250,'core_seconds':90,'margin_seconds':2},
            'policy':'original-audio-v1'}


def _vad_channel_samples(get_speech_timestamps, VadOptions, sample_count, slice_fn):
    core, margin = RATE * 90, RATE * 2
    found = []
    for begin in range(0, sample_count, core):
        lo, hi = max(0, begin - margin), min(sample_count, begin + core + margin)
        chunk = slice_fn(lo, hi)
        for r in get_speech_timestamps(chunk, VadOptions(min_silence_duration_ms=250)):
            s, e = max(begin, lo + r["start"]), min(begin + core, lo + r["end"])
            if s < e:
                if found and s <= found[-1][1]:
                    found[-1][1] = max(e, found[-1][1])
                else:
                    found.append([s, e])
    return found


def inventory(args):
    import numpy as np

    point_only = getattr(args, "command", None) == "voice"
    m = load(args.course)
    check_source(m)
    source = m["source"]
    fps = Fraction(source["rate"])
    duration = source["frames"] / fps
    filters = {"mix": "pan=mono|c0=0.5*c0+0.5*c1", "left": "pan=mono|c0=c0",
               "right": "pan=mono|c0=c1"}
    report = {}
    if not point_only:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
    with tempfile.TemporaryDirectory() as tmp:
        channels = () if point_only else tuple(args.channel or ["mix", "left", "right"])
        if channels:
            stereo_path = Path(tmp) / "stereo.pcm"
            ffmpeg("-i", source["path"], "-map", "0:a:0", "-ac", 2,
                   "-ar", RATE, "-f", "s16le", stereo_path, timeout=max(60, float(duration)*2))
            raw_mm = np.memmap(stereo_path, dtype="<i2", mode="r")
            n_frames = len(raw_mm) // 2
            stereo = raw_mm[:n_frames * 2].reshape(n_frames, 2)
            left_ch = stereo[:, 0]
            right_ch = stereo[:, 1]
            lr_identical = bool(np.array_equal(left_ch, right_ch))

            def _make_slice_fn(ch_name):
                if ch_name == "left":
                    return lambda lo, hi: left_ch[lo:hi].astype("float32") / 32768.0
                if ch_name == "right":
                    return lambda lo, hi: right_ch[lo:hi].astype("float32") / 32768.0
                return lambda lo, hi: (0.5 * left_ch[lo:hi].astype("float32") + 0.5 * right_ch[lo:hi].astype("float32")) / 32768.0

            def _peak_dbfs(ch_name):
                if n_frames == 0:
                    return None
                if ch_name == "left":
                    sub = left_ch[::16].astype("float32") / 32768.0
                elif ch_name == "right":
                    sub = right_ch[::16].astype("float32") / 32768.0
                else:
                    sub = (0.5 * left_ch[::16].astype("float32") + 0.5 * right_ch[::16].astype("float32")) / 32768.0
                peak = float(np.max(np.abs(sub))) if sub.size else 0.0
                return round(float(20 * np.log10(peak)), 2) if peak else None

            if lr_identical:
                # Dual-mono source (L == R): mix == left == right mathematically; run VAD once!
                shared_intervals = _vad_channel_samples(
                    get_speech_timestamps, VadOptions, n_frames, _make_slice_fn("left"),
                )
                shared_peak = _peak_dbfs("left")
                for channel in channels:
                    report[channel] = {
                        "samples": int(n_frames),
                        "peak_dbfs": shared_peak,
                        "interval_samples": [list(pair) for pair in shared_intervals],
                    }
            else:
                for channel in channels:
                    found = _vad_channel_samples(
                        get_speech_timestamps, VadOptions, n_frames, _make_slice_fn(channel),
                    )
                    report[channel] = {
                        "samples": int(n_frames),
                        "peak_dbfs": _peak_dbfs(channel),
                        "interval_samples": found,
                    }
            del left_ch, right_ch, stereo, raw_mm

            if getattr(args, 'review_audio', None):
                require('left' in channels and 'right' in channels, '原声核实缓存须保留左右声道，不能只用混合声道')
                path = args.review_audio
                path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                try:
                    with wave.open(str(temporary), 'wb') as wav, stereo_path.open('rb') as src_fh:
                        wav.setnchannels(2)
                        wav.setsampwidth(2)
                        wav.setframerate(RATE)
                        while chunk := src_fh.read(2 * 1048576):
                            wav.writeframesraw(chunk)
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
        elif getattr(args, 'review_audio', None):
            require(False, '原声核实缓存须保留左右声道，不能只用混合声道')

    # Voice matches are advisory. Only score separately supplied, apparently single-speaker windows.
    matches = []
    if args.voice_windows:
        import torch
        from speechbrain.inference.classifiers import EncoderClassifier

        data = load(args.voice_windows)
        require(data["course_sha256"] == sha(args.course), "声纹样本与本轮源素材不符")
        require(args.model and args.model.is_dir(), "请显式指定本地 SpeechBrain ECAPA 模型目录")
        require(len(data["references"]) >= 2, "至少需要两个有确认样本的角色")
        with tempfile.TemporaryDirectory() as cache:
            model = EncoderClassifier.from_hparams(source=str(args.model.resolve()), savedir=cache)

            def embed(row):
                a, b = row["start"], row["end"]
                require(0 <= a < b <= source["frames"] and b-a >= fps and b-a <= fps*30,
                        "声纹窗口应在原片内，长度为 1–30 秒")
                raw = ffmpeg("-ss", float(a/fps), "-i", source["path"], "-t", float((b-a)/fps),
                             "-map", "0:a:0", "-af", filters[row.get("channel", "mix")],
                             "-ar", RATE, "-f", "s16le", "-", timeout=40).stdout
                pcm = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768
                require(len(pcm) >= RATE, "有效音频不足一秒")
                with torch.inference_mode():
                    vec = model.encode_batch(torch.from_numpy(pcm).unsqueeze(0)).flatten()
                    return torch.nn.functional.normalize(vec, dim=0)

            references = {role: [(row,embed(row)) for row in rows]
                          for role, rows in data["references"].items()}
            require(all(references.values()), "每个参与角色都需要样本")
            for row in data["windows"]:
                vec = embed(row)
                a,b = row["start"],row["end"]
                scores = []
                for name, vectors in references.items():
                    comparable = [float(vec @ x) for ref,x in vectors if ref["end"] <= a or b <= ref["start"]]
                    if comparable:
                        scores.append((name,max(comparable)))
                scores.sort(key=lambda x:x[1], reverse=True)
                matches.append({"start": row["start"], "end": row["end"], "scores": scores,
                                "best_margin": scores[0][1]-scores[1][1] if len(scores)>1 else None})
    check_source(m)
    if point_only:
        require(data.get("baseline_fingerprint"), "定点声纹清单须绑定当前01底稿指纹")
        publish(args.output, {"course_sha256": data["course_sha256"],
                              "baseline_fingerprint": data["baseline_fingerprint"],
                              "model": str(args.model.resolve()), "voice_windows_sha256": sha(args.voice_windows),
                              "references": {role:[[r["start"],r["end"]] for r in rows]
                                             for role,rows in data["references"].items()},
                              "voice_matches": matches})
        return
    review_audio=getattr(args,'review_audio',None)
    from scene_detection import identity
    publish(args.output, {"course_sha256": sha(args.course), "audio_binding": audio_binding(m), "sample_rate": RATE, "source_frames": source["frames"],
                          **({'review_audio':{'path':str(review_audio),'sha256':sha(review_audio),'identity':identity(review_audio),'source_identity':source.get('identity')}} if review_audio else {}),
                          "channels": report, "voice_matches": matches, "voice_windows_sha256":
                          sha(args.voice_windows) if args.voice_windows else None,
                          "result": "candidate-evidence"})


def _review_input_windows(packet):
    return [*packet['windows'],*[window for window in packet.get('registered_review_windows',[])
        if window.get('course_sha256')==packet.get('course_sha256')
        and window.get('baseline_fingerprint')==packet.get('baseline_fingerprint')]]


def register_review(course,packet,result_path,directory):
    """Canonical producer used by both CLI and the built-in decision stage."""
    from interpretation_review import local_audio_proof,covers
    from resolve_revision import digest
    record=load(result_path)
    span=record['source_frames'];audio=record['audio'];result=record['result']
    require(packet['course_sha256']==sha(course),'取证窗口来自其他课程版本')
    windows=[w for w in _review_input_windows(packet)
             if covers(w['source_frames'],span) and w.get('audio')==audio]
    require(bool(windows),'结果未使用本轮准备的原声窗口')
    windows.sort(key=lambda w:w.get('picture',[])!=record.get('picture',[]))
    picture=windows[0].get('picture',[])
    if picture:
        require(record.get('picture')==picture and result.get('picture_observed') is True,
                '结果未引用已准备画面；定位样本不等于连续画面核准')
        for entry in picture:require(sha(Path(entry['path']))==entry['sha256'],'已准备画面已变化')
    require(sha(Path(audio['path']))==audio['sha256'],'原声窗口已改变')
    require(result.get('audio_observed') is True and result.get('boundary_certain') is True,
            '粗角色或未核准边界不能登记为精确结果')
    require(result.get('actual_speaker') not in (None,'unknown','multiple') and
            type(result.get('repeat_interpretation')) is bool,'角色或复述语义未核实')
    proof={**result,'contract':'prepared-local-review-v1','reviewed_range':span,'confirmed':True,'method':record.get('method'),
           'baseline_fingerprint':packet['baseline_fingerprint'],'picture_inputs':picture,
           'source_records':[{'path':str(result_path.resolve()),'sha256':sha(result_path),'source_frames':span},
                             {'path':audio['path'],'sha256':audio['sha256'],'source_frames':audio['source_frames']}]}
    local_audio_proof(proof,span)
    # Immutable content-addressed receipts: later correction cannot overwrite old scopes.
    directory.mkdir(parents=True,exist_ok=True)
    entries={};refs={}
    for kind in ('raw_audio_analysis','semantic_review'):
        value={**proof,'kind':kind};key=digest(value);path=directory/(key+'.json')
        if not path.exists():_atomic(path,_json(value))
        ref=kind+':'+key;refs['audio_ref' if kind=='raw_audio_analysis' else 'semantic_ref']=ref
        entries[ref]={'path':str(path.resolve()),'sha256':sha(path),'kind':kind,
                       'baseline_fingerprint':packet['baseline_fingerprint']}
    return {'source_frames':span,'evidence_files':entries,**refs,
            'local_review_result':{'path':str(result_path.resolve()),'sha256':sha(result_path),'source_frames':span}}


def record_review(args):
    print(json.dumps(register_review(args.course,load(args.windows),args.result,args.output),ensure_ascii=False))


def ingest_reviews(course,run,bundle,packet_path):
    from copy import deepcopy
    from interpretation_review import covers
    result=deepcopy(bundle);pending=[]
    if not bundle.get('local_review_results'):return result,pending
    packets=[]
    for path in dict.fromkeys([packet_path,run/'evidence-windows.json',run/'decision-evidence-windows.json',run/'residual-evidence-windows.json']):
        if path.is_file():
            packet=load(path)
            if packet.get('baseline_fingerprint')==bundle['baseline_fingerprint'] and packet.get('course_sha256')==sha(course):
                packets.append(packet)
    for entry in bundle['local_review_results']:
        span=entry['source_frames'];path=Path(entry['path'])
        try:
            require(sha(path)==entry['sha256'],'局部结果文件已变化')
            record=load(path)
            require(record['source_frames']==span,'局部结果声明范围不符')
            packet=next((item for item in packets if any(covers(w['source_frames'],span) and w.get('audio')==record.get('audio')
                         and w.get('picture',[])==record.get('picture',[]) for w in _review_input_windows(item))),None)
            require(packet is not None,'局部结果没有同底稿、同版且匹配声画的准备包；只重登记对应范围')
            refs=register_review(course,packet,path,run/'evidence/local')
            matched=[part for finding in result.get('findings',[]) for part in finding.get('parts',[])
                     if covers(span,part['source_frames'])]
            require(matched,'局部结果没有对应候选；按该范围细分取舍，不按行号套用')
            actual=load(path)['result']['repeat_interpretation']
            for part in matched:
                outcome=part.get('outcome')
                if outcome=='uncertain':continue
                if outcome in ('repeat','non_repeat'):
                    require(actual is (outcome=='repeat'),'实际局部语义与候选取舍冲突')
                if outcome=='planned_cut' and any(t.get('purpose')=='repeat_interpretation' and
                        t['start']<part['source_frames'][1] and part['source_frames'][0]<t['end'] for t in result['turns']):
                    require(actual is True,'独立口译删除与局部非复述判断冲突')
                part.update(audio_ref=refs['audio_ref'],semantic_ref=refs['semantic_ref'])
            result.setdefault('evidence_files',{}).update(refs['evidence_files'])
            # Retain the exact prepared inputs after windows=[] on a successful reuse.
            # These audit records never become pending requests or new approvals.
            window=next(w for w in _review_input_windows(packet)
                        if covers(w['source_frames'],span) and w.get('audio')==record.get('audio')
                        and w.get('picture',[])==record.get('picture',[]))
            registered={**window,'course_sha256':packet['course_sha256'],
                        'baseline_fingerprint':packet['baseline_fingerprint']}
            if registered not in result.setdefault('registered_review_windows',[]):
                result['registered_review_windows'].append(registered)
        except (ValueError,KeyError,TypeError,OSError) as exc:
            pending.append({'source_frames':span,'kind':'local_result','reason':str(exc)})
    return result,pending


def clip(args):
    require(args.start >= 0 and args.end > args.start and args.end-args.start <= 120, "核查短片限 120 秒")
    ffmpeg("-n", "-ss", args.start, "-i", args.video.resolve(strict=True), "-t", args.end-args.start,
           "-map", "0:v:0", "-map", "0:a:0", "-vf", "scale=640:-2", "-c:v", "libx264",
           "-preset", "veryfast", "-c:a", "aac", args.output, timeout=120)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    a = sub.add_parser("inventory")
    a.add_argument("--course", type=Path, required=True)
    a.add_argument("--output", type=Path, required=True)
    a.add_argument("--channel", choices=("mix", "left", "right"), action="append")
    a.add_argument("--voice-windows", type=Path)
    a.add_argument("--model", type=Path)
    a.add_argument('--review-audio',type=Path,help='Retain the already decoded stereo PCM for local review windows')
    a.set_defaults(run=inventory)
    v = sub.add_parser("voice", help="只比对登记的同课原声窗口")
    for key in ("course","output","voice-windows","model"):
        v.add_argument("--"+key,type=Path,required=True)
    v.set_defaults(run=inventory)
    r = sub.add_parser('record-review',help='登记已有窗口的实际局部原声结果，不推断或自动听辨')
    for key in ('course','windows','result','output'):
        r.add_argument('--'+key,type=Path,required=True)
    r.set_defaults(run=record_review)
    c = sub.add_parser("clip")
    for key in ("video", "output"):
        c.add_argument("--"+key, type=Path, required=True)
    c.add_argument("--start", type=float, required=True)
    c.add_argument("--end", type=float, required=True)
    c.set_defaults(run=clip)
    args = cli.parse_args()
    args.run(args)


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'speech_evidence.py')
