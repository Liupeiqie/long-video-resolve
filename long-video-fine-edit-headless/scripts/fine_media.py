"""Local FFmpeg source rendering, isolated PCM, and frame-based media validation."""
from bisect import bisect_right
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile
import json
import math
import os
import shutil
import subprocess
import wave

import numpy as np
from fine_runtime import require, load, bound_file
from fine_timeline import rate_of
from frame_rates import ntsc_mov_timescale_args, lossless_cfr_suffix, lossless_cfr_mux_args, cfr_copy_grid_args
from observability import digest, atomic

SAMPLE_RATE = 48000
AUDIO_REPORT_VERSION = 1
# Invalidate both silence caches whenever their measurement or candidate rules change.
SILENCE_CACHE_VERSION = f'2:{np.__version__}'
AUDIO_MEASUREMENT_CACHE = Path('silence', 'measurements')


def probe(runtime, path):
    data = runtime.command([runtime.render_environment['ffprobe']['path'],'-v','error','-show_streams','-show_format',
                            '-count_frames','-of','json',path],capture=True)
    return json.loads(data)


def stream(info, kind):
    rows = [s for s in info['streams'] if s['codec_type']==kind]
    require(len(rows)==1, 'Expected one ' + kind + ' stream')
    return rows[0]


def verify_video(runtime, path, snapshot, *, audio=True, codec=None, profile=None):
    info = probe(runtime,path)
    v = stream(info,'video')
    require(int(v['nb_read_frames'])==snapshot['main_frames'], 'Decoded video frame count differs')
    require(Fraction(v['avg_frame_rate'])==rate_of(snapshot), 'Output fps differs')
    settings = snapshot['settings']
    require([v['width'],v['height']]==[int(settings['timelineResolutionWidth']),int(settings['timelineResolutionHeight'])],
            'Output dimensions differ')
    require(not any(s['codec_type']=='subtitle' for s in info['streams']), 'Unexpected embedded subtitle')
    if codec:
        require(v['codec_name']==codec, 'Output codec differs')
    if profile:
        expected = {'Main': ('Main','yuv420p'), 'Main 4:2:2 10': ('Rext','yuv422p10le')}[profile]
        require(v['profile']==expected[0] and v['pix_fmt']==expected[1], 'Output profile differs')
    if audio:
        a = stream(info,'audio')
        require(a['channels']==2, 'Audio is not stereo')
        if codec=='hevc':
            require(a['codec_name']=='aac', 'Final audio codec differs')
        duration = float(a.get('duration') or info['format']['duration'])
        require(abs(duration-float(snapshot['main_frames']/rate_of(snapshot))) <= max(0.05, 1/float(rate_of(snapshot))),
                'Audio duration differs')
    return info


def pieces(snapshot, kind, track=1):
    """Coalesce scene cuts only when the continuous source and gain are identical."""
    result = []
    for row in sorted(snapshot['tracks'][kind], key=lambda r:r['start']):
        if row['track']!=track or row['start']>=snapshot['main_frames']:
            continue
        row = deepcopy(row)
        row['end'] = min(row['end'],snapshot['main_frames'])
        previous = result[-1] if result else None
        if previous and previous['end']==row['start'] and previous['path']==row['path'] and (
            previous['src']+previous['end']-previous['start']==row['src'] and
            previous.get('gain_db',0)==row.get('gain_db',0)) and not any(
                clip.get(key) for clip in (previous,row) for key in
                ('fade_in_frames','fade_out_frames','gain_keyframes')):
            previous['end'] = row['end']
        else:
            result.append(row)
    return result


def sample(frame, rate):
    return round(Fraction(str(frame)) * SAMPLE_RATE / rate)


def cached_media(receipt, key, destination, *, basis):
    try:
        saved = load(receipt)
        if not isinstance(saved, dict) or saved.get('basis') != basis:
            return None
        ref = saved[key]
        if (not isinstance(ref['sha256'], str) or len(ref['sha256']) != 64
                or bound_file(ref) != destination.resolve()):
            return None
        return saved
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None


