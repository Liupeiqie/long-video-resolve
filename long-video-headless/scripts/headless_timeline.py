"""File-backed RC16 timelines. Every receipt is derived by reopening the OTIO and SRT."""
from copy import deepcopy
from fractions import Fraction
from frame_rates import resolve_rate, resolve_timeline_rate_setting
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os

import opentimelineio as otio

from course_plan import check_source, frame_cues, load, require, sha
from resolve_revision import digest, fingerprint, predicted, source_identity, validate
from subtitles import parse

_OTIO_TO_RESOLVE_COLOR = {
    'BLUE': 'Blue', 'CYAN': 'Cyan', 'GREEN': 'Green', 'YELLOW': 'Yellow',
    'RED': 'Red', 'PINK': 'Pink', 'PURPLE': 'Purple', 'MAGENTA': 'Fuchsia',
    'ORANGE': 'Rose', 'WHITE': 'Cream', 'BLACK': 'Blue',
}


def _open_resolve_project(pm, target_project):
    proj = pm.LoadProject(target_project)
    if not proj:
        proj = pm.CreateProject(target_project)
    require(bool(proj), f'无法打开或新建 DaVinci Resolve 工程：{target_project}。'
            'LoadProject/CreateProject 均未返回有效工程；请先检查 Resolve 是否停在“软件更新”等模态弹窗，'
            '关闭弹窗后重跑同一导入命令；若无弹窗，检查项目库是否可写及脚本权限。'
            'SDK 无法确认弹窗状态，不自动等待、重试或关闭弹窗。')
    return proj


def span(start, duration, rate):
    return otio.opentime.TimeRange(otio.opentime.RationalTime(start, rate),
                                   otio.opentime.RationalTime(duration, rate))


def caption_rows(path, rate, end):
    return [dict(track=1, start=a, end=b, src=None, path=None, name='\n'.join(c.lines))
            for a,b,c in frame_cues(parse(Path(path).read_bytes()).cues, Fraction(rate), end)]


def meta(video_count, subtitles):
    return {'video':[{'index':i,'name':f'V{i}','subtype':None} for i in range(1,video_count+1)],
            'audio':[{'index':1,'name':'A1','subtype':'stereo'}],
            'subtitle':[{'index':1,'name':'S1','subtype':None}] if subtitles else []}


def make_snapshot(manifest, path, spans, caption, *, stage, markers=None):
    source = manifest['source']; media = str(Path(source['path']).resolve(strict=True))
    rows = {'video':[], 'audio':[], 'subtitle':[]}
    end = 0
    for a,b,o,track in spans:
        require(0 <= a < b <= source['frames'] and o == end, 'Source/output range discontinuity')
        end = o+b-a
        common = dict(start=o,end=end,src=a,path=media,name=Path(media).name)
        rows['video'].append(dict(common,track=track,audio_links=[[o,end]]))
        rows['audio'].append(dict(common,track=1,channel_mapping={'track_mapping':{'1':{'channel_idx':[1,2],'mute':False}}}))
    require(end > 0,'Empty timeline')
    if caption is not None:
        rows['subtitle'] = caption_rows(caption,source['rate'],end)
    snapshot = {'schema':2,'provenance':'headless-otio-readback','project_id':digest([manifest['project'],manifest['source']['identity']]),
                'project_name':manifest['project'],'timeline_id':str(Path(path).resolve()),'name':manifest['timelines'][stage],
                'start':0,'end':end,'settings':{'timelineFrameRate':source['rate'],
                    'timelineResolutionWidth':str(manifest['resolution'][0]),'timelineResolutionHeight':str(manifest['resolution'][1])},
                'markers':{str(k):v for k,v in (markers or {}).items()},'track_meta':meta(max(2 if stage=='03' else 1,max(r['track'] for r in rows['video'])),caption is not None),
                'tracks':rows,'sources':{media:source_identity(media)}}
    from content_contract import resolve_content_route
    route = resolve_content_route(manifest, required=False)
    if route:
        snapshot['content_route'] = route
    snapshot['fingerprint']=fingerprint(snapshot)
    return snapshot


def build(snapshot, caption):
    rate=float(Fraction(snapshot['settings']['timelineFrameRate']))
    timeline=otio.schema.Timeline(name=snapshot['name'])
    timeline.global_start_time=otio.opentime.RationalTime(0,rate)
    timeline.metadata['rc16']={k:snapshot[k] for k in ('project_id','project_name','timeline_id','settings','track_meta')}
    if snapshot.get('content_route'):
        timeline.metadata['rc16']['content_route'] = snapshot['content_route']
    if caption is not None:
        timeline.metadata['rc16']['caption']=str(Path(caption).resolve())
    for kind in ('video','audio'):
        for info in snapshot['track_meta'][kind]:
            track=otio.schema.Track(name=info['name'],kind=kind.capitalize())
            cursor=0
            for row in snapshot['tracks'][kind]:
                if row['track']!=info['index']:continue
                if row['start']>cursor:
                    track.append(otio.schema.Gap(source_range=span(0,row['start']-cursor,rate)))
                media=otio.schema.ExternalReference(target_url=row['path'])
                clip=otio.schema.Clip(name=row['name'],media_reference=media,
                                     source_range=span(row['src'],row['end']-row['start'],rate))
                relation='channel_mapping' if kind=='audio' else 'audio_links'
                clip.metadata[relation]=row[relation]
                track.append(clip);cursor=row['end']
            timeline.tracks.append(track)
    for frame,row in snapshot['markers'].items():
        color=row['color'].upper()
        if color not in ('BLACK','BLUE','CYAN','GREEN','MAGENTA','ORANGE','PINK','PURPLE','RED','WHITE','YELLOW'):
            color='WHITE'
        timeline.tracks.markers.append(otio.schema.Marker(name=row['name'],
            marked_range=span(int(frame),row['duration'],rate),color=color,metadata={'rc16':row,'display_color':color}))
    return timeline


def plain(value):
    # OTIO's metadata containers are not plain JSON dictionaries/lists.
    if hasattr(value,'items'):return {k:plain(v) for k,v in value.items()}
    if isinstance(value,(str,int,float,bool)) or value is None:return value
    return [plain(v) for v in value]


def read_snapshot(path):
    path=Path(path);timeline=otio.adapters.read_from_file(str(path))
    fields=plain(timeline.metadata['rc16']);caption=fields.pop('caption',None)
    rate=float(Fraction(fields['settings']['timelineFrameRate']))
    def frame(t):
        require(abs(t.rate-rate)<1e-8 and abs(t.value-round(t.value))<1e-6,'Non-integral timeline frame')
        return round(t.value)
    require(frame(timeline.global_start_time)==0,'Timeline origin changed')
    end=frame(timeline.duration());rows={'video':[],'audio':[],'subtitle':[]};sources={}
    expected=[(k,m) for k in ('video','audio') for m in fields['track_meta'][k]]
    require(len(timeline.tracks)==len(expected),'Timeline track count changed')
    for track,(kind,info) in zip(timeline.tracks,expected):
        require(track.kind==kind.capitalize() and track.name==info['name'],'Timeline track changed')
        for clip in track.find_clips():
            pos=clip.range_in_parent();src=clip.source_range
            require(frame(pos.duration)==frame(src.duration),'Clip duration changed')
            target=str(Path(clip.media_reference.target_url).resolve(strict=True))
            if target not in sources:sources[target]=source_identity(target)
            row=dict(track=info['index'],start=frame(pos.start_time),end=frame(pos.end_time_exclusive()),
                     src=frame(src.start_time),path=target,name=clip.name)
            key='channel_mapping' if kind=='audio' else 'audio_links';row[key]=plain(clip.metadata[key])
            rows[kind].append(row)
        rows[kind].sort(key=lambda r:(r['start'],r['track'],r['end']))
    if caption is not None:rows['subtitle']=caption_rows(caption,fields['settings']['timelineFrameRate'],end)
    markers={}
    for marker in timeline.tracks.markers:
        row=plain(marker.metadata['rc16']);at=str(frame(marker.marked_range.start_time))
        require(at not in markers and row['duration']==frame(marker.marked_range.duration) and row['name']==marker.name,
                'Marker range or name changed');markers[at]=row
        require(marker.color==marker.metadata.get('display_color',marker.color),'Marker color changed')
    snapshot=dict(fields,schema=2,provenance='headless-otio-readback',name=timeline.name,start=0,end=end,
                  markers=markers,tracks=rows,sources=sources)
    snapshot['fingerprint']=fingerprint(snapshot)
    return snapshot


def read_live(project_id,timeline_id):
    value=read_snapshot(timeline_id)
    require(value['project_id']==project_id and value['timeline_id']==timeline_id,'File timeline identity changed')
    return value


def publish_timeline(path, receipt, expected, caption):
    """Compare actual output before replacing; preserve an earlier version on change."""
    from course_workflow import write
    path,receipt=Path(path),Path(receipt)
    with TemporaryDirectory(dir=path.parent) as tmp:
        candidate=Path(tmp)/path.name
        otio.adapters.write_to_file(build(expected,caption),str(candidate))
        actual=read_snapshot(candidate)
        require(actual['fingerprint']==fingerprint(expected),'OTIO roundtrip differs from frame plan')
        if path.exists():
            old=read_snapshot(path)
            if old['fingerprint']!=actual['fingerprint']:
                # SRT is kept as a versioned dependency so old timeline readback is still valid.
                require(receipt.is_file() and old['fingerprint']==load(receipt)['fingerprint'],
                        'Existing timeline changed outside the runner; preserve it and inspect before editing')
                versions=path.parent/'timeline-versions';versions.mkdir(exist_ok=True)
                backup=versions/(path.stem+'-'+old['fingerprint']+'.otio')
                if not backup.exists():backup.write_bytes(path.read_bytes())
                os.replace(candidate,path)
        else:os.replace(candidate,path)
        actual=read_snapshot(path)
        require(actual['fingerprint']==fingerprint(expected),'Published timeline differs')
        write(receipt,actual)
    return actual


def version_caption(run, source):
    from course_workflow import write
    source=Path(source);directory=run/'timeline-captions';directory.mkdir(exist_ok=True)
    target=directory/(sha(source)+'.srt')
    if not target.exists():write(target,source.read_bytes())
    require(sha(target)==sha(source),'Versioned SRT changed')
    return target


def stage(args, run, manifest):
    from course_workflow import write, verify_anchors, remember_02
    from resolve_course import auxiliary_scene_ranges,auxiliary_layout,auxiliary_spans,auxiliary_markers,load_protected_chanting_actions,AUX_AUDIO_POLICY
    from content_contract import resolve_content_route, validate_edit_contract
    route = resolve_content_route(manifest, required=False)
    if (run/'edit.json').is_file() and args.stage != 'resolve_01':
        validate_edit_contract(route, load(run/'edit.json'))
    name=args.stage
    key=os.environ.get('LV_STAGE_FINGERPRINT','direct')
    if name=='resolve_01':
        scenes=load(run/'scenes.json')
        from content_contract import scene_source_binding
        require(scenes['course_sha256']==sha(args.course) or scenes.get('scene_source_binding') == scene_source_binding(manifest), 'Scene plan changed')
        check_source(manifest)
        caption=version_caption(run,manifest['srt']);path=run/'01.otio'
        spans=[[r['start'],r['end'],r['start'],1] for r in scenes['shots']]
        expected=make_snapshot(manifest,path,spans,caption,stage='01')
        require(expected['end']==manifest['source']['frames'],'Incomplete 01')
        publish_timeline(path,run/'01.sdk.json',expected,caption)
    elif name=='resolve_02':
        before=read_live(**{k:load(run/'01.sdk.json')[k] for k in ('project_id','timeline_id')})
        require(before['fingerprint']==load(run/'01.sdk.json')['fingerprint'],'01 changed')
        edit=load(run/'edit.json');scope=load(run/'scope.json');caption=version_caption(run,run/'edited.srt')
        require(sha(caption)==edit['srt_sha256'],'Edited subtitle changed')
        path=run/'02-unanchored.otio';expected=make_snapshot(manifest,run/'02.otio',edit['retained'],caption,stage='02')
        expected['markers']=predicted(before,scope)['markers'];expected['fingerprint']=fingerprint(expected)
        gate=validate(before,expected,scope,live_before=before)
        require(gate['safe_deletions_verified'],f'02 preflight: {gate["errors"]}')
        actual=publish_timeline(path,run/'02.sdk.json',expected,caption)
        result=validate(before,actual,scope,live_before=before,live_after=read_snapshot(path))
        require(result['safe_deletions_verified'],f'02 source readback: {result["errors"]}')
        remember_02(run,actual)
    elif name=='anchors':
        before=read_snapshot(run/'02-unanchored.otio');scope=load(run/'anchor-scope.json')
        require(before['fingerprint']==load(run/'02.sdk.json')['fingerprint'],'02 changed before anchors')
        expected=predicted(before,scope);expected['fingerprint']=fingerprint(expected)
        caption=version_caption(run,run/'edited.srt')
        publish_timeline(run/'02.otio',run/'anchored.sdk.json',expected,caption)
        write(run/'anchor-report.json',verify_anchors(run,run/'anchored.sdk.json',scope))
    elif name=='readback':
        before,after=[load(run/p) for p in ('01.sdk.json','anchored.sdk.json')]
        result=validate(before,after,load(run/'scope.json'),live_before=read_live(before['project_id'],before['timeline_id']),
                        live_after=read_live(after['project_id'],after['timeline_id']))
        require(result['safe_deletions_verified'],f'Source readback failed: {result["errors"]}')
        write(run/'source-readback.json',{**result,'stage_fingerprint':key,'readback_backend':'otio'})
    elif name=='picture_cleanup':
        from picture_cleanup import verify_snapshot
        before=load(run/'anchored.sdk.json');actual=read_live(before['project_id'],before['timeline_id'])
        verify_snapshot(before,actual,load(run/'picture-plan.json'))
        write(run/'picture-final.sdk.json',actual)
    elif name=='finish_check':
        from edit_finish import check_finish
        path=run/('picture-final.sdk.json' if args.picture_repair else 'anchored.sdk.json')
        kwargs={'picture_plan':run/'picture-plan.json','picture_baseline':run/'anchored.sdk.json'} if args.picture_repair else {}
        report=check_finish(run/'edit.json',path,run/'reviews/finish.json',run/'source-readback.json',
                            cleanup_scan=run/'cleanup.json',scenes_path=run/'scenes.json',live=True,**kwargs)
        write(run/'finish-report.json',{**report,'stage_fingerprint':key,'readback_backend':'otio'})
    elif name=='resolve_03':
        ranges=auxiliary_scene_ranges(
            load(run/'scenes.json'),load(run/'edit.json'),
            protected_actions=load_protected_chanting_actions(run, mode='frozen'),
        )
        from resolve_course import validate_protected_audio_plan
        validate_protected_audio_plan(run, load(run/'scenes.json'), load(run/'edit.json'),
                                      load_protected_chanting_actions(run, mode='frozen'))
        if not ranges:
            write(run/'03.receipt.json',{'status':'no-audience-or-inserts'});return
        cat = load(run/'anchors.json').get('insert_catalog',[]) if (run/'anchors.json').is_file() else []
        path=run/'03.otio';expected=make_snapshot(manifest,path,auxiliary_spans(ranges),None,stage='03',
                    markers=auxiliary_markers(ranges,cat))
        actual=publish_timeline(path,run/'03.snapshot.json',expected,None);original=load(run/'01.sdk.json')
        write(run/'03.receipt.json',{'status':'structural-pass','timeline_id':actual['timeline_id'],
            'project_id':actual['project_id'],'fingerprint':actual['fingerprint'],'parent_timeline_id':original['timeline_id'],
            'parent_fingerprint':original['fingerprint'],'scene_sha256':sha(run/'scenes.json'),
            'source_ranges':[list(r) for r in ranges],'layout_policy':'packed-assets-v1','assets':auxiliary_layout(ranges),
            'audio_policy':AUX_AUDIO_POLICY})
    else:raise ValueError('Unknown headless stage: '+name)


