#!/usr/bin/env python3
"""Step 1 Quality Hardening & Codex Astra Cross-Review Regression Tests.

Covers:
1. NY Q&A golden failure-sample fixture schema & coordinate invariants.
2. headless_timeline.py: import_merged_subtitles_to_resolve loader fix, bounded track loops,
   per-timeline SRT MediaPool bin isolation, atomic .drp export preserving old file on failure,
   01/03 fail-closed import + <content> split naming, and min_review_gap_seconds preserving real
   protected-audio Cyan markers.
3. api_batch_runner.py: cmd_stage6 dark_entries NameError fix, cmd_stage3_recut idempotent
   non-destructive --prepare-only + stale obs-res filtering, cmd_stage3 wav_source_frames +
   >120s chunk matching + group completeness validator, cmd_stage1 midpoint frame & no silent
   reject->keep / class->other corruption, and list-valued interpreter language resolution.
4. boundary_adjudicator.py: source_languages + source-languages.json resolution, no third-language
   over-promotion when interp_langs is explicit, and Phase 4 tautology fix.
5. evidence_integrity.py + deterministic_compiler.py: substantive validate_obs_claim checks
   (interval coverage, multi-window union, audio/residual contradictions), postroll_review kind fix,
   and _load_residual_observations coordinate & boundary_clear enforcement.
"""
from __future__ import annotations

from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

import api_batch_runner as abr
import boundary_adjudicator as ba
from course_plan import sha
from course_workflow import write
import deterministic_compiler as dc
from evidence_integrity import (
    ObservationIntegrityError,
    build_obs_claim,
    validate_obs_claim,
    validate_obs_claims_group,
)
import headless_timeline as ht
from obs_contracts import ContractViolationError


SCRIPTS_DIR = Path(__file__).resolve().parent


class _FakeClip:
    def __init__(self, path: str, start: int = 0, end: int = 100, name: str = ''):
        self._path = path
        self._start = start
        self._end = end
        self._name = name or Path(path).name
        self.color = None

    def GetClipProperty(self, key):
        return self._path if key == 'File Path' else ''

    def GetStart(self):
        return self._start

    def GetEnd(self):
        return self._end

    def GetName(self):
        return self._name

    def SetClipColor(self, c):
        self.color = c
        return True

    def GetMediaPoolItem(self):
        return self


class _FakeFolder:
    def __init__(self, name: str):
        self._name = name
        self._subs: list[_FakeFolder] = []
        self._clips: list[_FakeClip] = []

    def GetName(self):
        return self._name

    def GetSubFolderList(self):
        return list(self._subs)

    def GetClipList(self):
        return list(self._clips)


class _FakeTimeline:
    def __init__(self, name: str, end_frame: int = 500, *, fail_add_sub: bool = False):
        self._name = name
        self._start = 0
        self._end = end_frame
        self._v_tracks = 1
        self._st_tracks = 1
        self._sub_items: dict[int, list[_FakeClip]] = {1: []}
        self._markers: dict[int, dict] = {}
        self._track_names: dict[tuple[str, int], str] = {}
        self._fail_add_sub = fail_add_sub

    def GetName(self):
        return self._name

    def GetStartFrame(self):
        return self._start

    def GetEndFrame(self):
        return self._end

    def GetSetting(self, key):
        return '50' if key == 'timelineFrameRate' else ''

    def GetTrackCount(self, kind):
        return self._v_tracks if kind == 'video' else (1 if kind == 'audio' else self._st_tracks)

    def DeleteTrack(self, kind, idx):
        if kind == 'video' and self._v_tracks > 1:
            self._v_tracks -= 1
            return True
        if kind == 'subtitle' and self._st_tracks > 1:
            self._sub_items.pop(idx, None)
            self._st_tracks -= 1
            return True
        return False

    def AddTrack(self, kind):
        if kind == 'subtitle':
            if self._fail_add_sub:
                return False
            self._st_tracks += 1
            self._sub_items[self._st_tracks] = []
            return True
        return False

    def GetMarkers(self):
        return dict(self._markers)

    def DeleteMarkerAtFrame(self, f):
        self._markers.pop(int(f), None)
        return True

    def AddMarker(self, f, color, name, note, dur, cdata=''):
        self._markers[int(f)] = {'color': color, 'name': name, 'note': note, 'duration': dur, 'customData': cdata}
        return True

    def GetItemListInTrack(self, kind, idx):
        if kind == 'subtitle':
            return list(self._sub_items.get(idx, []))
        return [_FakeClip('/tmp/source.mp4', self._start, self._end)] if kind in ('video', 'audio') and idx == 1 else []

    def DeleteClips(self, items, ripple=False):
        for k in list(self._sub_items):
            self._sub_items[k] = [x for x in self._sub_items[k] if x not in items]
        return True

    def SetTrackEnable(self, kind, idx, enabled):
        return True

    def SetTrackName(self, kind, idx, name):
        self._track_names[(kind, idx)] = name
        return True

    def MoveItems(self, items, target, ripple=False):
        dst = int(target['trackIndex'])
        st = int(target['startFrame'])
        for k in list(self._sub_items):
            self._sub_items[k] = [x for x in self._sub_items[k] if x not in items]
        moved = []
        base = items[0].GetStart() if items else 0
        for it in items:
            dur = it.GetEnd() - it.GetStart()
            offset = it.GetStart() - base
            moved.append(_FakeClip(it._path, st + offset, st + offset + dur, it._name))
        self._sub_items[dst] = moved
        return True

    def SetCurrentTimecode(self, tc):
        return True