def render_pcm(runtime, snapshot, track, out):
    rate = rate_of(snapshot)
    water = 0
    out.parent.mkdir(parents=True,exist_ok=True)
    receipt=out.with_suffix('.receipt.json')
    renderer = runtime.render_environment
    basis=digest([snapshot['fingerprint'],track,str(rate),renderer])
    old = cached_media(receipt, 'pcm', out, basis=basis)
    if old:
        try:
            with wave.open(str(out), 'rb') as existing:
                if (existing.getnchannels(), existing.getsampwidth(), existing.getframerate(), existing.getnframes()) == (
                        2, 4, SAMPLE_RATE, sample(snapshot['main_frames'],rate)):
                    return old['pcm']
        except (FileNotFoundError, EOFError, wave.Error):
            pass
    with TemporaryDirectory(dir=out.parent) as tmp:
        temp = Path(tmp)/'track.wav'
        with wave.open(str(temp),'wb') as handle:
            handle.setparams((2,4,SAMPLE_RATE,0,'NONE','not compressed'))
            for row in pieces(snapshot,'audio',track):
                a,b = sample(row['start'],rate),sample(row['end'],rate)
                require(a>=water,'Overlapping audio track')
                if a>water:
                    handle.writeframes(b'\0' * ((a-water)*8))
                count=b-a
                seek = sample(row['src'],rate)
                part = Path(tmp)/'audio.raw'
                keyframes = row.get('gain_keyframes')
                gain = 0 if keyframes else row.get('gain_db',0)
                filters = [f'aresample={SAMPLE_RATE}', f'volume={gain}dB', 'apad', f'atrim=end_sample={count}']
                if row.get('fade_in_frames'):
                    fade_samples = sample(row['start'] + row['fade_in_frames'],rate) - a
                    filters.append(f'afade=t=in:ss=0:ns={fade_samples}')
                if row.get('fade_out_frames'):
                    fade_start = sample(row['end'] - row['fade_out_frames'],rate) - a
                    filters.append(f'afade=t=out:ss={fade_start}:ns={count-fade_start}')
                # Accurate input seek followed by sample trim with original PCM precision.
                runtime.command([renderer['ffmpeg']['path'],'-nostdin','-v','error','-y',
                    '-ss',f'{seek/SAMPLE_RATE:.9f}','-i',row['path'],'-map','0:a:0','-vn',
                    '-af',','.join(filters),
                    '-ar',str(SAMPLE_RATE),'-ac','2','-c:a','pcm_s32le','-f','s32le',part])
                require(part.stat().st_size==count*8,'PCM decoded sample extent differs')
                with part.open('rb') as inp:
                    if keyframes:
                        positions = [sample(row['start'] + f, rate) - a for f, _ in keyframes]
                        levels = [db for _, db in keyframes]
                        for first in range(0, count, SAMPLE_RATE):
                            last = min(first + SAMPLE_RATE, count)
                            raw = np.frombuffer(inp.read((last - first) * 8), dtype='<i4').reshape(-1, 2)
                            envelope = 10 ** (np.interp(np.arange(first, last), positions, levels) / 20)
                            processed = np.rint(raw * envelope[:, None]).clip(-2**31, 2**31 - 1)
                            handle.writeframesraw(processed.astype('<i4').tobytes())
                    else:
                        for block in iter(lambda: inp.read(1024*1024),b''):
                            handle.writeframesraw(block)
                water=b
            end=sample(snapshot['main_frames'],rate)
            if water<end:
                handle.writeframes(b'\0' * ((end-water)*8))
        with wave.open(str(temp),'rb') as handle:
            require(handle.getnframes()==end,'Isolated PCM frame count differs')
        os.replace(temp,out)
    ref=runtime.ref(out)
    atomic(receipt,{'basis':basis,'pcm':ref})
    return ref


def frame_stats(path, frames, rate, *, gain_edges=False):
    peaks = np.empty(frames, dtype=np.float64)
    energy = np.empty(frames, dtype=np.float64)
    boundary = np.empty(frames, dtype=np.float64) if gain_edges else None
    with wave.open(str(path),'rb') as pcm:
        for start in range(0,frames,max(1,int(rate*30))):
            end = min(frames,start+max(1,int(rate*30)))
            edges = np.array([sample(f,rate) for f in range(start,end+1)],dtype=np.int64)
            pcm.setpos(int(edges[0]))
            raw = np.frombuffer(pcm.readframes(int(edges[-1]-edges[0])),dtype='<i4').reshape(-1,2)
            values = raw.astype(np.float64)/2**31
            indexes = edges[:-1]-edges[0]
            peaks[start:end] = np.maximum.reduceat(np.abs(values),indexes,axis=0).max(axis=1)
            energy[start:end] = (np.add.reduceat(values**2,indexes,axis=0)/np.diff(edges)[:,None]).max(axis=1)
            if boundary is not None:
                boundary[start:end] = np.abs(values[indexes]).max(axis=1)
    return (peaks, energy, boundary) if gain_edges else (peaks, energy)


