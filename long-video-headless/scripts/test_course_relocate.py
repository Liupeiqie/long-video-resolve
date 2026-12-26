"""Tests for D.2 course_relocate.py (9-step DAG, 3 distinct snapshot fingerprints, multi-OTIO, crash recovery, external-CWD preflight)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import opentimelineio as otio

import course_plan as cp
import course_relocate as cr
import course_runner as runner
from headless_timeline import read_snapshot
from resolve_revision import fingerprint, source_identity
import scene_detection as sd


def _make_tiny_video(path: Path) -> Path:
    subprocess.run([
        'ffmpeg', '-nostdin', '-v', 'error', '-y',
        '-f', 'lavfi', '-i', 'color=c=blue:s=320x180:r=25:d=1.0',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1.0',
        '-ac', '2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
        str(path),
    ], check=True, timeout=30)
    return path


def _make_rc16_otio(path: Path, video_path: Path, project_id: str, frames: int = 25, marker_name: str | None = None) -> dict:
    tl = otio.schema.Timeline(name=path.stem)
    tl.global_start_time = otio.opentime.RationalTime(0, 25)
    tl.metadata['rc16'] = {
        'name': path.stem,
        'timeline_id': str(path.resolve()),
        'project_id': project_id,
        'settings': {'timelineFrameRate': '25'},
        'track_meta': {
            'video': [{'index': 1, 'name': 'V1', 'enabled': True}],
            'audio': [],
            'subtitle': [],
        },
        'start_frame': 0,
        'end_frame': frames,
    }
    tr = otio.schema.Track(name='V1', kind=otio.schema.TrackKind.Video)
    clip = otio.schema.Clip(
        name=video_path.name,
        media_reference=otio.schema.ExternalReference(target_url=str(video_path.resolve())),
        source_range=otio.opentime.TimeRange(
            otio.opentime.RationalTime(0, 25),
            otio.opentime.RationalTime(frames, 25),
        ),
    )
    clip.metadata['audio_links'] = []
    tr.append(clip)
    tl.tracks.append(tr)
    if marker_name:
        m = otio.schema.Marker(
            name=marker_name,
            marked_range=otio.opentime.TimeRange(otio.opentime.RationalTime(5, 25), otio.opentime.RationalTime(1, 25)),
            color=otio.schema.MarkerColor.BLUE,
        )
        m.metadata['rc16'] = {'name': marker_name, 'color': 'Blue', 'note': '', 'duration': 1, 'custom_data': ''}
        tl.tracks.markers.append(m)
    path.parent.mkdir(parents=True, exist_ok=True)
    otio.adapters.write_to_file(tl, str(path))
    snap = read_snapshot(path)
    return snap


def _make_shared_base_otio(path: Path, video_path: Path) -> None:
    tl = otio.schema.Timeline(name='shared-base-padded')
    tl.metadata['rc18_shared_base'] = {'base_group': 'padded', 'source': str(video_path.resolve())}
    tr = otio.schema.Track(name='V1', kind=otio.schema.TrackKind.Video)
    tr.append(otio.schema.Clip(
        name=video_path.name,
        media_reference=otio.schema.ExternalReference(target_url=str(video_path.resolve())),
        source_range=otio.opentime.TimeRange(otio.opentime.RationalTime(0, 25), otio.opentime.RationalTime(20, 25)),
    ))
    tr.append(otio.schema.Clip(
        name='black-pad',
        media_reference=otio.schema.GeneratorReference(generator_kind='SolidColor'),
        source_range=otio.opentime.TimeRange(otio.opentime.RationalTime(0, 25), otio.opentime.RationalTime(10, 25)),
    ))
    tl.tracks.append(tr)
    otio.adapters.write_to_file(tl, str(path))


def _write_json(path: Path, obj: dict) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    path.write_bytes(data)
    return cp.sha(path)


class CourseRelocateTests(unittest.TestCase):
    def _build_full_course_fixture(self, base_dir: Path) -> tuple[Path, Path, Path, Path]:
        src_dir = base_dir / 'media'
        src_dir.mkdir(parents=True)
        video = _make_tiny_video(src_dir / 'lecture.mp4')
        srt = src_dir / 'lecture.srt'
        srt.write_text('1\n00:00:00,000 --> 00:00:00,800\n你好世界\n', encoding='utf-8')

        proj_parent = base_dir / 'projects'
        proj_parent.mkdir()
        init_args = SimpleNamespace(
            root=proj_parent, video=video, srt=srt, date='2026-12-06',
            date_reference='unit-test', place='测试地', institution='测试院',
            title='搬迁测试课', content='演讲', interpretation='present', part=None, language='中文',
            lecturer_language=None, interpreter_language=None, subtitle_language=None,
        )
        course_p = cp.initialize(init_args, report=False)
        course_dir = course_p.parent
        manifest = cp.load(course_p)
        # Verify new course writes top-level source_video_sha256 without mutating manifest['source']
        self.assertEqual(manifest['source_video_sha256'], cp.sha(video))
        self.assertNotIn('sha256', manifest['source'])
        self.assertEqual(sd.probe(video.resolve()), manifest['source'])

        run_dir = course_dir / '临时' / '演讲' / 'rough-cut'
        run_dir.mkdir(parents=True, exist_ok=True)
        project_id = str(course_dir)
        course_sha = cp.sha(course_p)

        # Build scan.json & scenes.json
        scan_p = run_dir / 'scan.json'
        scan_sha = _write_json(scan_p, {'source': manifest['source'], 'candidates': []})
        _write_json(run_dir / 'reviews' / 'scenes.json', {'course_sha256': course_sha, 'scan_sha256': scan_sha, 'shots': []})
        scenes_sha = _write_json(run_dir / 'scenes.json', {'course_sha256': course_sha, 'scan_sha256': scan_sha, 'shots': []})

        # Build 3 DISTINCT snapshot fingerprints: 01.sdk.json (25f), 02.sdk.json (20f), anchored.sdk.json (20f + marker)
        snap01 = _make_rc16_otio(run_dir / '01.otio', video, project_id, frames=25)
        snap01_sha = _write_json(run_dir / '01.sdk.json', snap01)
        fp01 = snap01['fingerprint']

        snap02 = _make_rc16_otio(run_dir / '02.otio', video, project_id, frames=20)
        _write_json(run_dir / '02.sdk.json', snap02)
        fp02 = snap02['fingerprint']

        snap_anch = _make_rc16_otio(run_dir / '02.otio', video, project_id, frames=20, marker_name='主讲切换')
        snap_anch_sha = _write_json(run_dir / 'anchored.sdk.json', snap_anch)
        fp_anch = snap_anch['fingerprint']

        self.assertEqual(len({fp01, fp02, fp_anch}), 3, 'All 3 snapshot fingerprints must be distinct!')

        # Also add 03.otio + 03.sdk.json and rc18_shared_base padded OTIO
        snap03 = _make_rc16_otio(run_dir / '03.otio', video, project_id, frames=10)
        _write_json(run_dir / '03.sdk.json', snap03)
        _make_shared_base_otio(run_dir / 'shared-base-padded.otio', video)

        # Stage 2 obs + reviews/source-evidence + reviews/decisions.json + edit.json
        obs2_p = run_dir / 'evidence' / 'perception' / 'obs-w001.json'
        obs2_sha = _write_json(obs2_p, {'baseline_fingerprint': fp01, 'path': str(run_dir / '01.otio'), 'result': {'ok': True}})
        src_ev_p = run_dir / 'reviews' / 'source-evidence' / 'ev-1.json'
        src_ev_sha = _write_json(src_ev_p, {'baseline_fingerprint': fp01, 'obs_path': str(obs2_p), 'obs_sha256': obs2_sha})
        dec_sha = _write_json(run_dir / 'reviews' / 'decisions.json', {
            'course_sha256': course_sha, 'scenes_sha256': scenes_sha,
            'baseline_snapshot_sha256': snap01_sha, 'baseline_fingerprint': fp01,
            'evidence_files': {'ev-1': {'path': str(src_ev_p), 'sha256': src_ev_sha}},
        })
        edit_sha = _write_json(run_dir / 'edit.json', {
            'course_sha256': course_sha, 'scenes_sha256': scenes_sha,
            'decisions_sha256': dec_sha, 'baseline_snapshot_sha256': snap01_sha,
            'baseline_fingerprint': fp01, 'retained': [[0, 20]], 'frames': 20,
        })

        # Residual obs + proof
        res_obs_p = run_dir / 'evidence' / 'residual' / 'obs-res-001.json'
        res_obs_sha = _write_json(res_obs_p, {'baseline_fingerprint': fp01, 'candidate_fingerprint': fp_anch, 'edit_sha256': edit_sha})
        res_ev_p = run_dir / 'reviews' / 'residual-evidence-1' / 'res-1.json'
        _write_json(res_ev_p, {'obs_path': str(res_obs_p), 'obs_sha256': res_obs_sha})

        # Anchor obs + reviews/anchor-evidence + reviews/anchors.json + anchors.json + anchor-report.json
        anc_obs_p = run_dir / 'evidence' / 'anchors' / 'obs-anc-1.json'
        anc_obs_sha = _write_json(anc_obs_p, {'result': {'anchors': [5]}})
        anc_ev_p = run_dir / 'reviews' / 'anchor-evidence' / 'anchor-5.json'
        anc_ev_sha = _write_json(anc_ev_p, {
            'baseline_fingerprint': fp02,
            'native_observation': {'path': str(anc_obs_p), 'sha256': anc_obs_sha},
            'obs_claim': {
                'obs_path': str(anc_obs_p), 'obs_sha256': anc_obs_sha,
                'version_binding': {'baseline_fingerprint': fp02, 'edit_sha256': edit_sha},
            },
        })
        rev_anc_sha = _write_json(run_dir / 'reviews' / 'anchors.json', {
            'baseline_fingerprint': fp02, 'edit_sha256': edit_sha,
            'evidence_files': {'anchor-5': {'path': str(anc_ev_p), 'sha256': anc_ev_sha, 'baseline_fingerprint': fp02}},
        })
        _write_json(run_dir / 'anchors.json', {
            'baseline_fingerprint': fp02, 'edit_sha256': edit_sha,
            'evidence_files': {'anchor-5': {'path': str(anc_ev_p), 'sha256': anc_ev_sha, 'baseline_fingerprint': fp02}},
        })
        _write_json(run_dir / 'anchor-report.json', {
            'timeline_id': str(run_dir / '02.otio'),
            'candidate_fingerprint': fp_anch,
            'snapshot_sha256': snap_anch_sha,
            'review_sha256': rev_anc_sha,
        })

        # Finish evidence + reviews/finish.json + cleanup.json + source-readback.json + finish-report.json + state.json
        jr_obs_p = run_dir / 'evidence' / 'join-review' / 'obs-open.json'
        jr_obs_sha = _write_json(jr_obs_p, {'edit_sha256': edit_sha, 'result': {'ok': True}})
        fin_ev_p = run_dir / 'reviews' / 'finish-evidence' / 'fin-1.json'
        fin_ev_sha = _write_json(fin_ev_p, {'obs_path': str(jr_obs_p), 'obs_sha256': jr_obs_sha})
        rev_fin_sha = _write_json(run_dir / 'reviews' / 'finish.json', {
            'baseline_fingerprint': fp_anch, 'candidate_fingerprint': fp_anch, 'edit_sha256': edit_sha,
            'evidence_files': {'fin-1': {'path': str(fin_ev_p), 'sha256': fin_ev_sha}},
        })
        cleanup_sha = _write_json(run_dir / 'cleanup.json', {
            'timeline_id': str(run_dir / '02.otio'), 'fingerprint': fp_anch, 'dark_entries': [],
        })
        rb_sha = _write_json(run_dir / 'source-readback.json', {
            'project_id': project_id, 'timeline_id': str(run_dir / '02.otio'),
            'baseline_fingerprint': fp01, 'candidate_fingerprint': fp_anch,
        })
        _write_json(run_dir / 'finish-report.json', {
            'project_id': project_id, 'timeline_id': str(run_dir / '02.otio'),
            'candidate_fingerprint': fp_anch, 'edit_sha256': edit_sha,
            'review_sha256': rev_fin_sha, 'readback_sha256': rb_sha, 'cleanup_scan_sha256': cleanup_sha,
        })
        _write_json(run_dir / 'state.json', {'course_sha256': course_sha, 'root': str(course_dir)})
        return course_dir, course_p, video, srt

    def test_full_relocation_dag_external_cwd_and_legacy_hash_gate(self):
        with tempfile.TemporaryDirectory(prefix='reloc_full_') as tmp1, \
             tempfile.TemporaryDirectory(prefix='reloc_dest_') as tmp2, \
             tempfile.TemporaryDirectory(prefix='reloc_ext_cwd_') as ext_cwd:
            old_course_dir, _old_cp, old_video, old_srt = self._build_full_course_fixture(Path(tmp1))

            # Copy source media to brand-new inode/path
            new_media = Path(tmp2) / 'new-media'
            new_media.mkdir()
            new_video = new_media / 'lecture_copy.mp4'
            new_srt = new_media / 'lecture_copy.srt'
            shutil.copyfile(old_video, new_video)
            shutil.copyfile(old_srt, new_srt)
            self.assertNotEqual(os.stat(old_video).st_ino, os.stat(new_video).st_ino)

            # Move course directory to new path and DELETE old directory so old paths are unreachable!
            new_course_dir = Path(tmp2) / 'moved-course'
            shutil.copytree(old_course_dir, new_course_dir)
            shutil.rmtree(Path(tmp1))

            # 1. Tampered source video -> fail-closed
            bad_vid = new_media / 'bad.mp4'
            bad_vid.write_bytes(new_video.read_bytes() + b'X')
            with self.assertRaisesRegex(ValueError, 'SHA256 mismatch'):
                cr.rebind_course(new_course_dir, bad_vid, source_srt=new_srt)

            # 2. Dry-run writes zero files
            dr = cr.rebind_course(new_course_dir, new_video, source_srt=new_srt, dry_run=True)
            self.assertEqual(dr['status'], 'dry_run_ok')
            self.assertEqual(dr['otio_count'], 4)
            self.assertFalse((new_course_dir / 'relocate-receipt.json').exists())

            # 3. Real rebind!
            res = cr.rebind_course(new_course_dir, new_video, source_srt=new_srt)
            self.assertEqual(res['status'], 'rebound')
            self.assertFalse((new_course_dir / cr.JOURNAL_NAME).exists())

            # Verify ALL 9 DAG links and 3 distinct fingerprints!
            run_dir = new_course_dir / '临时' / '演讲' / 'rough-cut'
            new_cp = new_course_dir / '演讲.course.json'
            new_m = cp.load(new_cp)
            self.assertEqual(new_m['root'], str(new_course_dir.resolve()))
            self.assertEqual(new_m['source']['path'], str(new_video.resolve()))
            self.assertEqual(cp.load(run_dir / 'scan.json')['source']['identity'], new_m['source']['identity'])

            fp01 = cp.load(run_dir / '01.sdk.json')['fingerprint']
            fp02 = cp.load(run_dir / '02.sdk.json')['fingerprint']
            fp_anch = cp.load(run_dir / 'anchored.sdk.json')['fingerprint']
            self.assertEqual(len({fp01, fp02, fp_anch}), 3)

            # Verify anchor & finish fingerprint bindings (F-003 & F-004!)
            self.assertEqual(cp.load(run_dir / 'anchors.json')['baseline_fingerprint'], fp02)
            self.assertEqual(cp.load(run_dir / 'anchor-report.json')['snapshot_sha256'], cp.sha(run_dir / 'anchored.sdk.json'))
            self.assertEqual(cp.load(run_dir / 'anchor-report.json')['review_sha256'], cp.sha(run_dir / 'reviews' / 'anchors.json'))
            rev_fin = cp.load(run_dir / 'reviews' / 'finish.json')
            self.assertEqual(rev_fin['baseline_fingerprint'], fp_anch)
            self.assertEqual(rev_fin['candidate_fingerprint'], fp_anch)
            self.assertEqual(cp.load(run_dir / 'cleanup.json')['fingerprint'], fp_anch)
            rb = cp.load(run_dir / 'source-readback.json')
            self.assertEqual(rb['baseline_fingerprint'], fp01)
            self.assertEqual(rb['candidate_fingerprint'], fp_anch)
            fin_rep = cp.load(run_dir / 'finish-report.json')
            self.assertEqual(fin_rep['readback_sha256'], cp.sha(run_dir / 'source-readback.json'))
            self.assertEqual(fin_rep['cleanup_scan_sha256'], cp.sha(run_dir / 'cleanup.json'))
            self.assertEqual(fin_rep['review_sha256'], cp.sha(run_dir / 'reviews' / 'finish.json'))

            # Verify shared-base-padded.otio preserved GeneratorReference black clip
            sb_tl = otio.adapters.read_from_file(str(run_dir / 'shared-base-padded.otio'))
            clips = list(sb_tl.find_clips())
            self.assertEqual(len(clips), 2)
            self.assertIsInstance(clips[1].media_reference, otio.schema.GeneratorReference)
            self.assertEqual(clips[0].media_reference.target_url, str(new_video.resolve()))

            # 4. Run course_runner.preflight from EXTERNAL CWD outside course_dir!
            old_cwd = os.getcwd()
            try:
                os.chdir(ext_cwd)
                with patch.dict(os.environ, {'LV_SKIP_ENGINE_CHECK': '1'}):
                    pf = runner.preflight(new_cp, {'python': os.sys.executable, 'required_modules': [], 'models': []}, offline=True)
                self.assertEqual(pf['course_sha256'], cp.sha(new_cp))
            finally:
                os.chdir(old_cwd)

    def test_legacy_course_missing_hash_refused_and_export_portable_unblocks(self):
        with tempfile.TemporaryDirectory(prefix='reloc_leg_') as tmp1, \
             tempfile.TemporaryDirectory(prefix='reloc_leg2_') as tmp2:
            old_dir, old_cp, old_video, old_srt = self._build_full_course_fixture(Path(tmp1))
            # Simulate legacy course without source_video_sha256
            m = cp.load(old_cp)
            del m['source_video_sha256']
            old_cp.write_text(json.dumps(m, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

            moved_no_port = Path(tmp2) / 'moved-no-portable'
            shutil.copytree(old_dir, moved_no_port)
            with self.assertRaisesRegex(ValueError, 'No trusted source_video_sha256'):
                cr.rebind_course(moved_no_port, old_video, source_srt=old_srt)

            # Now run export-portable while old source is readable -> unblocks rebind!
            ep = cr.export_portable(old_dir)
            self.assertEqual(ep['source_video_sha256'], cp.sha(old_video))
            moved_with_port = Path(tmp2) / 'moved-with-portable'
            shutil.copytree(old_dir, moved_with_port)
            res = cr.rebind_course(moved_with_port, old_video, source_srt=old_srt)
            self.assertEqual(res['status'], 'rebound')

    def test_mid_commit_and_before_receipt_crash_recovery_and_runner_gate(self):
        with tempfile.TemporaryDirectory(prefix='reloc_crash_') as tmp1, \
             tempfile.TemporaryDirectory(prefix='reloc_crash2_') as tmp2:
            old_dir, _old_cp, old_video, old_srt = self._build_full_course_fixture(Path(tmp1))
            new_dir = Path(tmp2) / 'moved'
            shutil.copytree(old_dir, new_dir)

            class _Boom(RuntimeError):
                pass

            def crash_mid(stage, _jp, _j):
                if stage == 'mid_commit':
                    raise _Boom('mid_commit')

            with self.assertRaises(_Boom):
                cr.rebind_course(new_dir, old_video, source_srt=old_srt, fault_hook=crash_mid)

            # Unfinished journal blocks course_runner.preflight!
            self.assertTrue((new_dir / cr.JOURNAL_NAME).is_file())
            with patch.dict(os.environ, {'LV_SKIP_ENGINE_CHECK': '1'}):
                with self.assertRaisesRegex(ValueError, 'Unfinished relocation journal'):
                    runner.preflight(new_dir / '演讲.course.json', {'python': os.sys.executable, 'required_modules': [], 'models': []}, offline=True)

            # Crash again before_receipt
            def crash_rec(stage, _jp, _j):
                if stage == 'before_receipt':
                    raise _Boom('before_receipt')

            with self.assertRaises(_Boom):
                cr.recover_relocation(new_dir, fault_hook=crash_rec)
            self.assertTrue((new_dir / cr.JOURNAL_NAME).is_file())

            # Final recovery succeeds and cleans journal
            done = cr.recover_relocation(new_dir)
            self.assertEqual(done['status'], 'rebound')
            self.assertFalse((new_dir / cr.JOURNAL_NAME).exists())
            self.assertTrue((new_dir / 'relocate-receipt.json').is_file())

    def test_relocate_handles_standard_02_unanchored_otio_paired_with_02_sdk_json(self):
        """F-001 regression: standard headless_timeline runs emit 02-unanchored.otio (paired with 02.sdk.json) + 02.otio (anchored.sdk.json)."""
        with tempfile.TemporaryDirectory(prefix='reloc_unanc1_') as tmp1, \
             tempfile.TemporaryDirectory(prefix='reloc_unanc2_') as tmp2:
            old_dir, _old_cp, old_video, old_srt = self._build_full_course_fixture(Path(tmp1))
            run_dir = old_dir / '临时' / '演讲' / 'rough-cut'
            # Copy 02.otio -> 02-unanchored.otio (without creating 02-unanchored.sdk.json, matching headless_timeline.py:194-198!)
            shutil.copy2(run_dir / '02.otio', run_dir / '02-unanchored.otio')
            # F-011: Also include a historical timeline-versions/*.otio WITHOUT sidecar .sdk.json (headless_timeline.py:150-158!)
            tv_dir = run_dir / 'timeline-versions'
            tv_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(run_dir / '01.otio', tv_dir / '01-oldfp123.otio')
            new_dir = Path(tmp2) / 'relocated-unanchored'
            shutil.copytree(old_dir, new_dir)
            # Remove old directory so old paths are unavailable
            shutil.rmtree(old_dir)
            new_video = Path(tmp2) / 'video.mp4'
            new_srt = Path(tmp2) / 'source.srt'
            shutil.copy2(old_video, new_video)
            shutil.copy2(old_srt, new_srt)

            res = cr.rebind_course(new_dir, new_video, source_srt=new_srt)
            self.assertEqual(res['status'], 'rebound')
            new_run = new_dir / '临时' / '演讲' / 'rough-cut'
            s02 = cp.load(new_run / '02.sdk.json')
            sanc = cp.load(new_run / 'anchored.sdk.json')
            self.assertEqual(s02['timeline_id'], str((new_run / '02.otio').resolve()))
            self.assertEqual(sanc['timeline_id'], str((new_run / '02.otio').resolve()))
            self.assertEqual(s02['fingerprint'], cr.read_snapshot(new_run / '02-unanchored.otio')['fingerprint'])
            self.assertEqual(sanc['fingerprint'], cr.read_snapshot(new_run / '02.otio')['fingerprint'])
            # Historical OTIO preserved and rebound to new_video!
            hist_text = (new_run / 'timeline-versions' / '01-oldfp123.otio').read_text(encoding='utf-8')
            self.assertIn(str(new_video.resolve()), hist_text)
            self.assertNotIn(str(old_dir), hist_text)


if __name__ == '__main__':
    unittest.main()
