"""Authorised black-group assembly on one native duplicate; never edit 02.

Only the temporary black/silent dependency is generated with FFmpeg. The final
MOV remains a Resolve Deliver job using the separately confirmed native preset.
Native splitting, disabled-caption rendering and actual picture output need live
verification; metadata/mock success does not establish those capabilities.
"""
from __future__ import annotations

from fractions import Fraction
from frame_rates import ntsc_mov_timescale_args, STANDARD_NTSC_RATES, resolve_rate
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from course_plan import load, require, safe_link_or_copy, sha
from course_workflow import write
from deliver_settings import confirmed_preset
from delivery_plan import authorized, bound_file
from resolve_course import (require_writable, sdk_call)
from resolve_revision import collect, digest
from resolve_safety import sdk_list
from shared_padding import validate_plan


BLACK_SIGNAL_POLICY = 'exact-yuv-black-zero-pcm-v1'


def _run(command, timeout, label):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ValueError(f'缺少本机工具 {command[0]}，无法{label}；不换编码或跳过核验') from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f'{label}超时；未核验依赖不能入队') from exc


def _call(obj, name, *args, write_operation=False):
    method = getattr(obj, name, None)
    require(callable(method), f'本机官方SDK缺少 {type(obj).__name__}.{name}；不能构建补黑组')
    return sdk_call('shared-base:' + name, method, *args, mutates=write_operation)


def _authorisation(manifest, binding, export_plan_path, approval_path, preset_name, preset_evidence):
    """Finish every file/preset/approval gate before an SDK or FFmpeg write."""
    export_plan_path, approval_path = Path(export_plan_path), Path(approval_path)
    export_plan = load(export_plan_path)
    require(export_plan.get('base_group')=='padded', '补黑导出仅支持明确的补黑组计划')
    require(export_plan.get('binding') == binding, '共用底板导出计划来源不符')
    auth = authorized(approval_path, binding, 'shared-base-export', export_plan_path)
    preset = confirmed_preset(Path(preset_evidence), preset_name)
    require(auth.get('preset') == preset_name and auth.get('preset_evidence') == preset['record']
            and auth.get('format') == 'mov' and auth.get('codec') == preset['codec']
            and isinstance(auth.get('segments'), list) and auth['segments']
            and all(type(n) is int and n > 0 for n in auth['segments'])
            and len(set(auth['segments'])) == len(auth['segments'])
            and set(auth['segments']) <= {s['ordinal'] for s in export_plan['segments']},
            '共用底板预设、编码或分段范围未获明确授权')
    require(isinstance(export_plan.get('padding_plan'), dict), '共用底板未绑定共同补黑计划')
    padding_path = bound_file(export_plan['padding_plan'])
    padding = validate_plan(load(padding_path), binding)
    require(export_plan.get('frames') == padding['frames'] and
            Fraction(export_plan['rate']) == Fraction(padding['rate']) == Fraction(manifest['source']['rate']),
            '共用底板派生总长或帧率不符')
    require(padding['entries'], '无补黑条目应直接沿用原二号导出路径')
    return export_plan, padding, preset, auth


def _black_probe(path, frames, rate, resolution):
    result = _run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
                  30, '读回共用黑场依赖')
    require(result.returncode == 0, '共用黑场依赖不能读回：' + result.stderr.strip())
    data = json.loads(result.stdout); streams = data.get('streams', [])
    videos = [r for r in streams if r.get('codec_type') == 'video']
    audios = [r for r in streams if r.get('codec_type') == 'audio']
    require(len(videos) == len(audios) == 1 and not any(r.get('codec_type') == 'subtitle' for r in streams),
            '共用黑场依赖须为一条视频和一条立体声，无字幕')
    v, a = videos[0], audios[0]
    require(v.get('codec_name') == 'prores' and [v.get('width'), v.get('height')] == resolution
            and int(v.get('nb_frames', -1)) == frames and Fraction(v.get('avg_frame_rate', '0')) == Fraction(rate)
            and a.get('codec_name') == 'pcm_s16le' and a.get('channels') == 2
            and a.get('sample_rate') == '48000', '共用黑场依赖的帧数、分辨率、帧率或立体声不符')
    return {'frames': frames, 'rate': str(Fraction(rate)), 'resolution': resolution,
            'video': 'prores', 'audio': 'pcm_s16le', 'channels': 2, 'subtitle_tracks': 0}