def probe_source_timecode(media_path, rate):
    """Probe source media start timecode and total frames via ffprobe for Resolve OTIO compatibility."""
    import subprocess
    media_path = Path(media_path).resolve(strict=True)
    fps = Fraction(rate)
    fps_float = float(fps)
    from ffmpeg_env import ffmpeg_subprocess_env, ffprobe_bin as resolve_ffprobe_bin
    ffprobe_bin = os.environ.get('LV_FFPROBE_BIN', '').strip() or resolve_ffprobe_bin()
    raw = subprocess.check_output(
        [ffprobe_bin, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(media_path)],
        timeout=60,
        env=ffmpeg_subprocess_env(bin_path=ffprobe_bin),
    )
    info = json.loads(raw)
    streams = info.get('streams', [])
    fmt_tags = (info.get('format') or {}).get('tags') or {}
    tc_str = None
    # Prefer tmcd data stream tag, then video stream tag, then container format tag.
    for stream in streams:
        if stream.get('codec_type') == 'data' and (stream.get('tags') or {}).get('timecode'):
            tc_str = stream['tags']['timecode']
            break
    if not tc_str:
        for stream in streams:
            if stream.get('codec_type') == 'video' and (stream.get('tags') or {}).get('timecode'):
                tc_str = stream['tags']['timecode']
                break
    if not tc_str:
        tc_str = fmt_tags.get('timecode') or fmt_tags.get('Timecode')

    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    require(video is not None, f'源媒体缺少视频轨：{media_path}')
    audio_streams = [s for s in streams if s.get('codec_type') == 'audio']
    audio_channels = int(audio_streams[0].get('channels', 0)) if audio_streams else 0

    nb_frames = video.get('nb_frames')
    if nb_frames and str(nb_frames).isdigit():
        total_frames = int(nb_frames)
    else:
        dur = float(video.get('duration') or (info.get('format') or {}).get('duration') or 0)
        total_frames = max(0, round(dur * fps_float))

    start_frame = 0
    if tc_str:
        try:
            rt = otio.opentime.from_timecode(str(tc_str).strip(), fps_float)
            start_frame = round(rt.value)
        except ValueError:
            parts = str(tc_str).strip().replace(';', ':').split(':')
            if len(parts) == 4 and all(p.isdigit() for p in parts):
                hh, mm, ss, ff = map(int, parts)
                start_frame = ((hh * 3600) + (mm * 60) + ss) * round(fps_float) + ff
    return {
        'path': str(media_path),
        'uri': media_path.as_uri(),
        'timecode': str(tc_str).strip() if tc_str else '00:00:00:00',
        'start_frame': start_frame,
        'total_frames': total_frames,
        'rate': str(fps),
        'audio_channels': audio_channels,
    }


def _safe_available_frames(info: dict, max_source_end: int) -> int:
    probed_frames = int(info['total_frames'])
    require(probed_frames <= 0 or max_source_end <= probed_frames + 2,
            f'available_range 越界：源片段终点 {max_source_end} > 媒体总帧数 {probed_frames} + 2')
    return max(probed_frames, max_source_end)


def export_resolve_compatible(
    otio_path,
    snapshot_path,
    output_otio,
    *,
    caption_path=None,
    min_review_gap_seconds=0.0,
    hide_technical_pink=False,
    strict_purple_display_only=False,
    build_qa_hierarchy=None,
    borderline_items=None,
    video_category=None,
    overwrite=False,
):
    """Export a read-only DaVinci Resolve-compatible OTIO review copy without touching internal Headless files.

    Applies:
      1) DaVinci Resolve native ExternalReference format (plain UTF-8 resolved filesystem path for
         `target_url`, matching `clip.name` and `media_reference.name` to media filename so CJK and
         spaced paths link online in Resolve's OTIO importer without Media Offline)
      2) Source start timecode offset + ExternalReference.available_range from ffprobe
      3) Standard OTIO Marker.comment populated from rc16 marker notes
      4) Optional review-display-only short no_dub_gap marker filter (`min_review_gap_seconds`,
         strictly `math.ceil(Fraction(str(s)) * fps)`, e.g. 0.25s @ 50fps = 13 frames) without altering
         edit.json or internal 02.otio cut boundaries (W5 Decision 2A)
      5) Sidecar .resolve-import-guide.json preserving source Headless receipt linkage
    """
    import math
    from course_workflow import write
    otio_path = Path(otio_path).resolve(strict=True)
    snapshot_path = Path(snapshot_path).resolve(strict=True)
    output_otio = Path(output_otio).resolve()
    require(output_otio != otio_path, 'Resolve 审阅副本必须输出到独立路径，不能覆盖 Headless 内部 OTIO')
    if not overwrite:
        require(not output_otio.exists(), f'目标审阅副本已存在：{output_otio}')
    require(min_review_gap_seconds is None or float(min_review_gap_seconds) >= 0.0, 'min_review_gap_seconds 须 >= 0')

    if video_category is None:
        from review_report import detect_course_category
        video_category = detect_course_category(snapshot_path.parent)
    snap = load(snapshot_path)
    if snap.get('content_route'):
        from content_contract import resolve_content_route
        video_category = resolve_content_route(snap)['video_category']
    if build_qa_hierarchy is None:
        build_qa_hierarchy = video_category == 'qa'
    actual_internal = read_snapshot(otio_path)
    require(
        snap.get('fingerprint') == actual_internal['fingerprint'],
        '源 OTIO 与快照指纹不一致，请先确认最新内部时间线',
    )
    rate_str = actual_internal['settings']['timelineFrameRate']
    fps = Fraction(rate_str)
    fps_float = float(fps)

    timeline = otio.adapters.read_from_file(str(otio_path))
    probed_sources = {}
    max_source_end_by_path: dict[str, int] = {}
    for clip in timeline.find_clips():
        ref = clip.media_reference
        if not isinstance(ref, otio.schema.ExternalReference):
            continue
        src_path = str(Path(ref.target_url).resolve(strict=True))
        if clip.source_range is not None:
            end_rel = round(clip.source_range.start_time.value) + round(clip.source_range.duration.value)
            if end_rel > max_source_end_by_path.get(src_path, 0):
                max_source_end_by_path[src_path] = end_rel

    for clip in timeline.find_clips():
        ref = clip.media_reference
        if not isinstance(ref, otio.schema.ExternalReference):
            continue
        raw_target = ref.target_url
        src_path = str(Path(raw_target).resolve(strict=True))
        if src_path not in probed_sources:
            probed_sources[src_path] = probe_source_timecode(src_path, fps)
        info = probed_sources[src_path]
        src_name = Path(src_path).name
        clip.name = src_name
        ref.name = src_name
        # DaVinci Resolve's own EXPORT_OTIO writes raw UTF-8 filesystem paths in target_url;
        # percent-encoded file:// URIs cause Media Offline on CJK filenames during Resolve import.
        ref.target_url = src_path
        # Guard against ffprobe duration rounding 1 frame short when nb_frames is absent,
        # which would cause Resolve to truncate the clip by 1 frame and leave a 1-frame black gap.
        safe_total = _safe_available_frames(info, int(max_source_end_by_path.get(src_path, 0)))
        ref.available_range = span(info['start_frame'], safe_total, fps_float)
        if clip.source_range is not None and info['start_frame'] != 0:
            shifted_start = round(clip.source_range.start_time.value) + info['start_frame']
            dur_val = round(clip.source_range.duration.value)
            clip.source_range = span(shifted_start, dur_val, fps_float)

    # Guard single-track timelines (e.g. 02 rough-cut) against accidental OTIO Gap items before Resolve import.
    v_tracks = [t for t in timeline.tracks if t.kind == otio.schema.TrackKind.Video]
    a_tracks = [t for t in timeline.tracks if t.kind == otio.schema.TrackKind.Audio]
    if len(v_tracks) == 1:
        for tr_kind, tr_list in (('video', v_tracks), ('audio', a_tracks[:1])):
            for tr in tr_list:
                otio_gaps = [it for it in tr if isinstance(it, otio.schema.Gap)]
                require(
                    not otio_gaps,
                    f'导出 Resolve OTIO 前检测到 {tr_kind} 轨存在 {len(otio_gaps)} 处 Gap 空洞，拒绝导出含黑帧时间线',
                )

    min_gap_s = float(min_review_gap_seconds or 0.0)
    min_gap_frames = math.ceil(Fraction(str(min_gap_s)) * fps) if min_gap_s > 0.0 else 0
    filtered_short_gap_markers = 0

    kept_markers = []
    all_markers = list(timeline.tracks.markers)
    # Pair no_dub_gap start/end markers if stored as point markers, or check marker duration directly
    gap_start_frames: dict[str, list[int]] = {}
    if min_gap_frames > 0:
        for mk in all_markers:
            rc_meta = plain(mk.metadata.get('rc16', {})) if 'rc16' in mk.metadata else {}
            cdata = str(rc_meta.get('customData') or '')
            if cdata.startswith('rc16:no_dub_gap:'):
                # Format rc16:no_dub_gap:<id>:start / :end or rc16:no_dub_gap:<id>
                parts = cdata.split(':')
                gid = parts[2] if len(parts) >= 3 else cdata
                gap_start_frames.setdefault(gid, []).append(round(mk.marked_range.start_time.value))

    for marker in all_markers:
        rc_meta = plain(marker.metadata.get('rc16', {})) if 'rc16' in marker.metadata else {}
        note = rc_meta.get('note') or ''
        if note and not marker.comment:
            marker.comment = str(note)
        if min_gap_frames > 0:
            cdata = str(rc_meta.get('customData') or '')
            name_s = str(marker.name or '')
            is_protected_audio = any(
                k in name_s for k in ('笑声', '掌声', '藏文', '念诵', '念咒', '原声', '互动')
            )
            is_gap_marker = (
                not is_protected_audio
                and (
                    cdata.startswith('rc16:no_dub_gap')
                    or cdata.startswith('long-video-resolve:no-subtitle:no-dub-')
                    or ('no_dub_gap' in cdata)
                    or ('开口前空档' in name_s)
                )
            )
            if is_gap_marker:
                dur_f = round(marker.marked_range.duration.value)
                # Also check explicit paired start/end span or note metadata if point marker (duration <= 1)
                eff_span = dur_f
                if dur_f <= 1:
                    parts = cdata.split(':')
                    gid = parts[2] if len(parts) >= 3 else cdata
                    pts = sorted(gap_start_frames.get(gid) or [])
                    if len(pts) >= 2:
                        eff_span = pts[-1] - pts[0]
                    elif isinstance(rc_meta.get('gap_frames'), int):
                        eff_span = int(rc_meta['gap_frames'])
                if eff_span < min_gap_frames:
                    filtered_short_gap_markers += 1
                    continue
        kept_markers.append(marker)

    if filtered_short_gap_markers > 0:
        del timeline.tracks.markers[:]
        timeline.tracks.markers.extend(kept_markers)

    review_transform = None
    if hide_technical_pink or strict_purple_display_only or build_qa_hierarchy or borderline_items or video_category in ('speech', 'course'):
        from review_report import transform_markers_for_resolve_review
        raw_m_map: dict[str, dict] = {}
        for mk in timeline.tracks.markers:
            rc_meta = plain(mk.metadata.get('rc16', {})) if 'rc16' in mk.metadata else {}
            f_k = str(round(mk.marked_range.start_time.value))
            raw_m_map[f_k] = {
                'name': str(mk.name or rc_meta.get('name') or ''),
                'color': str(rc_meta.get('color') or getattr(mk, 'color', 'Blue') or 'Blue'),
                'duration': max(1, round(mk.marked_range.duration.value)),
                'note': str(rc_meta.get('note') or mk.comment or ''),
                'customData': str(rc_meta.get('customData') or ''),
            }
        subs_02 = list((actual_internal.get('tracks') or {}).get('subtitle') or [])
        review_transform = transform_markers_for_resolve_review(
            raw_m_map,
            subs_02,
            int(actual_internal['end']),
            fps_float,
            min_review_gap_seconds=min_gap_s,
            hide_technical_pink=bool(hide_technical_pink),
            strict_purple_display_only=bool(strict_purple_display_only),
            build_qa_hierarchy=bool(build_qa_hierarchy),
            borderline_items=borderline_items,
            video_category=video_category,
            content_route=load(snapshot_path).get('content_route'),
        )
        del timeline.tracks.markers[:]
        for mf, mrow in review_transform['ordered_markers']:
            col_u = str(mrow.get('color') or 'Blue').upper()
            if col_u not in ('BLACK', 'BLUE', 'CYAN', 'GREEN', 'MAGENTA', 'ORANGE', 'PINK', 'PURPLE', 'RED', 'WHITE', 'YELLOW'):
                col_u = 'BLUE'
            timeline.tracks.markers.append(
                otio.schema.Marker(
                    name=str(mrow.get('name') or ''),
                    marked_range=span(int(mf), max(1, int(mrow.get('duration') or 1)), fps_float),
                    color=col_u,
                    comment=str(mrow.get('note') or ''),
                    metadata={'rc16': mrow, 'display_color': col_u},
                )
            )
        filtered_short_gap_markers += int((review_transform.get('stats') or {}).get('hidden_short_gaps') or 0)

    linked_caption = None
    if caption_path is not None:
        cap = Path(caption_path).resolve(strict=True)
        linked_caption = {'path': str(cap), 'sha256': sha(cap)}
    elif 'rc16' in timeline.metadata and timeline.metadata['rc16'].get('caption'):
        cap = Path(str(timeline.metadata['rc16']['caption']))
        if cap.is_file():
            linked_caption = {'path': str(cap.resolve()), 'sha256': sha(cap)}

    timeline.metadata['resolve_review_copy'] = {
        'policy': 'resolve-compatible-review-copy-v1',
        'read_only_review_copy': True,
        'live_otio_import_verified': False,
        'source_otio': str(otio_path),
        'source_otio_sha256': sha(otio_path),
        'source_snapshot': str(snapshot_path),
        'source_timeline_id': actual_internal['timeline_id'],
        'source_fingerprint': actual_internal['fingerprint'],
        'min_review_gap_seconds': min_gap_s,
        'min_review_gap_frames': min_gap_frames,
        'filtered_short_gap_markers_count': filtered_short_gap_markers,
        'probed_sources': list(probed_sources.values()),
    }

    output_otio.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_otio.parent) as tmp:
        cand = Path(tmp) / output_otio.name
        otio.adapters.write_to_file(timeline, str(cand))
        reopened = otio.adapters.read_from_file(str(cand))
        require(len(list(reopened.find_clips())) == len(list(timeline.find_clips())), 'Resolve 兼容 OTIO 片段回读数量不符')
        os.replace(cand, output_otio)

    kept_marker_rows = {}
    for mk in timeline.tracks.markers:
        mf = int(round(mk.marked_range.start_time.value))
        rc_meta = plain(mk.metadata.get('rc16', {})) if 'rc16' in mk.metadata else {}
        color_name = str(rc_meta.get('color') or _OTIO_TO_RESOLVE_COLOR.get(mk.color, 'Blue'))
        note_text = str(rc_meta.get('note') or mk.comment or '')
        dur_val = max(1, int(round(mk.marked_range.duration.value)) or int(rc_meta.get('duration') or 1))
        cdata_text = str(rc_meta.get('customData') or '')
        kept_marker_rows[str(mf)] = {
            'color': color_name,
            'name': str(mk.name or ''),
            'note': note_text,
            'duration': dur_val,
            'customData': cdata_text,
        }

    guide_path = output_otio.with_name(output_otio.stem + '.resolve-import-guide.json')
    guide = {
        'policy': 'resolve-compatible-review-copy-v1',
        'status': 'exported-for-review',
        'live_otio_import_verified': False,
        'preserves_headless_receipts': True,
        'resolve_otio': {'path': str(output_otio), 'sha256': sha(output_otio)},
        'source_headless_receipt': {
            'otio_path': str(otio_path),
            'otio_sha256': sha(otio_path),
            'snapshot_path': str(snapshot_path),
            'timeline_id': actual_internal['timeline_id'],
            'fingerprint': actual_internal['fingerprint'],
        },
        'caption_srt': linked_caption,
        'sources': list(probed_sources.values()),
        'markers_count': len(timeline.tracks.markers),
        'markers': kept_marker_rows,
        'min_review_gap_seconds': min_gap_s,
        'min_review_gap_frames': min_gap_frames,
        'filtered_short_gap_markers_count': filtered_short_gap_markers,
        'review_marker_stats': (review_transform or {}).get('stats'),
        'qa_sections': (review_transform or {}).get('qa_sections') or [],
        'import_checklist': [
            '1. 优先使用 headless_timeline.py import-resolve 一键导入（自动完成 V1/A1 音画链接、S1 字幕偏移对齐、标记 note/customData 全量补回）。',
            '2. 若手动在 DaVinci Resolve 中导入本 .otio，导入后请手动链接 V1/A1 音画并导入伴随字幕（caption_srt）到 S1。',
            '3. 若要在 Resolve 中删减空隙，请先在菜单开启“时间线 → 视频 → 波纹操作时间线标记”，并使用“编辑 → 删除空隙”或波纹删除，避免后续标记错位。',
            '4. 本副本仅供审阅，不会使现有 Headless 回执失效；若在 Resolve 中做了实质剪辑改动或新增中插，须经受控重绑定/官方 aux_media 流程再进入下游。',
        ],
    }
    write(guide_path, guide)
    out_res = {**guide, 'guide_path': str(guide_path)}
    if review_transform is not None:
        out_res['_review_transform'] = review_transform
    return out_res


