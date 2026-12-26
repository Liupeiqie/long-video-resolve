"""Apply an approved Resolve preset and verify the settings the SDK and MOV expose."""
from fractions import Fraction
from frame_rates import resolve_rate
import json
import os
from pathlib import Path
import re
import subprocess

from course_plan import load, require, sha
from course_workflow import write

try:
    from ffmpeg_env import ffprobe_bin as _ffprobe_bin
except ImportError:
    def _ffprobe_bin() -> str:
        return (os.environ.get('LV_FFPROBE_BIN') or '').strip() or 'ffprobe'


MOV = '.mov'
MOV_MIME = 'video/quicktime'
RENDER_SPEC_PATH = Path(__file__).with_name('render_preset.json')
RENDER_SPEC = load(RENDER_SPEC_PATH)
require(RENDER_SPEC.get('schema') == 1 and RENDER_SPEC.get('codec_family') == 'H.265',
        '缺少或不支持共用 QuickTime/H.265 规格')
VIDEO_KBPS = RENDER_SPEC['video_kbps']
AUDIO_KBPS = RENDER_SPEC['audio_kbps']


def token(value):
    return re.sub(r'[^a-z0-9]', '', str(value).casefold())


def hevc(value):
    return token(value).startswith(('h265', 'hevc'))


def target_bitrate(value, kbps):
    text = str(value).strip()
    matched = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(kb/s|kbps|kbit/s|b/s|bps)?',text,re.IGNORECASE)
    if not matched:
        return False
    rate, unit = matched.groups()
    return Fraction(rate) in ((kbps,kbps*1000) if not unit else
                              (kbps*1000,) if unit.lower() in ('b/s','bps') else (kbps,))


def confirmed_preset(path, name):
    require(Path(path).is_file(), f'缺少已核定的 Deliver 预设凭据：{path}')
    path = Path(path)
    proof = load(path)
    wanted = {'preset': name, **{key: RENDER_SPEC[key] for key in (
        'format', 'encoder', 'video_kbps', 'multipass', 'audio_codec', 'audio_kbps', 'audio_channels')}}
    differences = [f'{key} 应为 {value}，实际 {proof.get(key, "缺失")}'
                   for key,value in wanted.items() if proof.get(key) != value]
    if proof.get('multipass')==1 and proof.get('multipass') is not True:
        differences.append('multipass 须是已确认开启的 true')
    if not hevc(proof.get('codec')):
        differences.append(f'codec 应为 H.265 的实际 SDK 选项，实际 {proof.get("codec", "缺失")}')
    if proof.get('profile') not in RENDER_SPEC['allowed_profiles']:
        differences.append(f'profile 应为已核定的 Main 或 Main 4:2:2 10，实际 {proof.get("profile", "缺失")}')
    if not str(proof.get('evidence') or '').strip():
        differences.append('缺少已在 Deliver 界面核对预设的证据')
    require(not differences, '导出预设差异：'+'；'.join(differences))
    return {**proof, 'record':{'path':str(path.resolve()),'sha256':sha(path)}}


