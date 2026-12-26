"""Synthetic native nesting, authorisation and queue contracts; no SDK/media calls."""
from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import shared_base as s
import queue_deliver as q
from course_plan import sha
from deliver_settings import confirmed_preset
from shared_padding import build_plan


class Media:
    def __init__(self, uid, path=None):self.uid, self.path = uid, path
    def GetUniqueId(self):return self.uid
    def GetClipProperty(self, key):return self.path or ''


class Item:
    def __init__(self, row, kind):
        self.media, self.src, self.start = row['mediaPoolItem'], row['startFrame'], row['recordFrame']
        self.end = self.start + row['endFrame'] - self.src
        self.kind, self.links = kind, []
    def GetMediaPoolItem(self):return self.media
    def GetStart(self):return self.start
    def GetEnd(self):return self.end
    def GetLeftOffset(self):return self.src
    def GetTrackTypeAndIndex(self):return [self.kind, 1]
    def GetLinkedItems(self):return self.links
    def GetSourceAudioChannelMapping(self):return json.dumps({'track_mapping': {'1': {'channel_idx': [1, 2], 'mute': False}}})


class Folder:
    def __init__(self, name, children=()):self.name, self.children, self.clips = name, list(children), []
    def GetName(self):return self.name
    def GetSubFolderList(self):return self.children
    def GetClipList(self):return self.clips