def _load_resolve_app():
    """Connect to a running DaVinci Resolve instance, auto-adding OS Scripting API paths when unset."""
    import sys
    if sys.platform == 'win32':
        default_api = os.path.join(os.environ.get('PROGRAMDATA', r'C:\ProgramData'), 'Blackmagic Design', 'DaVinci Resolve', 'Support', 'Developer', 'Scripting')
        default_lib = os.path.join(os.environ.get('PROGRAMFILES', r'C:\Program Files'), 'Blackmagic Design', 'DaVinci Resolve', 'fusionscript.dll')
    elif sys.platform.startswith('linux'):
        default_api = '/opt/resolve/Developer/Scripting'
        default_lib = '/opt/resolve/libs/Fusion/fusionscript.so'
    else:
        default_api = '/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting'
        default_lib = '/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so'
    api_dir = os.environ.get('RESOLVE_SCRIPT_API') or default_api
    lib_path = os.environ.get('RESOLVE_SCRIPT_LIB') or default_lib
    modules_dir = str(Path(api_dir) / 'Modules')
    if Path(modules_dir).is_dir() and modules_dir not in sys.path:
        sys.path.insert(0, modules_dir)
    if Path(lib_path).is_file() and not os.environ.get('RESOLVE_SCRIPT_LIB'):
        os.environ['RESOLVE_SCRIPT_LIB'] = lib_path
    if Path(api_dir).is_dir() and not os.environ.get('RESOLVE_SCRIPT_API'):
        os.environ['RESOLVE_SCRIPT_API'] = api_dir
    import DaVinciResolveScript as dvr
    resolve = dvr.scriptapp('Resolve')
    require(resolve is not None, '无法连接到运行中的 DaVinci Resolve，请先打开 DaVinci Resolve 并确认已开启外部脚本权限')
    return resolve


def _ensure_resolve_bin(mp, bin_name: str | None):
    """Select or create a direct subfolder under Resolve's Root MediaPool folder when bin_name is given."""
    if not bin_name or not str(bin_name).strip():
        return None
    target = str(bin_name).strip()
    if not hasattr(mp, 'GetRootFolder') or not hasattr(mp, 'SetCurrentFolder'):
        return None
    root = mp.GetRootFolder()
    if not root:
        return None
    sub = None
    for folder in (root.GetSubFolderList() or []):
        if folder and hasattr(folder, 'GetName') and folder.GetName() == target:
            sub = folder
            break
    if sub is None and hasattr(mp, 'AddSubFolder'):
        sub = mp.AddSubFolder(root, target)
    if sub is not None:
        mp.SetCurrentFolder(sub)
        return target
    return None


def _link_timeline_av(tl, v_items, track_index: int = 1) -> int:
    """Link matching V{track_index} and A{track_index} clips after OTIO import (Resolve leaves imported OTIO V/A unlinked)."""
    if not hasattr(tl, 'SetClipsLinked'):
        return 0
    a_items = tl.GetItemListInTrack('audio', track_index) or []
    if not a_items:
        return 0
    audio_by_span = {}
    audio_by_start = {}
    for a_item in a_items:
        if hasattr(a_item, 'GetStart'):
            st = int(a_item.GetStart())
            en = int(a_item.GetEnd()) if hasattr(a_item, 'GetEnd') else None
            audio_by_span[(st, en)] = a_item
            audio_by_start.setdefault(st, a_item)
    linked = 0
    for v_item in v_items:
        if not hasattr(v_item, 'GetStart'):
            continue
        st = int(v_item.GetStart())
        en = int(v_item.GetEnd()) if hasattr(v_item, 'GetEnd') else None
        a_item = audio_by_span.get((st, en)) or audio_by_start.get(st)
        if a_item is not None:
            require(tl.SetClipsLinked([v_item, a_item], True), f'导入后无法自动链接音画片段（轨 {track_index} 帧 {st}）')
            linked += 1
    return linked


def _restore_timeline_markers(tl, expected_markers: dict) -> int:
    """Restore full marker note/customData/color/duration dropped by Resolve's OTIO importer."""
    if not expected_markers or not hasattr(tl, 'AddMarker') or not hasattr(tl, 'DeleteMarkerAtFrame'):
        return 0
    current_raw = tl.GetMarkers() or {}
    current = {int(round(float(k))): v for k, v in current_raw.items()}
    restored = 0
    def _marker_layer_order(kv):
        f_i = int(kv[0])
        col = str((kv[1] or {}).get('color') or '').lower()
        # Draw Yellow Q&A section bars FIRST so Cyan/Blue/Purple/Red render cleanly on top in Resolve
        rank = 0 if col == 'yellow' else (1 if col == 'cyan' else 2)
        return (rank, f_i)

    expected_frames_set = {int(k) for k in expected_markers}
    for f_cur in list(current):
        if f_cur not in expected_frames_set:
            tl.DeleteMarkerAtFrame(f_cur)
            current.pop(f_cur, None)

    for frame_key, want in sorted(expected_markers.items(), key=_marker_layer_order):
        frame = int(frame_key)
        cur = current.get(frame)
        want_color = str(want.get('color') or 'Blue')
        want_name = str(want.get('name') or '')
        want_note = str(want.get('note') or '')
        want_dur = max(1, int(want.get('duration') or 1))
        want_cdata = str(want.get('customData') or '')
        matches = (
            cur is not None
            and str(cur.get('color') or '') == want_color
            and str(cur.get('name') or '') == want_name
            and str(cur.get('note') or '') == want_note
            and int(cur.get('duration') or 1) == want_dur
            and str(cur.get('customData') or '') == want_cdata
        )
        if matches:
            continue
        if cur is not None:
            tl.DeleteMarkerAtFrame(frame)
        require(
            tl.AddMarker(frame, want_color, want_name, want_note, want_dur, want_cdata),
            f'导入后无法补回时间线标记备注（帧 {frame}）',
        )
        restored += 1
    return restored


def _ensure_resolve_subfolder(mp, parent_folder, name: str):
    if parent_folder is None or not name:
        return None
    for sub in (parent_folder.GetSubFolderList() or []):
        if sub and hasattr(sub, 'GetName') and sub.GetName() == name:
            return sub
    if hasattr(mp, 'AddSubFolder'):
        return mp.AddSubFolder(parent_folder, name)
    return None


def _collect_aux_media_files(run_dir: Path) -> tuple[list[dict], list[dict]]:
    """Collect existing standalone insert & audience MOV rows from aux-assets.json and protected-inserts.json."""
    inserts = []
    audience = []
    seen_paths = set()
    for fname in ('aux-assets.json', 'protected-inserts.json'):
        p = run_dir / fname
        if not p.is_file():
            continue
        doc = load(p)
        for row in (doc.get('inserts') or []):
            mpath = str((row.get('media') or {}).get('path') or '').strip()
            if mpath and Path(mpath).is_file() and mpath not in seen_paths:
                seen_paths.add(mpath)
                inserts.append(row)
        for row in (doc.get('audience') or []):
            mpath = str((row.get('media') or {}).get('path') or '').strip()
            if mpath and Path(mpath).is_file() and mpath not in seen_paths:
                seen_paths.add(mpath)
                audience.append(row)
    return inserts, audience