def inspect_job(job, basis):
    preset = basis['preset']
    path = Path(basis['output'])
    start,end = basis['range']
    width,height = basis['resolution']
    required = {'TimelineName':basis['timeline'], 'TargetDir':str(path.parent),
                'MarkIn':start, 'MarkOut':end-1}
    differences = [f'{key} 应为 {value}，实际 {job.get(key, "缺失")}'
                   for key,value in required.items() if job.get(key)!=value]
    actual_name = Path(str(job.get('OutputFilename') or '')).name
    if actual_name not in (path.name, path.stem):
        differences.append(f'OutputFilename 应为 {path.name}，实际 {actual_name or "缺失"}')
    checks = {
        'PresetName': (preset['preset'], lambda v: v==preset['preset'] or token(v)=='custom'),
        'VideoFormat': ('QuickTime', lambda v: token(v) in ('mov','quicktime')),
        'VideoCodec': ('H.265', hevc),
        'AudioCodec': (RENDER_SPEC['audio_codec'], lambda v: token(v)==token(RENDER_SPEC['audio_codec'])),
        'EncodingProfile': (preset['profile'], lambda v: token(v)==token(preset['profile'])),
        'MultiPassEncode': (RENDER_SPEC['multipass'], lambda v: v is RENDER_SPEC['multipass']),
        'FormatWidth': (width, lambda v: str(v)==str(width)),
        'FormatHeight': (height, lambda v: str(v)==str(height)),
        'FrameRate': (basis['rate'], lambda v: resolve_rate(v)==Fraction(basis['rate'])),
        'FormatFrameRate': (basis['rate'], lambda v: resolve_rate(v)==Fraction(basis['rate'])),
        'IsExportAudio': (True, lambda v: v is True),
        'IsExportVideo': (True, lambda v: v is True),
        'RenderMode': ('Single clip', lambda v: token(v)=='singleclip'),
        'Encoder': (RENDER_SPEC['encoder'], lambda v: token(v)==token(RENDER_SPEC['encoder'])),
        'VideoQuality': (VIDEO_KBPS, lambda v: target_bitrate(v,VIDEO_KBPS)),
        'AudioBitRate': (AUDIO_KBPS, lambda v: target_bitrate(v,AUDIO_KBPS)),
        'AudioChannels': (RENDER_SPEC['audio_channels'], lambda v: str(v)==str(RENDER_SPEC['audio_channels'])),
        'ExportSubtitle': (basis['burn'], lambda v: v is basis['burn']),
        'ReplaceExistingFilesInPlace': (False, lambda v: v is False),
    }
    if basis['burn']:
        checks['SubtitleFormat'] = ('BurnIn', lambda v: token(v)=='burnin')
    observed = {**{key:job.get(key) for key in required}, 'OutputFilename':actual_name}
    unavailable = []
    for key,(expected,valid) in checks.items():
        value = job.get(key)
        if value is None or value=='':
            unavailable.append(key)
            continue
        try:
            matches = valid(value)
        except (ValueError, ZeroDivisionError, TypeError):
            matches = False
        if not matches:
            differences.append(f'{key} 应为 {expected}，实际 {value}')
        observed[key] = value
    return {'observed':observed,'not_exposed':unavailable,'differences':differences}


def queue_mov(project, job_path, basis):
    """Queue, but do not render. Reuse only render jobs bound to the same approval."""
    path = Path(basis['output'])
    preset = basis['preset']
    jobs = project.GetRenderJobList()
    require(isinstance(jobs,list), '无法读取 Deliver 队列')
    prior = load(job_path) if job_path.is_file() else {}
    require(not prior or prior['basis']==basis, f'输出已有不同版本的授权或队列登记：{path}')
    if prior.get('status')=='queued':
        existing = next((row for row in jobs if row.get('JobId')==prior['job_id']),None)
        if existing:
            checked = inspect_job(existing,basis)
            require(not checked['differences'],'导出任务差异：'+'；'.join(checked['differences']))
        else:
            require(path.is_file(), f'找不到已登记任务或产物：{path}')
        return prior
    require(not prior, f'上一次排队状态待核对：{job_path}')
    require(not path.exists(), f'输出路径已有未登记的文件：{path}')
    require(not any(Path(str(row.get('OutputFilename') or '')).name.casefold() in
                    (path.stem.casefold(),path.name.casefold()) and row.get('TargetDir')==str(path.parent)
                    for row in jobs), f'路径已有未登记的队列任务：{path}')
    names = project.GetRenderPresetList()
    require(isinstance(names,list) and preset['preset'] in names and project.LoadRenderPreset(preset['preset']),
            f'缺少或不能加载已核定的 Resolve 预设：{preset["preset"]}')
    current = project.GetCurrentRenderFormatAndCodec() or {}
    require(token(current.get('format')) in ('mov','quicktime') and
            token(current.get('codec'))==token(preset['codec']),
            f'活动预设应为 QuickTime/H.265 ({preset["codec"]})，实际 {current}')
    start,end = basis['range']
    width,height = basis['resolution']
    settings = {'SelectAllFrames':False,'MarkIn':start,'MarkOut':end-1,'TargetDir':str(path.parent),
                'CustomName':path.stem,'ExportAudio':True,'ExportVideo':True,'ExportSubtitle':basis['burn'],
                'UseUniqueFilenames':False,'ReplaceExistingFilesInPlace':False,
                'FormatWidth':width,'FormatHeight':height,'FrameRate':float(Fraction(basis['rate']))}
    if basis['burn']:
        settings['SubtitleFormat'] = 'BurnIn'
    require(project.SetCurrentRenderMode(1) and project.GetCurrentRenderMode()==1
            and project.SetRenderSettings(settings), f'无法应用单片导出范围或字幕模式：{path.name} {settings}')
    job_path.parent.mkdir(parents=True,exist_ok=True)
    write(job_path,{'basis':basis,'status':'adding'})
    job_id = project.AddRenderJob()
    require(job_id, f'Deliver 未能入队：{path}')
    rows = project.GetRenderJobList()
    actual = next((row for row in rows if row.get('JobId')==job_id),None) if isinstance(rows,list) else None
    readback = inspect_job(actual,basis) if actual else {'differences':['找不到刚入队的任务']}
    if readback['differences']:
        removed = project.DeleteRenderJob(job_id)
        write(job_path,{'basis':basis,'status':'rejected','job_id':job_id,
                        'removed':bool(removed),'readback':readback})
        raise ValueError('导出任务差异：'+'；'.join(readback['differences'])
                         +('；新增任务已撤下' if removed else '；新增任务未能撤下，请勿渲染'))
    result = {'basis':basis,'status':'queued','job_id':job_id,'readback':readback,'requested':settings}
    write(job_path,result)
    return result


