"""Measure current A1 speech with 400 ms loudness windows; no processed audio output."""
from bisect import bisect_left, bisect_right
from pathlib import Path
from tempfile import TemporaryDirectory
from fractions import Fraction
import json,math,re,subprocess,sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve/scripts'))
from course_plan import require,load
from delivery_plan import bound_file,record
from fine_audio_rules import checked_vad,binding,audio_signature

POLICY='fine-a1-level-v1-400ms-p20p80'
STANDARD=json.loads((Path(__file__).resolve().parents[1]/'assets/fine-audio-policy.json').read_text())['volume']


def _ffmpeg_bin(ffmpeg='ffmpeg'):
    if ffmpeg and ffmpeg != 'ffmpeg':
        return ffmpeg
    try:
        from fine_runtime import resolve_media_binary
        return resolve_media_binary('ffmpeg')
    except Exception:
        return ffmpeg or 'ffmpeg'


def _parse_ebur128_summary(stderr):
    """Parse Integrated I, LRA, and True Peak directly from ebur128=peak=true stderr summary."""
    idx = stderr.rfind('Summary:')
    if idx == -1:
        return None
    block = stderr[idx:]
    num = r'([-+]?\d+(?:\.\d+)?|-?inf|nan)'
    m_i = re.search(r'Integrated loudness:.*?^\s*I:\s*' + num + r'\s*LUFS', block, re.S | re.M)
    m_lra = re.search(r'Loudness range:.*?^\s*LRA:\s*' + num + r'\s*LU', block, re.S | re.M)
    m_tp = re.search(r'True peak:.*?^\s*Peak:\s*' + num + r'\s*dBFS', block, re.S | re.M)
    if not (m_i and m_lra and m_tp):
        return None
    return {
        'input_i': m_i.group(1),
        'input_lra': m_lra.group(1),
        'input_tp': m_tp.group(1),
        'source': 'ebur128-single-pass',
    }

def finite(x):
    n=float(x);return n if math.isfinite(n) else None

def percentile(values,q):
    values=sorted(values);at=(len(values)-1)*q;lo=math.floor(at);hi=math.ceil(at)
    return values[lo]+(values[hi]-values[lo])*(at-lo)

def distribution(segments):
    values=[r['median_400ms_lufs'] for r in segments if r.get('median_400ms_lufs') is not None]
    if not values:return {'measurable_segments':0,'p20_lufs':None,'p80_lufs':None,'spread_lu':None,'low_count':0,'high_count':0,'uneven_review_trigger':False}
    p20=percentile(values,.2);p80=percentile(values,.8)
    low=sum(x<=p20 for x in values);high=sum(x>=p80 for x in values)
    return {'measurable_segments':len(values),'p20_lufs':p20,'p80_lufs':p80,'spread_lu':p80-p20,
        'low_count':low,'high_count':high,'uneven_review_trigger':len(values)>=6 and p80-p20>4 and low>=2 and high>=2}

def measure(pcm,out,*,ffmpeg='ffmpeg',timeout=3600):
    ffmpeg=_ffmpeg_bin(ffmpeg)
    run_env = None
    try:
        from fine_runtime import media_subprocess_env
        run_env = media_subprocess_env(bin_path=ffmpeg)
    except Exception:
        pass
    out=Path(out);out.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory() as tmp:
        # M is the EBU 400ms momentary window, emitted every 100ms. Peak and
        # LUFS fields serve volume inspection only, never red/blue classification.
        cmd=[ffmpeg,'-nostdin','-hide_banner','-i',str(pcm),'-vn','-af',
             'ebur128=metadata=1:peak=true,astats=metadata=1:reset=1,ametadata=print:file=windows.txt','-f','null','-']
        run=subprocess.run(cmd,cwd=tmp,capture_output=True,text=True,timeout=timeout,env=run_env)
        require(run.returncode==0,'A1响度测量失败：'+run.stderr[-500:])
        text=(Path(tmp)/'windows.txt').read_text();(out/'400ms-metadata.txt').write_text(text)
        windows=[];current=None
        for line in text.splitlines():
            m=re.search(r'pts_time:([\d.eE+-]+)',line)
            if m:current={'start_ms':float(m[1])*1000};windows.append(current);continue
            m=re.match(r'(lavfi\.[^=]+)=(.+)',line)
            if m and current is not None:current[m[1]]=m[2]
        momentary_stderr=run.stderr
        (out/'ffmpeg-momentary.log').write_text(momentary_stderr)
    # Single-pass: extract Integrated LUFS, LRA, and True Peak directly from ebur128 summary;
    # fall back to loudnorm only if ebur128 summary fields are absent.
    summary=_parse_ebur128_summary(momentary_stderr)
    if summary is not None:
        (out/'ffmpeg-summary.log').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    else:
        run=subprocess.run([ffmpeg,'-nostdin','-hide_banner','-i',str(pcm),'-vn','-af',
            'loudnorm=I=-24:TP=-3:LRA=7:print_format=json','-f','null','-'],capture_output=True,text=True,timeout=timeout,env=run_env)
        require(run.returncode==0,'A1整体响度/真峰值测量失败：'+run.stderr[-500:])
        match=re.search(r'\{\s*"input_i".*?\}',run.stderr,re.S);require(match,'FFmpeg缺输入LUFS/LRA/真峰值')
        summary=json.loads(match[0]);(out/'ffmpeg-summary.log').write_text(run.stderr)
    peaks=[finite(r['lavfi.astats.Overall.Peak_level']) for r in windows if 'lavfi.astats.Overall.Peak_level' in r]
    peaks=[p for p in peaks if p is not None]
    # Read all channel/overall tail peaks too, so a final <100ms impulse is kept.
    peaks.extend(float(x) for x in re.findall(r'Peak level dB:\s*([-+]?\d+(?:\.\d+)?)',momentary_stderr))
    return windows,{'integrated_lufs':finite(summary['input_i']),'lra_lu':finite(summary['input_lra']),
        'sample_peak_dbfs':max(peaks) if peaks else None,'true_peak_dbtp':finite(summary['input_tp'])}