def _import_aux_media_into_resolve(mp, active_folder, run_dir: Path, tl=None) -> dict:
    """Import standalone insert/audience MOV files into Resolve MediaPool subfolders and sync Blue replace markers."""
    inserts, audience = _collect_aux_media_files(run_dir)
    imported_inserts = []
    imported_audience = []
    prev_folder = active_folder
    if prev_folder is None and hasattr(mp, 'GetCurrentFolder'):
        prev_folder = mp.GetCurrentFolder()
    if prev_folder is None and hasattr(mp, 'GetRootFolder'):
        prev_folder = mp.GetRootFolder()

    if inserts and hasattr(mp, 'ImportMedia'):
        ins_folder = _ensure_resolve_subfolder(mp, prev_folder, '中插素材')
        if ins_folder is not None and hasattr(mp, 'SetCurrentFolder'):
            mp.SetCurrentFolder(ins_folder)
        paths = [str(r['media']['path']) for r in inserts]
        clips = mp.ImportMedia(paths) or []
        imported_inserts = paths[:len(clips)] if clips else []
        if tl is not None and hasattr(tl, 'AddMarker') and hasattr(tl, 'DeleteMarkerAtFrame'):
            cur = {int(round(float(k))): v for k, v in (tl.GetMarkers() or {}).items()}
            for r in inserts:
                tr = r.get('timeline_range')
                if not (isinstance(tr, list) and len(tr) == 2 and int(tr[1]) > int(tr[0])):
                    continue
                f0, dur = int(tr[0]), int(tr[1]) - int(tr[0])
                aid = str(r.get('asset_id') or '中插')
                name = f'{aid}｜精剪回插原声画'
                note = str(r.get('reason') or '精剪阶段按同范围替换原声画，不拉长时间线')
                cdata = f"rc16:protected_insert:{r.get('event_id', aid)}"
                if f0 in cur:
                    # P1-6: never overwrite an existing verified timeline marker at f0
                    continue
                tl.AddMarker(f0, 'Blue', name, note, dur, cdata)
                cur[f0] = {'color': 'Blue', 'name': name, 'note': note, 'duration': dur, 'customData': cdata}

    if audience and hasattr(mp, 'ImportMedia'):
        aud_folder = _ensure_resolve_subfolder(mp, prev_folder, '观众素材')
        if aud_folder is not None and hasattr(mp, 'SetCurrentFolder'):
            mp.SetCurrentFolder(aud_folder)
        paths = [str(r['media']['path']) for r in audience]
        clips = mp.ImportMedia(paths) or []
        imported_audience = paths[:len(clips)] if clips else []

    if prev_folder is not None and hasattr(mp, 'SetCurrentFolder'):
        mp.SetCurrentFolder(prev_folder)
    return {
        'standalone_inserts_imported': len(imported_inserts),
        'standalone_audience_imported': len(imported_audience),
        'insert_paths': imported_inserts,
        'audience_paths': imported_audience,
    }


def _resolve_fps(value) -> Fraction | None:
    return resolve_rate(value)


def _scan_resolve_track_gaps(tl, kind: str, track_index: int = 1, *, fps: float | None = None,
                             expected_start: int | None = None, expected_end: int | None = None,
                             require_non_empty: bool = False, items_override=None) -> list[dict]:
    """Scan half-open absolute frame intervals using their union (nested clips are valid)."""
    raw_items = (tl.GetItemListInTrack(kind, track_index) or []) if items_override is None else items_override
    tl_start = int(tl.GetStartFrame()) if expected_start is None else int(expected_start)
    rate_f = float(fps) if fps and fps > 0 else None

    def _gap(a, b, where, diagnosis):
        # Relative NDF display at nominal FPS; never claim this is native DF timecode.
        tc = None
        if rate_f:
            sec, ff = divmod(max(0, a - tl_start), round(rate_f))
            hh, rem = divmod(sec, 3600)
            mm, ss = divmod(rem, 60)
            tc = f'{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}'
        return {'track': f'{kind[0].upper()}{track_index}', 'where': where,
                'gap_start_frame': a, 'gap_end_frame': b, 'gap_frames': max(0, b - a),
                'absolute_frame_range': [a, b], 'tc': tc,
                'timecode_format': 'timeline-relative nominal-fps NDF (not source/native DF)',
                'diagnosis': diagnosis}

    if not raw_items:
        return [_gap(tl_start, expected_end or tl_start, 'missing', 'missing_required_track')] if require_non_empty else []
    items = sorted(raw_items, key=lambda it: (round(float(it.GetStart())), round(float(it.GetEnd()))))
    gaps = []
    running_max_end = tl_start
    covering_item = None
    for idx, item in enumerate(items):
        cs, ce = round(float(item.GetStart())), round(float(item.GetEnd()))
        if cs > running_max_end:
            gap = _gap(running_max_end, cs, 'leading' if covering_item is None else f'before_clip_{idx + 1}',
                       'leading_gap' if covering_item is None else 'timeline_gap')
            if covering_item is not None:
                try:
                    gap_f = cs - running_max_end
                    if int(item.GetLeftOffset()) - (int(covering_item.GetLeftOffset()) + int(covering_item.GetDuration())) == gap_f:
                        gap['diagnosis'] = 'append_endframe_off_by_one' if gap_f == 1 else 'clip_truncated_by_gap'
                        gap['suspected_diagnosis'] = gap['diagnosis']
                        gap['diagnosis_basis'] = '推测：基于相邻源偏移与时长，未证明导入器根因'
                except (AttributeError, TypeError, ValueError):
                    pass
            gaps.append(gap)
        if ce > running_max_end:
            running_max_end, covering_item = ce, item
    if expected_end is not None and running_max_end < int(expected_end):
        gaps.append(_gap(running_max_end, int(expected_end), 'trailing', 'trailing_gap'))
    return gaps


def _audio_track_indices(tl) -> range:
    count = int(tl.GetTrackCount('audio') or 0) if hasattr(tl, 'GetTrackCount') else 1
    return range(1, max(1, count) + 1)


def _verify_resolve_timeline_continuity(tl, *, expected_frames: int, expected_rate_str: str,
                                        context: str = '02', video_tracks=(1,), multitrack=False) -> dict:
    """Strict import gate: frame rate, length, online media and composite picture coverage."""
    expected_fps = _resolve_fps(expected_rate_str)
    raw_fps = tl.GetSetting('timelineFrameRate') if hasattr(tl, 'GetSetting') else None
    actual_fps = _resolve_fps(raw_fps)
    require(expected_fps is not None and actual_fps is not None,
            f'{context} 帧率无法核实：{raw_fps!r}，fps_verified=False')
    require(actual_fps == expected_fps,
            f'{context} 达芬奇时间线帧率不符：实际 {raw_fps} != 预期 {expected_rate_str}')
    start = int(tl.GetStartFrame())
    end = start + int(expected_frames)
    require(int(tl.GetEndFrame()) == end, f'{context} 导入时间线总帧数不符：实际 {int(tl.GetEndFrame()) - start} != 预期 {expected_frames}')
    videos = [it for n in video_tracks for it in (tl.GetItemListInTrack('video', n) or [])]
    for it in videos:
        mpi = it.GetMediaPoolItem()
        require(mpi and str(mpi.GetClipProperty('File Path') or '').strip(),
                f'{context} 导入后存在离线片段（Media Offline）：{it.GetName()}')
    vg = _scan_resolve_track_gaps(tl, 'video', fps=float(expected_fps), expected_start=start,
                                   expected_end=end, require_non_empty=True, items_override=videos)
    audio_gaps = []
    audio_indices = list(_audio_track_indices(tl))
    for n in audio_indices:
        its = tl.GetItemListInTrack('audio', n) or []
        # 01/03 intentionally contain sparse audio matching their split picture.
        # Their combined audio must cover the timeline, rather than every split lane.
        if not multitrack:
            audio_gaps.extend(_scan_resolve_track_gaps(tl, 'audio', n, fps=float(expected_fps),
                              expected_start=start, expected_end=end, require_non_empty=True))
    if multitrack:
        ais = [it for n in video_tracks for it in (tl.GetItemListInTrack('audio', n) or [])]
        audio_gaps = _scan_resolve_track_gaps(tl, 'audio', fps=float(expected_fps), expected_start=start,
                                             expected_end=end, require_non_empty=True, items_override=ais)
        for n in audio_indices:
            if n not in video_tracks:
                audio_gaps.extend(_scan_resolve_track_gaps(tl, 'audio', n, fps=float(expected_fps),
                                  expected_start=start, expected_end=end, require_non_empty=True))
    if vg or audio_gaps:
        raise ValueError(f'{context} 导入达芬奇后检测到切口断帧/黑帧空洞（V1={len(vg)} 处，A1={sum(g["track"] == "A1" for g in audio_gaps)} 处），拒绝放行：{(vg + audio_gaps)[:5]}')
    return {'v1_gaps_count': 0, 'a1_gaps_count': 0, 'audio_gaps_count': 0,
            'audio_tracks_scanned': audio_indices, 'video_tracks_scanned': list(video_tracks), 'fps_verified': True, 'continuity_verified': True}


def check_resolve_gaps(*, project_name: str | None = None, timeline_name: str | None = None, resolve_app=None) -> dict:
    """Audit V1 and every defined audio track. --project loads the named project."""
    resolve = resolve_app if resolve_app is not None else _load_resolve_app()
    require(resolve is not None, '无法连接运行中的 DaVinci Resolve')
    pm = resolve.GetProjectManager()
    proj = pm.LoadProject(project_name) if project_name else pm.GetCurrentProject()
    require(proj is not None, f'无法打开或获取达芬奇工程：{project_name or "(current)"}')
    tl = None
    if timeline_name:
        for i in range(1, int(proj.GetTimelineCount() or 0) + 1):
            cand = proj.GetTimelineByIndex(i)
            if cand and cand.GetName() == timeline_name:
                tl = cand
                break
    else:
        tl = proj.GetCurrentTimeline()
    require(tl is not None, f'无法定位达芬奇时间线：{timeline_name or "(current)"}')
    raw_fps = tl.GetSetting('timelineFrameRate') if hasattr(tl, 'GetSetting') else None
    fps = _resolve_fps(raw_fps)
    fps_val = float(fps) if fps else None
    start, end = int(tl.GetStartFrame()), int(tl.GetEndFrame())
    v1_gaps = _scan_resolve_track_gaps(tl, 'video', fps=fps_val, expected_start=start, expected_end=end, require_non_empty=True)
    indices = list(_audio_track_indices(tl))
    audio_gaps = [g for n in indices for g in _scan_resolve_track_gaps(tl, 'audio', n, fps=fps_val,
                  expected_start=start, expected_end=end, require_non_empty=True)]
    a1_gaps = [g for g in audio_gaps if g['track'] == 'A1']
    return {'ok': bool(fps and not v1_gaps and not audio_gaps), 'project': proj.GetName(), 'timeline': tl.GetName(),
            'fps': fps_val, 'raw_fps': raw_fps, 'fps_verified': fps is not None,
            'start_frame': start, 'end_frame': end,
            'frame_coordinates': 'absolute Resolve frames, half-open [start,end)',
            'timecode_format': 'timeline-relative nominal-fps NDF (not source/native DF)',
            'audio_tracks_scanned': indices,
            'v1_clips': len(tl.GetItemListInTrack('video', 1) or []),
            'a1_clips': len(tl.GetItemListInTrack('audio', 1) or []),
            'v1_gaps_count': len(v1_gaps), 'a1_gaps_count': len(a1_gaps),
            'audio_gaps_count': len(audio_gaps), 'v1_gaps': v1_gaps, 'a1_gaps': a1_gaps, 'audio_gaps': audio_gaps}


def _default_02_timeline_name(run_dir: Path, target_project: str) -> str:
    """Resolve canonical 02 timeline name from course.json (per resolve-delivery-spec.md), with safe fallback."""
    candidates: list[Path] = []
    state_p = run_dir / 'state.json'
    if state_p.is_file():
        try:
            cp = str(load(state_p).get('course') or '').strip()
            if cp:
                candidates.append(Path(cp))
        except Exception:
            pass
    parts = run_dir.parts
    if len(parts) >= 4 and parts[-3] == '临时':
        course_root = run_dir.parents[2]
        content_name = run_dir.parent.name
        candidates.append(course_root / f'{content_name}.course.json')
    for cand in candidates:
        if cand.is_file():
            try:
                tl02 = str(((load(cand).get('timelines') or {}).get('02')) or '').strip()
                if tl02:
                    return tl02
            except Exception:
                pass
    content = run_dir.parent.name
    if len(parts) >= 4 and parts[-3] == '临时' and target_project:
        return f'【粗剪·{content}】{target_project}'
    return f'02_review_{content}'


def _find_source_srt(run_dir: Path) -> Path | None:
    """Locate source subtitles through the same manifests as category detection; enforce identity."""
    from review_report import course_manifest_paths
    rd = Path(run_dir).resolve()
    state = load(rd / 'state.json') if (rd / 'state.json').is_file() else {}
    candidates = []
    for mp in course_manifest_paths(rd):
        if mp.is_file():
            doc = load(mp)
            raw = doc.get('srt')
            if raw:
                p = Path(str(raw)).expanduser()
                candidates.append((p if p.is_absolute() else mp.parent / p, doc.get('srt_sha256')))
    if state.get('srt'):
        p = Path(str(state['srt'])).expanduser()
        candidates.append((p if p.is_absolute() else rd / p, None))
    declared_paths = [p for p, _ in candidates]
    candidates.append((rd / 'source.srt', None))
    for p, expected_sha in candidates:
        if p.is_file():
            for digest in (expected_sha, state.get('srt_sha256')):
                require(not digest or sha(p) == digest, f'原字幕哈希不一致（srt_sha256）：{p}')
            return p.resolve()
    require(not declared_paths, f'清单声明的 01 原字幕不存在：{declared_paths}')
    return None


def _scene01_v1_name(video_category):
    if video_category is None:
        return 'V1 保留正片'
    label = {'speech': '演讲正文', 'course': '课程正文', 'qa': '堪布与提问'}.get(video_category, '保留正片')
    return f'V1 保留正片（{label}）'


def _delete_failed_timeline(mp, tl, context):
    require(hasattr(mp, 'DeleteTimelines') and mp.DeleteTimelines([tl]),
            f'{context} 验收失败且 DeleteTimelines 清理失败，须人工清理候选轴 {tl.GetName()}')