def probe_mov(path, frames, rate, resolution, profile):
    result = subprocess.run([_ffprobe_bin(),'-v','error','-show_streams','-show_format','-of','json',str(path)],
                            capture_output=True,encoding='utf-8',timeout=30)
    require(result.returncode==0, f'无法读取导出文件 {path}：{result.stderr.strip()}')
    metadata = json.loads(result.stdout)
    streams = metadata.get('streams', [])
    videos = [s for s in streams if s.get('codec_type')=='video']
    audios = [s for s in streams if s.get('codec_type')=='audio']
    fmt = metadata.get('format', {})
    brand = fmt.get('tags', {}).get('major_brand', '')
    differences = []
    if path.suffix.lower()!=MOV or 'mov' not in fmt.get('format_name','').split(',') or brand.strip()!='qt':
        differences.append(f'应为 QuickTime MOV，实际容器 {fmt.get("format_name")}，brand {brand!r}')
    if len(videos)!=1 or len(audios)!=1:
        differences.append(f'应为一条视频和一条立体声音频，实际 {len(videos)} 视频、{len(audios)} 音频')
    if any(s.get('codec_type')=='subtitle' for s in streams):
        differences.append('文件含内嵌字幕轨')
    if len(videos)==1:
        video = videos[0]
        actual_profile = token(video.get('profile'))
        pixels = video.get('pix_fmt','')
        valid_profile = (actual_profile=='main' if profile=='Main' else
                         actual_profile in ('main42210','rext','rangextensions','rangeextensions')
                         and pixels in ('yuv422p10le','yuv422p10be'))
        observed = {'codec':video.get('codec_name'), 'profile':video.get('profile'),'pix_fmt':pixels,
                    'frames':video.get('nb_frames'),'rate':video.get('avg_frame_rate'),
                    'resolution':[video.get('width'),video.get('height')],
                    'actual_bit_rate':video.get('bit_rate')}
        try:
            valid_frames = int(observed['frames'])==frames and Fraction(observed['rate'])==Fraction(rate)
        except (ValueError, ZeroDivisionError, TypeError):
            valid_frames = False
        if not (observed['codec']=='hevc' and valid_profile and valid_frames and observed['resolution']==resolution):
            differences.append(f'视频应为 H.265/{profile}、{frames} 帧、{rate} fps、{resolution}，实际 {observed}')
    if len(audios)==1:
        audio = audios[0]
        if not (audio.get('codec_name')=='aac' and audio.get('channels')==2
                and audio.get('channel_layout') in (None,'stereo')):
            differences.append(f'音频应为 AAC 立体声，实际 {audio.get("codec_name")}/{audio.get("channels")}/{audio.get("channel_layout")}')
    require(not differences, f'{path.name} 导出差异：'+'；'.join(differences))
    return {'container':'quicktime','mime_type':MOV_MIME,'video':observed,
            'audio':{'codec':'aac','channels':2,'actual_bit_rate':audio.get('bit_rate')},'subtitle_tracks':0}