def analyze_pcm(root, snapshot, frames, pcm, speech, *, adjusted=False, config=None, comparison_frames=()):
    config = config or {}
    windows, metrics = measure(pcm, root, ffmpeg=config.get('ffmpeg','ffmpeg'),
                               timeout=config.get('timeout',3600))
    start = frames[0]
    rate = Fraction(str(snapshot['settings']['timelineFrameRate']).split()[0])
    def frame_pair(row):
        end_ms = row['start_ms'] + 100
        return (start + round((end_ms - 400) * float(rate) / 1000),
                start + round(end_ms * float(rate) / 1000))

    # A gain change can alter VAD boundaries. Preserve the original coordinates for the A/B check.
    wanted = {tuple(frames) for frames in comparison_frames}
    matched = []
    for row in windows if wanted else ():
        pair = frame_pair(row)
        if pair in wanted:
            value = finite(row.get('lavfi.r128.M', '-inf'))
            matched.append({'frames': list(pair), 'lufs': value if value is not None and value > -100 else None})

    # Build 400 ms peaks from the four constituent 100 ms sample-peak measurements.
    short_peaks = [finite(row.get('lavfi.astats.Overall.Peak_level', '-inf')) for row in windows]
    window_peaks = []
    for i in range(len(windows)):
        values = [peak for peak in short_peaks[max(0, i-3):i+1] if peak is not None]
        window_peaks.append(max(values) if values else None)
    window_starts = [row['start_ms'] for row in windows]
    windows_sorted = all(window_starts[i] <= window_starts[i + 1] for i in range(len(window_starts) - 1))
    segments = []
    all_windows = []
    for a,b in speech:
        lo=float(Fraction((a-start)*1000,rate));hi=float(Fraction((b-start)*1000,rate));values=[];peaks=[];representative_peaks=[]
        if windows_sorted:
            idx_lo = bisect_left(window_starts, lo - 1e-5)
            idx_hi = bisect_right(window_starts, hi + 1e-5)
            index_iter = range(idx_lo, idx_hi)
        else:
            index_iter = range(len(windows))
        for i in index_iter:
            row = windows[i]
            end=row['start_ms']+100;begin=end-400
            if lo-1e-5<=begin and end<=hi+1e-5:
                value=finite(row.get('lavfi.r128.M','-inf'))
                if value is not None and value>-100:
                    values.append(value)
                    all_windows.append({'frames': list(frame_pair(row)), 'lufs': value})
                    if window_peaks[i] is not None:
                        representative_peaks.append(window_peaks[i])
            if lo<=row['start_ms']<hi and row.get('lavfi.astats.Overall.Peak_level'):
                value=finite(row['lavfi.astats.Overall.Peak_level'])
                if value is not None:peaks.append(value)
        segments.append({'frames':[a,b],'windows':len(values),'median_400ms_lufs':percentile(values,.5) if values else None,
                         'min_400ms_lufs':min(values) if values else None,'max_400ms_lufs':max(values) if values else None,
                         'start_to_end_delta_lu':values[-1]-values[0] if len(values)>1 else None,
                         'sample_peak_dbfs':max(peaks) if peaks else None,
                         'median_400ms_peak_dbfs':percentile(representative_peaks,.5) if representative_peaks else None})
    dist=distribution(segments);joints=[]
    cuts=sorted({c['start'] for c in snapshot['tracks']['audio'] if c['track']==1}|
                {c['end'] for c in snapshot['tracks']['audio'] if c['track']==1})
    tol = math.ceil(float(rate) * 0.4)
    by_end = sorted(enumerate(all_windows), key=lambda p: (p[1]['frames'][1], p[0]))
    end_keys = [p[1]['frames'][1] for p in by_end]
    by_start = sorted(enumerate(all_windows), key=lambda p: (p[1]['frames'][0], p[0]))
    start_keys = [p[1]['frames'][0] for p in by_start]
    for at in cuts:
        bi_lo = bisect_left(end_keys, at - tol)
        bi_hi = bisect_right(end_keys, at)
        ai_lo = bisect_left(start_keys, at)
        ai_hi = bisect_right(start_keys, at + tol)
        if bi_lo < bi_hi and ai_lo < ai_hi:
            before_lufs = max(by_end[bi_lo:bi_hi], key=lambda p: p[0])[1]['lufs']
            after_lufs = min(by_start[ai_lo:ai_hi], key=lambda p: p[0])[1]['lufs']
            joints.append({'frame':at,'before_lufs':before_lufs,'after_lufs':after_lufs,'delta_lu':after_lufs-before_lufs})
    peak_ok=metrics['sample_peak_dbfs'] is None or metrics['sample_peak_dbfs']<=-3
    true_ok=not adjusted or metrics['true_peak_dbtp'] is None or metrics['true_peak_dbtp']<=-3
    return {'policy':POLICY,'status':'measured-requires-review' if dist['uneven_review_trigger'] or not peak_ok or not true_ok else 'measured',
        'frames':frames,
        'standard':STANDARD,'metrics':metrics,'speech_segments':segments,'speech_400ms_windows':all_windows,
        'speech_distribution':dist,'cut_joints':joints,'adjusted_audio':adjusted,'sample_peak_pass':peak_ok,
        **({'comparison_400ms_windows': matched} if wanted else {}),
        'adjusted_true_peak_pass':true_ok,'integrated_lufs_normalization_required':False,
        'processed_audio_generated':False,'measurement_metadata':record(Path(root)/'400ms-metadata.txt'),
        'limitation':'整体指标不代替局部试听；只调受影响讲话、平滑过渡，保持句内语气。通过后进入5.5。'}