def _purge_stale_media_pool_clips(mp, media_path: Path) -> None:
    """Remove previously cached Media Pool clips for the same path (e.g. SRTs) before re-importing."""
    if not hasattr(mp, 'DeleteClips'):
        return
    cap_str = str(media_path)
    cap_norm = str(Path(cap_str).resolve())
    stale = []
    stack = []
    root_f = mp.GetRootFolder() if hasattr(mp, 'GetRootFolder') else None
    cur_f = mp.GetCurrentFolder() if hasattr(mp, 'GetCurrentFolder') else None
    if root_f is not None:
        stack.append(root_f)
    elif cur_f is not None:
        stack.append(cur_f)
    seen_ids = set()
    while stack:
        fld = stack.pop()
        if fld is None or id(fld) in seen_ids:
            continue
        seen_ids.add(id(fld))
        for c in (fld.GetClipList() or []):
            raw_fp = str(c.GetClipProperty('File Path') or '')
            if not raw_fp:
                continue
            if raw_fp == cap_str or str(Path(raw_fp).resolve()) == cap_norm:
                stale.append(c)
        if hasattr(fld, 'GetSubFolderList'):
            stack.extend(fld.GetSubFolderList() or [])
    if stale:
        mp.DeleteClips(stale)


def _attach_source_subtitles(proj, mp, s01_tl, restore_tl, srt, rate_str, expected_frames):
    """Attach original SRT at source positions, read back every cue, always restore 02."""
    start = int(s01_tl.GetStartFrame())
    try:
        cues = frame_cues(parse(Path(srt).read_bytes()).cues, Fraction(rate_str), expected_frames)
        require(proj.SetCurrentTimeline(s01_tl), '无法切换到 01 字幕对照轴')
        _purge_stale_media_pool_clips(mp, Path(srt))
        clips = mp.ImportMedia([str(srt)])
        require(clips and len(clips) == 1, f'01 原字幕 ImportMedia 失败：{srt}')
        if int(s01_tl.GetTrackCount('subtitle') or 0) < 1:
            require(s01_tl.AddTrack('subtitle'), '01 新建字幕轨 S1 失败')
        require(mp.AppendToTimeline([{'mediaPoolItem': clips[0], 'trackIndex': 1, 'recordFrame': start}]),
                '01 原字幕 AppendToTimeline 失败')
        def read_items():
            return sorted(s01_tl.GetItemListInTrack('subtitle', 1) or [], key=lambda it: (round(float(it.GetStart())), round(float(it.GetEnd()))))
        items = read_items()
        require(len(items) == len(cues), f'01 原字幕条数不符：实际 {len(items)} != 预期 {len(cues)}')
        if cues and round(float(items[0].GetStart())) != start + cues[0][0]:
            move = getattr(s01_tl, 'MoveItems', None)
            require(callable(move) and move(items, {'trackType': 'subtitle', 'trackIndex': 1, 'startFrame': start + cues[0][0]}, False),
                    '01 原字幕 MoveItems 重定位失败')
            items = read_items()
        require(len(items) == len(cues), '01 原字幕重定位后条数不符')
        for idx, (it, (a, b, cue)) in enumerate(zip(items, cues), 1):
            actual = [round(float(it.GetStart())) - start, round(float(it.GetEnd())) - start]
            require(actual == [a, b], f'01 原字幕第 {idx} 条帧位错位：{actual} != {[a, b]}')
        require(int(s01_tl.GetEndFrame()) - start == expected_frames, '01 原字幕挂载后总帧数不符')
        return len(items)
    finally:
        require(proj.SetCurrentTimeline(restore_tl), '01 字幕处理后恢复 02 当前时间线失败')


def _verify_otio_continuity(otio_path: Path, expected_frames: int) -> dict:
    """Verify OTIO V1/A1 tracks have zero Gap items and exact expected frame span."""
    tl = otio.adapters.read_from_file(str(otio_path))
    summary = {}
    for kind in ('video', 'audio'):
        target_kind = otio.schema.TrackKind.Video if kind == 'video' else otio.schema.TrackKind.Audio
        tracks = [t for t in tl.tracks if t.kind == target_kind]
        require(tracks, f'{otio_path.name} 缺少 {kind} 轨')
        t0 = tracks[0]
        total = 0
        clips = 0
        for item in t0:
            if isinstance(item, otio.schema.Gap):
                raise ValueError(f'{otio_path.name} {kind}1 存在断帧/空洞（OTIO Gap），禁止导入达芬奇')
            if isinstance(item, otio.schema.Clip):
                dur = round(item.duration().value)
                require(dur > 0, f'{otio_path.name} {kind}1 存在零帧/负时长片段')
                total += dur
                clips += 1
        require(total == int(expected_frames),
                f'{otio_path.name} {kind}1 总帧数与预期不符：{total} != {expected_frames}')
        summary[f'{kind}1_clips'] = clips
        summary[f'{kind}1_frames'] = total
    return summary


def _require_verified_delivery_gate(run_dir: Path, snap: dict) -> None:
    """Enforce mandatory finish-report, rough-delivery, anchor-report, listening & P0 QC receipts before Resolve import."""
    anchored_p = run_dir / 'anchored.sdk.json'
    require(anchored_p.is_file(), f'禁止绕过门禁导入达芬奇：缺少已完成锚点快照 {anchored_p}')
    fp = snap.get('fingerprint')
    finish_p = run_dir / 'finish-report.json'
    rough_p = run_dir / 'rough-delivery.json'
    anchor_p = run_dir / 'anchor-report.json'
    require(finish_p.is_file(), f'禁止绕过门禁导入达芬奇：缺少 {finish_p}')
    require(rough_p.is_file(), f'禁止绕过门禁导入达芬奇：缺少 {rough_p}')
    require(anchor_p.is_file(), f'禁止绕过门禁导入达芬奇：缺少 {anchor_p}')
    finish = load(finish_p)
    rough = load(rough_p)
    anchor = load(anchor_p)
    require(finish.get('finish_pass') is True and finish.get('final_pass') is True
            and finish.get('live_readback_verified') is True
            and finish.get('actual_listening_pass') is not False
            and finish.get('completion_state') != 'needs-listening'
            and finish.get('editorial_qc_pass') is not False
            and finish.get('repairable_issues_remaining') == []
            and finish.get('candidate_fingerprint') == fp,
            'finish-report.json 未通过完整验收、真实听审或 P0 门禁，禁止导入达芬奇')
    require(rough.get('completion_state') == 'autonomous-pass' and rough.get('candidate_fingerprint') == fp
            and rough.get('editorial_qc_pass') is not False,
            'rough-delivery.json 未达到 autonomous-pass、editorial_qc_pass 失败或版本不符，禁止导入达芬奇')
    require(anchor.get('anchors_verified') is True and anchor.get('candidate_fingerprint') == fp,
            'anchor-report.json 未通过锚点回读核验，禁止导入达芬奇')
    if (run_dir / 'edit.json').is_file():
        require(finish.get('edit_sha256') == sha(run_dir / 'edit.json'), 'finish-report.json 对应旧版 edit.json')
    qc_path = run_dir / 'evidence' / 'join-review' / 'editorial-qc.json'
    if qc_path.is_file() or finish.get('editorial_qc_sha256'):
        require(qc_path.is_file(), f'缺少 P0 剪辑门禁报告 {qc_path}，禁止导入达芬奇')
        if finish.get('editorial_qc_sha256'):
            require(sha(qc_path) == finish['editorial_qc_sha256'], 'editorial-qc.json 哈希与 finish-report 不符')
        qc_doc = load(qc_path)
        require(qc_doc.get('p0_pass') is True and int(qc_doc.get('p0_defect_count') or 0) == 0,
                f'editorial-qc.json 存在 {qc_doc.get("p0_defect_count")} 项 P0 缺陷，禁止导入达芬奇')
        if qc_doc.get('edit_sha256') is not None and (run_dir / 'edit.json').is_file():
            require(qc_doc['edit_sha256'] == sha(run_dir / 'edit.json'), 'editorial-qc.json 已过期，请重跑 Stage 6 验收')