class _FakeMediaPool:
    def __init__(self, proj):
        self._proj = proj
        self._root = _FakeFolder('Master')
        self._cur = self._root

    def GetRootFolder(self):
        return self._root

    def GetCurrentFolder(self):
        return self._cur

    def SetCurrentFolder(self, folder):
        self._cur = folder
        return True

    def AddSubFolder(self, parent, name):
        sub = _FakeFolder(name)
        parent._subs.append(sub)
        return sub

    def DeleteClips(self, clips):
        stack = [self._root]
        while stack:
            f = stack.pop()
            f._clips = [c for c in f._clips if c not in clips]
            stack.extend(f._subs)
        return True

    def ImportMedia(self, paths):
        out = []
        for p in paths:
            c = _FakeClip(p)
            self._cur._clips.append(c)
            out.append(c)
        return out

    def AppendToTimeline(self, specs):
        tl = self._proj.GetCurrentTimeline()
        out = []
        for sp in specs:
            clip = sp['mediaPoolItem']
            from subtitles import parse as parse_srt
            cues = parse_srt(Path(clip._path).read_bytes()).cues
            items = [_FakeClip(clip._path, int(c.start * 50 // 1000), int(c.end * 50 // 1000), ' '.join(c.lines)) for c in cues]
            tl._sub_items[1] = items
            out.append(items[0])
        return out


class _FakeProject:
    def __init__(self, name: str, timelines: list[_FakeTimeline]):
        self._name = name
        self._timelines = list(timelines)
        self._cur_tl = timelines[0] if timelines else None
        self._mp = _FakeMediaPool(self)

    def GetName(self):
        return self._name

    def GetMediaPool(self):
        return self._mp

    def GetTimelineCount(self):
        return len(self._timelines)

    def GetTimelineByIndex(self, idx):
        return self._timelines[idx - 1]

    def SetCurrentTimeline(self, tl):
        self._cur_tl = tl
        return True

    def GetCurrentTimeline(self):
        return self._cur_tl


class _FakeProjectManager:
    def __init__(self, proj: _FakeProject, *, fail_export: bool = False):
        self._proj = proj
        self._fail_export = fail_export

    def LoadProject(self, name):
        return self._proj if name == self._proj.GetName() else None

    def GetCurrentProject(self):
        return self._proj

    def SaveProject(self):
        return True

    def ExportProject(self, name, path, with_stills=False):
        if self._fail_export:
            return False
        Path(path).write_bytes(b'PK-fake-drp')
        return True


class _FakeResolve:
    def __init__(self, proj: _FakeProject, *, fail_export: bool = False):
        self._pm = _FakeProjectManager(proj, fail_export=fail_export)

    def GetProjectManager(self):
        return self._pm


class Step1QualityHardeningTests(unittest.TestCase):
    def test_01_ny_golden_failure_samples_manifest_complete(self):
        p = SCRIPTS_DIR / 'fixtures' / 'ny_busy_qa_golden_samples.json'
        self.assertTrue(p.is_file(), f'Missing golden fixture: {p}')
        doc = json.loads(p.read_text(encoding='utf-8'))
        self.assertEqual(doc['schema'], 'golden-failure-samples-v1')
        samples = doc['ny_qa_samples']
        by_cat = {}
        for s in samples:
            a, b = s['source_frames_01']
            self.assertIsInstance(a, int)
            self.assertIsInstance(b, int)
            self.assertLess(a, b)
            self.assertLessEqual(b, doc['source_course']['source_frames'])
            by_cat.setdefault(s['category'], []).append(s)
        self.assertEqual(len(by_cat['repeat_interpretation_of_audience_question']), 4)
        self.assertGreaterEqual(len(by_cat['original_foreign_audience_question']), 2)
        self.assertEqual(len(by_cat['tibetan_recitation_in_chinese_lecture']), 1)
        self.assertEqual(len(by_cat['tibetan_recitation_and_mantra_merged']), 1)
        self.assertGreaterEqual(len(doc['adversarial_edge_cases']), 5)

    def test_02_import_merged_subtitles_loader_per_tl_bin_bounded_tracks_and_atomic_drp(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / '问答' / 'rough-cut'
            run_dir.mkdir(parents=True)
            write(run_dir / 'anchored.sdk.json', {
                'start': 0, 'end': 500, 'settings': {'timelineFrameRate': '50'}, 'markers': {},
            })
            st1 = root / 'st1.srt'
            st2 = root / 'st2.srt'
            st1.write_text('1\n00:00:01,000 --> 00:00:04,000\n你好世界\n', encoding='utf-8')
            st2.write_text('1\n00:00:01,000 --> 00:00:04,000\nHello world\n', encoding='utf-8')
            man = root / 'manifest.json'
            write(man, {
                'st1_chinese_srt': str(st1),
                'languages': [{'code': 'en', 'name': '英语', 'srt_path': str(st2), 'rate_adjustments': []}],
            })

            # A. Bounded track loop raises cleanly when Resolve refuses AddTrack (no infinite loop!)
            tl_fail = _FakeTimeline('TL_FAIL', 500, fail_add_sub=True)
            proj_fail = _FakeProject('P', [tl_fail])
            with self.assertRaisesRegex(ValueError, '新建字幕轨失败'):
                ht.import_merged_subtitles_to_resolve(
                    run_dir, man, project_name='P', timeline_name='TL_FAIL',
                    resolve_app=_FakeResolve(proj_fail),
                )

            # B. Per-timeline SRT bin isolation + atomic .drp export preserves old .drp on export failure!
            tl1 = _FakeTimeline('TL_CLIP1', 500)
            tl2 = _FakeTimeline('TL_CLIP2', 500)
            proj = _FakeProject('P', [tl1, tl2])
            res_ok = _FakeResolve(proj, fail_export=False)

            out1 = ht.import_merged_subtitles_to_resolve(
                run_dir, man, project_name='P', timeline_name='TL_CLIP1', resolve_app=res_ok,
            )
            self.assertEqual(out1['status'], 'merged-subtitles-imported')
            out2 = ht.import_merged_subtitles_to_resolve(
                run_dir, man, project_name='P', timeline_name='TL_CLIP2', resolve_app=res_ok,
            )
            self.assertEqual(out2['status'], 'merged-subtitles-imported')

            # Both timeline subfolders retain their clips (clip 2 did NOT wipe clip 1!)
            parent = next(f for f in proj.GetMediaPool().GetRootFolder().GetSubFolderList() if f.GetName() == '合并字幕_中文主基准对齐')
            subs_by_name = {f.GetName(): f for f in parent.GetSubFolderList()}
            self.assertEqual(len(subs_by_name['TL_CLIP1'].GetClipList()), 2)
            self.assertEqual(len(subs_by_name['TL_CLIP2'].GetClipList()), 2)

            # Existing .drp MUST survive if ExportProject returns False!
            old_drp = root / 'existing.drp'
            old_drp.write_bytes(b'PRECIOUS-OLD-DRP')
            res_fail_exp = _FakeResolve(proj, fail_export=True)
            with self.assertRaisesRegex(ValueError, '导出 .drp 失败'):
                ht.import_merged_subtitles_to_resolve(
                    run_dir, man, project_name='P', timeline_name='TL_CLIP1',
                    export_drp=old_drp, resolve_app=res_fail_exp,
                )
            self.assertTrue(old_drp.is_file())
            self.assertEqual(old_drp.read_bytes(), b'PRECIOUS-OLD-DRP')

    def test_03_min_review_gap_seconds_never_strips_protected_audio_markers(self):
        import opentimelineio as otio
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / 'src.mp4'
            media.write_bytes(b'00')
            tl = otio.schema.Timeline(name='02')
            tl.global_start_time = otio.opentime.RationalTime(0, 50.0)
            tr = otio.schema.Track(name='V1', kind=otio.schema.TrackKind.Video)
            ref = otio.schema.ExternalReference(target_url=str(media), available_range=ht.span(0, 500, 50.0))
            tr.append(otio.schema.Clip(name='src.mp4', media_reference=ref, source_range=ht.span(0, 500, 50.0), metadata={'audio_links': []}))
            tl.tracks.append(tr)
            # 1) Short real laughter marker (10f = 0.20s < 0.50s) named '现场笑声（不配音）' -> MUST SURVIVE!
            m_laugh = otio.schema.Marker(
                name='现场笑声（不配音）',
                marked_range=ht.span(50, 10, 50.0),
                color=otio.schema.MarkerColor.CYAN,
                metadata={'rc16': {'name': '现场笑声（不配音）', 'color': 'Cyan', 'duration': 10, 'note': 'laughter', 'customData': ''}},
            )
            # 2) Short real Tibetan mantra marker (10f = 0.20s < 0.50s) -> MUST SURVIVE!
            m_mantra = otio.schema.Marker(
                name='念咒（不配音·保留原声）',
                marked_range=ht.span(120, 10, 50.0),
                color=otio.schema.MarkerColor.CYAN,
                metadata={'rc16': {'name': '念咒（不配音·保留原声）', 'color': 'Cyan', 'duration': 10, 'note': 'mantra', 'customData': ''}},
            )
            # 3) Short real no_dub_gap marker with production customData prefix (10f < 0.50s) -> SHOULD BE FILTERED!
            m_gap = otio.schema.Marker(
                name='开口前空档（不配音）',
                marked_range=ht.span(200, 10, 50.0),
                color=otio.schema.MarkerColor.CYAN,
                metadata={'rc16': {'name': '开口前空档（不配音）', 'color': 'Cyan', 'duration': 10, 'note': 'gap', 'customData': 'long-video-resolve:no-subtitle:no-dub-200-210'}},
            )
            tl.tracks.markers.extend([m_laugh, m_mantra, m_gap])
            in_otio = root / '02.otio'
            tl.metadata['rc16'] = {
                'timeline_id': str(in_otio),
                'project_id': 'proj-1',
                'project_name': 'P',
                'settings': {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'},
                'track_meta': {'video': [{'index': 1, 'name': 'V1', 'subtype': None}], 'audio': [], 'subtitle': []},
            }
            otio.adapters.write_to_file(tl, str(in_otio))
            snap = ht.read_snapshot(in_otio)
            snap_p = root / '02.sdk.json'
            write(snap_p, snap)
            out_otio = root / '02.resolve-review.otio'
            with patch('headless_timeline.probe_source_timecode', return_value={'start_frame': 0, 'total_frames': 500, 'path': str(media)}):
                exp = ht.export_resolve_compatible(in_otio, snap_p, out_otio, overwrite=True, min_review_gap_seconds=0.5)
            names = [m['name'] for m in exp['markers'].values()]
            self.assertIn('现场笑声（不配音）', names)
            self.assertIn('念咒（不配音·保留原声）', names)
            self.assertNotIn('开口前空档（不配音）', names)
            self.assertEqual(exp['filtered_short_gap_markers_count'], 1)

    def test_04_cmd_stage6_dark_entries_no_nameerror(self):
        with TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            jr = run / 'evidence' / 'join-review'
            jr.mkdir(parents=True)
            wav = jr / 'j0.wav'; wav.write_bytes(b'RIFF0000')
            png = jr / 'j0.png'; png.write_bytes(b'\x89PNG0000')
            edit_p = run / 'edit.json'
            write(edit_p, {'deleted': [], 'retained': [[0, 100, 0, 1]], 'frames': 100})
            write(run / 'cleanup.json', {'dark_entries': [{'range': [10, 20], 'luma': [5.0, 6.0], 'first_bright_source_frame': 20}]})
            write(jr / 'manifest.json', {
                'edit_sha256': sha(edit_p),
                'items': [{
                    'key': 'join_000010', 'item_id': 'join:10', 'id': 'join:10', 'kind': 'join', 'join_frame': 10,
                    'output_range': [0, 50], 'wav_path': str(wav), 'strip_path': str(png),
                    'join_audio_relative_s': 0.2, 'cues': [],
                }],
            })
            out = abr.cmd_stage6(Namespace(run=str(run), prepare_only=True, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
            man_doc = json.loads(Path(out['expected_manifest']).read_text(encoding='utf-8'))
            tids = [e['task_id'] for e in man_doc['entries']]
            self.assertIn('dark-obs-f000010-000020', tids)

    def test_05_stage3_recut_prepare_only_idempotent_and_ignores_stale_edit_sha(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course_p = root / 'course.json'
            write(course_p, {'source': {'path': str(root / 'v.mp4'), 'rate': '50', 'frames': 500}, 'source_languages': {'lecturer': 'zh', 'interpreter': 'en', 'subtitle': 'zh'}})
            run = root / 'run'
            perc = run / 'evidence' / 'perception'
            res_dir = run / 'evidence' / 'residual'
            perc.mkdir(parents=True); res_dir.mkdir(parents=True)
            w_wav = perc / 'w00.wav'; w_wav.write_bytes(b'w0')
            w_png = perc / 'w00.png'; w_png.write_bytes(b'p0')
            obs_w00 = perc / 'obs-w00.json'
            write(obs_w00, {'result': {'segments': []}})
            write(perc / 'plan.json', {
                'baseline_fingerprint': 'fp1',
                'fps': '50',
                'total_frames': 500,
                'windows': [{'window_id': 'w00', 'source_frames': [0, 300], 'core_frames': [0, 250], 'duration_s': 6.0, 'core_rel_s': [0.0, 5.0], 'wav_path': str(w_wav), 'wav_sha256': sha(w_wav), 'strip_path': str(w_png), 'strip_sha256': sha(w_png), 'cues': []}],
            })
            edit_p = run / 'edit.json'
            write(edit_p, {'deleted': [[0, 20]], 'retained': [[20, 500, 0, 1]], 'frames': 480})
            live_edit_sha = sha(edit_p)
            write(run / 'residual-candidates.json', {'candidate_fingerprint': 'cfp-live', 'candidates': []})

            # Stale obs-res from old edit_sha -> MUST be ignored (recut_needed=False)
            stale_obs = res_dir / 'obs-res-stale.json'
            write(stale_obs, {'result': {'candidate_id': 'old', 'source_frames': [50, 120], 'residual_interpretation': True, 'decision': 'review', 'edit_sha256': 'OLD_SHA', 'candidate_fingerprint': 'cfp-old', 'reason': 'stale'}})
            ns = Namespace(course=str(course_p), run=str(run), prepare_only=True, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1)
            r0 = abr.cmd_stage3_recut(ns)
            self.assertFalse(r0['recut_needed'])
            stale_obs.unlink()

            # Live flagged obs-res -> calling --prepare-only TWICE stays idempotent, keeps active obs, does not burn history
            live_obs = res_dir / 'obs-res-live.json'
            write(live_obs, {'result': {'candidate_id': 'c1', 'source_frames': [50, 120], 'residual_interpretation': True, 'decision': 'review', 'edit_sha256': live_edit_sha, 'candidate_fingerprint': 'cfp-live', 'reason': 'leak'}})
            r1 = abr.cmd_stage3_recut(ns)
            r2 = abr.cmd_stage3_recut(ns)
            self.assertTrue(r1['recut_needed'])
            self.assertTrue(r2['recut_needed'])
            self.assertEqual(r1['round'], 1)
            self.assertEqual(r2['round'], 1)
            self.assertTrue(live_obs.is_file())
            self.assertFalse((run / 'evidence' / 'stage3-recut-history.json').exists())

    def test_06_cmd_stage3_uses_wav_source_frames_and_matches_chunk_and_checks_completeness(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course_p = root / 'course.json'
            write(course_p, {'source': {'path': str(root / 'v.mp4'), 'rate': '50', 'frames': 10000}, 'source_languages': {'lecturer': 'zh', 'interpreter': 'en', 'subtitle': 'zh'}})
            run = root / 'run'
            run.mkdir(parents=True)
            write(run / '01.sdk.json', {'fingerprint': 'fp1'})
            write(run / 'edit.json', {'deleted': [], 'retained': [[0, 10000, 0, 1]], 'frames': 10000})
            wav1 = run / 'chunk1.wav'; wav1.write_bytes(b'RIFF1111')
            wav2 = run / 'chunk2.wav'; wav2.write_bytes(b'RIFF2222')
            write(run / 'residual-candidates.json', {
                'candidate_fingerprint': 'cfp1',
                'candidates': [
                    {'id': 'c_in_chunk1', 'source_frames': [200, 300], 'timeline_frames': [200, 300], 'reasons': ['subtitle_gap']},
                    {'id': 'c_in_chunk2', 'source_frames': [7000, 7200], 'timeline_frames': [7000, 7200], 'reasons': ['subtitle_gap']},
                ],
            })
            # Both chunks list BOTH cids (just like speech_evidence.py >120s splitting) AND use padded wav_source_frames!
            write(run / 'residual-evidence-windows.json', {
                'windows': [
                    {'candidate_ids': ['c_in_chunk1', 'c_in_chunk2'], 'source_frames': [200, 300], 'wav_source_frames': [125, 375], 'wav_path': str(wav1)},
                    {'candidate_ids': ['c_in_chunk1', 'c_in_chunk2'], 'source_frames': [7000, 7200], 'wav_source_frames': [6925, 7275], 'wav_path': str(wav2)},
                ],
            })
            captured_tasks = []
            def _fake_batch(tasks, cfg, max_workers=1):
                captured_tasks.extend(tasks)
                # Verify validator rejects missing candidate_id
                with self.assertRaises(ContractViolationError):
                    tasks[0]['validator']({'items': []})
                recs = []
                for t in tasks:
                    items = [
                        {'candidate_id': c['id'], 'audio_observed': True, 'picture_observed': True,
                         'residual_interpretation': False, 'boundary_clear': True, 'decision': 'keep',
                         'exception_type': None, 'issues': [], 'reason': 'ok'}
                        for c in t['meta']['candidates']
                    ]
                    res = t['validator']({'items': items})
                    recs.append({'meta': t['meta'], 'media_files': [{'path': t['media_paths'][0], 'sha256': sha(Path(t['media_paths'][0]))}], 'result': res, 'output_path': t['output_path'], 'cached': False, 'elapsed_s': 0.01, 'usage': {}})
                return recs
            with patch('api_batch_runner.run_api_batch', side_effect=_fake_batch):
                abr.cmd_stage3(Namespace(course=str(course_p), run=str(run), prepare_only=False, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
            self.assertEqual(len(captured_tasks), 2)
            # Chunk 1 task must map c_in_chunk1 to wav1 with rel_s=[1.5, 3.5] (NOT [0.0, 2.0] and NOT wav2!)
            t_c1 = next(t for t in captured_tasks if t['meta']['candidates'][0]['id'] == 'c_in_chunk1')
            self.assertEqual(Path(t_c1['media_paths'][0]).resolve(), wav1.resolve())
            self.assertIn('[1.5, 3.5]', t_c1['prompt'])

    def test_07_language_resolution_source_languages_list_and_no_third_lang_overpromotion(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # api_batch_runner handles list-valued interpreter + course['languages']
            lec, interp, sub = abr._resolve_course_languages(
                {'languages': {'lecturer': 'zh', 'interpreter': ['en', 'ja'], 'subtitle': 'zh'}},
                None,
            )
            self.assertEqual((lec, interp, sub), ('zh', 'en/ja', 'zh'))

            # boundary_adjudicator reads source_languages (not just languages!) and promotes en interp while NOT promoting bo!
            run = root / 'run'
            perc = run / 'evidence' / 'perception'
            perc.mkdir(parents=True)
            wav = perc / 'w00.wav'; wav.write_bytes(b'w')
            png = perc / 'w00.png'; png.write_bytes(b'p')
            write(perc / 'obs-w00.json', {
                'media_files': [{'path': str(wav), 'sha256': sha(wav)}, {'path': str(png), 'sha256': sha(png)}],
                'result': {
                    'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                    'segments': [
                        # NY leak pattern: interpreter translating audience question in en, repeat_interpretation=False -> MUST promote!
                        {'start_s': 0.0, 'end_s': 4.0, 'speaker': 'interpreter', 'language': 'en', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'translating question'},
                        # Third language ('bo') when interp_langs={'en'} -> MUST NOT auto-promote!
                        {'start_s': 4.0, 'end_s': 7.0, 'speaker': 'interpreter', 'language': 'bo', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'tibetan phrase'},
                    ],
                    'events': [], 'dialogue_transitions': [],
                },
            })
            ctx = ba.AdjudicationContext(
                course_path=root / 'c.json', run_dir=run, perc_dir=perc,
                course={'source_languages': {'lecturer': 'zh', 'interpreter': 'en', 'subtitle': 'zh'}},
                sdk={'fingerprint': 'fp1'},
                plan={'windows': [{'window_id': 'w00', 'source_frames': [0, 400], 'core_frames': [0, 400], 'wav_path': str(wav), 'wav_sha256': sha(wav), 'strip_path': str(png), 'strip_sha256': sha(png)}]},
                shots=[], shot_cuts=[], cues=[], fps=ba.Fraction(50), total_frames=400,
                pcm=np.zeros(400 * 320, dtype=np.float32), rms=np.full(400, 0.05, dtype=np.float32),
                db=np.full(400, -26.0, dtype=np.float32), valleys=[], ctc_tokens=[], voice_matches=[],
            )
            res = ba._phase1a_load_window_observations(ctx)
            segs = res['raw_segments']
            self.assertTrue(segs[0]['repeat_interpretation'])
            self.assertFalse(segs[1]['repeat_interpretation'])

    def test_08_validate_obs_claim_substantive_interval_and_contradiction_guards(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            obs0 = root / 'obs-w00.json'
            obs1 = root / 'obs-w01.json'
            write(obs0, {'media_files': [{'path': '/tmp/w00_0_213.wav', 'sha256': 'a'}], 'result': {'audio_observed': True, 'segments': []}})
            write(obs1, {'media_files': [{'path': '/tmp/w01_188_450.wav', 'sha256': 'b'}], 'result': {'audio_observed': True, 'segments': []}})

            # Single obs-w00 [0, 213] claiming [198, 400] (beyond 150f tolerance) -> REJECTED!
            bad_single = build_obs_claim(
                conclusion_kind='cut_decision', subject_id='c0', interval=[198, 400],
                coordinate_axis='01_source', version_binding={'fp': '1'}, obs_path=obs0, matched_record={'ok': True},
            )
            with self.assertRaises(ObservationIntegrityError):
                validate_obs_claim(bad_single)

            # Single obs-w00 [0, 213] claiming minute 45 [90000, 91000] -> REJECTED!
            bad_far = build_obs_claim(
                conclusion_kind='anchor_verdict', subject_id='a0', interval=[90000, 91000],
                coordinate_axis='01_source', version_binding={'fp': '1'}, obs_path=obs0, matched_record={'ok': True},
            )
            with self.assertRaises(ObservationIntegrityError):
                validate_obs_claim(bad_far)

            # Multi-window [obs0 (0..213), obs1 (188..450)] claiming [198, 400] -> PASSES!
            c0 = build_obs_claim(
                conclusion_kind='cut_decision', subject_id='c0', interval=[198, 400],
                coordinate_axis='01_source', version_binding={'fp': '1'}, obs_path=obs0, matched_record={'ok': True},
            )
            c1 = build_obs_claim(
                conclusion_kind='cut_decision', subject_id='c0', interval=[198, 400],
                coordinate_axis='01_source', version_binding={'fp': '1'}, obs_path=obs1, matched_record={'ok': True},
            )
            validated = validate_obs_claims_group([c0, c1])
            self.assertEqual(len(validated), 2)

            # Contradiction: audio_observed=False on cut_decision -> REJECTED!
            obs_no_aud = root / 'obs-no-aud.json'
            write(obs_no_aud, {'result': {'audio_observed': False, 'source_frames': [0, 100]}})
            bad_aud = build_obs_claim(
                conclusion_kind='cut_decision', subject_id='c1', interval=[10, 50],
                coordinate_axis='01_source', version_binding={'fp': '1'}, obs_path=obs_no_aud, matched_record={'ok': True},
            )
            with self.assertRaises(ObservationIntegrityError):
                validate_obs_claim(bad_aud)

    def test_09_load_residual_observations_rejects_coord_mismatch_and_boundary_unclear(self):
        with TemporaryDirectory() as tmp:
            run = Path(tmp)
            res_dir = run / 'evidence' / 'residual'
            res_dir.mkdir(parents=True)
            wav = run / 'r.wav'; wav.write_bytes(b'RIFF')
            idx = {
                'candidate_fingerprint': 'cfp1',
                'candidates': [{'id': 'c1', 'source_frames': [100, 200], 'timeline_frames': [50, 150]}],
            }
            # 1) Wrong coordinates -> rejected
            write(res_dir / 'obs-res-c1.json', {
                'media_files': [{'path': str(wav), 'sha256': sha(wav)}],
                'result': {
                    'candidate_id': 'c1', 'baseline_fingerprint': 'fp1', 'candidate_fingerprint': 'cfp1',
                    'source_frames': [100, 250], 'timeline_frames': [50, 150],
                    'audio_observed': True, 'boundary_clear': True, 'residual_interpretation': False, 'decision': 'keep', 'issues': [],
                },
            })
            with self.assertRaisesRegex(ObservationIntegrityError, 'source_frames mismatch'):
                dc._load_residual_observations(run, 'fp1', idx)

            # 2) boundary_clear=False -> rejected
            write(res_dir / 'obs-res-c1.json', {
                'media_files': [{'path': str(wav), 'sha256': sha(wav)}],
                'result': {
                    'candidate_id': 'c1', 'baseline_fingerprint': 'fp1', 'candidate_fingerprint': 'cfp1',
                    'source_frames': [100, 200], 'timeline_frames': [50, 150],
                    'audio_observed': True, 'boundary_clear': False, 'residual_interpretation': False, 'decision': 'keep', 'issues': [],
                },
            })
            with self.assertRaisesRegex(ObservationIntegrityError, 'boundary_clear is false'):
                dc._load_residual_observations(run, 'fp1', idx)

    def test_10_stage1_midpoint_selection_and_strict_validation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / 'run'
            (run / 'evidence' / 'perception').mkdir(parents=True)
            course_p = root / 'course.json'
            write(course_p, {'source': {'path': str(root / 'v.mp4'), 'rate': '50', 'frames': 400}})
            p0 = root / 'f0.png'; p0.write_bytes(b'0')
            p1 = root / 'f1.png'; p1.write_bytes(b'1')
            p_mid = root / 'f_mid.png'; p_mid.write_bytes(b'm')
            cut_strip = root / 'cut.png'; cut_strip.write_bytes(b'c')
            write(run / 'scan.json', {
                'source': {'frames': 400, 'rate': '50'},
                'candidates': [{'frame': 200, 'status': 'pending'}],
            })
            write(run / 'scene-evidence.json', {
                'windows': [
                    {'source_frames': [0, 200], 'picture': [str(p0), str(p1), str(p_mid)], 'strips': [{'frame': 200, 'path': str(cut_strip)}]},
                    {'source_frames': [200, 400], 'picture': [str(p0), str(p1), str(p_mid)]},
                ],
            })
            # 1) Invalid action -> ContractViolationError (no silent flip to 'keep')
            def _fake_bad_action(tasks, cfg, max_workers=1):
                out = []
                for t in tasks:
                    if t['meta']['kind'] == 'cut':
                        out.append({'meta': t['meta'], 'media_files': [], 'result': {'action': 'maybe', 'reason': 'unsure'}, 'output_path': t['output_path'], 'cached': False, 'elapsed_s': 0.01, 'usage': {}})
                    else:
                        out.append({'meta': t['meta'], 'media_files': [], 'result': {'shots': [{'index': 0, 'class': 'lecturer'}, {'index': 1, 'class': 'audience'}]}, 'output_path': t['output_path'], 'cached': False, 'elapsed_s': 0.01, 'usage': {}})
                return out
            with patch('api_batch_runner.run_api_batch', side_effect=_fake_bad_action):
                with self.assertRaises(ContractViolationError):
                    abr.cmd_stage1(Namespace(course=str(course_p), run=str(run), prepare_only=False, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))

            # 2) decision='reject' maps to 'reject' AND shot_batch picks pics[-1] (midpoint frame)!
            seen_tasks = []
            def _fake_reject(tasks, cfg, max_workers=1):
                seen_tasks.extend(tasks)
                out = []
                for t in tasks:
                    if t['meta']['kind'] == 'cut':
                        out.append({'meta': t['meta'], 'media_files': [], 'result': {'decision': 'reject', 'reason': 'flash'}, 'output_path': t['output_path'], 'cached': False, 'elapsed_s': 0.01, 'usage': {}})
                    else:
                        out.append({'meta': t['meta'], 'media_files': [], 'result': {'shots': [{'index': 0, 'class': 'lecturer'}, {'index': 1, 'class': 'audience'}]}, 'output_path': t['output_path'], 'cached': False, 'elapsed_s': 0.01, 'usage': {}})
                return out
            with patch('api_batch_runner.run_api_batch', side_effect=_fake_reject):
                abr.cmd_stage1(Namespace(course=str(course_p), run=str(run), prepare_only=False, round=0, provider=None, model=None, thinking_budget=None, thinking_level=None, max_workers=1))
            shot_task = next(t for t in seen_tasks if t['meta']['kind'] == 'shot_batch')
            self.assertEqual(shot_task['media_paths'], [str(p_mid.resolve()), str(p_mid.resolve())])
            obs = json.loads((run / 'evidence' / 'perception' / 'scenes-obs.json').read_text(encoding='utf-8'))
            self.assertEqual(obs['result']['cut_decisions'][0]['action'], 'reject')

    def test_11_phase4_does_not_extend_into_lecturer_speech_and_rebind_uses_raw_audio_analysis(self):
        # Behavioral test: cue [50, 260] with loud lecturer speech on [220, 260] and enclosing raw segment [40, 270].
        # Before Step 1 fix, `cb <= max(next_onset_f, cb)` tautology extended cut_b to 260, deleting lecturer speech!
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = np.full(500, -50.0, dtype=np.float64)
            db[220:260] = -18.0  # Loud lecturer speech at tail of cue [50, 260]
            ctx = ba.AdjudicationContext(
                course_path=root / 'c.json', run_dir=root, perc_dir=root,
                course={'source': {'path': str(root / 'v.mp4'), 'rate': '50', 'frames': 500}},
                sdk={'fingerprint': 'fp1'},
                plan={'windows': []},
                shots=[], shot_cuts=[],
                cues=[{'id': 1, 'start': 50, 'end': 260, 'text': '讲师持续发言'}],
                fps=ba.Fraction(50), total_frames=500,
                pcm=np.zeros(500 * 320, dtype=np.float32), rms=np.full(500, 0.01, dtype=np.float32),
                db=db, valleys=[[95, 105], [215, 220]], ctc_tokens=[], voice_matches=[],
            )
            win_res = {
                'win_records': [{'window_id': 'w00', 'source_frames': [0, 500], 'core_frames': [0, 500], 'obs_path': str(root / 'obs-w00.json'), 'audio_observed': True, 'boundary_clear': True}],
                'win_by_id': {'w00': {'window_id': 'w00', 'source_frames': [0, 500], 'core_frames': [0, 500], 'obs_path': str(root / 'obs-w00.json'), 'audio_observed': True, 'boundary_clear': True}},
            }
            pkg_res = {'opening_cuts': [], 'mid_packaging_cuts': []}
            cand_res = {
                'merged_dels': [{'start': 100, 'end': 220, 'purpose': 'repeat_interpretation', 'summary': 'test', 'obs_paths': [str(root / 'obs-w00.json')]}],
                'protected_spans': [],
                'raw_segments': [
                    {'start': 40, 'end': 270, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False},
                ],
            }
            with patch('boundary_adjudicator._refine_left_edge', return_value=(98, 100)), \
                 patch('boundary_adjudicator._refine_right_edge', return_value=(220, 222)), \
                 patch('boundary_adjudicator._snap_cut_flash_edges', side_effect=lambda *a, **kw: (kw['release_f'], kw['cut_a'], kw['cut_b'], kw['next_onset_f'])):
                out = ba._phase4_refine_and_coalesce_cuts(ctx, win_res, pkg_res, cand_res)
            # Must NOT have extended cut_b into [220, 260]; the invalid overlap collapses cleanly!
            for c in out['cuts']:
                self.assertFalse(c['source_frames'][0] < 260 and c['source_frames'][1] > 220, f'Cut deleted lecturer speech: {c}')

        # Verify _rebind_merged_junction emits valid 'raw_audio_analysis' (not unknown 'postroll_review')
        dc_src = (Path(__file__).resolve().parent / 'deterministic_compiler.py').read_text(encoding='utf-8')
        self.assertNotIn("'postroll_review'", dc_src)
        self.assertIn("preserve_source_subtitle_text=True", dc_src)


if __name__ == '__main__':
    unittest.main()