def true_peak_frames(path, frames, rate, ffmpeg):
    """Measure 4× oversampled peaks on the planning grid, with continuous filter history."""
    peaks = np.empty(frames, dtype=np.float64)
    args = [ffmpeg, '-nostdin', '-v', 'error', '-i', str(path), '-map', '0:a:0',
            '-af', 'aresample=192000:filter_size=64', '-f', 'f32le', '-']
    with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
        step = max(1, round(float(rate) * 15))
        for a in range(0, frames, step):
            b = min(frames, a + step)
            edges = np.array([4 * (sample(f, rate) - sample(a, rate)) for f in range(a, b + 1)])
            raw = proc.stdout.read(int(edges[-1]) * 8)
            require(len(raw) == int(edges[-1]) * 8, 'Oversampled A1 does not cover the current frames')
            stereo = np.frombuffer(raw, dtype='<f4').reshape(-1, 2)
            peaks[a:b] = np.maximum.reduceat(np.abs(stereo), edges[:-1], axis=0).max(axis=1)
        if proc.stdout.read(1):
            proc.kill()
            raise ValueError('Oversampled A1 extends beyond the current frames')
        require(proc.wait() == 0, 'Cannot measure oversampled A1 peaks')
    return peaks


def gain_edge_amplitudes(path, rate, frames):
    """Read the two stereo samples beside each proposed gain boundary."""
    edges = {}
    with wave.open(str(path), 'rb') as pcm:
        for frame in frames:
            pcm.setpos(sample(frame, rate) - 1)
            pair = np.frombuffer(pcm.readframes(2), dtype='<i4').astype(float).reshape(2, 2)
            edges[frame] = np.abs(pair).max(axis=1) / 2**31
    return edges


def sliding_rms(path, frames, rate):
    """Exact 600 ms sample endpoints, evaluated in bounded overlapping PCM blocks."""
    values=np.full(frames,np.inf)
    window=SAMPLE_RATE*3//5
    with wave.open(str(path),'rb') as pcm:
        step=max(1,int(rate*30))
        for start in range(0,frames,step):
            end=min(frames,start+step)
            edges=np.array([sample(f,rate) for f in range(start,end)],dtype=np.int64)
            edges=edges[edges+window<=pcm.getnframes()]
            if not len(edges):
                break
            pcm.setpos(int(edges[0]))
            data=np.frombuffer(pcm.readframes(int(edges[-1]-edges[0]+window)),dtype='<i4').reshape(-1,2)
            squares=(data.astype(np.float64)/2**31)**2
            prefix=np.vstack((np.zeros((1,2)),np.cumsum(squares,axis=0)))
            positions=edges-edges[0]
            mean=(prefix[positions+window]-prefix[positions])/window
            values[start:start+len(edges)]=np.sqrt(np.maximum(mean,0).max(axis=1))
    return values


def db(value):
    return 20*math.log10(value) if value>0 else None


def measurement_path(cache, track, frames, rate):
    key = digest([SILENCE_CACHE_VERSION, track['sha256'], frames, str(rate)])
    return cache / f'{key}.npz'


def read_measurements(path, frames, rate):
    try:
        with np.load(path, allow_pickle=False) as data:
            peak = data['peak']
            rms = data['rms'] if 'rms' in data.files else None
        if peak.shape != (frames,) or peak.dtype != np.float64 or not ((0 <= peak) & (peak <= 1)).all():
            return None, None
        if rms is not None:
            # Use the same sample boundaries as the WAV renderer and the 600 ms RMS scan.
            last_start = sample(frames, rate) - SAMPLE_RATE * 3 // 5
            valid = bisect_right(range(frames), last_start, key=lambda frame: sample(frame, rate))
            if (rms.shape != (frames,) or rms.dtype != np.float64
                    or not ((0 <= rms[:valid]) & (rms[:valid] <= 1)).all()
                    or not np.isposinf(rms[valid:]).all()):
                return peak, None
        return peak, rms
    except (OSError, ValueError, TypeError, KeyError, EOFError, BadZipFile):
        pass
    return None, None


