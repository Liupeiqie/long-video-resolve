"""Real NTSC CFR intake, source PTS, both base groups, assets and OTIO/SDK gates."""
from fractions import Fraction
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import opentimelineio as otio

import aux_media
import course_plan as cp
from course_workflow import write
import delivery_plan as dp
from ffmpeg_env import ffmpeg_bin, ffprobe_bin
from frame_rates import (STANDARD_NTSC_RATES, supported_cfr_rate, resolve_rate,
                         resolve_timeline_rate_setting)
import headless_shared_base as hsb
import headless_timeline as ht
import intake_probe
import media_engine as me
import scene_detection as scene
import shared_base
import shared_padding as sp
from subtitles import parse


class NtscCfrTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        cls.root = Path(cls.temp.name)
        cls.sources = {}
        for raw in ('60000/1001', '30000/1001'):
            rate = Fraction(raw)
            path = cls.root / f'source-{rate.numerator}.mov'
            # Exact frame extent, ten-bit source and non-identical stereo channels.
            subprocess.run([ffmpeg_bin(), '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                f'testsrc2=size=160x120:rate={raw}', '-f', 'lavfi', '-i',
                'aevalsrc=0.08*sin(2*PI*233*t)|0.06*sin(2*PI*317*t):s=48000',
                '-frames:v', '180', '-t', f'{float(180/rate):.12f}',
                '-c:v', 'libx264', '-pix_fmt', 'yuv420p10le', '-threads:v', '2',
                '-video_track_timescale', str(rate.numerator), '-c:a', 'pcm_s16le', str(path)],
                check=True, capture_output=True, timeout=60)
            cls.sources[raw] = path

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_authoritative_policy_and_resolve_labels(self):
        for raw, label in (('24000/1001', '23.976'), ('30000/1001', '29.97'),
                           ('48000/1001', '47.952'), ('60000/1001', '59.94'),
                           ('24', '24'), ('25', '25'), ('30', '30'), ('50', '50'), ('60', '60')):
            self.assertTrue(supported_cfr_rate(raw))
            self.assertEqual(resolve_timeline_rate_setting(raw), label)
            self.assertEqual(ht._resolve_fps(label + ' NDF'), Fraction(raw))
        for raw in ('0', '-25', '1000/37', '29.5', '30000/1003'):
            self.assertFalse(supported_cfr_rate(raw))
            with self.assertRaises(ValueError):
                resolve_timeline_rate_setting(raw)

    def assert_grid(self, path, frames, rate):
        data = json.loads(subprocess.check_output([ffprobe_bin(), '-v', 'error', '-select_streams', 'v:0',
            '-show_streams', '-show_frames', '-show_entries',
            'stream=time_base,avg_frame_rate,nb_frames:frame=best_effort_timestamp', '-of', 'json', str(path)], timeout=60))
        video, = data['streams']
        self.assertEqual(Fraction(video['avg_frame_rate']), rate)
        self.assertEqual(Fraction(video['time_base']), Fraction(1, rate.numerator))
        self.assertEqual(int(video['nb_frames']), frames)
        grid = {'pts_start': 0, 'pts_stride': 1001}
        scene.check_pts(grid, 0, frames, [(i, row['best_effort_timestamp']) for i, row in enumerate(data['frames'])])

    def test_real_probe_initialize_and_intake(self):
        for raw, video in self.sources.items():
            with self.subTest(rate=raw):
                src = scene.probe(video)
                self.assertEqual((src['rate'], src['frames'], src['pts_stride']), (raw, 180, 1001))
                rate = Fraction(raw)
                self.assert_grid(video, 180, rate)
                # Nonzero, off-five-grid source seek must preserve the original PTS.
                decoded = scene.ffmpeg(src, 7, 83, 'showinfo', 2, ['-f', 'null', '-'])
                scene.check_pts(src, 7, 83, scene.SHOW.findall(decoded.stderr))
                srt = self.root / f'{rate.numerator}.srt'
                srt.write_text('1\n00:00:00,100 --> 00:00:01,000\n标准课程\n', encoding='utf-8')
                args = SimpleNamespace(root=self.root / f'intake-{rate.numerator}', video=video, srt=srt,
                    date='2026-12-11', date_reference='synthetic regression', place='测试', institution='测试',
                    title='NTSC', language='中文', content='课程', part=None,
                    video_category='course', video_subprofile='course.standard', interpretation='absent')
                course = cp.initialize(args, report=False)
                self.assertEqual(cp.load(course)['source']['rate'], raw)
                result = intake_probe.probe_intake(video, srt, self.root / f'probe-{rate.numerator}',
                                                   asr_model='none', sample_seconds=.5)
                # Probe returns its report plus intake template paths.
                report = result if isinstance(result, dict) and 'video' in result else cp.load(
                    self.root / f'probe-{rate.numerator}' / 'probe-report.json')
                self.assertTrue(report['video']['supported_cfr_ok'])
                self.assertFalse(report['video']['integer_cfr_ok'])

    def test_real_nonstandard_and_vfr_rejected(self):
        for name, options in (
            ('nonstandard', ['-r', '30000/1003', '-fps_mode', 'cfr']),
            ('vfr', ['-vf', "select='not(eq(mod(n,7),0))'", '-fps_mode', 'vfr']),
        ):
            dest = self.root / f'{name}.mov'
            subprocess.run([ffmpeg_bin(), '-v', 'error', '-i', str(self.sources['60000/1001']),
                '-an', *options, '-c:v', 'libx264', '-threads:v', '2', '-video_track_timescale', '60000', str(dest)],
                check=True, capture_output=True, timeout=60)
            with self.subTest(kind=name), self.assertRaises(ValueError):
                scene.probe(dest)
        # Metadata-only VFR traps are fail closed as well, independent of whitelist.
        for avg, nominal, tb in [('60000/1001', '60', '1/60000'), ('25', '25', '1/1001')]:
            stream = {'avg_frame_rate': avg, 'r_frame_rate': nominal, 'time_base': tb,
                      'start_pts': 0, 'nb_frames': '100'}
            with patch.object(scene, 'run', return_value=SimpleNamespace(stdout=json.dumps({'streams': [stream]}))), \
                    self.assertRaises(ValueError):
                scene.probe(self.sources['60000/1001'])

    def test_real_original_assets_evidence_and_padded_export(self):
        for raw, video in self.sources.items():
            with self.subTest(rate=raw):
                rate = Fraction(raw)
                root = self.root / f'export-{rate.numerator}'; root.mkdir()
                source = scene.probe(video)
                original_sha = cp.sha(video)
                spans = [[7, 38], [73, 120]]
                original = root / 'original.mov'
                me.encode(video, spans, rate, original, encoder='libx265')
                self.assertEqual(me.verify(video, original, spans, rate)['frames'], 78)
                self.assert_grid(original, 78, rate)
                for name, export in [('one', lambda out, ref: aux_media.export_one(source, rate,
                        {'source_frames': [7, 38]}, out, ref, {})),
                        ('multi', lambda out, ref: aux_media.export_spans_exact(source, rate, spans, out, ref, {}))]:
                    out = root / f'asset-{name}.mov'
                    media = export(out, out.with_suffix('.json'))
                    self.assert_grid(out, media['verification']['frames'], rate)
                manifest = {'root': str(root), 'project': 'synthetic', 'course': '测试', 'content': '课程', 'source': source,
                            'resolution': [160, 120], 'timelines': {'01': '01', '02': '02', '03': '03'}}
                course = root / 'course.json'; write(course, manifest)
                actual = ht.publish_timeline(root / '02.otio', root / '02.sdk.json', ht.make_snapshot(
                    manifest, root / '02.otio', [[7, 38, 0, 1], [73, 120, 31, 1]], None, stage='02'), None)
                evidence = me.local_evidence(course, root, actual, 3, 67)
                self.assert_grid(evidence['video']['path'], 64, rate)
                expected_spans = me.spans_for(actual, 3, 67)
                self.assertEqual(me._wav_sample_frames(evidence['audio']['path']),
                    sum(me.samples(b, rate, 48000)-me.samples(a, rate, 48000) for a, b in expected_spans))
                binding = {'project_id': actual['project_id'], 'timeline_id': actual['timeline_id'],
                           'fingerprint': actual['fingerprint']}
                padding = sp.build_plan(binding, raw, 78,
                    [{'binding': binding, 'language_code': 'id', 'interval_frames': [0, 31],
                      'safe_point_id': 'end', 'groups': [{'source_cue_ids': ['1'], 'target_lines': ['a'*38]}]}],
                    safe_points=[{'id': 'end', 'frame': 31, 'kind': 'lecture_sentence_end', 'role': 'lecturer',
                                  'confirmed': True, 'binding': binding, 'source_cue_ids': ['1'], 'evidence_ref': 'synthetic'}],
                    cue_ranges={'1': [0, 31]})
                self.assertTrue(padding['entries'])
                max_black = max(e['frames'] for e in padding['entries'])
                black = hsb.ensure_black_master(root / 'black', max_black, rate, [160, 120])
                master = Path(black['asset']['path'])
                self.assert_grid(master, max_black, rate)
                self.assertEqual(hsb.ensure_black_master(root / 'black', max_black, rate, [160, 120]), black)
                out = root / 'padded.mov'
                result = hsb.export_segment(manifest, actual, padding, 0, padding['frames'], out,
                    binding=binding, encoder='libx265', black_master_mkv=master)
                self.assert_grid(out, padding['frames'], rate)
                self.assertEqual(result['stage_a_verification']['status'], 'stage-a-exact-passed')
                self.assertEqual(result['stage_a_verification']['samples'], round(padding['frames']*48000/rate))
                self.assertEqual(result['stage_b_verification']['status'], 'stage-b-lossy-passed')
                self.assertTrue(result['stage_a_verification']['black_master_reused'])
                # The separate Resolve-native black dependency also accepts fractional expected samples.
                native = shared_base.black_dependency(root / 'native', 31, raw, [160, 120])
                self.assert_grid(native, 31, rate)
                # Exercise the authorized public export entry for both RC19 groups.
                padding_path = root / 'padding-plan.json'; write(padding_path, padding)
                preview = root / 'synthetic-review.mp4'; preview.write_bytes(b'synthetic approval fixture')
                write(root / 'review-ready.json', {'binding': binding, 'preview': str(preview),
                    'media': {'sha256': cp.sha(preview)}})
                write(root / 'human-acceptance.json', {'binding': binding, 'approved': True,
                    'review_sha256': cp.sha(root / 'review-ready.json')})
                groups = {}
                for base, end in [('original', 78), ('padded', padding['frames'])]:
                    stem = dp.delivery_name(manifest, ordinal=1)
                    target = root / '临时' / '共用底板' / base / (stem+'.mov')
                    plan_path = root / ('shared-segments.padding-ntsc.json' if base == 'padded' else 'shared-segments.json')
                    plan = {'binding': binding, 'base_group': base, 'frames': end, 'rate': raw,
                            'segments': [{'ordinal': 1, 'frames': [0, end], 'stem': stem,
                                          'base_revision': base, 'video': str(target)}]}
                    if base == 'padded': plan['padding_plan'] = dp.record(padding_path)
                    write(plan_path, plan)
                    groups[base] = {'languages': ['意大利语' if base == 'original' else '印尼语'],
                                    'plan': dp.record(plan_path)}
                write(root / 'base-groups.json', {'binding': binding, 'groups': groups})
                for base, end in [('original', 78), ('padded', padding['frames'])]:
                    approval = root / f'{base}-approval.json'
                    write(approval, {'binding': binding, 'purpose': 'shared-base-export', 'approved': True,
                        'human_reviewed': True, 'evidence': 'synthetic', 'segments': [1],
                        'plan_sha256': groups[base]['plan']['sha256']})
                    with patch.object(me, 'context', return_value=(manifest, {}, {}, actual, None, binding)), \
                            patch.object(me, 'read_live', return_value=actual):
                        exported = me.export(course, root, approval, 1, base=base, encoder='libx265')
                        self.assertEqual(exported['status'], 'needs-picture-review')
                        self.assert_grid(exported['video']['path'], end, rate)
                self.assertEqual(cp.sha(video), original_sha)

    def test_otio_readback_and_mock_resolve_import(self):
        for raw, video in self.sources.items():
            with self.subTest(rate=raw):
                rate = Fraction(raw); label = resolve_timeline_rate_setting(raw)
                root = self.root / f'otio-{rate.numerator}'; root.mkdir()
                caption = root / 'edited.srt'
                caption.write_text('1\n00:00:00,100 --> 00:00:00,901\n测试\n', encoding='utf-8')
                manifest = {'project': 'test', 'source': scene.probe(video), 'resolution': [160, 120],
                            'timelines': {'01': '01', '02': '02', '03': '03'}}
                for axis, spans in [('01', [[0, 180, 0, 1]]), ('02', [[7, 38, 0, 1], [73, 120, 31, 1]])]:
                    snap = ht.make_snapshot(manifest, root / f'{axis}.otio', spans, caption, stage=axis)
                    ht.publish_timeline(root / f'{axis}.otio', root / f'{axis}.sdk.json', snap, caption)
                    reopened = otio.adapters.read_from_file(str(root / f'{axis}.otio'))
                    self.assertEqual(reopened.duration().rate, float(rate))
                    self.assertEqual(reopened.duration().value, snap['end'])
                write(root / 'edit.json', {'deleted': [[38, 73]]})
                write(root / 'scenes.json', {'shots': [{'start': 38, 'end': 73, 'class': 'audience'}]})
                ht.build_scene01_multitrack_otio(root, root / '01.multitrack.otio')
                multi = otio.adapters.read_from_file(str(root / '01.multitrack.otio'))
                self.assertEqual((multi.duration().value, multi.duration().rate), (180, float(rate)))
                app = fake_resolve(raw)
                result = ht.import_to_resolve(root, project_name='NTSC-test', resolve_app=app,
                    include_aux=False, split_scene_01=False, generate_report=False)
                settings = app.GetProjectManager().project.settings
                self.assertEqual(settings['timelineFrameRate'], label)
                self.assertEqual(settings['timelinePlaybackFrameRate'], label)
                self.assertTrue(result['continuity_verified'])
                self.assertEqual((result['frame_diff'], result['v1_gaps_count'], result['a1_gaps_count']), (0, 0, 0))
                self.assertEqual(result['subtitle_max_frame_diff'], 0)
                self.assertTrue(result['scene01_timeline']['continuity']['fps_verified'])
                # A wrong actual FPS still blocks import and keeps the strict gap gate.
                with self.assertRaisesRegex(ValueError, '帧率不符'):
                    ht._verify_resolve_timeline_continuity(app.GetProjectManager().project.current,
                        expected_frames=78, expected_rate_str='25')