def import_to_resolve(
    run_dir,
    *,
    project_name=None,
    timeline_name=None,
    bin_name=None,
    include_scene_01=True,
    split_scene_01=True,
    include_aux=True,
    min_review_gap_seconds=0.5,
    hide_technical_pink=True,
    strict_purple_display_only=True,
    build_qa_hierarchy=None,
    shadow_report=None,
    generate_report=True,
    report_dir=None,
    overwrite_timeline=False,
    resolve_app=None,
    require_delivery_gate=None,
):
    """One-command import of a Headless rough-cut run into DaVinci Resolve with online media, linked V1/A1,
    5-color human review marker hierarchy, aligned S1 subtitles, and a 1-page prioritized review report.
    """
    run_dir = Path(run_dir).resolve(strict=True)
    otio_path = run_dir / '02.otio'
    require(otio_path.is_file(), f'缺少内部时间线：{otio_path}')
    enforce = (
        bool(require_delivery_gate)
        if require_delivery_gate is not None
        else (resolve_app is None or any((run_dir / fn).is_file() for fn in ('finish-report.json', 'rough-delivery.json', 'state.json')))
    )
    snap_path = run_dir / 'anchored.sdk.json'
    if not snap_path.is_file():
        require(not enforce, f'禁止未完成锚点定版即导入达芬奇：缺少 {snap_path}')
        snap_path = run_dir / '02.sdk.json'
    require(snap_path.is_file(), f'缺少时间线快照：{snap_path}')
    caption_path = run_dir / 'edited.srt'
    has_caption = caption_path.is_file()

    snap = load(snap_path)
    expected_frames = int(snap['end']) - int(snap.get('start', 0))
    if enforce:
        _require_verified_delivery_gate(run_dir, snap)
    if enforce or otio_path.read_bytes()[:16].strip() != b'{}':
        _verify_otio_continuity(otio_path, expected_frames)
    rate_str = str(snap['settings']['timelineFrameRate'])
    review_otio = run_dir / '02.resolve-review.otio'

    from review_report import (
        _load_borderline_items,
        detect_course_category,
        generate_review_report,
        should_build_qa_hierarchy,
    )
    course_cat = detect_course_category(
        run_dir,
        project_name=(project_name or str(snap.get('project_name') or '')),
        timeline_name=(timeline_name or ''),
    )
    resolved_qa_hierarchy = should_build_qa_hierarchy(
        build_qa_hierarchy,
        run_dir,
        project_name=(project_name or str(snap.get('project_name') or '')),
        timeline_name=(timeline_name or ''),
    )
    borderline_items = _load_borderline_items(run_dir, Path(shadow_report) if shadow_report else None)

    exported = export_resolve_compatible(
        otio_path,
        snap_path,
        review_otio,
        caption_path=caption_path if has_caption else None,
        min_review_gap_seconds=min_review_gap_seconds,
        hide_technical_pink=hide_technical_pink,
        strict_purple_display_only=strict_purple_display_only,
        build_qa_hierarchy=resolved_qa_hierarchy,
        borderline_items=borderline_items,
        video_category=course_cat,
        overwrite=True,
    )

    resolve = resolve_app if resolve_app is not None else _load_resolve_app()
    pm = resolve.GetProjectManager()
    require(pm is not None, '无法获取 DaVinci Resolve ProjectManager')

    target_project = (project_name or '').strip()
    if not target_project:
        # Derive readable project name from course directory if layout matches <course>/临时/<content>/rough-cut
        parts = run_dir.parts
        target_project = parts[-4] if len(parts) >= 4 and parts[-3] == '临时' else run_dir.name
    proj = _open_resolve_project(pm, target_project)
    proj.SetSetting('timelineFrameRate', resolve_timeline_rate_setting(rate_str))
    proj.SetSetting('timelinePlaybackFrameRate', resolve_timeline_rate_setting(rate_str))

    mp = proj.GetMediaPool()
    require(mp is not None, '无法获取 DaVinci Resolve MediaPool')
    active_bin = _ensure_resolve_bin(mp, bin_name)

    tl_name = (timeline_name or '').strip() or _default_02_timeline_name(run_dir, target_project)
    existing = []
    for idx in range(1, int(proj.GetTimelineCount() or 0) + 1):
        cand_tl = proj.GetTimelineByIndex(idx)
        if cand_tl and cand_tl.GetName() == tl_name:
            existing.append(cand_tl)
    require(not existing or overwrite_timeline, f'DaVinci Resolve 工程中已存在同名时间线 {tl_name!r}，请传 --overwrite-timeline 或指定新名称')
    created = []
    replacements = []
    renamed_old = []
    def import_candidate(path, name, old):
        import uuid
        candidate_name = f'{name}.__candidate_{uuid.uuid4().hex[:8]}' if old else name
        candidate = mp.ImportTimelineFromFile(str(path), {'timelineName': candidate_name, 'importSourceClips': True})
        require(candidate is not None, f'DaVinci Resolve 导入 OTIO 失败：{path}')
        created.append(candidate)
        if old:
            replacements.append((candidate, name, old))
        return candidate

    try:
        tl = import_candidate(review_otio, tl_name, existing)
        require(proj.SetCurrentTimeline(tl), '无法切换到导入的 02 时间线')
        continuity = _verify_resolve_timeline_continuity(
            tl, expected_frames=expected_frames, expected_rate_str=rate_str, context='02')
        tl_start = int(tl.GetStartFrame())
        actual_frames = int(tl.GetEndFrame()) - tl_start
        v1_items = tl.GetItemListInTrack('video', 1) or []

        linked_av_pairs = _link_timeline_av(tl, v1_items)
        markers_restored = _restore_timeline_markers(tl, exported.get('markers') or {})

        subtitle_items_count = 0
        subtitle_first_frame = None
        subtitle_items_verified = 0
        subtitle_max_frame_diff = 0
        subtitle_offset_verified = False
        if has_caption:
            expected_cues = frame_cues(parse(caption_path.read_bytes()).cues, Fraction(rate_str), expected_frames)
            if expected_cues:
                # DaVinci Resolve caches previously imported SRTs project-wide by path in the Media Pool;
                # recursively remove any stale clip with the same file path across all bins before re-importing.
                _purge_stale_media_pool_clips(mp, caption_path)
                srt_clips = mp.ImportMedia([str(caption_path)]) or []
                require(bool(srt_clips), f'无法将字幕导入媒体池：{caption_path}')
                if int(tl.GetTrackCount('subtitle') or 0) == 0:
                    require(tl.AddTrack('subtitle'), '无法在 DaVinci Resolve 时间线新建字幕轨 S1')
                require(
                    mp.AppendToTimeline([{'mediaPoolItem': srt_clips[0], 'trackIndex': 1, 'recordFrame': tl_start}]),
                    f'无法将字幕 {caption_path} 导入字幕轨 S1',
                )
                s1_items = sorted(
                    (tl.GetItemListInTrack('subtitle', 1) or []),
                    key=lambda it: (round(float(it.GetStart())), round(float(it.GetEnd()))),
                )
                require(
                    len(s1_items) == len(expected_cues),
                    f'导入字幕条数不符：实际 {len(s1_items)} != 预期 {len(expected_cues)}',
                )
                first_target = tl_start + expected_cues[0][0]
                if round(float(s1_items[0].GetStart())) != first_target:
                    move_fn = getattr(tl, 'MoveItems', None)
                    require(
                        callable(move_fn) and bool(move_fn(s1_items, {'trackType': 'subtitle', 'trackIndex': 1, 'startFrame': first_target}, False)),
                        f'无法将导入字幕重定位到起始帧：{first_target}',
                    )
                    s1_items = sorted(
                        (tl.GetItemListInTrack('subtitle', 1) or []),
                        key=lambda it: (round(float(it.GetStart())), round(float(it.GetEnd()))),
                    )
                    require(
                        len(s1_items) == len(expected_cues),
                        f'字幕重定位后条数不符：实际 {len(s1_items)} != 预期 {len(expected_cues)}',
                    )
                for idx, (item, (exp_start, exp_end, cue)) in enumerate(zip(s1_items, expected_cues)):
                    act_start = round(float(item.GetStart())) - tl_start
                    act_end = round(float(item.GetEnd())) - tl_start
                    diff = max(abs(act_start - exp_start), abs(act_end - exp_end))
                    if diff > subtitle_max_frame_diff:
                        subtitle_max_frame_diff = diff
                    require(
                        act_start == exp_start and act_end == exp_end,
                        f'字幕第 {idx + 1} 条（cue {cue.id}）帧位错位：实际 [{act_start}, {act_end}) != 预期 [{exp_start}, {exp_end})',
                    )
                post_frames = int(tl.GetEndFrame()) - int(tl.GetStartFrame())
                require(
                    post_frames == expected_frames,
                    f'导入字幕后时间线总帧数不符：实际 {post_frames} != 预期 {expected_frames}',
                )
                actual_frames = post_frames
                subtitle_items_count = len(s1_items)
                subtitle_items_verified = len(s1_items)
                subtitle_offset_verified = True
                subtitle_first_frame = round(float(s1_items[0].GetStart()))
            else:
                subtitle_offset_verified = True

        scene01_imported = None
        if include_scene_01 and (run_dir / '01.otio').is_file() and (run_dir / '01.sdk.json').is_file():
            use_split_01 = bool(split_scene_01 and (run_dir / 'edit.json').is_file() and (run_dir / 'scenes.json').is_file())
            if use_split_01:
                s01_otio = run_dir / '01.multitrack-resolve.otio'
                s01_meta = build_scene01_multitrack_otio(run_dir, s01_otio)
                s01_name = f'【场景编辑检测·分轨对照·{run_dir.parent.name}】{target_project}'
                s01_markers_dict = {}
            else:
                s01_otio = run_dir / '01.resolve-review.otio'
                s01_exported = export_resolve_compatible(run_dir / '01.otio', run_dir / '01.sdk.json', s01_otio, overwrite=True)
                s01_name = f'【场景编辑检测·{run_dir.parent.name}】{target_project}'
                s01_markers_dict = s01_exported.get('markers') or {}
                s01_meta = None
            s01_existing = [
                proj.GetTimelineByIndex(i) for i in range(1, int(proj.GetTimelineCount() or 0) + 1)
                if proj.GetTimelineByIndex(i) and proj.GetTimelineByIndex(i).GetName() == s01_name
            ]
            require(not s01_existing or overwrite_timeline, f'已有同名时间线 {s01_name}，请传 --overwrite-timeline')
            s01_tl = import_candidate(s01_otio, s01_name, s01_existing)
            s01_snap = load(run_dir / '01.sdk.json')
            s01_continuity = _verify_resolve_timeline_continuity(
                s01_tl, expected_frames=int(s01_snap['end']) - int(s01_snap.get('start', 0)),
                expected_rate_str=rate_str, context='01',
                video_tracks=(1, 2, 3) if use_split_01 else (1,),
                multitrack=use_split_01)
            s01_v1 = s01_tl.GetItemListInTrack('video', 1) or []
            s01_linked = _link_timeline_av(s01_tl, s01_v1, track_index=1)
            s01_markers = _restore_timeline_markers(s01_tl, s01_markers_dict)
            if use_split_01:
                s01_tl.SetTrackName('video', 1, _scene01_v1_name(course_cat))
                s01_tl.SetTrackName('video', 2, 'V2 观众轨（被删口译期观众）')
                s01_tl.SetTrackName('video', 3, 'V3 翻译轨（被删口译与包装）')
                s01_tl.SetTrackName('audio', 1, 'A1 保留正片原声')
                s01_tl.SetTrackName('audio', 2, 'A2 观众轨原声（静音）')
                s01_tl.SetTrackName('audio', 3, 'A3 翻译轨原声（静音）')
                for v_i in (1, 2, 3):
                    s01_tl.SetTrackEnable('video', v_i, True)
                s01_tl.SetTrackEnable('audio', 1, True)
                s01_tl.SetTrackEnable('audio', 2, False)
                s01_tl.SetTrackEnable('audio', 3, False)
                s01_v2 = s01_tl.GetItemListInTrack('video', 2) or []
                s01_v3 = s01_tl.GetItemListInTrack('video', 3) or []
                s01_linked += _link_timeline_av(s01_tl, s01_v2, track_index=2)
                s01_linked += _link_timeline_av(s01_tl, s01_v3, track_index=3)
                for it in s01_v2:
                    it.SetClipColor('Teal')
                for it in s01_v3:
                    it.SetClipColor('Brown')
            s01_sub_count = 0
            s01_srt = _find_source_srt(run_dir)
            if s01_srt is not None:
                s01_sub_count = _attach_source_subtitles(proj, mp, s01_tl, tl, s01_srt, rate_str,
                    int(s01_snap['end']) - int(s01_snap.get('start', 0)))
            scene01_imported = {
                'timeline_name': s01_name,
                'split_tracks': use_split_01,
                'video_clips': len(s01_v1),
                'multitrack_summary': s01_meta,
                'linked_av_pairs': s01_linked,
                'markers_restored': s01_markers,
                'subtitle_items': s01_sub_count,
                'subtitle_items_verified': s01_sub_count,
                'continuity': s01_continuity,
                'source_srt': str(s01_srt) if s01_srt is not None else None,
            }
            require(proj.SetCurrentTimeline(tl), '恢复 02 当前时间线失败')

        aux_imported = None
        aux_snap = next((p for p in (run_dir / '03.snapshot.json', run_dir / '03.sdk.json') if p.is_file()), None)
        if include_aux and (run_dir / '03.otio').is_file() and aux_snap is not None:
            aux_otio = run_dir / '03.resolve-review.otio'
            aux_exported = export_resolve_compatible(run_dir / '03.otio', aux_snap, aux_otio, overwrite=True)
            aux_name = f'【观众及中插·{run_dir.parent.name}】{target_project}'
            aux_existing = [
                proj.GetTimelineByIndex(i) for i in range(1, int(proj.GetTimelineCount() or 0) + 1)
                if proj.GetTimelineByIndex(i) and proj.GetTimelineByIndex(i).GetName() == aux_name
            ]
            require(not aux_existing or overwrite_timeline, f'已有同名时间线 {aux_name}，请传 --overwrite-timeline')
            aux_tl = import_candidate(aux_otio, aux_name, aux_existing)
            aux_snapshot = load(aux_snap)
            aux_continuity = _verify_resolve_timeline_continuity(
                aux_tl, expected_frames=int(aux_snapshot['end']) - int(aux_snapshot.get('start', 0)),
                expected_rate_str=rate_str, context='03',
                video_tracks=(1, 2), multitrack=True)
            aux_v1 = aux_tl.GetItemListInTrack('video', 1) or []
            aux_v2 = aux_tl.GetItemListInTrack('video', 2) or []
            aux_linked = _link_timeline_av(aux_tl, aux_v1, track_index=1)
            aux_markers_restored = _restore_timeline_markers(aux_tl, aux_exported.get('markers') or {})
            aux_imported = {
                'timeline_name': aux_name,
                'v1_clips': len(aux_v1),
                'v2_clips': len(aux_v2),
                'continuity': aux_continuity,
                'linked_av_pairs': aux_linked,
                'markers_restored': aux_markers_restored,
            }
            require(proj.SetCurrentTimeline(tl), '恢复 02 当前时间线失败')

        active_folder = mp.GetCurrentFolder() if hasattr(mp, 'GetCurrentFolder') else None
        aux_media_imported = _import_aux_media_into_resolve(mp, active_folder, run_dir, tl=tl) if include_aux else {
            'standalone_inserts_imported': 0, 'standalone_audience_imported': 0, 'insert_paths': [], 'audience_paths': [],
        }
        protected_markers_count = sum(
            1 for m in (exported.get('markers') or {}).values()
            if str(m.get('color') or '') in ('Blue', 'Cyan') and int(m.get('duration') or 1) > 1
        )

        markers_count = len(tl.GetMarkers() or {})
        pm.SaveProject()

        review_report_res = None
        if generate_report and (run_dir / 'anchored.sdk.json').is_file() and (run_dir / 'edit.json').is_file():
            if report_dir is not None:
                rep_out_dir = Path(report_dir).expanduser().resolve()
            elif len(run_dir.parts) >= 4 and run_dir.parts[-3] == '临时':
                rep_out_dir = run_dir.parents[2]
            else:
                rep_out_dir = run_dir
            review_report_res = generate_review_report(
                run_dir,
                project_name=proj.GetName(),
                timeline_name=tl_name,
                output_dir=rep_out_dir,
                shadow_report_path=Path(shadow_report) if shadow_report else None,
                transform_result=exported.get('_review_transform'),
                build_qa_hierarchy=resolved_qa_hierarchy,
            )

        # Only replace prior timelines once every imported candidate has passed validation.
        # Real DaVinci Resolve enforces unique timeline names across a project, so park each
        # prior timeline under a temporary backup name BEFORE renaming the verified candidate.
        import uuid as _uuid
        for candidate, final_name, old in replacements:
            for idx_old, old_tl in enumerate(old):
                prev_name = old_tl.GetName()
                backup_name = f'{final_name}.__replaced_{_uuid.uuid4().hex[:8]}_{idx_old}'
                if hasattr(old_tl, 'SetName'):
                    require(old_tl.SetName(backup_name), f'无法暂存旧时间线名：{prev_name}；原轴保留')
                    renamed_old.append((old_tl, prev_name))
        for candidate, final_name, old in replacements:
            require(candidate.SetName(final_name), f'候选轴验收通过但改名失败：{final_name}；原轴保留')
        for candidate, final_name, old in replacements:
            require(mp.DeleteTimelines(old), f'候选轴验收通过但删除旧轴失败：{final_name}')
        renamed_old.clear()
        pm.SaveProject()

        return {
            'status': 'imported-to-resolve',
            'project': proj.GetName(),
            'bin_name': active_bin,
            'timeline_name': tl.GetName(),
            'frame_rate': rate_str,
            'expected_frames': expected_frames,
            'actual_frames': actual_frames,
            'frame_diff': actual_frames - expected_frames,
            'video_clips': len(v1_items),
            'linked_av_pairs': linked_av_pairs,
            'media_online': True,
            'v1_gaps_count': continuity['v1_gaps_count'],
            'a1_gaps_count': continuity['a1_gaps_count'],
            'continuity_verified': continuity['continuity_verified'],
            'fps_verified': continuity['fps_verified'],
            'audio_tracks_scanned': continuity['audio_tracks_scanned'],
            'markers_count': markers_count,
            'markers_restored': markers_restored,
            'review_marker_stats': exported.get('review_marker_stats'),
            'subtitle_items': subtitle_items_count,
            'subtitle_items_verified': subtitle_items_verified,
            'subtitle_max_frame_diff': subtitle_max_frame_diff,
            'subtitle_offset_verified': subtitle_offset_verified,
            'subtitle_first_frame': subtitle_first_frame,
            'scene01_timeline': scene01_imported,
            'aux_timeline': aux_imported,
            'aux_media': aux_media_imported,
            'protected_range_markers_count': protected_markers_count,
            'review_report': review_report_res,
            'resolve_otio': str(review_otio),
            'preserves_headless_receipts': True,
            'source_otio_sha256': exported['source_headless_receipt']['otio_sha256'],
            'resolve_editing_tip': '如需在达芬奇中删减空隙，请确认菜单已开启“时间线 → 视频 → 波纹操作时间线标记”，避免后续标记错位。',
            'human_review_prompt': {
                'checkpoint': 'pre-subtitle-merge',
                'must_notify_user': True,
                'project': proj.GetName(),
                'timeline': tl.GetName(),
                'review_report_html': (review_report_res or {}).get('html_path'),
                'message': f'【合并前主动提示】粗剪（01/02/03 轴）已导入达芬奇工程 {proj.GetName()}（主轴 {tl.GetName()}），进入字幕合并前请先请人工检查粗剪结果与 6 大卡点清单。',
            },
        }
    except Exception as exc:
        cleanup_errors = []
        for candidate in reversed(created):
            try:
                _delete_failed_timeline(mp, candidate, '导入')
            except Exception as cleanup_exc:
                cleanup_errors.append(str(cleanup_exc))
        for old_tl, prev_name in reversed(renamed_old):
            try:
                if hasattr(old_tl, 'SetName') and not old_tl.SetName(prev_name):
                    cleanup_errors.append(f'恢复旧时间线名称失败：{prev_name}')
            except Exception as restore_exc:
                cleanup_errors.append(str(restore_exc))
        if cleanup_errors:
            raise ValueError(f'{exc}; 清理失败：{cleanup_errors}') from exc
        raise