def write_measurements(path, **arrays):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temporary:
        pending = Path(temporary) / 'measurement.npz'
        np.savez(pending, **arrays)
        os.replace(pending, path)


def valid_audio_report(value, fingerprint, tracks, frames, step):
    if not isinstance(value, dict) or value.get('version') != AUDIO_REPORT_VERSION:
        return False
    if value.get('candidate_fingerprint') != fingerprint or value.get('tracks') != tracks:
        return False
    clipped = value.get('clipped_frames')
    windows = value.get('windows')
    ranges = range(0, frames, step)
    if (type(clipped) is not int or not 0 <= clipped <= frames
            or not isinstance(windows, list) or len(windows) != len(ranges)):
        return False

    def has_db(row, field):
        if field not in row:
            return False
        number = row[field]
        return number is None or (type(number) in (int, float) and -math.inf < number <= 0)

    return has_db(value, 'peak_dbfs') and all(
        isinstance(window, dict) and window.get('range') == [start, min(start + step, frames)]
        and all(has_db(window, field) for field in ('peak_dbfs', 'rms_dbfs'))
        for start, window in zip(ranges, windows))


def audio_report(runtime, snapshot, *, a1=None):
    folder=runtime.run/'pcm'/snapshot['fingerprint']
    tracks = {'A1': a1 if a1 is not None else render_pcm(runtime, snapshot, 1, folder/'A1.wav'),
              'A2': render_pcm(runtime, snapshot, 2, folder/'A2.wav')}
    path=folder/'audio.json'
    frames, rate = snapshot['main_frames'], rate_of(snapshot)
    step=max(1,round(float(rate)*10))
    try:
        previous = load(path)
    except (FileNotFoundError, ValueError):
        previous = None
    if valid_audio_report(previous, snapshot['fingerprint'], tracks, frames, step):
        return path, tracks
    p,e = frame_stats(tracks['A1']['path'],frames,rate)
    # The report uses per-frame energy. Silence classification still needs its own sliding RMS.
    measurements = measurement_path(runtime.run / AUDIO_MEASUREMENT_CACHE, tracks['A1'], frames, rate)
    if not measurements.is_file():
        write_measurements(measurements, peak=p)
    windows=[{'range':[i,min(i+step,len(p))], 'peak_dbfs':db(float(p[i:i+step].max())),
              'rms_dbfs':db(float(np.sqrt(e[i:i+step].mean())))} for i in range(0,len(p),step)]
    atomic(path,{'version':AUDIO_REPORT_VERSION,'candidate_fingerprint':snapshot['fingerprint'],'tracks':tracks,'windows':windows,
                 'peak_dbfs':db(float(p.max())),'clipped_frames':int(np.count_nonzero(p>=0.999))})
    return path,tracks


def true_ranges(mask, minimum):
    indexes=np.flatnonzero(np.diff(np.r_[False,mask,False].astype(np.int8)))
    return [(int(a),int(b)) for a,b in zip(indexes[::2],indexes[1::2]) if b-a>=minimum]


def silence_measurements(snapshot, tracks, cache=None):
    rate = rate_of(snapshot)
    frames = snapshot['main_frames']
    measured = {}
    result = []
    for name in ('A1', 'A2'):
        track = tracks[name]
        if cache is None:
            peak, _ = frame_stats(track['path'], frames, rate)
            result.append((peak, sliding_rms(track['path'], frames, rate)))
            continue
        path = measurement_path(cache, track, frames, rate)
        if path not in measured:
            peak, rms = read_measurements(path, frames, rate)
            if peak is None:
                peak, _ = frame_stats(track['path'], frames, rate)
            if rms is None:
                rms = sliding_rms(track['path'], frames, rate)
                write_measurements(path, peak=peak, rms=rms)
            measured[path] = (peak, rms)
        result.append(measured[path])
    return result