def analyze(root,handoff,snapshot,review,config=None):
    vad = checked_vad(handoff,snapshot,review)
    pcm_ref = review['tracks']['A1']['pcm']
    frames = review['main_frames']
    report = analyze_pcm(root, snapshot, frames, bound_file(pcm_ref),
                         vad.get('speech_core',vad['speech']),
                         adjusted=review.get('adjusted_audio') is True, config=config)
    return {**report, 'binding':binding(handoff,snapshot), 'audio_signature':audio_signature(snapshot,frames),
            'pcm':pcm_ref, 'vad_report':review['vad_report']}


def check_stage(handoff,timeline,revision,content):
    require(content.get('sound_level_report'),'音量验收缺截图标准的A1实测回执')
    report=load(bound_file(content['sound_level_report']))
    require(report.get('policy')==POLICY and report.get('standard')==STANDARD
        and report.get('binding',{}).get('handoff_id')==handoff['handoff_id']
        and report['binding'].get('timeline_id')==timeline and report['binding'].get('timeline_revision')==revision,
        '音量回执不是当前A1/过程轴修订或400ms标准')
    bound_file(report['pcm']);bound_file(report['vad_report'])
    require(report['speech_distribution']==distribution(report['speech_segments']),'P20/P80讲话分布不可只勾选通过')
    metrics=report.get('metrics',{})
    peak=metrics.get('sample_peak_dbfs');true_peak=metrics.get('true_peak_dbtp')
    require(report.get('sample_peak_pass') is True and report.get('adjusted_true_peak_pass') is True
            and (peak is None or math.isfinite(peak) and peak<=-3)
            and (not report.get('adjusted_audio') or true_peak is None or math.isfinite(true_peak) and true_peak<=-3),
            '采样峰值须≤−3dBFS；调整音频真峰值须≤−3dBTP')
    if report['speech_distribution']['uneven_review_trigger']:
        require(content.get('observed',{}).get('uneven_regions_auditioned') is True
                and content.get('level_decision') in ('natural_dynamics_accepted','locally_adjusted_and_remeasured'),
                'P20–P80超过4LU且两端各2段时须局部试听复核，不自动拉平全片')
    if report['adjusted_audio']:
        require(all(content.get('observed',{}).get(k) is True for k in ('adjusted_distribution_remeasured','sync_verified','cut_joints_auditioned')),
                '调整后须复测讲话分布、同步及接缝听感')
    return report
