#!/usr/bin/env python3
"""Offline regressions for 2026-12-15 7-point hardening:
1. Strict P0 continuity / join-black-leak / listening / finish / import gates
2. Proactive pre-merge & post-merge human_review_prompt across entrypoints
3. Auto-continue pause classification & post-retranslation rate + re-merge gate
4. 120s merge cap upgrade & elimination of non-boundary micro-fragmentation
5. Unsubtitled chanting preserved on 02 (replace) & extracted to 03 V3 + handoff
6/7. Workspace guard (6 dirs, anti-stray) & canonical delivery_name HeyGen export/upload naming
"""
from contextlib import ExitStack
from fractions import Fraction
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

import aux_media as am
import batch_merge as bm
import course_plan as cp
import course_runner as cr
import delivery_plan as d
import edit_finish as ef
import editorial_qc as eqc
import headless_timeline as ht
import heygen_api_upload as api_up
import heygen_return as hr
import heygen_upload as hu
import resolve_course as rc
import stage_router as sr
import workspace_guard as wg
from content_contract import build_content_route, resolve_content_route
from merge_policy import language_policy
from resolve_revision import digest, fingerprint
from subtitles import Cue, serialize


def _write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


class _FakeMediaItem:
    def __init__(self, name, path=None):
        self._name = name
        self._path = path

    def GetName(self):
        return self._name

    def GetClipProperty(self, key):
        if key == 'File Path':
            return str(self._path or '/tmp/fake.mp4')
        return ''


class _FakeClip:
    def __init__(self, start, end, track=1, src=None, name='clip'):
        self._start = start
        self._end = end
        self._track = track
        self._src = start if src is None else src
        self._name = name
        self._color = ''

    def GetName(self):
        return self._name

    def GetStart(self):
        return self._start

    def GetEnd(self):
        return self._end

    def GetDuration(self):
        return self._end - self._start

    def GetMediaPoolItem(self):
        return _FakeMediaItem(self._name)

    def SetClipColor(self, color):
        self._color = color
        return True

    def GetProperty(self, _k):
        return 0


class _FakeSubFolder:
    def __init__(self, name):
        self._name = name
        self._clips = []

    def GetName(self):
        return self._name

    def GetClipProperty(self, key):
        if key == 'File Path':
            return str(self._path or '/tmp/fake.mp4')
        return ''

    def GetSubFolderList(self):
        return []

    def GetClipList(self):
        return list(self._clips)


class _FakeMediaPool:
    def __init__(self, root_proj):
        self._proj = root_proj
        self._root = _FakeSubFolder('Master')
        self._subfolders = []
        self._current = self._root

    def GetRootFolder(self):
        return self._root

    def AddSubFolder(self, parent, name):
        sf = _FakeSubFolder(name)
        self._subfolders.append(sf)
        parent.GetSubFolderList = lambda sfs=self._subfolders: list(sfs)
        return sf

    def SetCurrentFolder(self, folder):
        self._current = folder
        return True

    def DeleteClips(self, clips):
        for c in list(clips):
            if c in self._current._clips:
                self._current._clips.remove(c)
        return True

    def ImportMedia(self, paths):
        items = [_FakeMediaItem(Path(p).name, p) for p in paths]
        self._current._clips.extend(items)
        return items

    def AppendToTimeline(self, entries):
        tl = self._proj._current
        created = []
        for entry in entries:
            item = entry['mediaPoolItem'] if isinstance(entry, dict) else entry
            spath = getattr(item, '_path', None)
            if spath and str(spath).endswith('.srt'):
                from subtitles import parse as _parse_srt
                cues = _parse_srt(Path(spath).read_bytes()).cues
                clips = [_FakeClip(round(c.start * 25 / 1000), round(c.end * 25 / 1000), name='\n'.join(c.lines)) for c in cues]
                tl._items.setdefault(('subtitle', 1), []).extend(clips)
                created.extend(clips)
            else:
                c = _FakeClip(0, 100)
                created.append(c)
        return created

    def ImportTimelineFromFile(self, path, opts):
        tl = _FakeTimeline(opts['timelineName'], 100)
        self._proj._timelines.append(tl)
        return tl