def classify_silence(snapshot, tracks, protected, gap_exceptions=(), *, measurements=None):
    from fine_silence import measure
    rate = rate_of(snapshot)
    n = snapshot['main_frames']
    minimum=math.ceil(rate*Fraction(3,5))
    (p1, rms1), (p2, rms2) = measurements if measurements is not None else silence_measurements(snapshot, tracks)
    safe=np.ones(n,dtype=bool)
    for row in snapshot['tracks']['subtitle']:
        safe[row['start']:row['end']]=False
    for row in protected:
        a,b=row['frames']
        require(type(a)==type(b)==int and 0<=a<b<=n and row.get('reason') and row.get('evidence'),
                'Invalid protected sound interval')
        safe[a:b]=False
    eligible=(p1<=10**(-78/20)) & (p2<=10**(-78/20)) & safe
    window_ok=(rms1<=10**(-95/20)) & (rms2<=10**(-95/20))
    blue=[]
    with wave.open(tracks['A1']['path'],'rb') as a1, wave.open(tracks['A2']['path'],'rb') as a2:
        for a,b in true_ranges(eligible,minimum):
            if window_ok[a:b-minimum+1].all() and all(measure(pcm,rate,a,b)['passed'] for pcm in (a1,a2)):
                blue.append((a,b))
                continue
            for x,y in true_ranges(window_ok[a:b-minimum+1],1):
                first=a+x
                last=min(b,a+y-1+minimum)
                if blue:
                    first=max(first,blue[-1][1])
                if last-first>=minimum and all(measure(pcm,rate,first,last)['passed'] for pcm in (a1,a2)):
                    blue.append((first,last))
    red=(p1<=10**(-55/20)) & safe
    for a,b in blue:
        red[a:b]=False
    marks={}
    for color, spans in [('Blue',blue),('Red',true_ranges(red,minimum))]:
        for a,b in spans:
            marks[str(a)]={'color':color,'name':'静音候选' if color=='Blue' else '低电平待核',
                           'duration':b-a,'note':'A1/A2 PCM and subtitle/protection intersection','customData':''}
    protected_mask=np.zeros(n,dtype=bool)
    for row in protected:
        a,b=row['frames']
        protected_mask[a:b]=True
    for a,b in true_ranges(protected_mask,1):
        notes=[r['reason'] for r in protected if r['frames'][0]<b and a<r['frames'][1]]
        marks[str(a)]={'color':'Green','name':'保护声音','duration':b-a,'note':'; '.join(notes),'customData':''}
    for exception in gap_exceptions:
        a,b=exception['frames']
        color=exception['color']
        require(color in ('Blue','Red') and 0<b-a<=4 and exception.get('silence_verified') is True
                and exception.get('evidence') and safe[a:b].all(),'Invalid reviewed short silence exception')
        left=[(int(f),m) for f,m in marks.items() if int(f)+m['duration']==a and m['color']==color]
        right=marks.get(str(b))
        require(len(left)==1 and right and right['color']==color,'Exception must bridge adjacent same-color marks')
        f,mark=left[0]
        end=b+right['duration']
        require(not any(int(k)<b and a<int(k)+v['duration'] for k,v in marks.items()),'Exception crosses another marker')
        if color=='Blue':
            with wave.open(tracks['A1']['path'],'rb') as p1, wave.open(tracks['A2']['path'],'rb') as p2:
                require(all(measure(pcm,rate,f,end)['passed'] for pcm in (p1,p2)),'Merged Blue fails original thresholds')
        mark.update(duration=end-f,note=mark['note']+'; '+exception['evidence'])
        del marks[str(b)]
    return marks


def visible_video(snapshot):
    """Composite the picture-only V3 edits into a disjoint list of source runs."""
    base = pieces(snapshot,'video')
    overlays = pieces(snapshot,'video',track=3)
    edges = sorted({row[key] for row in base + overlays for key in ('start','end')})
    indexes = [0,0]
    for a,b in zip(edges,edges[1:]):
        for i, rows in enumerate((base,overlays)):
            while indexes[i] < len(rows) and rows[indexes[i]]['end'] <= a:
                indexes[i] += 1
        overlay = overlays[indexes[1]] if indexes[1] < len(overlays) else None
        row = overlay if overlay and overlay['start'] <= a else base[indexes[0]]
        yield {**row,'start':a,'end':b,'src':row['src'] + a - row['start']}