def _black_signal(path, frames, rate):
    """Check every pixel and audio sample of a new internal dependency once.

    This intentionally accepts the factory's constant limited-range ProRes black
    only, not arbitrary dark pictures or merely low-volume audio. The input is a
    generated dependency, never a course movie or decoded original-audio cache.
    """
    filters = ('[0:v:0]format=yuv444p,signalstats,metadata=mode=print:file=-[v];'
               '[0:a:0]astats=metadata=1:reset=0,ametadata=mode=print:file=-[a]')
    command = ['ffmpeg', '-v', 'error', '-nostdin', '-i', str(path), '-filter_complex', filters,
               '-map', '[v]', '-map', '[a]', '-f', 'null', '-']
    result = _run(command, 300, '核验生成黑场依赖的像素与零音')
    require(result.returncode == 0, '生成黑场依赖的像素/零音核验工具失败：' + result.stderr.strip())
    values = {}
    for line in result.stdout.splitlines():
        if '=' in line:
            key, value = line.strip().split('=', 1)
            values.setdefault(key, []).append(value)
    for key, expected in (('YMIN', 16), ('YMAX', 16), ('UMIN', 128), ('UMAX', 128), ('VMIN', 128), ('VMAX', 128)):
        seen = values.get('lavfi.signalstats.' + key, [])
        try:
            valid = len(seen) == frames and all(Fraction(v) == expected for v in seen)
        except (ValueError, ZeroDivisionError):
            valid = False
        require(valid, f'生成黑场依赖并非逐帧纯黑，或缺少完整像素记录：{key}')
    for channel in ('1', '2', 'Overall'):
        for statistic in ('Peak_level', 'RMS_level'):
            seen = values.get(f'lavfi.astats.{channel}.{statistic}', [])
            try:
                valid = bool(seen) and all(float(v) == float('-inf') for v in seen)
            except ValueError:
                valid = False
            require(valid, f'生成黑场依赖不是双声道零音，或缺少信号记录：{channel}.{statistic}')
    try:
        samples = values['lavfi.astats.Overall.Number_of_samples']
        last = Fraction(samples[-1])
        expected = Fraction(frames * 48000, 1) / Fraction(rate)
        # The observed PCM count is integral, while NTSC frame endpoints can lie between samples.
        valid = last.denominator == 1 and last > 0 and expected.numerator // expected.denominator <= last <= (
            expected.numerator + expected.denominator - 1) // expected.denominator
    except (KeyError, IndexError, ValueError, ZeroDivisionError):
        valid = False
    require(valid, '生成黑场依赖的零音样本覆盖不完整')
    return {'policy': BLACK_SIGNAL_POLICY, 'video_frames': frames,
            'limited_yuv8': {'Y': 16, 'U': 128, 'V': 128},
            'audio_channels': 2, 'audio_samples': int(last), 'audio_peak': '-inf', 'audio_rms': '-inf'}


def _signal_receipt(path):
    receipt_path = Path(path).with_suffix('.json')
    require(receipt_path.is_file(), '黑场依赖缺少逐像素/零音核验回执')
    receipt = load(receipt_path)
    require(receipt.get('sha256') == sha(path) and receipt.get('signal_verified') is True
            and receipt.get('signal', {}).get('policy') == BLACK_SIGNAL_POLICY,
            '黑场依赖的像素/零音核验未通过或已失效')
    return {'path': str(receipt_path.resolve()), 'sha256': sha(receipt_path)}


