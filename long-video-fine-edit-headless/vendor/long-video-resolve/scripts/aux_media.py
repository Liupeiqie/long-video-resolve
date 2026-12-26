#!/usr/bin/env python3
"""Prepare and export only the source intervals verified on the auxiliary timeline."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from frame_rates import ntsc_mov_timescale_args
import json
import math
import os
import re
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from course_plan import (course_project_path, load, merge_ranges,
                         require, require_course_run_directory, require_no_symlinks, safe_link_or_copy, sha, delivery_name)
from course_workflow import write
from course_runner import run_lock
from delivery_plan import adopt, authorized, bound_file, context, record
from resolve_course import (retained_pieces, validate_protected_audio_plan, AUX_AUDIO_POLICY, auxiliary_scene_ranges, get_timeline, sdk_manager, sdk_lock, verify, auxiliary_layout, auxiliary_spans, load_protected_chanting_actions)
from resolve_revision import collect, read_live
from scene_detection import check_pts, identity, same_identity

try:
    from ffmpeg_env import (
        ffmpeg_bin as _ffmpeg_bin,
        ffprobe_bin as _ffprobe_bin,
        filter_complex_script_flag as _filter_complex_script_flag,
        has_encoder as _has_encoder,
        record_hw_fallback as _record_hw_fallback,
    )
except ImportError:
    def _ffmpeg_bin() -> str:
        return (os.environ.get('LV_FFMPEG_BIN') or '').strip() or 'ffmpeg'

    def _ffprobe_bin() -> str:
        return (os.environ.get('LV_FFPROBE_BIN') or '').strip() or 'ffprobe'

    def _filter_complex_script_flag() -> str:
        return '-filter_complex_script'

    def _has_encoder(name: str) -> bool:
        try:
            out = subprocess.check_output([_ffmpeg_bin(), '-hide_banner', '-encoders'], text=True, stderr=subprocess.DEVNULL, timeout=10)
            return f' {name} ' in out
        except (subprocess.SubprocessError, OSError):
            return False

    def _record_hw_fallback(kind: str, reason: str, *, emit_stderr: bool = True) -> None:
        if emit_stderr:
            print(f'[aux_media] hw_fallback kind={kind} reason={reason}', file=sys.stderr)


def _prefer_prores_videotoolbox() -> bool:
    return (
        sys.platform == 'darwin'
        and os.environ.get('LV_DISABLE_HW_ENCODE') != '1'
        and _has_encoder('prores_videotoolbox')
    )


def _prores_codec_args(use_hw: bool) -> list[str]:
    if use_hw:
        return ['-c:v', 'prores_videotoolbox', '-profile:v', '3', '-pix_fmt', 'p210le']
    return ['-c:v', 'prores_ks', '-profile:v', '3', '-pix_fmt', 'yuv422p10le']


def asset_lists(expected, reinsert):
    scene_assets = auxiliary_layout(expected)
    uses = []
    for original in reinsert:
        sf = original["source_frames"]
        matches = [q for q in scene_assets if q["kind"] in ("insert","protected_audio")
                   and q["source_frames"][0]<sf[1] and sf[0]<q["source_frames"][1]]
        require(sum(min(sf[1],q["source_frames"][1])-max(sf[0],q["source_frames"][0]) for q in matches)==sf[1]-sf[0],
                "回插素材超出三号核定中插范围")
        require(len(matches)==1, "回插素材跨多个三号物理资产，须先按物理资产拆分")
        q = matches[0]
        a,b = q["source_frames"]
        uses.append({**original, "kind":"insert", "asset_kind":q["kind"],
                     "asset_id":q["asset_id"], "axis03_frames":q["axis03_frames"],
                     "asset_source_frames":[a,b], "asset_frames":[sf[0]-a,sf[1]-a]})
    used_assets = {r["asset_id"] for r in uses}
    extra_protected = [{**r, "kind":"insert", "asset_kind":"protected_audio",
                        "asset_source_frames":r["source_frames"],
                        "asset_frames":[0,r["source_frames"][1]-r["source_frames"][0]]}
                       for r in scene_assets if r["kind"]=="protected_audio" and r["asset_id"] not in used_assets]
    return scene_assets, uses + extra_protected + [r for r in scene_assets if r["kind"]=="audience"]


def build_plan(manifest, rough, edit, binding, run):
    receipt = load(run/'03.receipt.json')
    scenes_path = run/'scenes.json'
    scenes_digest = sha(scenes_path)
    require(edit['scenes_sha256']==scenes_digest, '镜头分类版本变化')
    expected = [list(row) for row in auxiliary_scene_ranges(
        load(scenes_path), edit, protected_actions=load_protected_chanting_actions(run))]
    validate_protected_audio_plan(run, load(scenes_path), edit, load_protected_chanting_actions(run, mode='frozen'))
    has_axis = bool(expected)
    require(receipt.get('status') == ('structural-pass' if has_axis else 'no-audience-or-inserts'),
            '三号轴尚未核验或无素材结论不符')
    if has_axis:
        original = load(run/'01.sdk.json')
        require(receipt.get('project_id')==binding['project_id']==original['project_id']
                and receipt.get('parent_timeline_id')==original['timeline_id']
                and receipt.get('parent_fingerprint')==original['fingerprint']
                and receipt.get('scene_sha256')==scenes_digest
                and receipt.get('source_ranges')==expected
                and receipt.get('audio_policy')==AUX_AUDIO_POLICY
                and receipt.get('layout_policy')=='packed-assets-v1'
                and receipt.get('assets')==auxiliary_layout(expected),
                '缺少本版三号与父轴的声画保存回读；不得拿旧版无声三号出件')
    scene_assets, assets = asset_lists(expected, rough.get('insert_boundaries', []))
    return {'binding':binding,'source':manifest['source'],'axis03':receipt,
            'expected_ranges':expected,'scene_assets':scene_assets,'assets':assets}



def insert_catalog(scenes, edit, captions, review):
    """Agent chooses disposition; script derives final-02 ranges and asset links."""
    entries=auxiliary_layout(auxiliary_scene_ranges(scenes,edit))
    inserts=[r for r in entries if r['kind']=='insert']
    tea_shots = {(s['start'], s['end']) for s in scenes.get('shots', []) if s.get('insert_kind') == 'tea_drinking'}
    choices=review.get('insert_actions',[])
    require(len(choices)==len(inserts) and len({r['event_id'] for r in choices})==len(choices)
            and {r['event_id'] for r in choices}=={r['event_id'] for r in inserts},
            '须逐项核定中插：keep（底板保留）、replace（回片替换）或 insert（明确抽出）')
    catalog=[]; boundaries=[]
    for asset in inserts:
        choice=next(r for r in choices if r['event_id']==asset['event_id'])
        mode=choice.get('mode'); a,b=asset['source_frames']
        approved={k:choice[k] for k in ('mode','confirmed','reason','evidence_ref','components','protected_audio_kind') if k in choice}
        require(mode in ('keep','replace','insert') and choice.get('confirmed') is True
                and choice.get('reason','').strip() and choice.get('evidence_ref'), '中插取舍缺实际依据')
        if (a, b) in tea_shots:
            require(mode == 'keep' and choice.get('components', ['video', 'audio']) == ['video', 'audio']
                    and not any(a < right and left < b for left, right in edit['deleted']),
                    '喝茶中插须在二号完整保留原声画')
            approved['insert_kind'] = 'tea_drinking'
        if choice.get('protected_audio_kind') in ('applause','laughter','tibetan-in-chinese-lecture','mantra'):
            require(mode in ('keep','replace') and choice.get('components',['video','audio'])==['video','audio'],
                    '掌声、笑声及已核准藏语/念咒中插须随底板上传并保留原声画素材')
            # Background-off returns may lose these sounds. Keep them on 02, and
            # always hand their original A/V and paired boundaries to fine editing.
            mode='replace'
            approved['mode']='replace'
        if mode=='insert':
            old=[r for r in edit.get('insert_boundaries',[]) if r['source_frames']==[a,b]]
            require(len(old)==1, '插入模式只适用于已明确抽出的中插，不能从二号再删一次')
            row={**asset,**old[0],**approved,'asset_frames':[0,b-a],'components':['video','audio']}
        else:
            pieces=retained_pieces(edit,a,b)
            require(pieces,'中插在二号没有保留内容，须核定已删除原因或明确抽出记录')
            components=choice.get('components',['video','audio'])
            require(components in (['video'],['video','audio']), '中插恢复只允许原画或完整原声画')
            complete=(sum(y-x for x,y,_ in pieces)==b-a and
                      all(x[2]+x[1]-x[0]==y[2] for x,y in zip(pieces,pieces[1:])))
            row={**asset,**approved,'components':components,
                 'timeline_ranges':[[out,out+y-x] for x,y,out in pieces]}
            if complete:
                pieces=[(a,b,pieces[0][2])]
            restored=[]
            for index,(x,y,start) in enumerate(pieces,1):
                stop=start+y-x
                left=[c for c in captions if c['end']<=start]
                right=[c for c in captions if c['start']>=stop]
                restored.append({**row,'event_id':asset['event_id'] if len(pieces)==1 else asset['event_id']+f'-part{index:02d}',
                    'source_frames':[x,y],'asset_source_frames':[a,b],
                    'asset_frames':[x-a,y-a],'axis02_frames':[start,stop],'timeline_range':[start,stop],
                    'before':{'frame':start,'cue_id':str(left[-1]['id']) if left else None},
                    'after':{'frame':stop,'cue_id':str(right[0]['id']) if right else None}})
            if len(restored)==1: row=restored[0]
            elif mode=='replace':
                catalog.append(row);boundaries.extend(restored);continue
        catalog.append(row)
        if mode!='keep': boundaries.append(row)
    return catalog,boundaries


def protected_audio_catalog(scenes, edit, captions, run_dir, *, protected_actions=None, existing_inserts=None):
    actions = list(protected_actions) if protected_actions is not None else load_protected_chanting_actions(run_dir, mode="frozen")
    entries = auxiliary_layout(auxiliary_scene_ranges(scenes, edit, protected_actions=actions))
    physical = [r for r in entries if r["kind"] in ("protected_audio","insert")]
    catalog, boundaries = [], []
    for act in actions:
        ref = act.get("evidence_ref")
        require(isinstance(ref,str) and ref.strip() and not ref.startswith("rough-cut:"), "念咒缺真实取证")
        sa,sb = act["source_frames"]
        parts = []
        for x,y,start in retained_pieces(edit,sa,sb):
            for q in physical:
                a,b = q["source_frames"]
                px,py = max(x,a),min(y,b)
                if px>=py:
                    continue
                lo,hi = start+px-x,start+py-x
                if q["kind"] == "insert":
                    uses = [r for r in (existing_inserts or []) if r.get("asset_id")==q["asset_id"]
                            and r["source_frames"][0] <= px < py <= r["source_frames"][1]]
                    require(len(uses)==1 and uses[0].get("mode")=="replace"
                            and uses[0].get("components")==["video","audio"], "念咒与中插恢复方式冲突")
                    uses[0].update(protected_audio_kind=act.get("protected_audio_kind") or act["kind"],
                                   has_subtitle=False, restore_mode="restore_av_no_dub")
                    continue
                row = {**act, "kind":"insert", "mode":"replace", "confirmed":True, "components":["video","audio"],
                       "has_subtitle":False, "restore_mode":"restore_av_no_dub", "asset_kind":q["kind"], "asset_id":q["asset_id"],
                       "axis03_frames":q["axis03_frames"], "source_frames":[px,py], "asset_source_frames":[a,b],
                       "asset_frames":[px-a,py-a], "axis02_frames":[lo,hi], "timeline_range":[lo,hi],
                       "before":{"frame":lo,"cue_id":next((str(c["id"]) for c in reversed(captions) if c["end"]<=lo),None)},
                       "after":{"frame":hi,"cue_id":next((str(c["id"]) for c in captions if c["start"]>=hi),None)}}
                parts.append(row)
                if not any(r["asset_id"]==q["asset_id"] for r in catalog):
                    catalog.append({**row, **q, "evidence_ref":ref, "asset_source_frames":[a,b]})
        for i,row in enumerate(parts,1):
            row["event_id"] = act["event_id"] if len(parts)==1 else act["event_id"]+f"-part{i:02d}"
            boundaries.append(row)
    require(len({r["event_id"] for r in boundaries})==len(boundaries), "念咒 event_id 重复")
    for asset in catalog:
        asset['usages']=[r for r in boundaries if r['asset_id']==asset['asset_id']]
        asset['timeline_ranges']=[r['axis02_frames'] for r in asset['usages']]
    return catalog, boundaries, actions

def protected_insert_rows(run, snapshot):
    """Read only a receipt bound to this timeline and edit; never trust a stale sidecar."""
    path = Path(run)/'protected-inserts.json'
    if not path.is_file():
        return []
    doc = load(path)
    require(doc.get('timeline_fingerprint') and doc['timeline_fingerprint']==snapshot['fingerprint'],
            '保护中插缺同版时间线指纹')
    edit = Path(run)/'edit.json'
    require(not edit.is_file() or doc.get('edit_sha256')==sha(edit), '保护中插 edit 摘要不符')
    rows = doc.get('inserts',[])
    require(len({r['event_id'] for r in rows})==len(rows), '保护中插 event_id 重复')
    for r in rows:
        sf,af = r['source_frames'],r['asset_frames']
        tl = r.get('axis02_frames') or r.get('timeline_range')
        require(tl and sf[1]-sf[0]==af[1]-af[0]==tl[1]-tl[0]>0
                and r['before']['frame']==tl[0] and r['after']['frame']==tl[1]
                and r.get('evidence_ref') and not str(r['evidence_ref']).startswith('rough-cut:'),
                '保护中插源帧、素材、时间线或证据不符')
        bound_file(r['media'])
    return rows


def empty_receipt(plan):
    return {'binding':plan['binding'],'axis03':plan['axis03'],'scene_assets':[],
            'inserts':[],'audience':[]}


def prepare(course, run):
    run = require_course_run_directory(load(course), run)
    require_no_symlinks(run)
    manifest, rough, edit, _, _, binding = context(course, run)
    plan = build_plan(manifest, rough, edit, binding, run)
    path = run/'aux-plan.json'
    adopt(path, plan)
    if not plan['scene_assets']:
        adopt(run/'aux-assets.json',empty_receipt(plan))
    return path


def media_info(path):
    data = subprocess.run([_ffprobe_bin(),'-v','error','-show_streams','-show_format','-of','json',str(path)],
                          capture_output=True, check=True, timeout=30)
    return json.loads(data.stdout)


def export_one(source, fps, row, target, sidecar, basis):
    start, end = row['source_frames']
    duration = Fraction(end-start,fps)
    def seconds(value):
        return f'{float(value):.9f}'

    # The source video was already verified CFR. Preserve input timestamps to audit
    # every selected source frame before emitting a zero-origin, standalone file.
    time_base = 1 / (fps * source['pts_stride'])
    start_pts = source['pts_start'] + start * source['pts_stride']
    end_pts = source['pts_start'] + end * source['pts_stride']
    absolute_start, absolute_end = start_pts*time_base, end_pts*time_base
    # Decode before the cut so compressed audio can restore its decoder state.
    # The original PTS bounds below still determine the exported interval.
    seek_micros = max(0, int(start * 1_000_000 / fps) - 200_000)
    seek = f'{seek_micros // 1_000_000}.{seek_micros % 1_000_000:06d}'
    filters = (f'[0:v:0]trim=start_pts={start_pts}:end_pts={end_pts},showinfo,setpts=PTS-STARTPTS[v];'
               f'[0:a:0]atrim=start={seconds(absolute_start)}:end={seconds(absolute_end)},'
               f'asetpts=PTS-round(({seconds(absolute_start)})/TB)[a]')
    base_args = [_ffmpeg_bin(),'-nostdin','-hide_banner','-nostats','-v','info','-xerror',
                 '-copyts','-ss',seek,'-threads','2','-i',source['path'],'-filter_complex_threads','2','-filter_complex',filters,
                 '-map','[v]','-map','[a]','-map_metadata','-1','-map_chapters','-1',
                 '-fps_mode','cfr','-r',str(fps),*ntsc_mov_timescale_args(fps)]
    timeout_s = max(120, math.ceil(duration) * 4)
    with TemporaryDirectory(dir=target.parent) as folder:
        temporary = Path(folder)/'asset.mov'
        encoded = None
        if _prefer_prores_videotoolbox():
            try:
                encoded = subprocess.run(
                    [*base_args, *_prores_codec_args(True), '-c:a', 'pcm_s24le', str(temporary)],
                    capture_output=True, check=True, timeout=timeout_s,
                )
            except (subprocess.SubprocessError, OSError) as exc:
                _record_hw_fallback('prores_videotoolbox:export_one', f'{type(exc).__name__}: {exc}')
                temporary.unlink(missing_ok=True)
                encoded = None
        if encoded is None:
            encoded = subprocess.run(
                [*base_args, *_prores_codec_args(False), '-c:a', 'pcm_s24le', str(temporary)],
                capture_output=True, check=True, timeout=timeout_s,
            )
        decoded_frames = re.findall(rb'Parsed_showinfo_[0-9]+[^\n]*?\bn:\s*(\d+)\s+pts:\s*(-?\d+)',
                                    encoded.stderr)
        check_pts(source,start,end,decoded_frames)
        info = media_info(temporary)
        video, = [s for s in info['streams'] if s['codec_type']=='video']
        audio, = [s for s in info['streams'] if s['codec_type']=='audio']
        require(int(video['nb_frames']) == end-start and Fraction(video['avg_frame_rate'])==fps
                and Fraction(video['start_time']) == 0
                and audio['codec_name']=='pcm_s24le' and audio['channels']==2
                and audio.get('channel_layout','stereo')=='stereo'
                and abs(Fraction(audio['start_time'])) <= 1/fps
                and abs(Fraction(audio['duration'])-duration)<=1/fps,
                '素材帧数、帧率、音轨或音画时长回读不符')
        require(same_identity(identity(Path(source['path'])), source['identity']), '导出过程中源文件变化')
        media = {**record(target,sha(temporary)), 'identity':identity(temporary),
                 'verification': {'frames':end-start,'first_source_pts':start_pts,
                                  'last_source_pts':end_pts-source['pts_stride'],
                                  'source_frame_grid_verified':True,'audio_codec':'pcm_s24le',
                                  'audio_channels':2,'audio_duration_s':audio['duration']}}
        sidecar.parent.mkdir(parents=True,exist_ok=True)
        write(sidecar,{'basis':basis,'media':media})
        # Same filesystem. Keep a completed file immutable on resume (exFAT-safe).
        safe_link_or_copy(temporary,target,move=True)
    return media


def export(course, run, plan_path, approval):
    run = require_course_run_directory(load(course), run)
    require_no_symlinks(run)
    require(Path(plan_path).resolve()==run/'aux-plan.json', '三号素材计划必须使用课程运行目录正式版本')
    manifest, rough, edit, _, _, binding = context(course, run)
    plan = load(plan_path)
    source = manifest['source']
    require(plan == build_plan(manifest,rough,edit,binding,run), '三号素材计划不是当前版本')
    fps = Fraction(source['rate'])
    path = run/'aux-assets.json'
    if not plan['scene_assets']:
        adopt(path,empty_receipt(plan))
        return path
    authorized(approval,binding,'aux-assets',plan_path)
    require(same_identity(identity(Path(source['path'])), source['identity']), '素材源文件已变化')
    with run_lock(run/'.aux-assets.lock',wait=True):
        require_no_symlinks(run)
        latest_manifest, latest_rough, latest_edit, _, _, latest_binding = context(course, run)
        require(plan == build_plan(latest_manifest,latest_rough,latest_edit,latest_binding,run),
                '三号素材计划在排队期间改变')
        authorized(approval,binding,'aux-assets',plan_path)
        live = read_live(binding['project_id'],binding['timeline_id'])
        require(live['fingerprint']==binding['fingerprint'],'二号轴自验收后发生变化')
        actual=read_live(binding['project_id'],plan['axis03']['timeline_id'])
        require(actual['fingerprint']==plan['axis03']['fingerprint'],'三号轴自保存回读后发生变化')
        assets = empty_receipt(plan)
        files = {}
        pending_jobs = []
        seen_keys = set()

        claimed = set()
        protected = load(run/'protected-inserts.json') if (run/'protected-inserts.json').is_file() else {}
        protected_paths = {r['media']['path'] for r in protected.get('inserts',[])}
        for row in plan['scene_assets']:
            a, b = row['source_frames']
            key = (row['asset_id'], a, b)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            category = '中插素材' if row['kind'] in ('insert','protected_audio') else '观众素材'
            output = course_project_path(manifest, 'xx视频素材', category,
                                         delivery_name(manifest, asset=row['asset_id'], extension='.mov'))
            require(str(output.resolve()) not in protected_paths and str(output.resolve()) not in claimed, '中插输出路径冲突')
            claimed.add(str(output.resolve()))
            output.parent.mkdir(parents=True, exist_ok=True)
            sidecar = run / 'aux-assets' / f"{row['kind']}-{a}-{b}.json"
            basis = {'source': source, 'source_frames': [a, b], 'kind': row['kind'],
                     'axis03': plan['axis03'], 'audio_policy': AUX_AUDIO_POLICY}
            saved = None
            if sidecar.exists():
                saved = load(sidecar)
                require(saved['basis'] == basis and saved['media']['path'] == str(output.resolve()),
                        '已出件素材版本不符')
                if output.exists():
                    bound_file(saved['media'])
            require(not output.exists() or sidecar.exists(), '已有无回执素材，请先核对文件再采纳')
            if output.exists():
                files[key] = saved['media']
            else:
                pending_jobs.append((key, row, output, sidecar, basis))

        if len(pending_jobs) > 1:
            workers = max(1, min(2, len(pending_jobs)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                exported_list = list(pool.map(
                    lambda job: (job[0], export_one(source, fps, job[1], job[2], job[3], job[4])),
                    pending_jobs,
                ))
            for key, media in exported_list:
                files[key] = media
        elif len(pending_jobs) == 1:
            key, row, output, sidecar, basis = pending_jobs[0]
            files[key] = export_one(source, fps, row, output, sidecar, basis)

        def output_row(row):
            a, b = row.get('asset_source_frames', row['source_frames'])
            key = (row['asset_id'], a, b)
            return {**row, 'media': files[key], 'source_rate': str(fps), 'source_path': source['path'],
                    'source_pts_start': source['pts_start'], 'source_pts_stride': source['pts_stride']}

        # Preserve original ordering in receipts.
        assets['scene_assets'] = [output_row(row) for row in plan['scene_assets']]
        for row in plan['assets']:
            assets['inserts' if row['kind'] in ('insert','protected_audio') else 'audience'].append(output_row(row))
        adopt(path,assets)
    return path


def _stream_start_frac(stream):
    raw = stream.get('start_time')
    return Fraction(raw) if raw not in (None, '', 'N/A') else Fraction(0)


def _exact_pts_select(spans, fps, v_stream):
    v_start = _stream_start_frac(v_stream)
    v_tb = Fraction(v_stream['time_base'])
    stride_q = Fraction(1, 1) / (fps * v_tb)
    raw_pts = v_stream.get('start_pts')
    if stride_q.denominator == 1 and raw_pts not in (None, '', 'N/A'):
        pts_start = int(raw_pts)
        pts_stride = int(stride_q)
        return '+'.join(
            f'between(pts,{pts_start + a * pts_stride},{pts_start + (b - 1) * pts_stride})'
            for a, b in spans
        )
    return '+'.join(
        f'between(floor((t-({float(v_start):.9f}))*{float(fps):.9f}+0.5),{a},{b - 1})'
        for a, b in spans
    )


def export_spans_exact(source, fps, spans, target, sidecar, basis, *, source_info=None):
    """Export one or more retained source frame spans as a single exact-frame, integer-sample-accurate ProRes+PCM24 MOV."""
    from media_engine import samples as frame_samples
    fps = Fraction(fps)
    require(spans and all(0 <= a < b for a, b in spans), '中插源帧范围无效')
    info_src = source_info or media_info(source['path'])
    v_src, = [s for s in info_src['streams'] if s['codec_type'] == 'video']
    a_src, = [s for s in info_src['streams'] if s['codec_type'] == 'audio']
    sr = int(a_src['sample_rate'])
    require(a_src['channels'] == 2, '原片须为双声道立体声')
    total_frames = sum(b - a for a, b in spans)
    duration = Fraction(total_frames, fps)
    timeout_s = max(120, math.ceil(duration) * 6)

    def _run_encode(pre_args, script_path, out_path):
        if _prefer_prores_videotoolbox():
            try:
                args_hw = [
                    _ffmpeg_bin(), '-nostdin', '-hide_banner', '-v', 'error', '-xerror',
                    *pre_args, '-filter_complex_threads', '2', _filter_complex_script_flag(), str(script_path),
                    '-map', '[v]', '-map', '[a]', '-map_metadata', '-1', '-map_chapters', '-1',
                    '-fps_mode', 'cfr', '-r', str(fps), *ntsc_mov_timescale_args(fps),
                    *_prores_codec_args(True), '-c:a', 'pcm_s24le', '-ac', '2', str(out_path),
                ]
                subprocess.run(args_hw, capture_output=True, check=True, timeout=timeout_s)
                return
            except (subprocess.SubprocessError, OSError) as exc:
                _record_hw_fallback('prores_videotoolbox:export_spans_exact', f'{type(exc).__name__}: {exc}')
                out_path.unlink(missing_ok=True)
        args_sw = [
            _ffmpeg_bin(), '-nostdin', '-hide_banner', '-v', 'error', '-xerror',
            *pre_args, '-filter_complex_threads', '2', _filter_complex_script_flag(), str(script_path),
            '-map', '[v]', '-map', '[a]', '-map_metadata', '-1', '-map_chapters', '-1',
            '-fps_mode', 'cfr', '-r', str(fps), *ntsc_mov_timescale_args(fps),
            *_prores_codec_args(False), '-c:a', 'pcm_s24le', '-ac', '2', str(out_path),
        ]
        subprocess.run(args_sw, capture_output=True, check=True, timeout=timeout_s)

    def _verify_output(out_path):
        info = media_info(out_path)
        video, = [s for s in info['streams'] if s['codec_type'] == 'video']
        audio, = [s for s in info['streams'] if s['codec_type'] == 'audio']
        ok = (
            int(video['nb_frames']) == total_frames
            and Fraction(video['avg_frame_rate']) == fps
            and Fraction(video['start_time']) == 0
            and audio['codec_name'] == 'pcm_s24le'
            and audio['channels'] == 2
            and abs(Fraction(audio['start_time'])) <= 1 / fps
            and abs(Fraction(audio['duration']) - duration) <= 1 / fps
        )
        return ok, video, audio

    with TemporaryDirectory(dir=target.parent) as folder:
        temporary = Path(folder) / 'asset.mov'
        fast_verified = False
        video = audio = None

        # Fast-seek bounded decode coalescing spans within <= 5s gaps (avoids frame-0 full decode!)
        gap_limit = max(1, int(fps * 5))
        groups = []
        for a, b in spans:
            if groups and a - groups[-1][-1][1] <= gap_limit:
                groups[-1].append((a, b))
            else:
                groups.append([(a, b)])
        if len(groups) <= 8:
            try:
                v_start = _stream_start_frac(v_src)
                a_start = _stream_start_frac(a_src)
                a_tb = Fraction(a_src['time_base'])
                inputs = []
                graph = []
                v_parts = []
                a_parts = []
                a_idx = 0
                for gi, grp in enumerate(groups):
                    g_start, g_end = grp[0][0], grp[-1][1]
                    seek_sec = max(Fraction(0), min(v_start, a_start) + Fraction(g_start, fps) - Fraction(2))
                    dur_sec = max(v_start, a_start) + Fraction(g_end, fps) - seek_sec + Fraction(2)
                    if seek_sec > 0:
                        inputs += ['-ss', f'{float(seek_sec):.6f}', '-t', f'{float(dur_sec):.6f}', '-threads', '2', '-i', source['path']]
                        sel = _exact_pts_select(grp, fps, v_src)
                    else:
                        inputs += ['-t', f'{float(dur_sec):.6f}', '-threads', '2', '-i', source['path']]
                        sel = '+'.join(f'between(n,{a},{b - 1})' for a, b in grp)
                    graph.append(f"[{gi}:v:0]select='{sel}',setpts=N/({fps}*TB)[vg{gi}]")
                    v_parts.append(f'[vg{gi}]')
                    if len(grp) > 1:
                        alabels = ''.join(f'[ag{gi}_{j}]' for j in range(len(grp)))
                        graph.append(f'[{gi}:a:0]asplit={len(grp)}{alabels}')
                    for j, (a, b) in enumerate(grp):
                        ain = f'[ag{gi}_{j}]' if len(grp) > 1 else f'[{gi}:a:0]'
                        s0, s1 = frame_samples(a, fps, sr), frame_samples(b, fps, sr)
                        expected_n = s1 - s0
                        if seek_sec > 0:
                            t0 = a_start + Fraction(s0, sr)
                            t1 = a_start + Fraction(s1, sr)
                            pts0 = round(t0 / a_tb)
                            pts1 = round(t1 / a_tb) + max(1, round(Fraction(1, sr) / a_tb))
                            graph.append(
                                f'{ain}atrim=start_pts={pts0}:end_pts={pts1},asetpts=PTS-STARTPTS,'
                                f'atrim=start_sample=0:end_sample={expected_n},asetpts=PTS-STARTPTS[ac{a_idx}]'
                            )
                        else:
                            graph.append(f'{ain}atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS[ac{a_idx}]')
                        a_parts.append(f'[ac{a_idx}]')
                        a_idx += 1
                if len(v_parts) > 1:
                    graph.append(''.join(v_parts) + f'concat=n={len(v_parts)}:v=1:a=0,setpts=N/({fps}*TB)[v]')
                else:
                    graph.append(f'{v_parts[0]}setpts=N/({fps}*TB)[v]')
                if len(a_parts) > 1:
                    graph.append(''.join(a_parts) + f'concat=n={len(a_parts)}:v=0:a=1[a]')
                else:
                    graph.append(f'{a_parts[0]}anull[a]')
                fast_script = Path(folder) / 'insert-graph-fast.txt'
                fast_script.write_text(';'.join(graph), encoding='utf-8')
                _run_encode(['-copyts', *inputs], fast_script, temporary)
                fast_verified, video, audio = _verify_output(temporary)
                if not fast_verified:
                    temporary.unlink(missing_ok=True)
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                print(f'[aux_media] fast-seek export_spans_exact fallback to frame-0 ({type(exc).__name__}: {exc})', file=sys.stderr)
                temporary.unlink(missing_ok=True)
                fast_verified = False

        if not fast_verified:
            selection = '+'.join(f'between(n,{a},{b-1})' for a, b in spans)
            graph = [f"[0:v:0]select='{selection}',setpts=N/({fps}*TB)[v]"]
            if len(spans) > 1:
                labels = ''.join(f'[a{i}]' for i in range(len(spans)))
                graph.append(f'[0:a:0]asplit={len(spans)}{labels}')
            for i, (a, b) in enumerate(spans):
                ain = f'[a{i}]' if len(spans) > 1 else '[0:a:0]'
                s0, s1 = frame_samples(a, fps, sr), frame_samples(b, fps, sr)
                graph.append(f'{ain}atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS[c{i}]')
            if len(spans) > 1:
                graph.append(''.join(f'[c{i}]' for i in range(len(spans))) + f'concat=n={len(spans)}:v=0:a=1[a]')
            else:
                graph.append('[c0]anull[a]')
            script = Path(folder) / 'insert-graph.txt'
            script.write_text(';'.join(graph), encoding='utf-8')
            _run_encode(['-threads', '2', '-i', source['path']], script, temporary)
            ok, video, audio = _verify_output(temporary)
            require(ok, '中插素材帧数、帧率、立体声音轨或时长回读不符')

        require(same_identity(identity(Path(source['path'])), source['identity']), '导出过程中源文件变化')
        media = {
            **record(target, sha(temporary)),
            'identity': identity(temporary),
            'verification': {
                'frames': total_frames,
                'source_spans': [list(x) for x in spans],
                'integer_sample_accurate': True,
                'audio_codec': 'pcm_s24le',
                'audio_channels': 2,
                'audio_duration_s': audio['duration'],
            },
        }
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        write(sidecar, {'basis': basis, 'media': media})
        safe_link_or_copy(temporary, target, move=True)
    return media


def export_protected_inserts(course, run, spec_path):
    """Export confirmed protected-audio / Q&A live inserts into xx视频素材/中插素材 and official protected-inserts.json."""
    from media_engine import spans_for
    manifest = load(course)
    run = require_course_run_directory(manifest, run)
    require_no_symlinks(run)
    source = manifest['source']
    require(same_identity(identity(Path(source['path'])), source['identity']), '素材源文件已变化')
    fps = Fraction(source['rate'])
    snap_p = run / 'anchored.sdk.json'
    if not snap_p.is_file():
        snap_p = run / '02.sdk.json'
    require(snap_p.is_file(), f'缺少二号时间线快照：{snap_p}')
    snap = load(snap_p)
    captions = snap.get('tracks', {}).get('subtitle') or []
    # OTIO subtitle snapshots retain text/ranges but not SRT cue IDs. Recover
    # IDs only by matching the current edited SRT's exact frame boundaries.
    if (run/'edited.srt').is_file():
        from subtitles import parse
        from course_plan import frame_cues
        cues = frame_cues(parse((run/'edited.srt').read_bytes()).cues, fps, snap['end'])
        captions = [{**c, 'id':next((cue.id for a,b,cue in cues
                                    if a==int(c['start']) and b==int(c['end'])), c.get('id'))}
                    for c in captions]

    spec = load(spec_path)
    raw_items = list((spec.get('inserts') or []) if isinstance(spec, dict) else (spec or []))
    if isinstance(spec, dict):
        raw_items.extend(spec.get('protected_audio_actions') or [])
    items = []
    seen_item_keys = set()
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        k = (
            ('id', str(it['event_id'])) if it.get('event_id')
            else ('sf', tuple(it['source_frames'])) if it.get('source_frames')
            else ('tr', tuple(it.get('timeline_range') or it.get('axis02_frames') or ()))
        )
        if k in seen_item_keys:
            continue
        seen_item_keys.add(k)
        items.append(it)
    require(isinstance(items, list) and items, '中插清单为空')
    edit = load(run/'edit.json')
    aux = load(run/'aux-assets.json') if (run/'aux-assets.json').is_file() else {}
    reserved = [r for key in ('scene_assets','inserts','audience') for r in aux.get(key,[])]
    reserved.extend(it for it in raw_items if isinstance(it,dict))
    max_num = max((int(m.group(1)) for row in reserved
                   if (m := re.fullmatch(r'念咒(\d{3,})', str(row.get('asset_id') or '').strip()))), default=0)
    normalized = []
    for idx,item in enumerate(items,1):
        target = item.get('timeline_range') or item.get('axis02_frames') or item.get('timeline_frames')
        sf = item.get('source_frames')
        if target:
            pieces = retained_pieces(edit,*target,axis='output')
            require(sum(b-a for a,b,_ in pieces)==target[1]-target[0], '保护素材二号范围不连续')
            if sf:
                require(sf==[pieces[0][0],pieces[-1][1]], '保护素材源帧与二号范围不符')
        else:
            require(sf and len(sf)==2, '保护素材缺源帧')
            pieces = retained_pieces(edit,*sf)
        require(pieces, '保护素材没有保留内容')
        require(item.get('evidence_ref') and not str(item['evidence_ref']).startswith('rough-cut:'), '保护素材缺真实取证')
        for part,(a,b,out) in enumerate(pieces,1):
            asset_id = item.get('asset_id')
            if not asset_id:
                max_num += 1
                asset_id = f'念咒{max_num:03d}'
            normalized.append({**item, 'asset_id':asset_id,
                               'event_id':str(item.get('event_id') or f'protected-{idx}')+(f'-k{part:02d}' if len(pieces)>1 else ''),
                               'source_frames':[a,b], 'timeline_range':[out,out+b-a]})
    items = normalized
    claimed = set()
    aux_paths = {r['media']['path'] for key in ('scene_assets','inserts','audience') for r in aux.get(key,[])}


    out_rows = []
    with run_lock(run / '.protected-inserts.lock', wait=True):
        source_info = media_info(source['path'])
        prepared_entries = []
        pending_exports = []

        for idx, item in enumerate(items, 1):
            asset_id = str(item.get('asset_id') or f'念咒{idx:03d}').strip()
            reason = str(item.get('reason') or '原声画保护区回插中插').strip()
            tl_range = item.get('timeline_range') or item.get('axis02_frames') or item.get('timeline_frames')
            src_frames = item.get('source_frames')
            if tl_range is not None:
                t0, t1 = int(tl_range[0]), int(tl_range[1])
                spans = spans_for(snap, t0, t1)
                src_bounds = [spans[0][0], spans[-1][1]]
            else:
                require(src_frames and len(src_frames) == 2, f'{asset_id} 缺少 timeline_range 或 source_frames')
                a, b = int(src_frames[0]), int(src_frames[1])
                spans = [(a, b)]
                src_bounds = [a, b]
                t0 = t1 = None
            event_id = str(item.get('event_id') or f'protected-insert-{src_bounds[0]}-{src_bounds[1]}')
            output = course_project_path(
                manifest, 'xx视频素材', '中插素材',
                delivery_name(manifest, asset=asset_id, extension='.mov'),
            )
            require(str(output.resolve()) not in claimed and str(output.resolve()) not in aux_paths, '中插输出路径冲突')
            claimed.add(str(output.resolve()))
            output.parent.mkdir(parents=True, exist_ok=True)
            sidecar = run / 'aux-assets' / f'protected-{asset_id}-{src_bounds[0]}-{src_bounds[1]}.json'
            basis = {
                'policy': 'protected-inserts-v1',
                'source': source,
                'source_spans': [list(x) for x in spans],
                'timeline_range': [t0, t1] if t0 is not None else None,
                'audio_policy': AUX_AUDIO_POLICY,
            }
            media = None
            if sidecar.exists() and output.exists():
                saved = load(sidecar)
                if saved.get('basis') == basis and saved.get('media', {}).get('path') == str(output.resolve()):
                    bound_file(saved['media'])
                    media = saved['media']
                else:
                    raise ValueError(f'已出件中插素材版本不符：{output}')
            else:
                require(not output.exists(), f'已有无回执中插素材，请先核对再采纳：{output}')
                pending_exports.append((len(prepared_entries), spans, output, sidecar, basis))
            prepared_entries.append((item, asset_id, reason, event_id, spans, src_bounds, t0, t1, media))

        exported_media = {}
        if len(pending_exports) > 1:
            workers = max(1, min(2, len(pending_exports)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(
                    lambda job: (job[0], export_spans_exact(source, fps, job[1], job[2], job[3], job[4], source_info=source_info)),
                    pending_exports,
                ))
            exported_media = dict(results)
        elif len(pending_exports) == 1:
            pos, spans, output, sidecar, basis = pending_exports[0]
            exported_media[pos] = export_spans_exact(source, fps, spans, output, sidecar, basis, source_info=source_info)

        for pos, (item, asset_id, reason, event_id, spans, src_bounds, t0, t1, media) in enumerate(prepared_entries):
            if media is None:
                media = exported_media[pos]
            row = {
                'event_id': event_id,
                'asset_id': asset_id,
                'kind': 'insert',
                'mode': 'replace',
                'confirmed': True,
                'reason': reason,
                'components': list(item.get('components') or ['video', 'audio']),
                'source_frames': src_bounds,
                'source_spans': [list(x) for x in spans],
                'asset_frames': [0, sum(b - a for a, b in spans)],
                'media': media,
                'source_rate': str(fps),
                'source_path': source['path'],
                'source_pts_start': source['pts_start'],
                'source_pts_stride': source['pts_stride'],
            }
            if t0 is not None:
                left = [c for c in captions if int(c['end']) <= t0]
                right = [c for c in captions if int(c['start']) >= t1]
                row['timeline_range'] = [t0, t1]
                row['axis02_frames'] = [t0, t1]
                row['before'] = {'frame': t0, 'cue_id': str(left[-1]['id']) if left and left[-1].get('id') is not None else None}
                row['after'] = {'frame': t1, 'cue_id': str(right[0]['id']) if right and right[0].get('id') is not None else None}
            if item.get('protected_audio_kind'):
                row['protected_audio_kind'] = item['protected_audio_kind']
            elif item.get('kind') in ('mantra', 'tibetan_recitation', 'tibetan-in-chinese-lecture', 'unsubtitled_chanting', 'protected_audio'):
                row['protected_audio_kind'] = item['kind']
            if 'has_subtitle' in item:
                row['has_subtitle'] = bool(item['has_subtitle'])
            if item.get('restore_mode'):
                row['restore_mode'] = item['restore_mode']
            if item.get('source_cue_ids'):
                row['source_cue_ids'] = list(item['source_cue_ids'])
            if item.get('evidence_ref'):
                row['evidence_ref'] = item['evidence_ref']
            out_rows.append(row)

        receipt = {
            'policy': 'protected-inserts-v1',
            'timeline_fingerprint': snap.get('fingerprint'),
            'edit_sha256': sha(run/'edit.json'),
            'source_rate': str(fps),
            'inserts': out_rows,
        }
        out_path = run / 'protected-inserts.json'
        write(out_path, receipt)
    return out_path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage',choices=('plan','export','export-protected'))
    for name in ('course','run','plan','approval','spec'):
        p.add_argument('--'+name,type=Path,required=name in ('course','run'))
    a = p.parse_args()
    if a.stage=='plan':
        result = prepare(a.course,a.run)
    elif a.stage=='export':
        result = export(a.course,a.run,a.plan,a.approval)
    else:
        require(a.spec is not None, 'export-protected requires --spec <inserts.json>')
        result = export_protected_inserts(a.course,a.run,a.spec)
    print(json.dumps({'path':str(result)},ensure_ascii=False))


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'aux_media.py')