def render_master(runtime, snapshot, profile='Main'):
    """Render visible V1/V3 picture and actual A1 as lossless media."""
    folder=runtime.run/'media'/snapshot['fingerprint']/profile.replace(' ','-').replace(':','')
    folder.mkdir(parents=True,exist_ok=True)
    rate=rate_of(snapshot)
    suffix=lossless_cfr_suffix(rate)
    destination=folder/('master'+suffix)
    master_receipt=folder/'master.json'
    fmt={'Main':'yuv420p','Main 4:2:2 10':'yuv422p10le'}[profile]
    width,height=(int(snapshot['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
    renderer = runtime.render_environment
    basis = digest([snapshot['fingerprint'], profile, renderer])
    if cached_media(master_receipt, 'master', destination, basis=basis):
        return destination
    files=[]
    for row in visible_video(snapshot):
        key=digest([snapshot['sources'][row['path']],row['src'],row['end']-row['start'],str(rate),width,height,fmt])
        path=folder/(key+suffix)
        receipt=path.with_suffix('.json')
        chunk_basis = digest([key, renderer])
        if not cached_media(receipt, 'chunk', path, basis=chunk_basis):
            temp=path.with_suffix('.partial'+suffix)
            # Accurate seek to the selected source frame on the same CFR grid.
            runtime.command([renderer['ffmpeg']['path'],'-nostdin','-v','error','-y','-ss',f'{float(Fraction(row["src"],rate)):.9f}',
                '-i',row['path'],'-map','0:v:0','-an','-vf',
                f'scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1',
                '-frames:v',str(row['end']-row['start']),'-fps_mode','cfr','-r',str(rate),
                '-pix_fmt',fmt,'-c:v','ffv1','-threads','2',*lossless_cfr_mux_args(rate),temp])
            v=stream(probe(runtime,temp),'video')
            require(int(v['nb_read_frames'])==row['end']-row['start'],'Source interval decoded frame count differs')
            os.replace(temp,path)
            atomic(receipt,{'basis':chunk_basis,'chunk':runtime.ref(path)})
        files.append(path)
    # A single PCM stream preserves sample-continuous joins even for fractional frame rates.
    pcm=folder/'a1.wav'
    render_pcm(runtime,snapshot,1,pcm)
    listing=folder/'concat.txt'
    listing.write_text(''.join("file '"+p.name+"'\n" for p in files),encoding='utf-8')
    candidate=folder/('master.partial'+suffix)
    # The concat demuxer interprets the '?' in a Windows extended path as a
    # URL delimiter. Resolve its relative entries from the working directory.
    runtime.command([renderer['ffmpeg']['path'],'-nostdin','-v','error','-y','-f','concat','-safe','1','-i',listing.name,
                     '-i',pcm.name,'-map','0:v:0','-map','1:a:0','-c:v','copy','-c:a','pcm_s32le',
                     *cfr_copy_grid_args(rate),*lossless_cfr_mux_args(rate),candidate.name],cwd=folder)
    verify_video(runtime,candidate,snapshot)
    os.replace(candidate,destination)
    atomic(master_receipt,{'basis':basis,'master':runtime.ref(destination)})
    return destination


def render_video(runtime, snapshot, master, ass, output, *, profile=None, fonts=None, title_plan=None):
    output.parent.mkdir(parents=True,exist_ok=True)
    receipt=output.with_suffix('.render.json')
    renderer = runtime.render_environment
    basis={'timeline':snapshot['fingerprint'],'master':runtime.ref(master),'ass':runtime.ref(ass) if ass else None,
           'profile':profile,'fonts':[runtime.ref(Path(p)) for p in fonts or []],'renderer':digest(renderer)}
    role_images = title_plan.get('role_images', {}) if title_plan else {}
    if role_images:
        images = {kind: bound_file(ref) for kind, ref in role_images.items()}
        basis['titles'] = {'images': role_images, 'clips': title_plan['clips']}
    old = cached_media(receipt, 'output', output, basis=basis)
    if old:
        try:
            info = old['probe']
            video = stream(info, 'video')
            audio = stream(info, 'audio')
            if (video['codec_name'] == ('hevc' if profile else 'h264')
                    and int(video['nb_read_frames']) == snapshot['main_frames']
                    and audio['channels'] == 2 and isinstance(info['format'], dict)):
                return old['output'], info
        except (ValueError, KeyError, TypeError):
            pass
    # Use a relative filter input to avoid Windows drive letter and Unicode escaping.
    # x265 opens its statistics with a relative ANSI path on Windows.
    # Keep the encoder working directory short and publish on the output volume.
    with TemporaryDirectory() as tmp, TemporaryDirectory(dir=output.parent) as staged:
        work=Path(tmp)
        if ass:
            shutil.copyfile(ass,work/'overlay.ass')
        if ass and fonts:
            (work/'fonts').mkdir()
            for font in fonts:
                shutil.copyfile(font,work/'fonts'/Path(font).name)
        vf='ass=overlay.ass'+(':fontsdir=fonts' if fonts else '')
        base=[renderer['ffmpeg']['path'],'-nostdin','-v','error','-y','-i',master.resolve()]
        if role_images:
            filters = []
            previous = '[0:v:0]'
            for index,(kind,path) in enumerate(images.items(),1):
                base.extend(['-i',path])
                spans = [clip['frames'] for clip in title_plan['clips'] if clip['kind'] == kind]
                require(spans, f'Static overlay {kind} has no scheduled frames')
                enabled = '+'.join(f'between(n,{a},{b-1})' for a,b in spans)
                output_label = f'[title{index}]'
                filters.append(f"{previous}[{index}:v]overlay=format=auto:enable='{enabled}'{output_label}")
                previous = output_label
            filters.append(f'{previous}{vf}[burned]')
            base.extend(['-filter_complex_threads','2','-filter_complex',';'.join(filters),'-map','[burned]'])
        else:
            base.extend(['-map','0:v:0'])
            if ass:
                base.extend(['-vf',vf])
        base += ['-threads','2']
        render=Path(staged).resolve()/('result.mov' if profile else 'result.mp4')
        rate = rate_of(snapshot)
        if profile:
            fmt={'Main':'yuv420p','Main 4:2:2 10':'yuv422p10le'}[profile]
            xprofile={'Main':'main','Main 4:2:2 10':'main422-10'}[profile]
            codec=['-c:v','libx265','-profile:v',xprofile,'-pix_fmt',fmt,'-b:v','10240k',
                   '-preset','medium']
            runtime.command(base+codec+['-x265-params','pass=1:stats=encode.log:pools=2:log-level=error',
                                       '-an','-f','null',os.devnull],cwd=work)
            runtime.command(base+codec+['-x265-params','pass=2:stats=encode.log:pools=2:log-level=error',
                                       '-map','0:a:0','-c:a','aac','-b:a','150k','-ac','2','-tag:v','hvc1',
                                       *ntsc_mov_timescale_args(rate),'-movflags','+faststart',render],cwd=work)
        else:
            runtime.command(base+['-c:v','libx264','-preset','veryfast','-crf','18','-pix_fmt','yuv420p',
                                  '-map','0:a:0','-c:a','aac','-b:a','150k','-ac','2',
                                  *ntsc_mov_timescale_args(rate),'-movflags','+faststart',
                                  render],cwd=work)
        info=verify_video(runtime,render,snapshot,codec='hevc' if profile else 'h264',profile=profile)
        os.replace(render,output)
    ref=runtime.ref(output)
    atomic(receipt,{'basis':basis,'output':ref,'probe':info})
    return ref,info


def verify_delivery_audio(runtime, path, snapshot):
    info = probe(runtime, path)
    audio = stream(info, 'audio')
    require(len(info['streams']) == 1 and audio['codec_name'] == 'pcm_s24le'
            and int(audio['sample_rate']) == SAMPLE_RATE and audio['channels'] == 2
            and abs(Fraction(audio['duration_ts'])*Fraction(audio['time_base'])*SAMPLE_RATE
                    - sample(snapshot['main_frames'],rate_of(snapshot))) <= 1,
            'Standalone audio must match the final A1 extent as 48 kHz stereo 24-bit PCM')
    return audio


def render_delivery_audio(runtime, snapshot, master, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix('.partial.wav')
    runtime.command([runtime.render_environment['ffmpeg']['path'], '-nostdin', '-v', 'error', '-y',
                     '-i', master.resolve(), '-map', '0:a:0', '-c:a', 'pcm_s24le', '-rf64', 'auto', temporary])
    verify_delivery_audio(runtime, temporary, snapshot)
    os.replace(temporary, output)
    return runtime.ref(output)