def build_scene01_multitrack_otio(run_dir: Path, out_otio: Path) -> dict:
    """Build a 3-track Resolve-compatible 01 scene-detection review OTIO:
    V1/A1 = retained main picture & audio;
    V2/A2 = deleted audience reaction shots during removed interpretation (Teal, A2 muted in Resolve);
    V3/A3 = deleted interpreter / opening packaging (Brown, A3 muted in Resolve).
    """
    run_dir = Path(run_dir).resolve()
    snap = load(run_dir / '01.sdk.json')
    edit = load(run_dir / 'edit.json')
    scenes = load(run_dir / 'scenes.json')
    fps = resolve_rate((snap.get('settings') or {}).get('timelineFrameRate', '50'))
    fps_f = float(fps)
    end_f = int(snap['end'])
    v1_rows = (snap.get('tracks') or {}).get('video') or []
    require(v1_rows, '01.sdk.json 缺少视频片段')
    media_path = str(Path(v1_rows[0]['path']).resolve())
    media_name = Path(media_path).name

    del_spans = [(int(a), int(b)) for a, b in (edit.get('deleted') or [])]
    aud_spans = [
        (int(s['start']), int(s['end']))
        for s in (scenes.get('shots') or scenes.get('scenes') or [])
        if str(s.get('class') or s.get('kind') or '') == 'audience'
    ]
    pts = {0, end_f}
    for r in v1_rows:
        pts.add(int(r['start'])); pts.add(int(r['end']))
    for a, b in del_spans + aud_spans:
        pts.add(max(0, min(end_f, a))); pts.add(max(0, min(end_f, b)))
    sorted_pts = sorted(pts)

    def _in_any(mid, spans):
        return any(a <= mid < b for a, b in spans)

    # Track 1 = retained, Track 2 = deleted audience, Track 3 = deleted interpreter/packaging
    track_segs: dict[int, list[tuple[int, int]]] = {1: [], 2: [], 3: []}
    for a, b in zip(sorted_pts, sorted_pts[1:]):
        if b <= a:
            continue
        mid = (a + b) // 2
        if not _in_any(mid, del_spans):
            t_idx = 1
        elif _in_any(mid, aud_spans):
            t_idx = 2
        else:
            t_idx = 3
        track_segs[t_idx].append((a, b))

    info = probe_source_timecode(media_path, fps)
    tc_offset = int(info['start_frame'])
    avail_total = _safe_available_frames(
        info,
        max(end_f, max((int(r['src']) + int(r['end']) - int(r['start']) for r in v1_rows), default=0)),
    )

    def _rt(f):
        return otio.opentime.RationalTime(int(f), fps_f)

    def _tr(a, dur):
        return otio.opentime.TimeRange(_rt(a), _rt(dur))

    tl = otio.schema.Timeline(name=f'【场景编辑检测·分轨对照】{run_dir.parent.name}')
    tl.global_start_time = _rt(0)
    from review_report import detect_course_category
    v_names = {1: _scene01_v1_name(detect_course_category(run_dir)), 2: 'V2 观众轨（被删口译期观众）', 3: 'V3 翻译轨（被删口译与包装）'}
    a_names = {1: 'A1 保留正片原声', 2: 'A2 观众轨原声（静音）', 3: 'A3 翻译轨原声（静音）'}

    for kind, names_map in ((otio.schema.TrackKind.Video, v_names), (otio.schema.TrackKind.Audio, a_names)):
        for t_idx in (1, 2, 3):
            tr = otio.schema.Track(name=names_map[t_idx], kind=kind)
            cursor = 0
            for a, b in track_segs[t_idx]:
                if a > cursor:
                    tr.append(otio.schema.Gap(source_range=_tr(0, a - cursor)))
                ref = otio.schema.ExternalReference(
                    target_url=media_path,
                    available_range=_tr(tc_offset, avail_total),
                )
                ref.name = media_name
                tr.append(otio.schema.Clip(name=media_name, media_reference=ref, source_range=_tr(tc_offset + a, b - a)))
                cursor = b
            if cursor < end_f:
                tr.append(otio.schema.Gap(source_range=_tr(0, end_f - cursor)))
            tl.tracks.append(tr)

    out_otio = Path(out_otio)
    out_otio.parent.mkdir(parents=True, exist_ok=True)
    otio.adapters.write_to_file(tl, str(out_otio))
    return {
        'otio': str(out_otio),
        'v1_retained_clips': len(track_segs[1]),
        'v2_audience_clips': len(track_segs[2]),
        'v3_interpreter_clips': len(track_segs[3]),
        'frames': end_f,
    }


def verify_drp_subtitle_colors(
    drp_path: Path,
    *,
    expected_blocks: int,
    expected_apricot: int,
    expected_chocolate: int,
) -> dict:
    """Verify exported .drp subtitle clip colors directly from project.xml Sm2TiItemLockableBlob
    (works around DaVinci Resolve's SubtitleItem.GetClipColor() empty-string API bug)."""
    import re, zipfile
    drp_path = Path(drp_path)
    require(drp_path.is_file(), f'DRP 文件不存在：{drp_path}')
    with zipfile.ZipFile(drp_path, 'r') as zf:
        proj_txt = zf.read('project.xml').decode('utf-8', errors='ignore')
        blobs = {}
        for m in re.finditer(
            r'<Sm2TiItemLockableBlob[^>]*>.*?<FieldsBlob>([^<]*)</FieldsBlob>.*?<BlobOwner>([^<]+)</BlobOwner>.*?</Sm2TiItemLockableBlob>',
            proj_txt, re.S,
        ):
            fb, owner = m.group(1), m.group(2)
            if fb.endswith('802810'):
                blobs[owner] = 'Apricot'
            elif fb.endswith('802814'):
                blobs[owner] = 'Chocolate'
        matched = None
        for name in zf.namelist():
            if not (name.startswith('SeqContainer/') and name.endswith('.xml')):
                continue
            txt = zf.read(name).decode('utf-8', errors='ignore')
            gids = re.findall(r'<Sm2TiGenerator\b[^>]*\bDbId="([^"]+)"', txt)
            if len(gids) == expected_blocks:
                apr = sum(1 for g in gids if blobs.get(g) == 'Apricot')
                cho = sum(1 for g in gids if blobs.get(g) == 'Chocolate')
                matched = {'seq_xml': name, 'subtitle_blocks': len(gids), 'xml_apricot': apr, 'xml_chocolate': cho}
                break
        require(matched is not None, f'未在 {drp_path.name} 中找到包含 {expected_blocks} 个字幕块的合并字幕轴')
        require(
            matched['xml_apricot'] == expected_apricot and matched['xml_chocolate'] == expected_chocolate,
            f'{drp_path.name} 字幕着色核验失败：期望 Apricot={expected_apricot}/Chocolate={expected_chocolate}，'
            f'实测 {matched["xml_apricot"]}/{matched["xml_chocolate"]}',
        )
        return {'ok': True, 'drp': str(drp_path), **matched}