def fake_resolve(raw):
    """Read OTIO/captions like an importer, reporting Resolve's rounded FPS label."""
    rate = Fraction(raw)
    class Item:
        def __init__(self, name, path, start, end):
            self.name, self.path, self.start, self.end = name, path, start, end
        def GetName(self): return self.name
        def GetMediaPoolItem(self): return self
        def GetClipProperty(self, key): return self.path if key == 'File Path' else ''
        def GetStart(self): return self.start
        def GetEnd(self): return self.end
    class Timeline:
        def __init__(self, path, name):
            self.name = name; self.subs = []
            timeline = otio.adapters.read_from_file(str(path))
            self.end = round(timeline.duration().value)
            self.rows = {}
            for track in timeline.tracks:
                kind = 'video' if track.kind == otio.schema.TrackKind.Video else 'audio'
                if kind in self.rows: continue
                items = []
                for clip in track:
                    if not isinstance(clip, otio.schema.Clip): continue
                    at = clip.range_in_parent()
                    start = round(at.start_time.value)
                    items.append(Item(clip.name, clip.media_reference.target_url, start, start+round(at.duration.value)))
                self.rows[kind] = items
        def GetName(self): return self.name
        def GetStartFrame(self): return 0
        def GetEndFrame(self): return self.end
        def GetSetting(self, key): return resolve_timeline_rate_setting(raw)
        def GetTrackCount(self, kind): return 1
        def GetItemListInTrack(self, kind, index): return self.subs if kind == 'subtitle' else self.rows.get(kind, [])
        def GetMarkers(self): return {}
    class Project:
        def __init__(self): self.settings = {}; self.timelines = []; self.current = None
        def GetName(self): return 'NTSC-test'
        def SetSetting(self, key, value): self.settings[key] = value; return True
        def GetMediaPool(self): return self
        def GetTimelineCount(self): return len(self.timelines)
        def GetTimelineByIndex(self, index): return self.timelines[index-1]
        def SetCurrentTimeline(self, timeline): self.current = timeline; return True
        def ImportTimelineFromFile(self, path, options):
            tl = Timeline(path, options['timelineName']); self.timelines.append(tl); return tl
        def ImportMedia(self, paths): return [Item(Path(p).name, p, 0, 0) for p in paths]
        def AppendToTimeline(self, items):
            path = items[0]['mediaPoolItem'].path
            self.current.subs = [Item('caption', path, a, b) for a, b, c in cp.frame_cues(parse(Path(path).read_bytes()).cues, rate, self.current.end)]
            return True
        def DeleteTimelines(self, tls): return True
    class Manager:
        def __init__(self): self.project = Project()
        def LoadProject(self, name): return self.project
        def SaveProject(self): return True
    manager = Manager()
    return SimpleNamespace(GetProjectManager=lambda: manager)