class _FakeTimeline:
    def __init__(self, name, frames, fps='50', *, sub_tracks=1, with_gap=False):
        self._name = name
        self._frames = frames
        self._fps = str(fps)
        self._start = 0
        self._markers = {}
        self._v_tracks = 1
        self._a_tracks = 1
        self._s_tracks = sub_tracks
        v_clips = [_FakeClip(0, frames // 2), _FakeClip((frames // 2) + (1 if with_gap else 0), frames)]
        self._items = {
            ('video', 1): v_clips,
            ('audio', 1): [_FakeClip(0, frames)],
        }
        for s in range(1, sub_tracks + 1):
            self._items[('subtitle', s)] = []

    def GetName(self):
        return self._name

    def GetClipProperty(self, key):
        if key == 'File Path':
            return str(self._path or '/tmp/fake.mp4')
        return ''

    def SetName(self, name):
        self._name = name
        return True

    def GetSetting(self, key):
        if key == 'timelineFrameRate':
            return self._fps
        return ''

    def GetStartFrame(self):
        return self._start

    def GetEndFrame(self):
        return self._start + self._frames

    def GetTrackCount(self, kind):
        return {'video': self._v_tracks, 'audio': self._a_tracks, 'subtitle': self._s_tracks}[kind]

    def AddTrack(self, kind):
        if kind == 'subtitle':
            self._s_tracks += 1
            self._items[('subtitle', self._s_tracks)] = []
            return True
        return False

    def DeleteTrack(self, kind, idx):
        if kind == 'video' and idx == self._v_tracks and self._v_tracks > 1:
            self._v_tracks -= 1
            return True
        if kind == 'subtitle' and idx == self._s_tracks and self._s_tracks > 1:
            self._s_tracks -= 1
            return True
        return False

    def GetItemListInTrack(self, kind, idx):
        return list(self._items.get((kind, idx), []))

    def DeleteClips(self, clips, _ripple=False):
        for k in list(self._items):
            self._items[k] = [c for c in self._items[k] if c not in clips]
        return True

    def GetMarkers(self):
        return dict(self._markers)

    def AddMarker(self, frame, color, name, note, dur, cdata=''):
        self._markers[frame] = {'color': color, 'name': name, 'note': note, 'duration': dur, 'customData': cdata}
        return True

    def DeleteMarkerAtFrame(self, frame):
        self._markers.pop(frame, None)
        return True

    def SetTrackEnable(self, *_args):
        return True

    def SetTrackName(self, *_args):
        return True

    def SetCurrentTimecode(self, *_args):
        return True

    def MoveItems(self, items, dst, _ripple=False):
        dst_idx = int(dst['trackIndex'])
        for k in list(self._items):
            if k[0] == 'subtitle':
                self._items[k] = [c for c in self._items[k] if c not in items]
        self._items.setdefault(('subtitle', dst_idx), []).extend(items)
        return True


class _FakeProject:
    def __init__(self, name, timelines):
        self._name = name
        self._timelines = list(timelines)
        self._current = timelines[0] if timelines else None
        self._mp = _FakeMediaPool(self)

    def GetName(self):
        return self._name

    def GetClipProperty(self, key):
        if key == 'File Path':
            return str(self._path or '/tmp/fake.mp4')
        return ''

    def GetMediaPool(self):
        return self._mp

    def GetTimelineCount(self):
        return len(self._timelines)

    def GetTimelineByIndex(self, idx):
        return self._timelines[idx - 1]

    def SetCurrentTimeline(self, tl):
        self._current = tl
        return True


class _FakePM:
    def __init__(self, project):
        self._project = project

    def LoadProject(self, _name):
        return self._project

    def GetCurrentProject(self):
        return self._project

    def DeleteTimeline(self, tl):
        self._project._timelines = [t for t in self._project._timelines if t is not tl]
        return True

    def ExportProject(self, *_args):
        return True

    def SaveProject(self):
        return True


class _FakeResolve:
    def __init__(self, project):
        self._pm = _FakePM(project)

    def GetProjectManager(self):
        return self._pm


def _build_minimal_verified_run(root: Path, *, frames=250, rate='25', content='课程',
                                extra_finish=None, extra_qc=None, with_chanting=False,
                                custom_cues=None, custom_markers=None):
    run = root / '临时' / content / 'rough-cut'
    run.mkdir(parents=True, exist_ok=True)
    for dname in cp.PROJECT_DIRECTORIES:
        (root / dname).mkdir(parents=True, exist_ok=True)
    (root / '临时' / '字幕').mkdir(parents=True, exist_ok=True)

    video = root / 'xx视频素材' / 'source.mp4'
    video.write_bytes(b'fake-source-video')
    source_srt = root / 'xx资料' / 'source.srt'
    cues = custom_cues or [
        Cue('1', 0, 4000, ('第一句讲解开始。',)),
        Cue('2', 4500, 9500, ('第二句讲解继续。',)),
    ]
    source_srt.write_bytes(serialize(cues))
    edited_srt = run / 'edited.srt'
    edited_srt.write_bytes(source_srt.read_bytes())

    manifest = {
        'schema': 1,
        'project': '测试工程',
        'course': '测试系列',
        'date': '2026-12-15',
        'date_reference': 'explicit',
        'content': content,
        'language': '蒙古语',
        'root': str(root),
        'source': {
            'path': str(video),
            'rate': str(rate),
            'frames': frames,
            'pts_start': 0,
            'pts_stride': 1,
            'identity': {'size': video.stat().st_size, 'head_sha256': cp.sha(video)},
        },
        'source_video_sha256': cp.sha(video),
        'srt': str(source_srt),
        'srt_sha256': cp.sha(source_srt),
        'resolution': [1920, 1080],
        'timelines': {
            '01': f'【场景编辑检测·{content}】测试',
            '02': f'【粗剪·{content}】测试_蒙古语',
            '03': f'【观众及中插·{content}】测试',
        },
        'video_category': 'course',
        'video_subprofile': 'course.standard',
        'interpretation': 'absent',
    }
    route = resolve_content_route(manifest)
    manifest['content_route'] = route
    manifest['source']['identity'] = ht.source_identity(video)
    course_p = root / f'{content}.course.json'
    _write_json(course_p, manifest)

    snap_ht = ht.make_snapshot(manifest, run / '02.otio', [[0, frames, 0, 1]], edited_srt, stage='02', markers=custom_markers)
    actual = ht.publish_timeline(run / '02.otio', run / 'anchored.sdk.json', snap_ht, edited_srt)
    snap = {**actual, 'provenance': 'resolve-sdk-live'}
    anchor_snap_p = run / 'anchored.sdk.json'
    _write_json(anchor_snap_p, snap)
    _write_json(run / '02.sdk.json', snap)
    _write_json(run / '01.sdk.json', {**snap, 'timeline_id': 'tid-01', 'name': manifest['timelines']['01']})

    scenes = {'course_sha256': cp.sha(course_p), 'shots': [{'start': 0, 'end': frames, 'class': 'lecturer'}]}
    _write_json(run / 'scenes.json', scenes)

    turns = [{'start': 0, 'end': frames, 'action': 'keep', 'speaker': 'lecturer', 'purpose': 'lecture'}]
    if with_chanting:
        turns = [
            {'start': 0, 'end': 25, 'action': 'keep', 'speaker': 'lecturer', 'purpose': 'lecture'},
            {'start': 25, 'end': 100, 'action': 'keep', 'speaker': 'lecturer', 'purpose': 'mantra',
             'has_subtitle': False, 'restore_mode': 'restore_av_no_dub', 'evidence_ref': 'ev-mantra'},
            {'start': 100, 'end': frames, 'action': 'keep', 'speaker': 'lecturer', 'purpose': 'lecture'},
        ]
    _write_json(run / 'scope.json', {'turns': turns})

    edit = {
        'baseline_fingerprint': snap['fingerprint'],
        'course_sha256': cp.sha(course_p),
        'scenes_sha256': cp.sha(run / 'scenes.json'),
        'srt_sha256': cp.sha(edited_srt),
        'retained': [[0, frames, 0, 1]],
        'deleted': [],
        'joins': [],
        'frames': frames,
        'confirmed_interpretation_ranges': [],
        'insert_boundaries': [],
        'pending': [],
    }
    edit_p = run / 'edit.json'
    _write_json(edit_p, edit)

    qc_doc = {
        'schema': 'editorial-qc-v1',
        'edit_sha256': cp.sha(edit_p),
        'p0_pass': True,
        'p0_defect_count': 0,
        'p0_defects': [],
    }
    if extra_qc:
        qc_doc.update(extra_qc)
    qc_p = run / 'evidence' / 'join-review' / 'editorial-qc.json'
    _write_json(qc_p, qc_doc)

    finish = {
        'policy': 'edit-finish-v1',
        'timeline_id': snap['timeline_id'],
        'project_id': snap['project_id'],
        'candidate_fingerprint': snap['fingerprint'],
        'finish_pass': True,
        'final_pass': True,
        'repairable_issues_remaining': [],
        'live_readback_verified': True,
        'autonomous_edit_pass': True,
        'actual_listening_pass': True,
        'editorial_qc_pass': True,
        'editorial_qc_sha256': cp.sha(qc_p),
        'completion_state': 'autonomous-pass',
        'edit_sha256': cp.sha(edit_p),
    }
    if extra_finish:
        finish.update(extra_finish)
    _write_json(run / 'finish-report.json', finish)
    _write_json(run / 'anchor-report.json', {
        'timeline_id': snap['timeline_id'],
        'candidate_fingerprint': snap['fingerprint'],
        'anchors_verified': True,
        'dialogue_mode_coverage_verified': True,
        'dialogue_boundary_frames': [],
    })
    _write_json(run / 'rough-delivery.json', {
        'project': manifest['project'],
        'timeline': manifest['timelines']['02'],
        'timeline_id': snap['timeline_id'],
        'completion_state': 'autonomous-pass',
        'candidate_fingerprint': snap['fingerprint'],
        'anchor_snapshot': str(anchor_snap_p),
        'chinese_srt': str(edited_srt),
        'chinese_srt_sha256': cp.sha(edited_srt),
        'editorial_qc_pass': bool(finish.get('editorial_qc_pass', True)),
        'editorial_qc_sha256': cp.sha(qc_p),
        'content_route': route,
    })

    return course_p, manifest, run, edited_srt, edit_p


class Gates120sChantingLayoutTests(unittest.TestCase):
    def test_item1_editorial_qc_and_delivery_import_gates(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            course_p, manifest, run, _, _ = _build_minimal_verified_run(root)

            # A. V1/A1 gap triggers P0 output_timeline_gap_or_overlap
            bad_snap = {
                'settings': {'timelineFrameRate': '50'},
                'tracks': {
                    'video': [{'track': 1, 'start': 0, 'end': 49}, {'track': 1, 'start': 50, 'end': 100}],
                    'audio': [{'track': 1, 'start': 0, 'end': 100}],
                    'subtitle': [],
                },
            }
            qc_gap = eqc.analyze_editorial_qc(
                edit={'frames': 100, 'retained': [[0, 100, 0, 1]], 'deleted': [], 'joins': []},
                scenes={'shots': [{'start': 0, 'end': 100, 'class': 'lecturer'}]},
                snap=bad_snap,
                fps=50.0,
                pixel_check=False,
            )
            self.assertFalse(qc_gap['p0_pass'])
            self.assertIn('output_timeline_gap_or_overlap', [d['code'] for d in qc_gap['p0_defects']])

            # B. Join pure-black frame drop triggers P0 join_black_frame_leak unless in approved_dark_ranges
            bright = np.full((56, 54, 96), 140, dtype=np.float32)
            bright[27:29] = 0.0  # 2 pure black frames right on join frame 28 (lo=0 -> abs [27, 29))
            edit_join = {'frames': 100, 'retained': [[0, 28, 0, 1], [40, 112, 28, 1]], 'deleted': [[28, 40]], 'joins': [28]}
            with patch.object(eqc, '_decode_output_gray_range', return_value=bright):
                qc_blk = eqc.analyze_editorial_qc(
                    edit=edit_join, scenes={'shots': [{'start': 0, 'end': 120, 'class': 'lecturer'}]},
                    video_path=root / 'xx视频素材' / 'source.mp4', fps=50.0, pixel_check=True,
                )
                self.assertIn('join_black_frame_leak', [d['code'] for d in qc_blk['p0_defects']])

                qc_dark_ok = eqc.analyze_editorial_qc(
                    edit=edit_join, scenes={'shots': [{'start': 0, 'end': 120, 'class': 'lecturer'}]},
                    video_path=root / 'xx视频素材' / 'source.mp4', fps=50.0, pixel_check=True,
                    approved_dark_ranges=[[26, 31]],
                )
                self.assertNotIn('join_black_frame_leak', [d['code'] for d in qc_dark_ok['p0_defects']])

            # C. delivery_plan.context & headless_timeline reject failed actual_listening_pass or editorial_qc_pass
            finish_p = run / 'finish-report.json'
            orig_finish = json.loads(finish_p.read_text())
            _write_json(finish_p, {**orig_finish, 'actual_listening_pass': False})
            with self.assertRaises(ValueError):
                d.context(course_p, run)
            with self.assertRaisesRegex(ValueError, '听审'):
                ht.import_to_resolve(run, project_name='P', require_delivery_gate=True)

            _write_json(finish_p, orig_finish)
            _write_json(run / 'rough-delivery.json', {**json.loads((run / 'rough-delivery.json').read_text()), 'editorial_qc_pass': False})
            with self.assertRaises(ValueError):
                d.context(course_p, run)
            with self.assertRaisesRegex(ValueError, 'editorial_qc'):
                ht.import_to_resolve(run, project_name='P', require_delivery_gate=True)

    def test_item2_and_item3_prompts_auto_continue_and_retranslation_gate(self):
        # A. Runner pause classification & execute_courses pre-merge prompt
        class _FakeDeliveredJob:
            course = Path('/tmp/c.course.json')
            run = Path('/tmp/run')
            state_path = Path('/tmp/run/state.json')
            config = {}
            receipts = ({'timeline': '02'}, {'status': 'no-audience-or-inserts'})
            def execute(self, *_args):
                return {'status': 'delivered', 'completion_state': 'autonomous-pass'}

        delivered = cr.execute_courses([_FakeDeliveredJob()])[0]
        self.assertEqual(delivered['human_review_prompt']['checkpoint'], 'pre-subtitle-merge')
        self.assertTrue(delivered['human_review_prompt']['must_notify_user'])

        rec = cr._classify_runner_pause('failed', 'stage2', 'ValueError: temporary broken pipe', [])
        self.assertTrue(rec['auto_continue'])
        self.assertFalse(rec['requires_user_input'])

        blk = cr._classify_runner_pause('failed', 'delivery', '缺少对应版本及人工验收的明确授权', [])
        self.assertFalse(blk['auto_continue'])
        self.assertTrue(blk['requires_user_input'])

        routed = sr.route_request(stage='decisions', outputs=['a.json'])
        self.assertTrue(routed['auto_continue'])
        self.assertFalse(routed['requires_user_input'])

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            course_p, manifest, run, edited_srt, _ = _build_minimal_verified_run(root)

            # B. prepare_chinese_master emits pre-merge prompt
            cm = d.prepare_chinese_master(course_p, run)
            self.assertEqual(cm['pre_merge_review_notice']['stage'], 'pre-subtitle-merge')
            self.assertTrue(cm['pre_merge_review_notice']['must_notify_user'])

            # C. batch_merge emits pre-merge prompt when unconfirmed
            review_p = root / 'review.json'
            _write_json(review_p, {'speakers_by_cue': {'1': 'lecturer', '2': 'lecturer'}})
            bm_wait = bm.run_batch_merge(course_p, run, review_p, srt_dir=root / 'srts', checkpoints_confirmed=False)
            self.assertEqual(bm_wait['status'], 'awaiting-checkpoint-confirmation')
            self.assertEqual(bm_wait['human_review_prompt']['checkpoint'], 'pre-subtitle-merge')
            self.assertTrue(bm_wait['human_review_prompt']['must_notify_user'])

            # D. verify_retranslation blocks under-rate and unmerged SRT, passes after merge receipt matches
            fr_srt = root / 'fr.srt'
            # French rate=803 chars/min; 4s needs >=54 chars, write only 5 chars -> fail
            fr_srt.write_text('1\n00:00:00,000 --> 00:00:04,000\nSalut\n', encoding='utf-8')
            fail_res = d.verify_retranslation(course_p, run, 'fr', fr_srt)
            self.assertFalse(fail_res['rate_pass'])
            self.assertEqual(fail_res['status'], 'rate-floor-failed')
            self.assertTrue(fail_res['auto_continue'])
            self.assertFalse(fail_res['requires_user_input'])

            # Valid length, but no merge.json yet -> requires_remerge=True
            fr_srt.write_text('1\n00:00:00,000 --> 00:00:04,000\n' + ('Bonjour tout le monde ' * 4).strip() + '\n', encoding='utf-8')
            need_merge = d.verify_retranslation(course_p, run, 'fr', fr_srt)
            self.assertTrue(need_merge['rate_pass'])
            self.assertTrue(need_merge['requires_remerge'])
            self.assertFalse(need_merge['ready_for_resolve_import'])

            # With matching verified merge.json -> ready
            merge_p = root / 'fr.merge.json'
            _write_json(merge_p, {
                'rate_floor_verified': True,
                'srt': {'path': str(fr_srt), 'sha256': cp.sha(fr_srt)},
                'target_line_counts': {'1': 1},
            })
            ok_res = d.verify_retranslation(course_p, run, 'fr', fr_srt, merge_path=merge_p)
            self.assertTrue(ok_res['ready_for_resolve_import'])
            self.assertFalse(ok_res['requires_remerge'])

            # import_merged_subtitles_to_resolve blocks missing merge_path & modified SRT, emits post-merge prompt when valid
            man_bad = root / 'man-bad.json'
            _write_json(man_bad, {'st1_chinese_srt': cm['st1_srt'], 'languages': [{'code': 'fr', 'name': '法语', 'srt_path': str(fr_srt)}]})
            tl04 = _FakeTimeline('04轴', 250, fps='25')
            app = _FakeResolve(_FakeProject('测试工程', [tl04]))
            with self.assertRaisesRegex(ValueError, 'merge.json'):
                ht.import_merged_subtitles_to_resolve(run, man_bad, timeline_name='04轴', resolve_app=app, require_delivery_gate=True)

            man_ok = root / 'man-ok.json'
            _write_json(man_ok, {'st1_chinese_srt': cm['st1_srt'], 'languages': [{'code': 'fr', 'name': '法语', 'srt_path': str(fr_srt), 'merge_path': str(merge_p)}]})
            imp = ht.import_merged_subtitles_to_resolve(run, man_ok, timeline_name='04轴', resolve_app=app, require_delivery_gate=True)
            self.assertEqual(imp['human_review_prompt']['checkpoint'], 'post-subtitle-merge')
            self.assertTrue(imp['human_review_prompt']['must_notify_user'])

            # Mutate fr_srt without re-running merge -> hash mismatch blocked!
            fr_srt.write_text('1\n00:00:00,000 --> 00:00:04,000\nChanged without merge!\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '不一致'):
                ht.import_merged_subtitles_to_resolve(run, man_ok, timeline_name='04轴', resolve_app=app, require_delivery_gate=True)

    def test_item4_120s_cap_and_micro_marker_fragmentation_fix(self):
        for code in ('uk', 'it', 'mg', 'he', 'fr', 'my', 'tr', 'de', 'ta', 'mn', 'id'):
            self.assertEqual(language_policy(code)['check_duration_ms'], 120000)

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # Build 110s continuous lecture (2750 frames @ 25fps): 22 cues x 5s
            frames = 2750
            cues = [Cue(str(i), (i - 1) * 5000, i * 5000 - 200, (f'第{i}句连续讲解内容。',)) for i in range(1, 23)]
            markers = {
                '500': {'color': 'Cyan', 'name': '开口前空档（不配音）', 'duration': 20, 'customData': 'long-video-resolve:no-subtitle:no-dub-500-520'},
                '520': {'color': 'Pink', 'name': '堪布开口', 'duration': 1, 'customData': 'long-video-resolve:anchor:no-dub-500-520-onset'},
                '1250': {'color': 'Purple', 'name': '演示手势', 'duration': 1, 'customData': 'long-video-resolve:anchor:gesture-1250'},
            }
            course_p, manifest, run, edited_srt, edit_p = _build_minimal_verified_run(
                root, frames=frames, rate='25', custom_cues=cues, custom_markers=markers,
            )
            snap = json.loads((run / 'anchored.sdk.json').read_text())
            edit = json.loads(edit_p.read_text())

            cm = d.prepare_chinese_master(course_p, run)
            doc = json.loads(Path(cm['path']).read_text())
            self.assertEqual(doc['max_duration_ms'], 120000)
            # 110s fits in 1 single block under 120s without false micro-marker fragmentation!
            self.assertEqual(cm['groups_count'], 1)

            # Adding a real Cyan laughter region splits around it even when ignore_pre_speech_gaps=True
            snap['markers']['1500'] = {
                'color': 'Cyan', 'name': '观众笑声（不配音）', 'duration': 25,
                'customData': 'long-video-resolve:no-subtitle:laughter-1500',
            }
            fixed_pts, regions = d.subtitle_boundaries(run, edit, snap, [], ignore_pre_speech_gaps=True)
            self.assertEqual(regions, [(1500, 1525)])
            self.assertNotIn(500, fixed_pts)
            self.assertNotIn(520, fixed_pts)
            self.assertNotIn(1250, fixed_pts)
            self.assertIn(1500, fixed_pts)
            self.assertIn(1525, fixed_pts)

    def test_item5_unsubtitled_chanting_02_keep_03_extract_and_handoff(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            course_p, manifest, run, _, edit_p = _build_minimal_verified_run(root, with_chanting=True)
            review = {'protected_audio_actions':[{'event_id':'chant', 'protected_audio_kind':'mantra',
                'source_frames':[25,100], 'axis02_frames':[25,100], 'evidence_ref':'ev-mantra',
                'has_subtitle':False, 'restore_mode':'restore_av_no_dub'}]}
            actions = rc.load_protected_chanting_actions(run, mode='review', request=review)
            _write_json(run/'reviews/anchors.json',review)
            _write_json(run/'anchors.json',{**review, 'edit_sha256':cp.sha(edit_p),
                'review_sha256':cp.sha(run/'reviews/anchors.json'),
                'protected_audio_schema':rc.PROTECTED_AUDIO_SCHEMA, 'protected_audio_actions':actions})
            self.assertEqual(rc.load_protected_chanting_actions(run, mode='frozen'),actions)
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]['source_frames'], [25, 100])
            self.assertFalse(actions[0]['has_subtitle'])
            self.assertEqual(actions[0]['restore_mode'], 'restore_av_no_dub')

            scenes = json.loads((run / 'scenes.json').read_text())
            edit = json.loads(edit_p.read_text())
            aux_ranges = rc.auxiliary_scene_ranges(scenes, edit, protected_actions=actions)
            self.assertEqual(aux_ranges, [(25, 100, 3)])
            layout = rc.auxiliary_layout(aux_ranges)
            self.assertEqual(layout[0]['kind'], 'protected_audio')
            self.assertEqual(layout[0]['asset_id'], '念咒001')

            from types import SimpleNamespace
            ht.stage(SimpleNamespace(course=course_p, run=run, stage='resolve_03'), run, manifest)
            receipt03 = json.loads((run / '03.receipt.json').read_text())
            self.assertEqual(receipt03['status'], 'structural-pass')
            self.assertEqual(receipt03['assets'][0]['kind'], 'protected_audio')

            p_cat, p_ins, p_acts = am.protected_audio_catalog(
                scenes, edit, [{'start': 0, 'end': 100, 'id': '1'}], run,
            )
            self.assertEqual(len(p_cat), 1)
            self.assertEqual(p_cat[0]['mode'], 'replace')
            self.assertEqual(p_cat[0]['components'], ['video', 'audio'])

            # handoff reuse retains unsubtitled chanting event
            rough_doc = {
                **json.loads((run / 'rough-delivery.json').read_text()),
                'protected_audio_actions': p_acts,
            }
            _write_json(run / 'rough-delivery.json', rough_doc)
            base_plan = {'segments': [{'ordinal': 1, 'frames': [0, 250]}]}
            reuse = hr.build_rough_cut_reuse(run, manifest, rough_doc, base_plan, padding=None)
            self.assertEqual(len(reuse['protected_audio_events']), 1)
            self.assertEqual(reuse['protected_audio_events'][0]['restore_mode'], 'restore_av_no_dub')
            self.assertFalse(reuse['protected_audio_events'][0]['has_subtitle'])
            self.assertEqual(reuse['protected_audio_events'][0]['source_frames'], [25, 100])

    def test_item7_workspace_guard_and_heygen_canonical_naming(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            course_p, manifest, run, edited_srt, _ = _build_minimal_verified_run(root)

            # A. Clean 6-dir layout passes
            self.assertTrue(wg.audit_project_workspace(course_p)['ok'])

            # B. Deleted required directory is caught
            (root / 'xx资料').rename(root / '.backup_xx资料')
            miss_rep = wg.audit_project_workspace(course_p)
            self.assertFalse(miss_rep['ok'])
            self.assertIn('xx资料', miss_rep['missing_dirs'])
            (root / '.backup_xx资料').rename(root / 'xx资料')

            # C. Stray file/folder at root or misnamed MOV/SRT caught
            (root / 'stray_folder').mkdir()
            (root / '临时' / '测试系列-段01.mov').write_bytes(b'x')
            (root / '临时' / '字幕' / 'merged.srt').write_text('x', encoding='utf-8')
            dirty = wg.audit_project_workspace(course_p)
            self.assertFalse(dirty['ok'])
            self.assertIn('stray_folder', dirty['stray_entries'])
            self.assertEqual(len(dirty['naming_violations']), 2)
            (root / 'stray_folder').rmdir()
            (root / '临时' / '测试系列-段01.mov').unlink()
            (root / '临时' / '字幕' / 'merged.srt').unlink()

            with self.assertRaisesRegex(ValueError, '-段01'):
                wg.verify_export_and_upload_names(manifest, ordinal=1, heygen_title='测试系列-段01')
            with self.assertRaisesRegex(ValueError, 'merged.srt'):
                wg.verify_export_and_upload_names(manifest, ordinal=1, upload_srt_filename='merged.srt')

            # D. End-to-end upload_packet -> plan_upload -> heygen_api_upload uses canonical delivery_name
            raw_cues = [Cue('1', 0, 4000, ('第一句。',)), Cue('2', 4500, 9500, ('第二句。',))]
            source_review = run / 'source-review.json'
            binding = d.context(course_p, run)[-1]
            _write_json(source_review, {
                'binding': binding, 'timing_reviewed': True, 'evidence': 'test', 'max_duration_ms': 120000,
                'speakers_by_cue': {'1': 'lecturer', '2': 'lecturer'},
                'groups': [{'cue_ids': ['1', '2'], 'sentence_reviewed': True}],
            })
            src_merge = d.prepare_source_merge(course_p, run, source_review)
            mn_cues = [Cue('1', 0, 9500, ('Mongolian sentence repeated to exceed rate threshold cleanly ' * 4, '第一句。', '第二句。'))]
            mn_srt = d.merged_caption_path(manifest, '蒙古语', 'v1')
            d.adopt(mn_srt, serialize(mn_cues))
            mn_merge = run / 'languages' / '蒙古语' / 'v1' / 'merge.json'
            _write_json(mn_merge, {
                'binding': binding, 'language': '蒙古语', 'language_code': 'mn', 'team_version': 'v1',
                'rate_floor_verified': True, 'srt': d.record(mn_srt),
                'groups': [{'cue_ids': ['1', '2']}], 'target_line_counts': {'1': 1},
            })
            seg_rev = run / 'segments-review.json'
            _write_json(seg_rev, {'binding': binding, 'languages': ['蒙古语'], 'natural_breaks': []})
            plan_p = d.prepare_segments(course_p, run, seg_rev, [mn_merge], src_merge)
            seg = json.loads(plan_p.read_text())['segments'][0]
            vid = Path(seg['video'])
            vid.parent.mkdir(parents=True, exist_ok=True)
            vid.write_bytes(b'fake-hevc-mov')
            _write_json(run / 'verified-exports' / '01.json', {
                'status': 'file-checks-passed', 'binding': binding, 'frames': seg['frames'],
                'plan_sha256': cp.sha(plan_p), 'video': d.record(vid), 'picture_without_subtitles': True,
                'bytes': vid.stat().st_size, 'media': {'mime_type': 'video/quicktime', 'video': {'codec': 'hevc', 'profile': 'Main 10'}},
            })
            approval_p = root / 'xx资料' / 'approval.json'
            _write_json(approval_p, {
                'binding': binding, 'purpose': 'heygen-upload', 'plan_sha256': cp.sha(plan_p),
                'approved': True, 'human_reviewed': True, 'evidence': 'approved',
                'segments': [1], 'account': 'acc@example.invalid', 'workspace': 'ws-1', 'route': 'heygen-oauth-proofread',
            })
            intent_res = d.upload_packet(course_p, run, approval_p, '蒙古语', 'v1', 1)
            expected_stem = cp.delivery_name(manifest, ordinal=1)
            expected_vid = cp.delivery_name(manifest, ordinal=1, extension='.mov')
            expected_srt = cp.delivery_name(manifest, ordinal=1, language='中文', extension='.srt')
            self.assertEqual(intent_res['upload_video_filename'], expected_vid)
            self.assertEqual(intent_res['upload_srt_filename'], expected_srt)
            self.assertEqual(intent_res['heygen_title'], expected_stem)

            captured = {'uploads': [], 'proofreads': []}

            class _FakeClient:
                def create_direct_upload(self, filename, mime, size):
                    captured['uploads'].append((filename, mime, size))
                    idx = len(captured['uploads'])
                    return {'asset_id': f'aid-{idx}', 'upload_url': f'https://example.invalid/{idx}', 'upload_headers': {}}

                def put_presigned_file(self, *_args, **_kwargs):
                    return None

                def complete_direct_upload(self, _aid):
                    return None

                def create_proofread(self, **kw):
                    captured['proofreads'].append(kw)
                    return {
                        'proofread_project_id': 'pr-1',
                        'request_payload': dict(hu.REQUIRED_HEYGEN_PROOFREAD_SETTINGS),
                        'proofread_settings': dict(hu.REQUIRED_HEYGEN_PROOFREAD_SETTINGS),
                        'raw': {'data': dict(hu.REQUIRED_HEYGEN_PROOFREAD_SETTINGS)},
                        **hu.REQUIRED_HEYGEN_PROOFREAD_SETTINGS,
                    }

            up_res = api_up.execute_intent_upload(
                course_p, Path(intent_res['intent']['path']),
                account='acc@example.invalid', client=_FakeClient(),
            )
            self.assertEqual(up_res['proofread_project_id'], 'pr-1')
            self.assertEqual(captured['uploads'][0][0], expected_vid)
            self.assertEqual(captured['uploads'][1][0], expected_srt)
            self.assertEqual(captured['proofreads'][0]['title'], expected_stem)


if __name__ == '__main__':
    unittest.main()