class Timeline:
    def __init__(self, project, name, uid, source=False):
        self.project, self.name, self.uid, self.source = project, name, uid, source
        self.content = 'graded adopted original'
        self.media = Media('nested:' + uid)
        self.items = {'video': [], 'audio': [], 'subtitle': []}
        self.counts = {'video': 1, 'audio': 1, 'subtitle': 1 if source else 0}
        self.enabled = {('subtitle', 1): True}
        self.changes = []
        self.settings = {'timelineFrameRate': '25', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'}
    def GetName(self):return self.name
    def GetUniqueId(self):return self.uid
    def GetMediaPoolItem(self):return self.media
    def GetStartFrame(self):return 0
    def GetEndFrame(self):return 100 if self.source else max([0, *[i.end for items in self.items.values() for i in items]])
    def GetSetting(self, key):return self.settings[key]
    def SetSettings(self, values):self.settings.update(values);self.changes.append('settings');return True
    def GetTrackCount(self, kind):return self.counts[kind]
    def GetTrackSubType(self, kind, n):return 'stereo'
    def GetIsTrackEnabled(self, kind, n):return self.enabled.get((kind, n), True)
    def SetTrackEnable(self, kind, n, enabled):self.enabled[kind, n] = enabled;self.changes.append('track-enable');return True
    def DeleteTrack(self, kind, n):self.counts[kind] -= 1;self.changes.append('delete-empty-track');return True
    def AddTrack(self, kind, *args):self.counts[kind] += 1;self.changes.append('add-track');return True
    def SetStartTimecode(self, value):self.changes.append('start-timecode');return value == '00:00:00:00'
    def GetItemListInTrack(self, kind, n):return self.items[kind]
    def SetClipsLinked(self, items, enabled):
        a, b = items;a.links = [b];b.links = [a];self.changes.append('link');return True
    def DuplicateTimeline(self, name):
        copy = Timeline(self.project, name, 'copy', source=True)
        copy.content = self.content;self.project.timelines.append(copy)
        self.project.duplicates += 1
        return copy


class Pool:
    def __init__(self, project):
        self.project = project
        self.dependencies = Folder('粗剪工作依赖')
        self.pre = Folder('口型翻译前（可删）', [self.dependencies])
        self.root = Folder('root', [Folder('C', [self.pre])])
        self.current = self.pre
        self.appends, self.fail_append = 0, None
        self.moves = 0
    def GetRootFolder(self):return self.root
    def GetCurrentFolder(self):return self.current
    def SetCurrentFolder(self, folder):self.current = folder;return True
    def MoveClips(self, clips, folder):folder.clips.extend(clips);self.moves += 1;return True
    def CreateEmptyTimeline(self, name):
        target = Timeline(self.project, name, 'derived');self.project.timelines.append(target);return target
    def AppendToTimeline(self, rows):
        self.appends += 1
        if self.appends == self.fail_append:return []
        row, = rows;kind = 'video' if row['mediaType'] == 1 else 'audio'
        item = Item(row, kind);self.project.current.items[kind].append(item);return [item]


class Project:
    def __init__(self):
        self.duplicates = 0
        self.original = Timeline(self, '02', 'original-02', source=True)
        self.timelines = [self.original];self.pool = Pool(self);self.current = self.original
    def GetUniqueId(self):return 'project'
    def GetMediaPool(self):return self.pool
    def GetTimelineCount(self):return len(self.timelines)
    def GetTimelineByIndex(self, n):return self.timelines[n - 1]
    def SetCurrentTimeline(self, timeline):self.current = timeline;return True


class SharedBaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root = Path(self.tmp.name)
        self.binding = {'project_id': 'project', 'timeline_id': 'original-02', 'fingerprint': 'accepted-02', 'source_srt_sha256': 'original-caption'}
        self.manifest = {'course': 'C', 'source': {'rate': '25'}, 'resolution': [1920, 1080], 'timelines': {'02': '02'}}
        self.project = Project();self.manager = object()
        point = {'id': 'end', 'frame': 100, 'kind': 'lecture_sentence_end', 'confirmed': True,
                 'role': 'lecturer', 'evidence_ref': 'approved full sentence', 'source_cue_ids': ['1'], 'binding': self.binding}
        request = {'binding': self.binding, 'language_code': 'id', 'interval_frames': [0, 100], 'safe_point_id': 'end',
                   'groups': [{'source_cue_ids': ['1'], 'target_lines': ['a' * 75]}]}
        self.padding = build_plan(self.binding, '25', 100, [request], safe_points=[point], cue_ranges={'1': [0, 100]})
        self.padding_path = self.root / 'padding.json';self.put(self.padding_path, self.padding)
        self.plan_path = self.root / 'mov-plan.json'
        self.export = {'base_group':'padded','binding': self.binding, 'rate': '25', 'frames': 150, 'segments': [{'ordinal': 1, 'frames': [0, 150]}],
                       'padding_plan': {'path': str(self.padding_path), 'sha256': sha(self.padding_path)}}
        self.put(self.plan_path, self.export)
        self.preset_path = self.root / 'preset.json'
        self.put(self.preset_path, {'preset': 'Approved MOV', 'format': 'mov', 'encoder': 'Auto', 'video_kbps': 10240,
                                   'multipass': True, 'audio_codec': 'AAC', 'audio_kbps': 150, 'audio_channels': 2,
                                   'codec': 'H265', 'profile': 'Main', 'evidence': 'synthetic approved local preset fixture'})
        self.auth_path = self.root / 'approval.json'
        self.auth = {'binding': self.binding, 'purpose': 'shared-base-export', 'approved': True, 'human_reviewed': True,
                     'evidence': 'synthetic explicit export approval', 'plan_sha256': sha(self.plan_path),
                     'segments': [1], 'preset': 'Approved MOV', 'format': 'mov', 'codec': 'H265',
                     'preset_evidence': confirmed_preset(self.preset_path, 'Approved MOV')['record']}
        self.put(self.auth_path, self.auth)

    def put(self, path, value):path.write_text(json.dumps(value))

    def invoke(self):
        return s.ensure_shared_base(self.manager, self.project, self.project.original, self.manifest, self.root,
                                    self.binding, export_plan_path=self.plan_path, approval_path=self.auth_path,
                                    preset_name='Approved MOV', preset_evidence=self.preset_path)

    def snapshots(self, project, timeline):
        return {'project_id': 'project', 'timeline_id': timeline.uid, 'name': timeline.name,
                'content': timeline.content,
                'fingerprint': 'accepted-02' if timeline is project.original and timeline.content == 'graded adopted original' else 'copy-fingerprint'}

    def black(self, directory, frames, rate, resolution):
        directory.mkdir(parents=True, exist_ok=True);path = directory / f'black-{frames}.mov';path.write_bytes(b'synthetic known black stereo')
        self.put(path.with_suffix('.json'), {'sha256': sha(path), 'signal_verified': True,
                                            'signal': {'policy': s.BLACK_SIGNAL_POLICY}})
        return path

    def signal_text(self, frames=50, samples=96000):
        lines = []
        for _ in range(frames):
            for key, value in (('YMIN', 16), ('YMAX', 16), ('UMIN', 128), ('UMAX', 128), ('VMIN', 128), ('VMAX', 128)):
                lines.append(f'lavfi.signalstats.{key}={value}')
        for channel in ('1', '2', 'Overall'):
            lines.extend([f'lavfi.astats.{channel}.Peak_level=-inf', f'lavfi.astats.{channel}.RMS_level=-inf'])
        lines.append(f'lavfi.astats.Overall.Number_of_samples={samples}')
        return '\n'.join(lines)

    def patches(self):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.object(s, 'require_writable'))
        self.collect = stack.enter_context(patch.object(s, 'collect', side_effect=self.snapshots))
        stack.enter_context(patch.object(s, 'sdk_call', side_effect=lambda label, method, *args, **kw: method(*args)))
        self.black_mock = stack.enter_context(patch.object(s, 'black_dependency', side_effect=self.black))
        stack.enter_context(patch.object(s, '_black_probe', return_value={}))
        self.save = stack.enter_context(patch('shared_black_group.save_current'))
        return stack

    def test_unclassified_old_export_is_rejected_before_sdk_or_black_generation(self):
        self.export.pop('base_group');self.put(self.plan_path,self.export)
        self.auth['plan_sha256']=sha(self.plan_path);self.put(self.auth_path,self.auth)
        with self.patches(),self.assertRaisesRegex(ValueError,'明确的补黑组'):
            self.invoke()
        self.collect.assert_not_called();self.black_mock.assert_not_called()

    def test_missing_authorisation_is_rejected_before_sdk_or_ffmpeg(self):
        self.auth['approved'] = False;self.put(self.auth_path, self.auth)
        with self.patches(), self.assertRaisesRegex(ValueError, '明确授权'):
            self.invoke()
        self.collect.assert_not_called();self.black_mock.assert_not_called()
        self.assertEqual(self.project.duplicates, 0)

    def test_wrong_preset_or_padding_hash_never_mutates_source(self):
        self.auth['codec'] = 'H264';self.put(self.auth_path, self.auth)
        with self.patches(), self.assertRaisesRegex(ValueError, '预设'):
            self.invoke()
        self.collect.assert_not_called();self.black_mock.assert_not_called()
        self.auth['codec'] = 'H265';self.put(self.auth_path, self.auth)
        self.padding_path.write_text('{}')
        with self.patches(), self.assertRaisesRegex(ValueError, '文件版本'):
            self.invoke()
        self.collect.assert_not_called()



    def test_source_all_video_or_audio_tracks_disabled_refuses_before_copy(self):
        for kind in ('video', 'audio'):
            with self.subTest(kind=kind):
                self.project.original.enabled = {(kind, 1): False}
                with self.patches(), self.assertRaisesRegex(ValueError, '全部关轨'):
                    self.invoke()
                self.black_mock.assert_not_called()
                self.assertEqual(self.project.duplicates, 0)
                self.assertEqual(self.project.original.changes, [])





    def test_queue_selects_actual_derived_axis_and_keeps_original_fingerprint(self):
        derived = Timeline(self.project, 'internal actual shared base', 'derived')
        receipt = self.root / 'base-receipt.json';self.put(receipt, {'synthetic': True})
        with patch.object(q, 'context', return_value=(self.manifest, {}, {'frames': 100}, {}, None, self.binding)), \
             patch.object(q, 'mov_plan_path', return_value=self.plan_path), \
             patch.object(q, 'bottom_plate', return_value=self.root / 'output.mov'), \
             patch.object(q, 'sdk_lock', return_value=nullcontext()), \
             patch.object(q, 'activate', return_value=(self.manager, self.project)), \
             patch.object(q, 'require_writable'), patch.object(q, 'read_live', return_value={'fingerprint': 'accepted-02'}), \
             patch.object(q, 'get_timeline', return_value=self.project.original), \
             patch.object(s, 'ensure_shared_base', return_value={'timeline': derived, 'receipt_path': receipt}) as ensure, \
             patch.object(q, 'queue_mov', return_value={'job_id': 'mock-job', 'readback': {}}) as queue, \
             patch('sys.argv', ['queue_deliver.py', '--course', 'unused.json', '--run', str(self.root), '--approval', str(self.auth_path),
                                '--segment', '1', '--preset', 'Approved MOV', '--preset-evidence', str(self.preset_path)]), \
             redirect_stdout(io.StringIO()):
            q.main()
        ensure.assert_called_once()
        basis = queue.call_args.args[2]
        self.assertEqual(basis['timeline'], derived.name)
        self.assertEqual(basis['range'], [0, 150])
        self.assertEqual(basis['original_timeline_id'], 'original-02')
        self.assertEqual(basis['original_fingerprint'], 'accepted-02')

    def test_original_queue_without_padding_keeps_original_path(self):
        self.export.pop('padding_plan');self.export['frames'] = 100;self.export['segments'][0]['frames'] = [0, 100]
        self.put(self.plan_path, self.export);self.auth['plan_sha256'] = sha(self.plan_path);self.put(self.auth_path, self.auth)
        with patch.object(q, 'context', return_value=(self.manifest, {}, {'frames': 100}, {}, None, self.binding)), \
             patch.object(q, 'mov_plan_path', return_value=self.plan_path), \
             patch.object(q, 'bottom_plate', return_value=self.root / 'output.mov'), \
             patch.object(q, 'sdk_lock', return_value=nullcontext()), \
             patch.object(q, 'activate', return_value=(self.manager, self.project)), \
             patch.object(q, 'require_writable'), patch.object(q, 'read_live', return_value={'fingerprint': 'accepted-02'}), \
             patch.object(q, 'get_timeline', return_value=self.project.original), \
             patch.object(s, 'ensure_shared_base') as ensure, \
             patch.object(q, 'queue_mov', return_value={'job_id': 'legacy-job', 'readback': {}}) as queue, \
             patch('sys.argv', ['queue_deliver.py', '--course', 'unused.json', '--run', str(self.root), '--approval', str(self.auth_path),
                                '--segment', '1', '--preset', 'Approved MOV', '--preset-evidence', str(self.preset_path)]), \
             redirect_stdout(io.StringIO()):
            q.main()
        ensure.assert_not_called()
        basis = queue.call_args.args[2]
        self.assertEqual(basis['timeline'], '02')
        self.assertEqual(basis['range'], [0, 100])
        self.assertNotIn('shared_base', basis)

    def test_queue_denied_authorisation_cannot_activate_sdk(self):
        self.auth['approved'] = False;self.put(self.auth_path, self.auth)
        with patch.object(q, 'context', return_value=(self.manifest, {}, {'frames': 100}, {}, None, self.binding)), \
             patch.object(q, 'mov_plan_path', return_value=self.plan_path), patch.object(q, 'activate') as activate, \
             patch('sys.argv', ['queue_deliver.py', '--course', 'unused.json', '--run', str(self.root), '--approval', str(self.auth_path),
                                '--segment', '1', '--preset', 'Approved MOV', '--preset-evidence', str(self.preset_path)]), \
             self.assertRaisesRegex(ValueError, '明确授权'):
            q.main()
        activate.assert_not_called()

    def test_black_factory_only_generates_internal_colour_and_stereo_silence_and_reuses_receipt(self):
        commands = []
        def run(command, **kwargs):
            commands.append(command)
            if command[0] == 'ffmpeg':
                if '-filter_complex' in command:
                    self.assertIn('signalstats', command[command.index('-filter_complex') + 1])
                    self.assertIn('astats=', command[command.index('-filter_complex') + 1])
                    return SimpleNamespace(returncode=0, stdout=self.signal_text(), stderr='')
                self.assertIn('anullsrc=r=48000:cl=stereo', command)
                self.assertIn('color=c=black:s=1920x1080:r=25', command)
                self.assertEqual(command[command.index('-frames:v') + 1], '50')
                self.assertEqual(command[command.index('-c:v') + 1], 'prores_ks')
                Path(command[-1]).write_bytes(b'synthetic black dependency')
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            data = {'streams': [{'codec_type': 'video', 'codec_name': 'prores', 'width': 1920, 'height': 1080,
                                  'nb_frames': '50', 'avg_frame_rate': '25/1'},
                                 {'codec_type': 'audio', 'codec_name': 'pcm_s16le', 'channels': 2, 'sample_rate': '48000'}]}
            return SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr='')
        with patch.object(s.subprocess, 'run', side_effect=run):
            first = s.black_dependency(self.root / 'internal', 50, '25', [1920, 1080])
            second = s.black_dependency(self.root / 'internal', 50, '25', [1920, 1080])
        self.assertEqual(first, second)
        self.assertEqual(sum(c[0] == 'ffmpeg' and '-frames:v' in c for c in commands), 1)
        self.assertEqual(sum(c[0] == 'ffmpeg' and '-filter_complex' in c for c in commands), 1)





    def test_exact_signal_check_accepts_complete_black_and_zero_stereo_samples(self):
        with patch.object(s.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=self.signal_text(), stderr='')) as run:
            result = s._black_signal(Path('/synthetic/generated-black.mov'), 50, '25')
        self.assertEqual(result['video_frames'], 50)
        self.assertEqual(result['audio_samples'], 96000)
        self.assertEqual(result['policy'], s.BLACK_SIGNAL_POLICY)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('-i') + 1], '/synthetic/generated-black.mov')

    def test_signal_check_rejects_nonblack_pixels_nonzero_audio_or_incomplete_coverage(self):
        full = self.signal_text()
        cases = [('grey', full.replace('lavfi.signalstats.YMAX=16', 'lavfi.signalstats.YMAX=17', 1)),
                 ('tinted', full.replace('lavfi.signalstats.UMIN=128', 'lavfi.signalstats.UMIN=129', 1)),
                 ('missing-video', self.signal_text(frames=49)),
                 ('quiet-not-zero', full.replace('lavfi.astats.2.Peak_level=-inf', 'lavfi.astats.2.Peak_level=-120')),
                 ('missing-channel', full.replace('lavfi.astats.2.RMS_level=-inf', '')),
                 ('missing-samples', self.signal_text(samples=95999))]
        for label, text in cases:
            with self.subTest(label=label), patch.object(s.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=text, stderr='')), self.assertRaises(ValueError):
                s._black_signal(Path('/synthetic/generated-black.mov'), 50, '25')

    def test_missing_signal_tool_does_not_skip_check_or_switch_encoding(self):
        with patch.object(s.subprocess, 'run', side_effect=FileNotFoundError()), self.assertRaisesRegex(ValueError, '缺少本机工具 ffmpeg'):
            s._black_signal(Path('/synthetic/generated-black.mov'), 50, '25')


if __name__ == '__main__':unittest.main()
