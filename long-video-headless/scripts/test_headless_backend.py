"""Real generated A/V, OTIO readback, precise source cuts and recovery tests."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import shutil
import subprocess
import unittest

import numpy as np
import opentimelineio as otio

from course_plan import sha
from course_workflow import write
from headless_timeline import make_snapshot, publish_timeline, read_snapshot, read_live
from media_engine import encode, verify, spans_for, local_evidence, _wav_sample_frames
from resolve_revision import fingerprint
from scene_detection import probe


class FileTimelineTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.source=self.root/'原片 with space.mov'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=320x240:rate=25',
            '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','4','-c:v','libx264',
            '-c:a','pcm_s16le','-ac','2',str(self.source)],check=True,timeout=60)
        self.manifest={'project':'fixture','source':probe(self.source),'resolution':[320,240],
                       'timelines':{'01':'source','02':'rough','03':'aux'}}
        self.caption=self.root/'caption.srt';self.caption.write_text('1\n00:00:00,000 --> 00:00:02,000\n测试\n',encoding='utf-8')

    def test_precise_cut_and_reopened_media(self):
        path=self.root/'02.otio';receipt=self.root/'02.json';spans=[[0,25,0,1],[75,100,25,1]]
        snap=make_snapshot(self.manifest,path,spans,self.caption,stage='02')
        actual=publish_timeline(path,receipt,snap,self.caption)
        self.assertEqual(actual['fingerprint'],fingerprint(snap))
        self.assertEqual(spans_for(actual,0,50),[[0,25],[75,100]])
        self.assertEqual(read_live(actual['project_id'],actual['timeline_id']),actual)
        video=self.root/'review.mp4';encode(str(self.source),[[0,25],[75,100]],25,video,caption=self.caption,preview=True)
        self.assertEqual(verify(str(self.source),video,[[0,25],[75,100]],25,caption=self.caption)['frames'],50)
        # A repeat reads the existing timeline, with no duplicate files or clips.
        digest=sha(path);publish_timeline(path,receipt,snap,self.caption);self.assertEqual(sha(path),digest)

    def test_external_change_is_preserved(self):
        path=self.root/'02.otio';receipt=self.root/'02.json';first=make_snapshot(self.manifest,path,[[0,50,0,1]],self.caption,stage='02')
        publish_timeline(path,receipt,first,self.caption)
        t=otio.adapters.read_from_file(str(path));t.name='user change';otio.adapters.write_to_file(t,str(path));changed=sha(path)
        with self.assertRaisesRegex(ValueError,'outside the runner'):
            publish_timeline(path,receipt,first,self.caption)
        self.assertEqual(sha(path),changed)

    def test_03_packed_stereo_and_actual_marker(self):
        path=self.root/'03.otio';receipt=self.root/'03.json'
        marker={'color':'Blue','name':'观众001','note':'fixture','duration':20,'customData':'asset'}
        snap=make_snapshot(self.manifest,path,[[10,30,0,2],[50,75,20,1]],None,stage='03',markers={0:marker})
        actual=publish_timeline(path,receipt,snap,None)
        self.assertEqual(actual['end'],45);self.assertEqual(actual['markers']['0'],marker)
        self.assertEqual([r['track'] for r in actual['tracks']['video']],[2,1])
        self.assertEqual([(r['start'],r['end']) for r in actual['tracks']['audio']],[(0,20),(20,45)])
        self.assertEqual(actual['tracks']['subtitle'],[])

    def test_relink_copied_media_and_caption(self):
        from relink_timeline import relink
        path=self.root/'02.otio';receipt=self.root/'02.json'
        snap=make_snapshot(self.manifest,path,[[0,50,0,1]],self.caption,stage='02')
        publish_timeline(path,receipt,snap,self.caption)
        copied=self.root/'new disk';copied.mkdir();media=copied/'source.mov';caption=copied/'subtitle.srt'
        shutil.copyfile(self.source,media);shutil.copyfile(self.caption,caption)
        output=copied/'02.otio';result=relink(path,receipt,media,sha(self.source),output,caption,sha(self.caption))
        after=read_snapshot(output);self.assertEqual(result['status'],'relinked');self.assertEqual(after['end'],50)
        self.assertEqual(after['tracks']['video'][0]['path'],str(media.resolve()));self.assertEqual(after['tracks']['subtitle'],snap['tracks']['subtitle'])

    def test_local_evidence_fast_seek_single_and_multi_span(self):
        course=self.root/'course.json';write(course,self.manifest)
        run=self.root/'run';run.mkdir()
        # Cross-cut timeline: frames [0,25) and [75,100) from a 100-frame (4s @ 25fps) video
        path=self.root/'02.otio';receipt=self.root/'02.json'
        snap=make_snapshot(self.manifest,path,[[0,25,0,1],[75,100,25,1]],self.caption,stage='02')
        actual=publish_timeline(path,receipt,snap,self.caption)
        # Single span near start, single span near end, and multi-span across cut
        for a,b,expected_spans in [(0,20,[(0,20)]),(30,50,[(80,100)]),(10,40,[(10,25),(75,90)])]:
            ev=local_evidence(course,run,actual,a,b)
            self.assertEqual([tuple(x) for x in ev['source_ranges']],expected_spans)
            checked=verify(str(self.source),Path(ev['video']['path']),expected_spans,25)
            self.assertEqual(checked['frames'],b-a)
            expected_samples=sum((hi-lo)*48000//25 for lo,hi in expected_spans)
            self.assertEqual(_wav_sample_frames(Path(ev['audio']['path'])),expected_samples)

    def test_local_evidence_matches_full_decode_and_supports_fallback(self):
        course=self.root/'course.json';write(course,self.manifest)
        path=self.root/'02.otio';receipt=self.root/'02.json'
        snap=make_snapshot(self.manifest,path,[[0,25,0,1],[75,100,25,1]],self.caption,stage='02')
        actual=publish_timeline(path,receipt,snap,self.caption)
        run_fast=self.root/'run_fast';run_fast.mkdir()
        run_slow=self.root/'run_slow';run_slow.mkdir()
        ev_fast=local_evidence(course,run_fast,actual,10,40)
        with patch('media_engine._fast_extract_evidence',return_value=False):
            ev_slow=local_evidence(course,run_slow,actual,10,40)
        self.assertEqual(ev_fast['video']['sha256'],ev_slow['video']['sha256'])
        raw_fast=subprocess.run(['ffmpeg','-v','error','-i',ev_fast['audio']['path'],'-f','f32le','pipe:1'],capture_output=True,check=True).stdout
        raw_slow=subprocess.run(['ffmpeg','-v','error','-i',ev_slow['audio']['path'],'-f','f32le','pipe:1'],capture_output=True,check=True).stdout
        a_fast=np.frombuffer(raw_fast,dtype='<f4');a_slow=np.frombuffer(raw_slow,dtype='<f4')
        self.assertEqual(a_fast.size,a_slow.size)
        self.assertLess(float(np.abs(a_fast-a_slow).max()),1e-5)

    def test_local_evidence_nonzero_start_time(self):
        offset_src=self.root/'offset.mov'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=320x240:rate=25',
            '-f','lavfi','-i','sine=frequency=440:sample_rate=48000','-t','4','-output_ts_offset','0.4',
            '-c:v','libx264','-c:a','pcm_s16le','-ac','2',str(offset_src)],check=True,timeout=60)
        manifest={'project':'offset','source':probe(offset_src),'resolution':[320,240],
                  'timelines':{'01':'source','02':'rough','03':'aux'}}
        course=self.root/'offset.course.json';write(course,manifest)
        run=self.root/'run_offset';run.mkdir()
        path=self.root/'01.otio';receipt=self.root/'01.json'
        snap=make_snapshot(manifest,path,[[0,100,0,1]],None,stage='01')
        actual=publish_timeline(path,receipt,snap,None)
        ev=local_evidence(course,run,actual,25,75)
        self.assertEqual(_wav_sample_frames(Path(ev['audio']['path'])),2*48000)
        info=probe(Path(ev['video']['path']))
        self.assertEqual(info['frames'],50)

    def test_asr_evidence_ffmpeg_decode(self):
        from asr_evidence import decode_audio_16k
        samples=decode_audio_16k(self.source)
        self.assertEqual(str(samples.dtype),'float32')
        self.assertEqual(samples.ndim,1)
        self.assertGreater(samples.size,60000)

    def test_hardware_preview_and_parallel_prepare_pictures(self):
        import sys as _sys
        from speech_evidence import prepare_pictures
        # Multi-batch parallel prepare_pictures produces valid JPEGs and hits cache cleanly on rerun
        run=self.root/'pic_run';run.mkdir()
        frames=[0,1,2,25,26,50,51,75,76,99]
        pics1,stats1=prepare_pictures(self.manifest['source'],run,frames,materialize=True)
        self.assertEqual(len(pics1),len(frames))
        self.assertEqual(stats1['extracted'],len(frames))
        pics2,stats2=prepare_pictures(self.manifest['source'],run,frames,materialize=True)
        self.assertEqual(stats2['cache_hits'],len(frames))
        self.assertEqual({k:v['sha256'] for k,v in pics1.items()},{k:v['sha256'] for k,v in pics2.items()})
        # On macOS, verify both single-pass and parallel VideoToolbox previews pass exact frame/luma/audio verify()!
        if _sys.platform=='darwin':
            from media_engine import _encode_preview_parallel
            hw_vid=self.root/'review-hw.mp4'
            encode(str(self.source),[[0,25],[75,100]],25,hw_vid,caption=self.caption,preview=True,hardware_preview=True)
            checked=verify(str(self.source),hw_vid,[[0,25],[75,100]],25,caption=self.caption)
            self.assertEqual(checked['frames'],50)
            par_vid=self.root/'review-par.mp4'
            _encode_preview_parallel(str(self.source),[[0,25],[75,100]],25,par_vid,caption=self.caption,max_part_seconds=1,workers=2)
            checked_par=verify(str(self.source),par_vid,[[0,25],[75,100]],25,caption=self.caption)
            self.assertEqual(checked_par['frames'],50)

    def test_resolve_compatible_otio_export_with_nonzero_timecode_and_cjk_path(self):
        from headless_timeline import export_resolve_compatible
        from relink_timeline import relink

        # Create synthetic MOV with non-zero camera SMPTE start timecode 01:00:00:00 (90000 frames @ 25fps) + Chinese/space path!
        tc_source = self.root / '测试 课程 01.mov'
        subprocess.run(
            ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=25',
             '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
             '-t', '4', '-timecode', '01:00:00:00',
             '-c:v', 'libx264', '-c:a', 'pcm_s16le', '-ac', '2', str(tc_source)],
            check=True, timeout=60,
        )
        tc_manifest = {
            'project': 'tc-fixture', 'source': probe(tc_source), 'resolution': [320, 240],
            'timelines': {'01': 'source', '02': 'rough', '03': 'aux'},
        }
        internal_otio = self.root / '02.otio'
        internal_snap = self.root / 'anchored.sdk.json'
        marker = {'color': 'Blue', 'name': '问答主讲恢复开口', 'note': '实听核对主讲切入点', 'duration': 1, 'customData': 'anchor:1'}
        snap = make_snapshot(tc_manifest, internal_otio, [[10, 40, 0, 1], [60, 90, 30, 1]], self.caption, stage='02', markers={30: marker})
        publish_timeline(internal_otio, internal_snap, snap, self.caption)
        internal_sha_before = sha(internal_otio)
        internal_fp_before = read_snapshot(internal_otio)['fingerprint']

        review_otio = self.root / 'review' / '02.resolve.otio'
        exported = export_resolve_compatible(internal_otio, internal_snap, review_otio, caption_path=self.caption)

        # Internal 02.otio & its headless fingerprint MUST be 100% untouched!
        self.assertEqual(sha(internal_otio), internal_sha_before)
        self.assertEqual(read_snapshot(internal_otio)['fingerprint'], internal_fp_before)
        self.assertFalse(exported['live_otio_import_verified'])
        self.assertTrue(exported['preserves_headless_receipts'])
        self.assertTrue(Path(exported['guide_path']).is_file())

        # Reopen exported Resolve-compatible OTIO and verify Resolve-native UTF-8 path, clip/ref names, available_range, TC shift & Marker.comment!
        t = otio.adapters.read_from_file(str(review_otio))
        clips = list(t.find_clips())
        self.assertEqual(len(clips), 4)  # 2 video + 2 audio
        expected_path = str(tc_source.resolve())
        expected_name = tc_source.name
        for clip in clips:
            self.assertEqual(clip.media_reference.target_url, expected_path)
            self.assertEqual(clip.media_reference.name, expected_name)
            self.assertEqual(clip.name, expected_name)
            avail = clip.media_reference.available_range
            self.assertIsNotNone(avail)
            self.assertEqual(round(avail.start_time.value), 90000)  # 01:00:00:00 @ 25fps
            self.assertEqual(round(avail.duration.value), 100)
        self.assertTrue(exported['sources'][0]['uri'].startswith('file:///'))
        self.assertIn('%20', exported['sources'][0]['uri'])  # sidecar guide keeps RFC 3986 URI
        v_clips = list(t.tracks[0].find_clips())
        self.assertEqual(round(v_clips[0].source_range.start_time.value), 90010)
        self.assertEqual(round(v_clips[1].source_range.start_time.value), 90060)
        self.assertEqual(t.tracks.markers[0].comment, '实听核对主讲切入点')

        # Also test relink_timeline(..., resolve_compatible=True)
        rel_dir = self.root / 'relocated'
        rel_dir.mkdir()
        rel_media = rel_dir / 'copied.mov'
        rel_cap = rel_dir / 'copied.srt'
        shutil.copyfile(tc_source, rel_media)
        shutil.copyfile(self.caption, rel_cap)
        rel_out = rel_dir / '02.otio'
        rel_res = relink(internal_otio, internal_snap, rel_media, sha(tc_source), rel_out, rel_cap, sha(self.caption), resolve_compatible=True)
        self.assertEqual(rel_res['status'], 'relinked')
        self.assertTrue((rel_dir / '02.resolve.otio').is_file())
        self.assertTrue((rel_dir / '02.resolve.resolve-import-guide.json').is_file())

    def test_import_to_resolve_one_command_receipt_and_offline_guard(self):
        from headless_timeline import import_to_resolve
        run_dir = self.root / 'run_imp'
        run_dir.mkdir()
        otio_p = run_dir / '02.otio'
        snap_p = run_dir / 'anchored.sdk.json'
        cap_p = run_dir / 'edited.srt'
        shutil.copyfile(self.caption, cap_p)
        marker = {
            'color': 'Blue', 'name': '说话人切换', 'note': '实听核对',
            'duration': 1, 'customData': 'long-video-resolve:anchor:spk-5',
        }
        snap = make_snapshot(self.manifest, otio_p, [[10, 40, 0, 1], [60, 90, 30, 1]], cap_p, stage='02', markers={5: marker})
        publish_timeline(otio_p, snap_p, snap, cap_p)
        otio_sha_before = sha(otio_p)

        class FakeMPI:
            def __init__(self, fp):
                self._fp = fp
            def GetClipProperty(self, k):
                return self._fp if k == 'File Path' else ''

        class FakeItem:
            def __init__(self, name, fp, start=0, end=60):
                self._name = name
                self._mpi = FakeMPI(fp) if fp else None
                self._start = start
                self._end = end
            def GetName(self):
                return self._name
            def GetMediaPoolItem(self):
                return self._mpi
            def GetStart(self):
                return self._start
            def GetEnd(self):
                return self._end

        class FakeTL:
            def __init__(self, name, frames, fp, start_frame=0):
                self._name = name
                self._start_frame = start_frame
                self._frames = frames
                self._fp = fp
                self._sub_tracks = 0
                self._sub_items = []
            def GetName(self):
                return self._name
            def GetStartFrame(self):
                return self._start_frame
            def GetEndFrame(self):
                sub_max = max((it.GetEnd() for it in self._sub_items), default=self._start_frame + self._frames)
                return max(self._start_frame + self._frames, sub_max)
            def GetItemListInTrack(self, kind, idx):
                return [FakeItem('v1', self._fp, self._start_frame, self._start_frame + self._frames)] if kind in ('video', 'audio') else list(self._sub_items)
            def GetSetting(self, key):
                return '25' if key == 'timelineFrameRate' else ''
            def GetTrackCount(self, kind):
                return self._sub_tracks if kind == 'subtitle' else 1
            def AddTrack(self, kind):
                if kind == 'subtitle':
                    self._sub_tracks += 1
                    return True
                return False
            def GetMarkers(self):
                return {5: {'name': '说话人切换'}}

        class FakeMP:
            def __init__(self, proj, fp):
                self._proj = proj
                self._fp = fp
                self.imported_otio_opts = None
                self.appended_items = []
            def DeleteTimelines(self, tls):
                self._proj._tls = [t for t in self._proj._tls if t not in tls]
                return True
            def ImportTimelineFromFile(self, path, opts):
                self.imported_otio_opts = (path, dict(opts))
                tl = FakeTL(opts['timelineName'], 60, self._fp)
                self._proj._tls.append(tl)
                return tl
            def ImportMedia(self, paths):
                return [FakeMPI(p) for p in paths]
            def AppendToTimeline(self, items):
                self.appended_items.append(list(items))
                cur = self._proj._cur_tl
                if cur and items and items[0].get('trackIndex') == 1:
                    rf = items[0].get('recordFrame', cur.GetEndFrame())
                    cur._sub_items.append(FakeItem('sub1', str(cap_p), rf + 0, rf + 50))
                    return True
                return False

        class FakeProj:
            def __init__(self, name, fp):
                self._name = name
                self._tls = []
                self._cur_tl = None
                self._mp = FakeMP(self, fp)
                self.settings = {}
            def GetName(self):
                return self._name
            def SetSetting(self, k, v):
                self.settings[k] = v
                return True
            def GetMediaPool(self):
                return self._mp
            def GetTimelineCount(self):
                return len(self._tls)
            def GetTimelineByIndex(self, idx):
                return self._tls[idx - 1]
            def SetCurrentTimeline(self, tl):
                self._cur_tl = tl
                return True

        class FakePM:
            def __init__(self, fp):
                self._fp = fp
                self._proj = None
                self.saved = False
            def LoadProject(self, name):
                return None
            def CreateProject(self, name):
                self._proj = FakeProj(name, self._fp)
                return self._proj
            def SaveProject(self):
                self.saved = True
                return True

        class FakeResolve:
            def __init__(self, fp):
                self._pm = FakePM(fp)
            def GetProjectManager(self):
                return self._pm

        # 1) Online import succeeds with 0 frame diff, S1 subtitles, and untouched internal 02.otio
        r_ok = FakeResolve(str(self.source.resolve()))
        out = import_to_resolve(run_dir, project_name='TestProj', timeline_name='02_test', resolve_app=r_ok)
        self.assertEqual(out['status'], 'imported-to-resolve')
        self.assertEqual(out['frame_diff'], 0)
        self.assertTrue(out['media_online'])
        self.assertEqual(out['subtitle_items'], 1)
        self.assertEqual(out['subtitle_items_verified'], 1)
        self.assertEqual(out['subtitle_max_frame_diff'], 0)
        self.assertTrue(out['subtitle_offset_verified'])
        self.assertEqual(out['markers_count'], 1)
        self.assertTrue(r_ok._pm.saved)
        self.assertTrue(r_ok._pm._proj._mp.imported_otio_opts[1]['importSourceClips'])
        self.assertEqual(r_ok._pm._proj._mp.appended_items[0][0]['recordFrame'], 0)
        self.assertEqual(sha(otio_p), otio_sha_before)

        # 2) Offline clip (Media Offline) MUST fail closed!
        r_off = FakeResolve('')
        with self.assertRaises(ValueError):
            import_to_resolve(run_dir, project_name='TestProj', timeline_name='02_off', resolve_app=r_off)

    def test_import_to_resolve_subtitle_alignment_and_guards(self):
        from headless_timeline import import_to_resolve
        run_dir = self.root / 'run_srt_guards'
        run_dir.mkdir()
        otio_p = run_dir / '02.otio'
        snap_p = run_dir / 'anchored.sdk.json'
        cap_p = run_dir / 'edited.srt'
        # 3 cues on a 60-frame (2.4s @ 25fps) timeline: [5,15), [20,35), [40,55)
        cap_p.write_text(
            '1\n00:00:00,200 --> 00:00:00,600\n第一句\n\n'
            '2\n00:00:00,800 --> 00:00:01,400\n第二句\n\n'
            '3\n00:00:01,600 --> 00:00:02,200\n第三句\n',
            encoding='utf-8',
        )
        snap = make_snapshot(self.manifest, otio_p, [[10, 40, 0, 1], [60, 90, 30, 1]], cap_p, stage='02')
        publish_timeline(otio_p, snap_p, snap, cap_p)
        expected_spans = [(5, 15), (20, 35), (40, 55)]

        def make_fake_resolve(
            *,
            start_frame=0,
            append_at_end=False,
            allow_move=True,
            corrupt_spans=None,
            extra_post_end=0,
        ):
            src_fp = str(self.source.resolve())

            class FakeMPI:
                def __init__(self, fp):
                    self._fp = fp
                def GetClipProperty(self, k):
                    return self._fp if k == 'File Path' else ''

            class FakeItem:
                def __init__(self, name, fp, s, e):
                    self._name = name
                    self._mpi = FakeMPI(fp)
                    self._s = s
                    self._e = e
                def GetName(self):
                    return self._name
                def GetMediaPoolItem(self):
                    return self._mpi
                def GetStart(self):
                    return self._s
                def GetEnd(self):
                    return self._e

            class FakeTL:
                def __init__(self, name):
                    self._name = name
                    self._sub_tracks = 0
                    self._sub_items = []
                    self.move_calls = []
                def GetName(self):
                    return self._name
                def GetStartFrame(self):
                    return start_frame
                def GetEndFrame(self):
                    base_end = start_frame + 60
                    sub_max = max((it.GetEnd() for it in self._sub_items), default=base_end)
                    extra = extra_post_end if self._sub_items else 0
                    return max(base_end, sub_max) + extra
                def GetItemListInTrack(self, kind, idx):
                    if kind in ('video', 'audio'):
                        return [FakeItem('v1', src_fp, start_frame, start_frame + 60)]
                    return list(self._sub_items)
                def GetSetting(self, key):
                    return '25' if key == 'timelineFrameRate' else ''
                def GetTrackCount(self, kind):
                    return self._sub_tracks if kind == 'subtitle' else 1
                def AddTrack(self, kind):
                    if kind == 'subtitle':
                        self._sub_tracks += 1
                        return True
                    return False
                def GetMarkers(self):
                    return {}
                def MoveItems(self, items, target, ripple):
                    self.move_calls.append((len(items), dict(target), ripple))
                    if not allow_move:
                        return False
                    if not items:
                        return True
                    delta = int(target['startFrame']) - items[0].GetStart()
                    for it in items:
                        it._s += delta
                        it._e += delta
                    return True

            class FakeMP:
                def __init__(self, proj):
                    self._proj = proj
                    self.append_calls = []
                def DeleteTimelines(self, tls):
                    self._proj._tls = [t for t in self._proj._tls if t not in tls]
                    return True
                def ImportTimelineFromFile(self, path, opts):
                    tl = FakeTL(opts['timelineName'])
                    self._proj._tls.append(tl)
                    return tl
                def ImportMedia(self, paths):
                    return [FakeMPI(p) for p in paths]
                def AppendToTimeline(self, items):
                    self.append_calls.append(list(items))
                    cur = self._proj._cur_tl
                    spans = list(corrupt_spans) if corrupt_spans is not None else list(expected_spans)
                    origin = (start_frame + 60) if append_at_end else int(items[0].get('recordFrame', start_frame + 60))
                    for i, (a, b) in enumerate(spans):
                        cur._sub_items.append(FakeItem(f'c{i+1}', str(cap_p), origin + a, origin + b))
                    return True

            class FakeProj:
                def __init__(self, name):
                    self._name = name
                    self._tls = []
                    self._cur_tl = None
                    self._mp = FakeMP(self)
                def GetName(self):
                    return self._name
                def SetSetting(self, k, v):
                    return True
                def GetMediaPool(self):
                    return self._mp
                def GetTimelineCount(self):
                    return len(self._tls)
                def GetTimelineByIndex(self, idx):
                    return self._tls[idx - 1]
                def SetCurrentTimeline(self, tl):
                    self._cur_tl = tl
                    return True

            class FakePM:
                def __init__(self):
                    self._proj = None
                    self.saved = False
                def LoadProject(self, name):
                    return None
                def CreateProject(self, name):
                    self._proj = FakeProj(name)
                    return self._proj
                def SaveProject(self):
                    self.saved = True
                    return True

            class FakeResolve:
                def __init__(self):
                    self._pm = FakePM()
                def GetProjectManager(self):
                    return self._pm

            return FakeResolve()

        # (a) recordFrame passed == tl.GetStartFrame() (0)
        r_a = make_fake_resolve(start_frame=0)
        res_a = import_to_resolve(run_dir, project_name='P', timeline_name='tl_a', resolve_app=r_a)
        self.assertEqual(r_a._pm._proj._mp.append_calls[0][0]['recordFrame'], 0)
        self.assertEqual(res_a['subtitle_items_verified'], 3)
        self.assertEqual(res_a['subtitle_max_frame_diff'], 0)
        self.assertTrue(res_a['subtitle_offset_verified'])

        # (b) Non-zero timeline start frame (86400) + Resolve ignores recordFrame and appends at end -> MoveItems fixes it
        r_b = make_fake_resolve(start_frame=86400, append_at_end=True, allow_move=True)
        res_b = import_to_resolve(run_dir, project_name='P', timeline_name='tl_b', resolve_app=r_b)
        self.assertEqual(r_b._pm._proj._mp.append_calls[0][0]['recordFrame'], 86400)
        self.assertEqual(r_b._pm._proj._cur_tl.move_calls[0][1]['startFrame'], 86400 + 5)
        self.assertEqual(res_b['subtitle_items_verified'], 3)
        self.assertEqual(res_b['subtitle_max_frame_diff'], 0)
        self.assertTrue(res_b['subtitle_offset_verified'])

        # (c) First & last exact, middle cue start shifted by +1 -> fails
        r_c = make_fake_resolve(corrupt_spans=[(5, 15), (21, 35), (40, 55)])
        with self.assertRaisesRegex(ValueError, '第 2 条'):
            import_to_resolve(run_dir, project_name='P', timeline_name='tl_c', resolve_app=r_c)
        self.assertFalse(r_c._pm.saved)

        # (d) Cue end frame wrong -> fails
        r_d = make_fake_resolve(corrupt_spans=[(5, 15), (20, 36), (40, 55)])
        with self.assertRaisesRegex(ValueError, '第 2 条'):
            import_to_resolve(run_dir, project_name='P', timeline_name='tl_d', resolve_app=r_d)
        self.assertFalse(r_d._pm.saved)

        # (e) Cue count mismatch -> fails
        r_e = make_fake_resolve(corrupt_spans=[(5, 15), (20, 35)])
        with self.assertRaisesRegex(ValueError, '条数不符'):
            import_to_resolve(run_dir, project_name='P', timeline_name='tl_e', resolve_app=r_e)
        self.assertFalse(r_e._pm.saved)

        # (f) Whole subtitle track appended after video end & MoveItems fails (original bug) -> fails
        r_f = make_fake_resolve(append_at_end=True, allow_move=False)
        with self.assertRaisesRegex(ValueError, '重定位'):
            import_to_resolve(run_dir, project_name='P', timeline_name='tl_f', resolve_app=r_f)
        self.assertFalse(r_f._pm.saved)

        # (g) Timeline total frames lengthens after subtitle import -> fails
        r_g = make_fake_resolve(extra_post_end=10)
        with self.assertRaisesRegex(ValueError, '导入字幕后时间线总帧数不符'):
            import_to_resolve(run_dir, project_name='P', timeline_name='tl_g', resolve_app=r_g)
        self.assertFalse(r_g._pm.saved)

        # (h) No subtitle file (edited.srt absent) -> succeeds without touching subtitle track
        run_nocap = self.root / 'run_nocap'
        run_nocap.mkdir()
        otio_nc = run_nocap / '02.otio'
        snap_nc = run_nocap / 'anchored.sdk.json'
        snap_no = make_snapshot(self.manifest, otio_nc, [[10, 40, 0, 1], [60, 90, 30, 1]], None, stage='02')
        publish_timeline(otio_nc, snap_nc, snap_no, None)
        r_h = make_fake_resolve()
        res_h = import_to_resolve(run_nocap, project_name='P', timeline_name='tl_h', resolve_app=r_h)
        self.assertEqual(res_h['subtitle_items'], 0)
        self.assertEqual(res_h['subtitle_items_verified'], 0)
        self.assertEqual(res_h['subtitle_max_frame_diff'], 0)
        self.assertFalse(res_h['subtitle_offset_verified'])
        self.assertEqual(r_h._pm._proj._mp.append_calls, [])
        self.assertTrue(r_h._pm.saved)


if __name__=='__main__':unittest.main()