def import_merged_subtitles_to_resolve(
    run_dir: Path,
    manifest_path: Path,
    *,
    project_name: str | None = None,
    timeline_name: str | None = None,
    export_drp: Path | None = None,
    resolve_app=None,
    require_delivery_gate: bool | None = None,
) -> dict:
    """Build or update the 04 merged-subtitle review timeline in DaVinci Resolve:
    - Clean single V1 + A1 (zero V2 color-block track, zero speedup markers)
    - ST1 = Chinese master merged SRT (enabled), ST2..ST(N+1) = target languages (100% aligned start frames)
    - Direct SubtitleItem.SetClipColor('Apricot' | 'Chocolate') on escalated blocks
    - Optional .drp export + project.xml Sm2TiItemLockableBlob verification.
    """
    from subtitles import parse as parse_srt
    run_dir = Path(run_dir).resolve()
    spec = load(Path(manifest_path))
    st1_srt = Path(spec['st1_chinese_srt']).resolve()
    langs = list(spec.get('languages') or [])
    require(st1_srt.is_file() and langs, '合并字幕清单须包含有效 st1_chinese_srt 与 languages 列表')

    enforce = (
        bool(require_delivery_gate)
        if require_delivery_gate is not None
        else (resolve_app is None or any((run_dir / fn).is_file() for fn in ('finish-report.json', 'rough-delivery.json', 'state.json')))
    )
    snap = load(run_dir / 'anchored.sdk.json')
    fps = resolve_rate((snap.get('settings') or {}).get('timelineFrameRate', '50'))
    expected_frames = int(snap['end']) - int(snap['start'])
    if enforce:
        _require_verified_delivery_gate(run_dir, snap)
        otio_02 = run_dir / '02.otio'
        require(otio_02.is_file(), f'禁止导入 04 轴：缺少 {otio_02}')
        _verify_otio_continuity(otio_02, expected_frames)
    elif (run_dir / '02.otio').is_file() and (run_dir / '02.otio').read_bytes()[:16].strip() != b'{}':
        _verify_otio_continuity(run_dir / '02.otio', expected_frames)
    from review_report import (
        detect_course_category,
        should_build_qa_hierarchy,
        transform_markers_for_resolve_review,
    )
    course_cat = detect_course_category(
        run_dir,
        project_name=project_name or str(snap.get('project_name') or ''),
        timeline_name=timeline_name or '',
    )
    resolved_qa_hierarchy = should_build_qa_hierarchy(
        None,
        run_dir,
        project_name=project_name or str(snap.get('project_name') or ''),
        timeline_name=timeline_name or '',
    )
    core_markers = transform_markers_for_resolve_review(
        snap.get('markers') or {},
        list((snap.get('tracks') or {}).get('subtitle') or []),
        int(snap['end']),
        float(fps),
        hide_technical_pink=True,
        hide_technical_gaps=True,
        hide_ambient_applause_cyan=False,
        yellow_section_as_point=True,
        strict_purple_display_only=True,
        build_qa_hierarchy=resolved_qa_hierarchy,
        video_category=course_cat,
    )['markers']

    resolve = resolve_app if resolve_app is not None else _load_resolve_app()
    require(resolve is not None, '无法连接运行中的 DaVinci Resolve')
    pm = resolve.GetProjectManager()
    proj = pm.LoadProject(project_name) if project_name else pm.GetCurrentProject()
    require(proj is not None, f'无法打开达芬奇工程：{project_name}')
    mp = proj.GetMediaPool()
    root = mp.GetRootFolder()

    tl_name = timeline_name or f'【合并字幕·{run_dir.parent.name}】{proj.GetName()}'
    tl04 = next(
        (proj.GetTimelineByIndex(i) for i in range(1, int(proj.GetTimelineCount() or 0) + 1)
         if proj.GetTimelineByIndex(i) and proj.GetTimelineByIndex(i).GetName() == tl_name),
        None,
    )
    created04 = tl04 is None
    if tl04 is None:
        mp.SetCurrentFolder(root)
        review_otio = run_dir / '02.resolve-review.otio'
        export_resolve_compatible(run_dir / '02.otio', run_dir / 'anchored.sdk.json', review_otio, overwrite=True)
        tl04 = mp.ImportTimelineFromFile(str(review_otio), {'timelineName': tl_name, 'importSourceClips': True})
    require(tl04 is not None, f'无法创建或定位合并字幕轴：{tl_name}')
    try:
        _verify_resolve_timeline_continuity(tl04, expected_frames=expected_frames,
                                             expected_rate_str=str(fps), context='04 复用前')
        require(proj.SetCurrentTimeline(tl04), '无法切换到 04 时间线')

        # Ensure single V1 + core markers only (zero V2, zero speedup markers)
        for _ in range(32):
            v_cnt = int(tl04.GetTrackCount('video') or 0)
            if v_cnt <= 1:
                break
            require(tl04.DeleteTrack('video', v_cnt), f'删除多余视频轨失败（track={v_cnt}）')
            require(int(tl04.GetTrackCount('video') or 0) < v_cnt, f'删除多余视频轨后轨数未减少（track={v_cnt}）')
        for fr in list((tl04.GetMarkers() or {}).keys()):
            tl04.DeleteMarkerAtFrame(int(round(float(fr))))
        _restore_timeline_markers(tl04, core_markers)

        total_st = 1 + len(langs)
        temp_st = total_st + 1
        for _ in range(64):
            st_cnt = int(tl04.GetTrackCount('subtitle') or 0)
            if st_cnt <= 1:
                break
            require(tl04.DeleteTrack('subtitle', st_cnt), f'删除多余字幕轨失败（ST{st_cnt}）')
            require(int(tl04.GetTrackCount('subtitle') or 0) < st_cnt, f'删除字幕轨后轨数未减少（ST{st_cnt}）')
        if int(tl04.GetTrackCount('subtitle') or 0) >= 1 and tl04.GetItemListInTrack('subtitle', 1):
            require(tl04.DeleteClips(tl04.GetItemListInTrack('subtitle', 1), False), '清理 ST1 旧字幕失败')
        for _ in range(64):
            st_cnt = int(tl04.GetTrackCount('subtitle') or 0)
            if st_cnt >= temp_st:
                break
            require(tl04.AddTrack('subtitle'), f'新建字幕轨失败（当前 {st_cnt}，目标 {temp_st}）')
            require(int(tl04.GetTrackCount('subtitle') or 0) > st_cnt, f'新建字幕轨后轨数未增加（当前 {st_cnt}）')
        require(int(tl04.GetTrackCount('subtitle') or 0) >= temp_st, f'字幕轨数不足：{tl04.GetTrackCount("subtitle")} < {temp_st}')

        parent_sub_f = _ensure_resolve_subfolder(mp, root, '合并字幕_中文主基准对齐')
        require(parent_sub_f is not None, '无法创建或定位媒体池字幕父目录：合并字幕_中文主基准对齐')
        sub_f = _ensure_resolve_subfolder(mp, parent_sub_f, tl_name)
        require(sub_f is not None, f'无法创建或定位时间线专属字幕目录：{tl_name}')
        require(mp.SetCurrentFolder(sub_f), f'无法切换到字幕目录：{tl_name}')
        if sub_f.GetClipList():
            require(mp.DeleteClips(sub_f.GetClipList()), f'清理旧字幕目录失败：{tl_name}')

        tl_start = int(tl04.GetStartFrame())
        track_specs = [(1, '中文合并源稿 (zh)', str(st1_srt), None)]
        for idx, row in enumerate(langs, 2):
            lbl = row.get('track_name') or f"{row['name']} ({row['code']})"
            srt_p = Path(row['srt_path']).resolve()
            if enforce or row.get('merge_path'):
                mp_raw = row.get('merge_path')
                require(mp_raw, f"{row.get('name') or row.get('code')} 缺少 merge.json 语速校验回执，禁止跳过合并与语速核验导入达芬奇")
                mp_path = Path(mp_raw).resolve()
                require(mp_path.is_file(), f'合并字幕缺少 merge.json 语速校验回执：{mp_path}')
                m_doc = load(mp_path)
                require(m_doc.get('rate_floor_verified') is True,
                        f"{row.get('name') or row.get('code')} 尚未通过语速与调时核验，禁止导入达芬奇")
                expected_sha = (m_doc.get('srt') or {}).get('sha256')
                if expected_sha:
                    require(sha(srt_p) == expected_sha,
                            f"{row.get('name') or row.get('code')} 字幕文件与已核验 merge.json 不一致（疑为重译后未重跑语速调时）：{srt_p}")
            track_specs.append((idx, lbl, str(srt_p), row))

        imported = {}
        for idx, lbl, spath, row in track_specs:
            clips = mp.ImportMedia([spath])
            require(clips and len(clips) == 1, f'导入字幕失败：{spath}')
            imported[idx] = (clips[0], lbl, spath, row)

        def _place(clip, spath, dst_idx):
            cues = parse_srt(Path(spath).read_bytes()).cues
            ff = round(Fraction(cues[0].start) * fps / 1000)
            tl04.SetTrackEnable('subtitle', 1, True)
            added = mp.AppendToTimeline([{'mediaPoolItem': clip, 'trackIndex': 1}])
            require(added and added[0], f'挂载字幕轨 ST{dst_idx} 失败：{spath}')
            its = sorted(tl04.GetItemListInTrack('subtitle', 1) or [], key=lambda x: x.GetStart())
            require(len(its) == len(cues), f'ST{dst_idx} 字幕条数不一致：{len(its)} != {len(cues)}')
            if dst_idx == 1:
                require(tl04.MoveItems(its, {'trackType': 'subtitle', 'trackIndex': temp_st, 'startFrame': tl_start + ff}, False), 'ST1 暂移失败')
                t_its = sorted(tl04.GetItemListInTrack('subtitle', temp_st) or [], key=lambda x: x.GetStart())
                require(tl04.MoveItems(t_its, {'trackType': 'subtitle', 'trackIndex': 1, 'startFrame': tl_start + ff}, False), 'ST1 归位失败')
            else:
                require(tl04.MoveItems(its, {'trackType': 'subtitle', 'trackIndex': dst_idx, 'startFrame': tl_start + ff}, False), f'ST{dst_idx} 归位失败')
            return sorted(tl04.GetItemListInTrack('subtitle', dst_idx) or [], key=lambda x: x.GetStart())

        starts_by_st = {}
        colored = {'Apricot': 0, 'Chocolate': 0}
        total_blocks = 0
        pending_colors = []
        for idx in list(range(2, total_st + 1)) + [1]:
            clip, lbl, spath, row = imported[idx]
            its = _place(clip, spath, idx)
            total_blocks += len(its)
            tl04.SetTrackName('subtitle', idx, lbl)
            tl04.SetTrackEnable('subtitle', idx, idx == 1)
            starts_by_st[idx] = [int(it.GetStart()) for it in its]
            if row is not None:
                ra = row.get('rate_adjustments')
                if ra is None and row.get('merge_path'):
                    ra = load(Path(row['merge_path'])).get('rate_adjustments') or []
                ra_map = {int(x['group']): x['resolve_clip_color'] for x in (ra or []) if x.get('resolve_clip_color')}
                pending_colors.append((idx, ra_map))

        for idx in range(2, total_st + 1):
            require(starts_by_st[idx] == starts_by_st[1], f'ST{idx} 起点帧与 ST1 中文主轨未对齐')
        tl04.DeleteTrack('subtitle', temp_st)
        # Apply SubtitleItem.SetClipColor AFTER DeleteTrack so Resolve persists 100% of Sm2TiItemLockableBlob entries
        for idx, ra_map in pending_colors:
            its = sorted(tl04.GetItemListInTrack('subtitle', idx) or [], key=lambda x: x.GetStart())
            for gi, it in enumerate(its, 1):
                if gi in ra_map:
                    c_name = ra_map[gi]
                    require(it.SetClipColor(c_name), f'字幕块着色失败：ST{idx} 第 {gi} 块 {c_name}')
                    colored[c_name] = colored.get(c_name, 0) + 1
        require(int(tl04.GetEndFrame()) - int(tl04.GetStartFrame()) == expected_frames, '04 轴总帧数与 02 粗剪不一致')
        _verify_resolve_timeline_continuity(
            tl04, expected_frames=expected_frames, expected_rate_str=str(fps), context='04',
        )
        tl04.SetCurrentTimecode('00:00:00:00')
        import time
        time.sleep(0.3)
        pm.SaveProject()

        drp_check = None
        if export_drp is not None:
            export_drp = Path(export_drp)
            export_drp.parent.mkdir(parents=True, exist_ok=True)
            tmp_drp = export_drp.with_name(f'.{export_drp.stem}.tmp.{os.getpid()}.drp')
            if tmp_drp.exists():
                tmp_drp.unlink()
            try:
                ok = pm.ExportProject(proj.GetName(), str(tmp_drp), False)
                require(ok and tmp_drp.is_file() and tmp_drp.stat().st_size > 0, f'导出 .drp 失败（原文件已保留）：{export_drp}')
                os.replace(tmp_drp, export_drp)
            finally:
                if tmp_drp.exists():
                    tmp_drp.unlink()
            drp_check = verify_drp_subtitle_colors(
                export_drp,
                expected_blocks=total_blocks,
                expected_apricot=colored['Apricot'],
                expected_chocolate=colored['Chocolate'],
            )

        return {
            'status': 'merged-subtitles-imported',
            'project': proj.GetName(),
            'timeline': tl04.GetName(),
            'video_tracks': int(tl04.GetTrackCount('video')),
            'subtitle_tracks': int(tl04.GetTrackCount('subtitle')),
            'subtitle_blocks': total_blocks,
            'all_starts_aligned_to_st1': True,
            'colored_blocks': colored,
            'markers': len(tl04.GetMarkers() or {}),
            'drp_verification': drp_check,
            'human_review_prompt': {
                'checkpoint': 'post-subtitle-merge',
                'must_notify_user': True,
                'project': proj.GetName(),
                'timeline': tl04.GetName(),
                'subtitle_tracks': int(tl04.GetTrackCount('subtitle')),
                'colored_blocks': colored,
                'drp': str(export_drp) if export_drp is not None else None,
                'message': f'【合并后主动提示】已将 ST1–ST{total_st} 合并字幕导入达芬奇 04 轴 {tl04.GetName()}（Apricot {colored["Apricot"]} 块 / Chocolate {colored["Chocolate"]} 块），请先请人工在达芬奇看一眼再决定后续导出/上传。',
            },
        }
    except Exception:
        if created04:
            _delete_failed_timeline(mp, tl04, '04')
        raise


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)
    exp = sub.add_parser('export-resolve', help='Export a DaVinci Resolve-compatible read-only OTIO review copy')
    exp.add_argument('--timeline', type=Path, required=True)
    exp.add_argument('--snapshot', type=Path, required=True)
    exp.add_argument('--output', type=Path, required=True)
    exp.add_argument('--caption', type=Path)
    exp.add_argument('--min-review-gap-seconds', type=float, default=0.0,
                     help='Optional display-only filter hiding no_dub_gap markers shorter than ceil(s * fps) frames in review copy (0 = show all)')
    exp.add_argument('--overwrite', action='store_true', help='Allow overwriting an existing review .otio copy')

    imp = sub.add_parser('import-resolve', help='One-command import of a Headless rough-cut run into running DaVinci Resolve (linked V1/A1, full marker notes, aligned S1)')
    imp.add_argument('--run', type=Path, required=True, help='Path to Headless rough-cut directory containing 02.otio and anchored.sdk.json')
    imp.add_argument('--project', default=None, help='Target DaVinci Resolve project name (loads or creates)')
    imp.add_argument('--timeline-name', default=None, help='Target timeline name inside Resolve')
    imp.add_argument('--bin-name', default=None, help='Optional MediaPool subfolder name (e.g. 问答) to place imported timelines into')
    imp.add_argument('--include-scene-01', action='store_true', default=True, help='Also import 01.otio scene-cut timeline (default: enabled)')
    imp.add_argument('--no-scene-01', action='store_true', help='Skip importing 01.otio scene-cut timeline')
    imp.add_argument('--single-track-01', action='store_true', help='Import 01 as single V1 track instead of default 3-track split (V1 main / V2 audience / V3 interpreter)')
    imp.add_argument('--include-aux', action='store_true', default=True, help='Also import 03.otio and standalone insert/audience MOVs (default: enabled)')
    imp.add_argument('--no-aux', action='store_true', help='Skip importing 03.otio and standalone insert/audience MOVs')
    imp.add_argument('--min-review-gap-seconds', type=float, default=0.5,
                     help='Hide no_dub_gap Cyan markers shorter than this duration in the Resolve review copy (default: 0.5s)')
    imp.add_argument('--shadow-report', type=Path, default=None,
                     help='Optional Stage 3 shadow/gate report JSON to surface Red borderline review markers & report items')
    imp.add_argument('--report-dir', type=Path, default=None,
                     help='Directory for the 1-page Rough-Cut Review Summary Report (.html/.md/.json); defaults to course root or run_dir')
    imp.add_argument('--keep-technical-pink', action='store_true', help='Show technical Pink speech-start markers in Resolve review copy')
    imp.add_argument('--all-purple-gestures', action='store_true', help='Keep all Purple gesture markers instead of physical displays only')
    imp.add_argument('--no-qa-sections', action='store_true', help='Disable Yellow Level-1 Q&A section framing and Blue denoising')
    imp.add_argument('--no-report', action='store_true', help='Skip generating the 1-page Rough-Cut Review Summary Report')
    imp.add_argument('--overwrite-timeline', action='store_true', help='Replace existing timeline with the same name')

    ms = sub.add_parser('import-merged-subtitles', help='Build 04 merged-subtitle timeline (ST1=Chinese master, ST2+=target langs, direct SubtitleItem.SetClipColor, 0 V2, 0 speedup markers)')
    ms.add_argument('--run', type=Path, required=True)
    ms.add_argument('--manifest', type=Path, required=True, help='JSON with st1_chinese_srt and languages=[{code,name,srt_path,merge_path|rate_adjustments}]')
    ms.add_argument('--project', default=None)
    ms.add_argument('--timeline-name', default=None)
    ms.add_argument('--export-drp', type=Path, default=None, help='Optional .drp export path with automatic project.xml color verification')

    vd = sub.add_parser('verify-drp', help='Verify exported .drp subtitle clip colors directly from project.xml Sm2TiItemLockableBlob')
    vd.add_argument('--drp', type=Path, required=True)
    vd.add_argument('--expected-blocks', type=int, required=True)
    vd.add_argument('--expected-apricot', type=int, required=True)
    vd.add_argument('--expected-chocolate', type=int, required=True)

    cg = sub.add_parser('check-resolve-gaps', help='Read-only audit of a Resolve timeline for any cut-to-cut V1/A1 black-frame gaps')
    cg.add_argument('--project', default=None, help='Target Resolve project name (default: current project)')
    cg.add_argument('--timeline', default=None, help='Target timeline name (default: current timeline)')

    a = p.parse_args(argv)
    if a.cmd == 'export-resolve':
        res = export_resolve_compatible(
            a.timeline, a.snapshot, a.output,
            caption_path=a.caption, min_review_gap_seconds=a.min_review_gap_seconds,
            overwrite=a.overwrite,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif a.cmd == 'import-resolve':
        res = import_to_resolve(
            a.run,
            project_name=a.project,
            timeline_name=a.timeline_name,
            bin_name=a.bin_name,
            include_scene_01=(not a.no_scene_01),
            split_scene_01=(not a.single_track_01),
            include_aux=(not a.no_aux),
            min_review_gap_seconds=a.min_review_gap_seconds,
            hide_technical_pink=(not a.keep_technical_pink),
            strict_purple_display_only=(not a.all_purple_gestures),
            build_qa_hierarchy=(False if a.no_qa_sections else None),
            shadow_report=a.shadow_report,
            generate_report=(not a.no_report),
            report_dir=a.report_dir,
            overwrite_timeline=a.overwrite_timeline,
            require_delivery_gate=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif a.cmd == 'import-merged-subtitles':
        res = import_merged_subtitles_to_resolve(
            a.run, a.manifest,
            project_name=a.project,
            timeline_name=a.timeline_name,
            export_drp=a.export_drp,
            require_delivery_gate=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif a.cmd == 'verify-drp':
        res = verify_drp_subtitle_colors(
            a.drp,
            expected_blocks=a.expected_blocks,
            expected_apricot=a.expected_apricot,
            expected_chocolate=a.expected_chocolate,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif a.cmd == 'check-resolve-gaps':
        res = check_resolve_gaps(project_name=a.project, timeline_name=a.timeline)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res['ok']:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