def black_dependency(directory, frames, rate, resolution):
    """Create one content-addressed internal black/stereo-silence MOV, never final output."""
    basis = {'policy': 'generated-black-stereo-v1', 'frames': frames,
             'rate': str(Fraction(rate)), 'resolution': resolution}
    key = digest(basis); directory = Path(directory)
    path, receipt_path = directory / (key + '.mov'), directory / (key + '.json')
    if receipt_path.is_file():
        old = load(receipt_path)
        require(old.get('basis') == basis and path.is_file() and old.get('sha256') == sha(path),
                '已有黑场依赖或回执发生变化，不覆盖')
        _black_probe(path, frames, rate, resolution)
        if old.get('signal_verified') is not True or old.get('signal', {}).get('policy') != BLACK_SIGNAL_POLICY:
            signal = _black_signal(path, frames, rate)
            write(receipt_path, dict(old, signal_verified=True, signal=signal))
        return path
    require(not path.exists(), '已有未登记的黑场依赖，不覆盖')
    directory.mkdir(parents=True, exist_ok=True)
    width, height = resolution
    duration = Fraction(frames, 1) / Fraction(rate)
    with TemporaryDirectory(dir=directory) as tmp:
        output = Path(tmp) / 'black.mov'
        if Fraction(rate) in STANDARD_NTSC_RATES:
            # Make both lavfi inputs finite; -frames:v/-shortest can stop PCM
            # one audio packet early at fractional NTSC endpoints.
            limits = ['-vf', f'trim=end_frame={frames}', '-af', f'atrim=end_sample={round(duration*48000)}']
            shortest = []
        else:
            limits = ['-frames:v', str(frames), '-t', f'{float(duration):.12f}']
            shortest = ['-shortest']
        command = ['ffmpeg', '-v', 'error', '-nostdin', '-n', '-f', 'lavfi', '-i',
                   f'color=c=black:s={width}x{height}:r={basis["rate"]}', '-f', 'lavfi', '-i',
                   'anullsrc=r=48000:cl=stereo', '-map', '0:v:0', '-map', '1:a:0',
                   *limits, *ntsc_mov_timescale_args(rate),
                   '-c:v', 'prores_ks', '-profile:v', '2', '-pix_fmt', 'yuv422p10le',
                   '-c:a', 'pcm_s16le', '-ar', '48000', '-ac', '2', *shortest, str(output)]
        result = _run(command, 300, '生成共用黑场依赖')
        require(result.returncode == 0 and output.is_file(), '生成共用黑场依赖失败：' + result.stderr.strip())
        observed = _black_probe(output, frames, rate, resolution)
        signal = _black_signal(output, frames, rate)
        try:
            safe_link_or_copy(output, path, move=False)
        except FileExistsError:
            require(sha(output) == sha(path), '并发黑场依赖内容冲突，不覆盖')
        write(receipt_path, {'basis': basis, 'sha256': sha(path), 'observed': observed,
                             'signal_verified': True, 'signal': signal,
                             'generation': 'FFmpeg color=black + anullsrc stereo; internal dependency only'})
    return path


def _folder(parent, name):
    matches = [r for r in sdk_list(parent.GetSubFolderList(), 'shared-base-folders') if r.GetName() == name]
    require(len(matches) == 1, '缺少或重名既有课程素材箱：' + name)
    return matches[0]


def _display(timeline, manifest):
    for key, value in (('timelineFrameRate', manifest['source']['rate']),
                       ('timelineResolutionWidth', manifest['resolution'][0]),
                       ('timelineResolutionHeight', manifest['resolution'][1])):
        observed = timeline.GetSetting(key)
        try:
            valid = (resolve_rate(observed) == Fraction(str(value)) if key == 'timelineFrameRate'
                     else Fraction(str(observed)) == Fraction(str(value)))
        except (ValueError, ZeroDivisionError):
            valid = False
        require(valid, f'内部共用底板参数不符：{key} 应为{value}，实际{observed}')


def _track_states(timeline, kinds=('video', 'audio', 'subtitle')):
    result = {}
    for kind in kinds:
        count = timeline.GetTrackCount(kind)
        require(type(count) is int and count >= 0, '不能读取时间线轨道数量：' + kind)
        states = [_call(timeline, 'GetIsTrackEnabled', kind, n) for n in range(1, count + 1)]
        require(all(type(value) is bool for value in states), '不能明确读回时间线轨道启用状态：' + kind)
        result[kind] = states
    return result


def _same_av(source_states, copy_states):
    return all(source_states.get(kind) == copy_states.get(kind) for kind in ('video', 'audio'))


def ensure_shared_base(manager, project, source, manifest, run, binding, *, export_plan_path,
                       approval_path, preset_name, preset_evidence):
    """After complete export authorisation, make/reconcile a reusable internal axis.

    Invoke under the existing SDK lock. Existing unregistered or changed axes are
    refused, never deleted. Local native changes resume through their recorded operation cursor.
    """
    export_plan, padding, preset, auth = _authorisation(manifest, binding, export_plan_path,
                                                       approval_path, preset_name, preset_evidence)
    # The complete file/approval/preset gates above precede every SDK/FFmpeg write.
    require_writable(project)
    require(project.GetUniqueId() == binding['project_id'] and source.GetUniqueId() == binding['timeline_id'],
            '共用底板工程或原二号身份不符')
    original = collect(project, source)
    require(original['fingerprint'] == binding['fingerprint'] and source.GetStartFrame() == 0
            and source.GetEndFrame() == padding['source_frames'], '原二号现场或原帧数不是采用版')
    _display(source, manifest)
    source_states = _track_states(source)
    require(any(source_states['video']) and any(source_states['audio']),
            '采用二号轨道启用状态变化或全部关轨；至少须启用一路画面和原声，不修改原轴或入队')
    from shared_black_group import ensure
    return ensure(manager,project,source,manifest,run,binding,padding)
