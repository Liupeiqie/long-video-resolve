"""Tests for B.1 subscription_runner (all 8 stages contract, intake/stage6 fixes, WAL & kernel lock recovery)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import api_batch_runner as abr
import subscription_runner as sr


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return path


class SubscriptionRunnerTests(unittest.TestCase):
    def test_intake_prepare_only_and_subscription_roundtrip_zero_network(self):
        with tempfile.TemporaryDirectory(prefix='sub_intake_') as tmp:
            probe_dir = Path(tmp) / 'probe'
            samples_dir = probe_dir / 'intake-samples'
            samples_dir.mkdir(parents=True)
            wav1 = samples_dir / 'sample_01_opening.wav'
            wav1.write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00')

            # 1. api_batch_runner intake --prepare-only succeeds with zero network
            ns = sr._make_stage_args('intake', probe_dir=probe_dir)
            ns.prepare_only = True
            prep = abr.cmd_intake(ns)
            self.assertTrue(prep['prepare_only'])
            self.assertEqual(prep['entries_count'], 1)
            self.assertTrue(Path(prep['expected_manifest']).is_file())

            # 2. subscription_runner plan/record/verify roundtrip
            plan = sr.plan_stage('intake', probe_dir=probe_dir)
            self.assertEqual(plan['total_tasks'], 1)
            self.assertEqual(plan['pending_count'], 1)
            self.assertFalse(plan['tasks'][0]['already_done'])
            self.assertFalse(plan['dispatch']['coordinator_reads_media'])
            self.assertEqual(plan['dispatch']['max_concurrency'], 4)
            job = json.loads(Path(plan['batches'][0]['job_path']).read_text())
            self.assertEqual(job['tasks'], plan['tasks'])

            # Fail-closed on invalid payload (missing required audio_observed / speakers)
            with self.assertRaises(ValueError):
                sr.record_results(Path(plan['plan_path']), [{'task_id': 'sample_01_opening', 'payload': {'bad': 1}}])
            self.assertFalse(Path(plan['tasks'][0]['output_path']).exists())

            # Valid payload records cleanly and passes verify
            valid_payload = {
                'audio_observed': True,
                'speakers': [{'role': 'lecturer', 'language': 'zh', 'repeat_interpretation': False, 'summary': 'Chinese lecture'}],
                'has_interpretation': False,
                'summary': 'Single Chinese lecturer',
            }
            rec = sr.record_results(Path(plan['plan_path']), [{'task_id': 'sample_01_opening', 'payload': valid_payload}])
            self.assertTrue(rec['ok'])
            self.assertEqual(rec['recorded_count'], 1)

            ver = sr.verify_plan(Path(plan['plan_path']))
            self.assertTrue(ver['ok'])
            self.assertEqual(ver['done'], 1)

            # Re-planning marks task already_done
            plan2 = sr.plan_stage('intake', probe_dir=probe_dir)
            self.assertEqual(plan2['already_done_count'], 1)
            self.assertEqual(plan2['pending_count'], 0)

    def test_version_key_change_forces_reobserve_never_skips_stale_obs(self):
        with tempfile.TemporaryDirectory(prefix='sub_ver_') as tmp:
            probe_dir = Path(tmp) / 'probe'
            wav1 = probe_dir / 'sample_01.wav'
            probe_dir.mkdir(parents=True)
            wav1.write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt ')

            plan = sr.plan_stage('intake', probe_dir=probe_dir)
            valid_payload = {
                'audio_observed': True,
                'speakers': [{'role': 'lecturer', 'language': 'zh', 'repeat_interpretation': False, 'summary': 'ok'}],
                'has_interpretation': False,
                'summary': 'ok',
            }
            sr.record_results(Path(plan['plan_path']), [{'task_id': 'sample_01', 'payload': valid_payload}])

            # Tamper version_key in saved obs -> plan must NOT treat as already_done and verify must fail
            obs_p = Path(plan['tasks'][0]['output_path'])
            doc = json.loads(obs_p.read_text(encoding='utf-8'))
            doc['version_key'] = 'stale-old-salt'
            obs_p.write_text(json.dumps(doc), encoding='utf-8')

            ver = sr.verify_plan(Path(plan['plan_path']))
            self.assertFalse(ver['ok'])
            self.assertIn('version_key_mismatch', ver['invalid'][0]['reason'])

            plan2 = sr.plan_stage('intake', probe_dir=probe_dir)
            self.assertEqual(plan2['already_done_count'], 0)
            self.assertEqual(plan2['pending_count'], 1)

    def test_stage6_with_dark_entry_has_no_undefined_course_or_edit_sha(self):
        with tempfile.TemporaryDirectory(prefix='sub_s6_') as tmp:
            root = Path(tmp)
            course_p = _write_json(root / 'course.json', {'source': {'rate': '50', 'frames': 1000}})
            run_dir = root / 'run'
            jr_dir = run_dir / 'evidence' / 'join-review'
            jr_dir.mkdir(parents=True)
            wav_p = jr_dir / 'open.wav'
            strip_p = jr_dir / 'open.png'
            wav_p.write_bytes(b'wav-bytes')
            strip_p.write_bytes(b'png-bytes')
            _write_json(run_dir / 'edit.json', {'retained': [[0, 500]]})
            _write_json(run_dir / 'cleanup.json', {
                'dark_entries': [{
                    'range': [0, 20],
                    'luma': [5.0, 12.0, 25.0],
                    'first_bright_source_frame': 20,
                }],
            })
            _write_json(jr_dir / 'manifest.json', {
                'edit_sha256': 'abc123def456',
                'fps': '50',
                'items': [{
                    'item_id': 'opening:0',
                    'key': 'opening-0',
                    'join_frame': 0,
                    'output_frame': 0,
                    'wav_path': str(wav_p),
                    'strip_path': str(strip_p),
                    'join_audio_relative_s': 0.0,
                    'cues': [{'text': 'hello'}],
                }],
            })

            plan = sr.plan_stage('stage6', course=course_p, run=run_dir)
            tids = [t['task_id'] for t in plan['tasks']]
            self.assertIn('opening-0', tids)
            self.assertIn('dark-obs-f000000-000020', tids)
            from course_plan import sha as _file_sha
            dark_t = [t for t in plan['tasks'] if t['task_id'] == 'dark-obs-f000000-000020'][0]
            self.assertEqual(dark_t['meta']['edit_sha256'], _file_sha(run_dir / 'edit.json'))

    def test_stage3_recut_wal_fault_injection_and_idempotency(self):
        with tempfile.TemporaryDirectory(prefix='sub_wal_') as tmp:
            root = Path(tmp)
            course_p = _write_json(root / 'course.json', {'source': {'rate': '50', 'frames': 1000}})
            run_dir = root / 'run'
            res_dir = run_dir / 'evidence' / 'residual'
            perc_dir = run_dir / 'evidence' / 'perception'
            arch_dir = res_dir / 'recut-r1'
            res_dir.mkdir(parents=True)
            perc_dir.mkdir(parents=True)
            wav_p = perc_dir / 'w001.wav'
            wav_p.write_bytes(b'wav-bytes')

            f1 = _write_json(res_dir / 'obs-res-001.json', {'old': 1})
            f2 = _write_json(res_dir / 'obs-res-002.json', {'old': 2})
            hist_p = res_dir / 'stage3-recut-history.json'

            import obs_contracts as oc
            fake_dry = {
                'stage': 'stage3-recut',
                'dry_plan_only': True,
                'recut_needed': True,
                'round': 1,
                'tasks': [{
                    'task_id': 'w001',
                    'version_key': 'recut-r1-salt',
                    'schema_version': 'obs-window-v2',
                    'normalizer_version': '1',
                    'media_paths': [str(wav_p)],
                    'output_path': str(perc_dir / 'obs-w001.json'),
                    'prompt': 'Re-listen w001',
                    'validator': oc.validate_intake_obs,
                    'postprocess': abr._unwrap_dict,
                    'meta': {'round': 1},
                }],
                'pre_obs_copies': [],
                'archive_moves': [
                    {'src': str(f1), 'dst': str(arch_dir / f1.name)},
                    {'src': str(f2), 'dst': str(arch_dir / f2.name)},
                ],
                'history_path': str(hist_p),
                'history_entry': {'round': 1, 'flagged_count': 2, 'archived_files': 2},
                'existing_rounds': [],
            }

            class _Crash(RuntimeError):
                pass

            # Fault point 1: crash before first move -> WAL persisted as 'preparing', 0 files moved yet
            def crash_before(stage_name, _pp, _doc):
                if stage_name == 'before_first_move':
                    raise _Crash('boom_before')

            with patch.object(abr, 'cmd_stage3_recut', return_value=fake_dry):
                with self.assertRaises(_Crash):
                    sr.plan_stage('stage3-recut', course=course_p, run=run_dir, round_idx=1, fault_hook=crash_before)

            plan_p = run_dir / 'evidence' / 'subscription-plan' / 'stage3-recut-r01.json'
            self.assertTrue(plan_p.is_file())
            self.assertEqual(json.loads(plan_p.read_text(encoding='utf-8'))['status'], 'preparing')
            self.assertTrue(f1.is_file() and f2.is_file())

            # Fault point 2: resume, crash mid_move (f1 moved, f2 still in src)
            def crash_mid(stage_name, _pp, _doc):
                if stage_name == 'mid_move':
                    raise _Crash('boom_mid')

            with patch.object(abr, 'cmd_stage3_recut', side_effect=AssertionError('Must recover WAL without calling cmd_stage3_recut!')):
                with self.assertRaises(_Crash):
                    sr.plan_stage('stage3-recut', course=course_p, run=run_dir, round_idx=1, fault_hook=crash_mid)
            self.assertFalse(f1.exists())
            self.assertTrue((arch_dir / f1.name).is_file())
            self.assertTrue(f2.is_file())

            # Fault point 3: resume, crash before_history_commit (both f1 & f2 moved, history not written)
            def crash_hist(stage_name, _pp, _doc):
                if stage_name == 'before_history_commit':
                    raise _Crash('boom_hist')

            with patch.object(abr, 'cmd_stage3_recut', side_effect=AssertionError('Must recover WAL!')):
                with self.assertRaises(_Crash):
                    sr.plan_stage('stage3-recut', course=course_p, run=run_dir, round_idx=1, fault_hook=crash_hist)
            self.assertFalse(f2.exists())
            self.assertTrue((arch_dir / f2.name).is_file())
            self.assertFalse(hist_p.exists())

            # Final recovery: completes history commit and flips status to 'prepared'
            with patch.object(abr, 'cmd_stage3_recut', side_effect=AssertionError('Must recover WAL!')):
                recovered = sr.plan_stage('stage3-recut', course=course_p, run=run_dir, round_idx=1)
            self.assertTrue(recovered.get('recovered_wal'))
            self.assertEqual(recovered['status'], 'prepared')
            self.assertTrue(hist_p.is_file())
            self.assertEqual(len(json.loads(hist_p.read_text(encoding='utf-8'))['rounds']), 1)

            # Idempotent repeat call after 'prepared'
            with patch.object(abr, 'cmd_stage3_recut', side_effect=AssertionError('Must resume existing prepared plan!')):
                again = sr.plan_stage('stage3-recut', course=course_p, run=run_dir, round_idx=1)
            self.assertTrue(again.get('resumed_existing'))
            self.assertEqual(again['status'], 'prepared')

    def test_kernel_lock_rejects_live_holder_and_recovers_after_sigkill(self):
        if os.name == 'nt':
            self.skipTest('SIGKILL test is POSIX-only')
        with tempfile.TemporaryDirectory(prefix='sub_lock_') as tmp:
            lock_p = Path(tmp) / 'stage3-recut-r01.lock'
            holder_code = (
                'import fcntl, os, sys, time\n'
                f'fd = os.open({str(lock_p)!r}, os.O_CREAT | os.O_RDWR, 0o666)\n'
                'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                'print("LOCKED", flush=True)\n'
                'time.sleep(30)\n'
            )
            proc = subprocess.Popen([sys.executable, '-c', holder_code], stdout=subprocess.PIPE, text=True)
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, 'LOCKED')
                # While live process holds lock, acquiring kernel lock MUST fail closed
                with self.assertRaises(RuntimeError):
                    with sr._kernel_lock(lock_p):
                        pass
                # Hard-kill holder with SIGKILL (no cleanup runs, .lock file stays on disk!)
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
            finally:
                if proc.stdout:
                    proc.stdout.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

            self.assertTrue(lock_p.is_file(), '.lock file remains on disk after SIGKILL')
            # Kernel auto-released lock on SIGKILL -> immediate recovery succeeds!
            with sr._kernel_lock(lock_p) as acquired:
                self.assertEqual(acquired, lock_p)

    def test_stale_plan_version_task_set_and_media_drift_rejected(self):
        """F-002 regression: if live version_key, task set, or media SHA changes after plan, record & verify MUST reject."""
        with tempfile.TemporaryDirectory(prefix='sub_f002_') as tmp:
            root = Path(tmp)
            media = root / 'clip.wav'
            media.write_bytes(b'audio-v1')
            out_p = root / 'obs-t1.json'
            plan_p = root / 'plan.json'
            live_task = {
                'task_id': 't1',
                'version_key': 'vk-v1',
                'schema_version': '2.0',
                'normalizer_version': 'norm-v1',
                'output_path': out_p,
                'media_files': [media],
                'validator': lambda d: isinstance(d, dict) and bool(d.get('ok')),
                'postprocess': lambda d: d,
            }
            plan_doc = {
                'schema': 'subscription-plan-v1',
                'status': 'prepared',
                'stage': 'stage2',
                'course': str(root / 'c.json'),
                'run': str(root),
                'round': 0,
                'tasks': [{
                    'task_id': 't1',
                    'version_key': 'vk-v1',
                    'schema_version': '2.0',
                    'normalizer_version': 'norm-v1',
                    'output_path': str(out_p.resolve()),
                    'expected_media': [{'path': str(media.resolve()), 'sha256': sr.sha(media)}],
                    'meta': {},
                }],
            }
            plan_p.write_text(json.dumps(plan_doc, indent=2) + '\n', encoding='utf-8')

            # 1. Live version_key changed -> record_results AND verify_plan MUST reject!
            drifted_vk = {**live_task, 'version_key': 'vk-v2'}
            with patch.object(sr, '_load_live_task_map', return_value={'t1': drifted_vk}):
                with self.assertRaisesRegex(ValueError, 'stale against live task contract'):
                    sr.record_results(plan_p, [{'task_id': 't1', 'payload': {'ok': True}}], finalize=False)
                self.assertFalse(out_p.exists())
                vrep = sr.verify_plan(plan_p)
                self.assertFalse(vrep['ok'])
                self.assertEqual(vrep['invalid'][0]['reason'], 'plan_stale_version_key')

            # 2. Live task set grew (t2 added) -> record_results AND verify_plan MUST reject!
            live_t2 = {**live_task, 'task_id': 't2', 'output_path': root / 'obs-t2.json'}
            with patch.object(sr, '_load_live_task_map', return_value={'t1': live_task, 't2': live_t2}):
                with self.assertRaisesRegex(ValueError, 'stale against live task contract'):
                    sr.record_results(plan_p, [{'task_id': 't1', 'payload': {'ok': True}}], finalize=False)
                vrep = sr.verify_plan(plan_p)
                self.assertFalse(vrep['ok'])
                self.assertTrue(any(d['reason'] == 'plan_missing_live_task' for d in vrep['invalid']))

            # 3. Media changed on disk -> record_results AND verify_plan MUST reject!
            media.write_bytes(b'audio-v2-mutated')
            with patch.object(sr, '_load_live_task_map', return_value={'t1': live_task}):
                with self.assertRaisesRegex(ValueError, 'stale against live task contract'):
                    sr.record_results(plan_p, [{'task_id': 't1', 'payload': {'ok': True}}], finalize=False)
                vrep = sr.verify_plan(plan_p)
                self.assertFalse(vrep['ok'])
                self.assertEqual(vrep['invalid'][0]['reason'], 'plan_stale_media_sha256')

    def test_finalize_blocks_aggregation_when_sibling_observation_is_invalid(self):
        """F-003 regression: _finalize_stage_if_complete must NOT aggregate if any sibling obs fails full validation."""
        with tempfile.TemporaryDirectory(prefix='sub_f003_') as tmp:
            root = Path(tmp)
            m1, m2 = root / 'm1.png', root / 'm2.png'
            m1.write_bytes(b'img1')
            m2.write_bytes(b'img2')
            o1, o2 = root / 'obs-1.json', root / 'obs-2.json'
            # Pre-seed obs-1 with STALE version_key (file exists on disk, but invalid!)
            o1.write_text(json.dumps({
                'task_id': 't1', 'version_key': 'OLD-STALE-KEY',
                'media_files': [{'path': str(m1.resolve()), 'sha256': sr.sha(m1)}],
                'result': {'ok': True},
            }), encoding='utf-8')
            plan_p = root / 'plan.json'
            live_map = {
                't1': {'task_id': 't1', 'version_key': 'vk-cur', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                       'output_path': o1, 'media_files': [m1], 'validator': lambda d: bool(d.get('ok')), 'postprocess': lambda d: d},
                't2': {'task_id': 't2', 'version_key': 'vk-cur', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                       'output_path': o2, 'media_files': [m2], 'validator': lambda d: bool(d.get('ok')), 'postprocess': lambda d: d},
            }
            plan_doc = {
                'schema': 'subscription-plan-v1', 'status': 'prepared', 'stage': 'stage1',
                'course': str(root / 'c.json'), 'run': str(root), 'round': 0,
                'tasks': [
                    {'task_id': tid, 'version_key': 'vk-cur', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                     'output_path': str(lt['output_path'].resolve()),
                     'expected_media': [{'path': str(lt['media_files'][0].resolve()), 'sha256': sr.sha(lt['media_files'][0])}],
                     'meta': {}}
                    for tid, lt in live_map.items()
                ],
            }
            plan_p.write_text(json.dumps(plan_doc, indent=2) + '\n', encoding='utf-8')

            with patch.object(sr, '_load_live_task_map', return_value=live_map), \
                 patch.dict(sr.STAGE_DISPATCH, {'stage1': lambda _ns: (_ for _ in ()).throw(AssertionError('Aggregator must NOT run with stale sibling!'))}):
                res = sr.record_results(plan_p, [{'task_id': 't2', 'payload': {'ok': True}}], finalize=True)
            self.assertTrue(res['ok'])
            self.assertFalse(res['finalized'], 'Aggregation MUST be blocked while sibling obs-1 has stale version_key')

    def test_stage4_real_plan_record_aggregate_verify_and_invalid_reject(self):
        """F-010 regression: Stage 4 browse_sheet & verify_event tasks have callable validate_anchors_visual_obs validator."""
        with tempfile.TemporaryDirectory(prefix='sub_f010_') as tmp:
            root = Path(tmp)
            course_p = root / 'course.json'
            run_dir = root / 'run'
            anc_dir = run_dir / 'evidence' / 'anchors'
            browse_dir = anc_dir / 'browse'
            browse_dir.mkdir(parents=True)
            course_p.write_text(json.dumps({'root': str(root), 'source': {'path': str(root / 'v.mp4'), 'fps': 50}}), encoding='utf-8')
            (run_dir / '02.sdk.json').write_text(json.dumps({'fingerprint': 'fp02', 'end': 1000}), encoding='utf-8')
            (run_dir / 'edit.json').write_text(json.dumps({'retained': [[0, 1000, 0, 1]]}), encoding='utf-8')
            sheet_p = browse_dir / 'browse_000_0_1000.png'
            sheet_p.write_bytes(b'\x89PNG\r\n\x1a\nfake-sheet')
            (anc_dir / 'visual-browse-plan.json').write_text(json.dumps({
                'baseline_fingerprint': 'fp02',
                'edit_sha256': sr.sha(run_dir / 'edit.json'),
                'sheets': [{
                    'sheet_id': 'browse_000',
                    'path': str(sheet_p),
                    'output_frames': [0, 1000],
                    'sampled_output_frames': [100, 500, 900],
                }],
            }), encoding='utf-8')

            plan = sr.plan_stage('stage4', course=course_p, run=run_dir)
            self.assertEqual(plan['total_tasks'], 1)
            self.assertEqual(plan['tasks'][0]['validator_name'], 'validate_anchors_visual_obs')

            # Invalid payload (bad kind) MUST be rejected fail-closed without writing obs-anchors-visual.json
            with self.assertRaises(Exception):
                sr.record_results(Path(plan['plan_path']), [{
                    'task_id': 'browse_000',
                    'payload': {'event_anchors': [{'frame': 100, 'kind': 'INVALID_KIND', 'reason': 'bad'}]},
                }])
            self.assertFalse((anc_dir / 'obs-anchors-visual.json').exists())

            # Valid payload succeeds, aggregates into obs-anchors-visual.json, and verifies clean!
            rec = sr.record_results(Path(plan['plan_path']), [{
                'task_id': 'browse_000',
                'payload': {'event_anchors': [{'frame': 100, 'kind': 'display', 'name': '展示书籍', 'reason': '讲者举起书本讲解'}]},
            }])
            self.assertTrue(rec['ok'])
            self.assertTrue(rec['finalized'])
            self.assertTrue((anc_dir / 'obs-anchors-visual.json').is_file())
            vrep = sr.verify_plan(Path(plan['plan_path']))
            self.assertTrue(vrep['ok'], vrep)

    def test_upstream_and_prompt_context_drift_rejected_including_recut(self):
        """F-002 regression: upstream evidence/perception/plan.json & sibling obs drift MUST invalidate recut plan."""
        with tempfile.TemporaryDirectory(prefix='sub_f002b_') as tmp:
            root = Path(tmp)
            perc_dir = root / 'evidence' / 'perception'
            perc_dir.mkdir(parents=True)
            p_up = perc_dir / 'plan.json'
            p_up.write_text('{"v": 1}\n', encoding='utf-8')
            sib_obs = perc_dir / 'obs-w01.json'
            sib_obs.write_text('{"result": {"segments": []}}\n', encoding='utf-8')
            up_hashes = sr._upstream_dependency_hashes(None, root)
            self.assertIn(str(p_up.resolve()), up_hashes)
            self.assertIn(str(sib_obs.resolve()), up_hashes)
            media = root / 'm.wav'
            media.write_bytes(b'wav1')
            out_p = root / 'obs-w00.json'
            plan_p = root / 'plan.json'
            plan_doc = {
                'schema': 'subscription-plan-v1', 'status': 'prepared', 'stage': 'stage3-recut',
                'course': str(root / 'c.json'), 'run': str(root), 'round': 1,
                'upstream_hashes': up_hashes,
                'tasks': [{
                    'task_id': 'w00', 'version_key': 'vk1', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                    'output_path': str(out_p.resolve()), 'validator_name': 'validate_window_obs',
                    'prompt': 'lang=zh', 'meta': {'lang': 'zh'},
                    'expected_media': [{'path': str(media.resolve()), 'sha256': sr.sha(media)}],
                }],
            }
            plan_p.write_text(json.dumps(plan_doc, indent=2) + '\n', encoding='utf-8')
            # Mutate real evidence/perception/plan.json -> recut verify & record MUST reject!
            p_up.write_text('{"v": 2}\n', encoding='utf-8')
            vrep = sr.verify_plan(plan_p)
            self.assertFalse(vrep['ok'])
            self.assertTrue(any(d['reason'] == 'plan_stale_upstream_changed' for d in vrep['invalid']))
            with self.assertRaisesRegex(ValueError, 'stale against live task contract'):
                sr.record_results(plan_p, [{'task_id': 'w00', 'payload': {'segments': []}}], finalize=False)

    def test_t10_t11_compact_cli_stdout_budget_and_disk_artifacts(self):
        """T10 & T11: subscription_runner plan/record/verify default to compact stdout (plan <= 1536B on 17-task/6-batch Chinese paths) and --full restores full JSON."""
        with tempfile.TemporaryDirectory(prefix='sub_t10_中_') as tmp:
            root = Path(tmp) / '2026.06.06. 线上 课程【意识真是从大脑中产生的吗】-蒙语' / '临时' / '第5课' / 'rough-cut'
            probe_dir = root / 'intake-samples'
            probe_dir.mkdir(parents=True)
            live_tasks = []
            for idx in range(17):
                w = probe_dir / f'sample_{idx:02d}_课程长路径测试音频片段.wav'
                w.write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00')
                import obs_contracts as oc
                live_tasks.append({
                    'task_id': f'w-course-{idx * 3000}-{(idx + 1) * 3000}',
                    'version_key': f'vk-{idx}',
                    'schema_version': '2.0',
                    'normalizer_version': '1',
                    'media_paths': [str(w)],
                    'output_path': str(probe_dir / f'obs-sample_{idx:02d}.json'),
                    'prompt': ('详细听音并校验每条字幕、原声保护、念诵与中插边界 ' * 160),
                    'validator': oc.validate_intake_obs,
                    'postprocess': abr._unwrap_dict,
                    'meta': {'idx': idx, 'note': '中文路径与提示词体积测试' * 5},
                })
            import io
            from contextlib import redirect_stdout
            buf_plan = io.StringIO()
            with patch.object(sr, '_capture_live_tasks', return_value=live_tasks), redirect_stdout(buf_plan):
                rc = sr.main(['plan', '--stage', 'intake', '--probe-dir', str(probe_dir), '--batch-size', '3'])
            self.assertEqual(rc, 0)
            out_line = buf_plan.getvalue().strip()
            self.assertNotIn('\n', out_line)
            self.assertLessEqual(len(out_line.encode('utf-8')), 1536, f'Compact plan exceeded 1536B: {len(out_line.encode("utf-8"))}')
            cplan = json.loads(out_line)
            self.assertNotIn('tasks', cplan)
            self.assertEqual(cplan['total_tasks'], 17)
            self.assertEqual(len(cplan['batches']), 6)
            self.assertTrue(Path(cplan['plan_path']).is_file())
            full_disk = json.loads(Path(cplan['plan_path']).read_text(encoding='utf-8'))
            self.assertEqual(len(full_disk['tasks']), 17)

            # --full restores full JSON
            buf_full = io.StringIO()
            with patch.object(sr, '_capture_live_tasks', return_value=live_tasks), redirect_stdout(buf_full):
                sr.main(['plan', '--stage', 'intake', '--probe-dir', str(probe_dir), '--batch-size', '3', '--full'])
            full_stdout = json.loads(buf_full.getvalue())
            self.assertEqual(len(full_stdout['tasks']), 17)

            # T11: verify fail -> rc=1, compact < 1KB, disk verify file written
            buf_vfail = io.StringIO()
            with patch.object(sr, '_capture_live_tasks', return_value=live_tasks), redirect_stdout(buf_vfail):
                vrc = sr.main(['verify', '--plan', cplan['plan_path']])
            self.assertEqual(vrc, 1)
            self.assertLess(len(buf_vfail.getvalue().strip().encode('utf-8')), 1024)
            v_json = json.loads(buf_vfail.getvalue())
            self.assertEqual(v_json['missing_count'], 17)
            self.assertTrue(Path(v_json['verify_path']).is_file())

            # T11: record compact < 1KB, writes last-record.json, verify pass -> rc=0
            res_p = root / 'all_results.json'
            payload_ok = {
                'audio_observed': True,
                'speakers': [{'role': 'lecturer', 'language': 'zh', 'repeat_interpretation': False, 'summary': 'ok'}],
                'has_interpretation': False, 'summary': 'ok',
            }
            _write_json(res_p, [{'task_id': t['task_id'], 'payload': payload_ok} for t in live_tasks])
            buf_rec = io.StringIO()
            with patch.object(sr, '_capture_live_tasks', return_value=live_tasks), \
                 patch.object(sr, '_finalize_stage_if_complete', return_value={'stage': 'intake', 'completed': 17}), \
                 redirect_stdout(buf_rec):
                rrc = sr.main(['record', '--plan', cplan['plan_path'], '--input', str(res_p)])
            self.assertEqual(rrc, 0)
            self.assertLess(len(buf_rec.getvalue().strip().encode('utf-8')), 1024)
            rec_json = json.loads(buf_rec.getvalue())
            self.assertTrue(rec_json['ok'] and rec_json['finalized'])
            self.assertTrue(Path(rec_json['record_summary_path']).is_file())

            buf_vok = io.StringIO()
            with patch.object(sr, '_capture_live_tasks', return_value=live_tasks), redirect_stdout(buf_vok):
                vrc2 = sr.main(['verify', '--plan', cplan['plan_path']])
            self.assertEqual(vrc2, 0)
            self.assertEqual(json.loads(buf_vok.getvalue())['done'], 17)

            # F-005 ultra-long path fallback tests (~800B plan_path + ~800B batches_dir AND >1500B plan_path)
            long_800_pp = '/' + ('a' * 195 + '/') * 4 + 'stage2.json'
            long_800_jp = '/' + ('b' * 195 + '/') * 4 + 'stage2-batches/batch-000.json'
            c_800 = sr._compact_plan_output({
                'schema': 'subscription-plan-v1', 'stage': 'stage2', 'round': 0, 'status': 'prepared',
                'plan_path': long_800_pp, 'batch_size': 3, 'total_tasks': 17, 'already_done_count': 0,
                'pending_count': 17, 'request_id': 'r' * 32,
                'dispatch': {'mode': 'parallel_batches', 'max_concurrency': 4},
                'batches': [{'batch_index': i, 'count': 3, 'job_path': long_800_jp} for i in range(6)],
            })
            raw_800 = json.dumps(c_800, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            self.assertLessEqual(len(raw_800), 1536, len(raw_800))
            self.assertEqual(c_800['plan_path'], long_800_pp)

            long_1600_pp = '/' + ('中' * 100 + '/') * 5 + 'very-long-stage2.json'  # >1500 UTF-8 bytes
            c_1600 = sr._compact_plan_output({
                'schema': 'subscription-plan-v1', 'stage': 'stage2', 'round': 0, 'status': 'prepared',
                'plan_path': long_1600_pp, 'batch_size': 3, 'total_tasks': 17, 'already_done_count': 0,
                'pending_count': 17, 'request_id': 'r' * 32,
                'dispatch': {'mode': 'parallel_batches', 'max_concurrency': 4},
                'batches': [{'batch_index': 0, 'count': 3, 'job_path': long_1600_pp + '.b0'}],
            })
            raw_1600 = json.dumps(c_1600, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            self.assertLessEqual(len(raw_1600), 1536, len(raw_1600))
            self.assertTrue(c_1600['plan_path_truncated'])
            self.assertTrue(c_1600['plan_file'])

    def test_t13_course_runner_and_intake_probe_compact_vs_full(self):
        """T13: course_runner & intake_probe compact stdout vs --full + last-runner-result.json."""
        import io
        from contextlib import redirect_stdout
        import course_runner as cr
        import intake_probe as ip

        with tempfile.TemporaryDirectory(prefix='t13_cr_') as tmp:
            root = Path(tmp)
            run_dir = root / 'run'
            run_dir.mkdir()
            course_p = _write_json(root / 'c.json', {'root': str(root), 'source': {'path': str(root / 'v.mp4')}, 'srt': str(root / 's.srt')})
            rich_row = {
                'course': str(course_p), 'run': str(run_dir), 'state': str(run_dir / 'state.json'),
                'status': 'needs-agent', 'owner': 'agent', 'terminal': False,
                'resume_argv': ['py', 'course_runner.py', '--resume'],
                'requests': [{
                    'stage': 'decisions',
                    'evidence': ['huge_ev_' * 100],
                    'frame_locations': [{'report': 'x', 'preview': [{'a': 'big_' * 200}]}],
                    'observability': {'request_id': 'r' * 32, 'items_path': '/tmp/items.json', 'item_count': 5},
                    'review_adapter': {
                        'subscription_plan_argv': ['py', 'subscription_runner.py', 'plan'],
                        'steps': [{'long_prompt': 'x' * 2000}],
                    },
                }],
            }
            buf_c = io.StringIO()
            with patch.object(sys, 'argv', ['course_runner.py', '--course', str(course_p), '--run', str(run_dir)]), \
                 patch('course_runner.lock_course_content'), \
                 patch('course_workflow.profile', return_value={}), \
                 patch('course_runner.Runner'), \
                 patch('course_runner.execute_courses', return_value=[rich_row]), \
                 redirect_stdout(buf_c):
                rc = cr.main()
            self.assertEqual(rc, cr.REVIEW_EXIT)
            compact_out = json.loads(buf_c.getvalue())
            self.assertEqual(compact_out['courses'][0]['requests'][0]['stage'], 'decisions')
            self.assertEqual(compact_out['courses'][0]['requests'][0]['request_id'], 'r' * 32)
            self.assertNotIn('frame_locations', compact_out['courses'][0]['requests'][0])
            disk_res = run_dir / 'observability' / 'last-runner-result.json'
            self.assertTrue(disk_res.is_file())
            self.assertIn('frame_locations', json.loads(disk_res.read_text())['requests'][0])

            buf_f = io.StringIO()
            with patch.object(sys, 'argv', ['course_runner.py', '--course', str(course_p), '--run', str(run_dir), '--full']), \
                 patch('course_runner.lock_course_content'), \
                 patch('course_workflow.profile', return_value={}), \
                 patch('course_runner.Runner'), \
                 patch('course_runner.execute_courses', return_value=[rich_row]), \
                 redirect_stdout(buf_f):
                cr.main()
            full_out = json.loads(buf_f.getvalue())
            self.assertIn('frame_locations', full_out['courses'][0]['requests'][0])

            # intake_probe compact vs --full
            fake_probe = {
                'report': str(root / 'intake-probe.json'), 'schema': 'intake-probe-v1',
                'needs_confirmation': False, 'conflicts': [],
                'profile_recommendation': {'recommended_category': 'course'},
                'video': {'frames': 1000, 'fps': '25', 'duration_s': 40.0, 'resolution': [1920, 1080]},
                'audio_samples': [{'sample_id': '1', 'blob': 'x' * 1000}],
                'intake_template': {'big': 'y' * 1000},
            }
            vid_p = root / 'v.mp4'; srt_p = root / 's.srt'
            vid_p.write_bytes(b'v'); srt_p.write_text('1\n', encoding='utf-8')
            buf_ip_c = io.StringIO()
            with patch.object(ip, 'probe_intake', return_value=fake_probe), redirect_stdout(buf_ip_c):
                ip.main(['--video', str(vid_p), '--srt', str(srt_p), '--out-dir', str(root)])
            ipc = json.loads(buf_ip_c.getvalue())
            self.assertNotIn('intake_template', ipc)
            self.assertEqual(ipc['audio_samples_count'], 1)
            buf_ip_f = io.StringIO()
            with patch.object(ip, 'probe_intake', return_value=fake_probe), redirect_stdout(buf_ip_f):
                ip.main(['--video', str(vid_p), '--srt', str(srt_p), '--out-dir', str(root), '--full'])
            self.assertIn('intake_template', json.loads(buf_ip_f.getvalue()))

    def test_t14_plan_to_record_writes_batch_metrics_and_no_dummy_ledger(self):
        """T14: plan_stage -> record_results writes observability/batches/<id>.json, populates agent_batch_union_seconds > 0, and writes zero model='none' rows to api-ledger.jsonl."""
        import observability as obs
        import performance_report as pr
        with tempfile.TemporaryDirectory(prefix='sub_t14_') as tmp:
            root = Path(tmp)
            course_p = _write_json(root / 'course.json', {'source': {'rate': '50', 'frames': 1000}})
            run_dir = root / 'run'
            anc_dir = run_dir / 'evidence' / 'anchors'
            browse_dir = anc_dir / 'browse'
            browse_dir.mkdir(parents=True)
            _write_json(run_dir / '02.sdk.json', {'fingerprint': 'fp02', 'end': 1000})
            _write_json(run_dir / 'edit.json', {'retained': [[0, 1000, 0, 1]]})
            sheet_p = browse_dir / 'browse_000_0_1000.png'
            sheet_p.write_bytes(b'\x89PNG\r\n\x1a\nfake-sheet')
            _write_json(anc_dir / 'visual-browse-plan.json', {
                'baseline_fingerprint': 'fp02',
                'edit_sha256': sr.sha(run_dir / 'edit.json'),
                'sheets': [{'sheet_id': 'browse_000', 'path': str(sheet_p), 'output_frames': [0, 1000], 'sampled_output_frames': [100, 500]}],
            })
            t0 = time.time() - 5.0
            _write_json(run_dir / 'state.json', {
                'received_at_epoch': t0 - 2.0,
                'invocations': [{'trace_id': 'i1', 'status': 'needs-agent', 'start_epoch': t0 - 2.0, 'end_epoch': t0}],
                'stages': {}, 'status': 'needs-agent',
            })
            obs.register_request(run_dir, {'stage': 'anchor_plan', 'outputs_needed_from_agent': [], 'frame_locations': []}, 'i1', 'needs-agent')

            plan = sr.plan_stage('stage4', course=course_p, run=run_dir)
            self.assertIn('planned_at_epoch', plan)
            self.assertTrue(plan['request_id'])
            time.sleep(0.05)
            rec = sr.record_results(Path(plan['plan_path']), [{
                'task_id': 'browse_000',
                'payload': {'event_anchors': [{'frame': 100, 'kind': 'display', 'name': '展示', 'reason': '展示书本'}]},
            }])
            self.assertTrue(rec['ok'] and rec['finalized'])
            batch_files = list((run_dir / 'observability' / 'batches').glob('*.json'))
            self.assertEqual(len(batch_files), 1)
            bdoc = json.loads(batch_files[0].read_text())
            self.assertEqual(bdoc['attribution_source'], 'plan_to_record')
            self.assertLessEqual(plan['planned_at_epoch'], bdoc['start_epoch'])
            self.assertLessEqual(bdoc['start_epoch'], bdoc['end_epoch'])

            perf = json.loads((run_dir / 'observability' / 'performance.json').read_text())
            self.assertGreater(perf['agent_batch_union_seconds'], 0.0)
            self.assertIsNone(perf['total_tokens_observed'])

            ledger_p = run_dir / 'observability' / 'api-ledger.jsonl'
            if ledger_p.is_file():
                rows = [json.loads(l) for l in ledger_p.read_text().splitlines() if l.strip()]
                none_rows = [r for r in rows if r.get('model') == 'none']
                self.assertEqual(none_rows, [], f'Unexpected dummy model=none rows in api-ledger.jsonl: {none_rows}')

    def test_t15_rework_dedup_timing_modes_numeric_r10_and_session_lock_safety(self):
        """T15: parallel batches, explicit bounds vs retry noop, 5 timing modes, r9->r10 numeric sort, and CODEX_THREAD_ID multi-batch safety."""
        import observability as obs
        import performance_report as pr
        with tempfile.TemporaryDirectory(prefix='sub_t15_') as tmp:
            root = Path(tmp)
            run_dir = root / 'run'
            run_dir.mkdir()
            _write_json(run_dir / 'state.json', {
                'received_at_epoch': 90.0,
                'invocations': [{'trace_id': 'i1', 'status': 'needs-agent', 'start_epoch': 90.0, 'end_epoch': 95.0}],
                'stages': {}, 'status': 'needs-agent',
            })
            # (d) batch_path numeric regex checks
            bid_hex = 'a' * 32
            self.assertTrue(obs.batch_path(run_dir, bid_hex))
            self.assertTrue(obs.batch_path(run_dir, f'{bid_hex}-r2'))
            self.assertTrue(obs.batch_path(run_dir, f'{bid_hex}-r10'))
            self.assertTrue(obs.batch_path(run_dir, f'{bid_hex}-r100'))
            for bad in (f'{bid_hex}-r0', f'{bid_hex}-r1', f'{bid_hex}-r02', 'short'):
                with self.assertRaises(ValueError):
                    obs.batch_path(run_dir, bad)

            # (e) Multi-batch plan_stage under active CODEX_THREAD_ID must NOT fail bind_session
            wavs = []
            for i in range(4):
                w = root / f'm{i}.wav'; w.write_bytes(b'wav')
                wavs.append(w)
            live_map = {
                f't{i}': {
                    'task_id': f't{i}', 'version_key': 'vk1', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                    'output_path': root / f'obs-t{i}.json', 'media_paths': [str(wavs[i])],
                    'validator': lambda d: isinstance(d, dict) and bool(d.get('ok')), 'postprocess': lambda d: d,
                }
                for i in range(4)
            }
            with patch.dict(os.environ, {'CODEX_THREAD_ID': 'codex-thread-xyz', 'LV_OBSERVABILITY_REGISTRY': str(root / 'reg')}), \
                 patch.object(sr, '_capture_live_tasks', return_value=list(live_map.values())):
                p_multi = sr.plan_stage('stage1', course=_write_json(root / 'c.json', {'source': {'rate': '25', 'frames': 100}}), run=run_dir, batch_size=2)
            self.assertEqual(len(p_multi['batches']), 2)

            # (a) & (b) Explicit bounds [100,130] (5000 tok) -> [130,150] (identical payload + 5000 tok) -> retry [100,130] noop
            b0 = p_multi['batches'][0]['obs_batch_id']
            b1 = p_multi['batches'][1]['obs_batch_id']
            p_multi_p = Path(p_multi['plan_path'])
            with patch.object(sr, '_load_live_task_map', return_value=live_map):
                sr.record_results(p_multi_p, {
                    'started_at_epoch': 100.0, 'ended_at_epoch': 130.0,
                    'token_usage': {'input_tokens': 4000, 'output_tokens': 1000, 'total_tokens': 5000},
                    'results': [{'task_id': 't0', 'payload': {'ok': True}}, {'task_id': 't1', 'payload': {'ok': True}}],
                }, finalize=False)
                # 2nd parallel batch (batch 1) recorded concurrently at [105, 125] with 3000 tokens
                sr.record_results(p_multi_p, {
                    'started_at_epoch': 105.0, 'ended_at_epoch': 125.0,
                    'token_usage': {'input_tokens': 2400, 'output_tokens': 600, 'total_tokens': 3000},
                    'results': [{'task_id': 't2', 'payload': {'ok': True}}, {'task_id': 't3', 'payload': {'ok': True}}],
                }, finalize=False)
                # Distinct explicit interval [130, 150] on batch 0 with IDENTICAL payload & IDENTICAL tokens -> -r2!
                sr.record_results(p_multi_p, {
                    'started_at_epoch': 130.0, 'ended_at_epoch': 150.0,
                    'token_usage': {'input_tokens': 4000, 'output_tokens': 1000, 'total_tokens': 5000},
                    'results': [{'task_id': 't0', 'payload': {'ok': True}}, {'task_id': 't1', 'payload': {'ok': True}}],
                }, finalize=False)
                # Exact retry of [100, 130] -> strict NO-OP!
                sr.record_results(p_multi_p, {
                    'started_at_epoch': 100.0, 'ended_at_epoch': 130.0,
                    'token_usage': {'input_tokens': 4000, 'output_tokens': 1000, 'total_tokens': 5000},
                    'results': [{'task_id': 't0', 'payload': {'ok': True}}, {'task_id': 't1', 'payload': {'ok': True}}],
                }, finalize=False)
            pr.generate(run_dir)
            perf = json.loads((run_dir / 'observability' / 'performance.json').read_text())
            self.assertAlmostEqual(perf['agent_batch_union_seconds'], 50.0, places=2)
            self.assertEqual(perf['total_tokens_observed']['total_tokens'], 13000)
            self.assertTrue((run_dir / 'observability' / 'batches' / f'{b0}.json').is_file())
            self.assertTrue((run_dir / 'observability' / 'batches' / f'{b1}.json').is_file())
            self.assertTrue((run_dir / 'observability' / 'batches' / f'{b0}-r2.json').is_file())
            self.assertFalse((run_dir / 'observability' / 'batches' / f'{b0}-r3.json').exists())

            # (c) All 4 non-both-endpoint timing_key modes end-to-end through sr.record_results across distinct wall-clock timestamps
            e2e_modes = [
                ('start_only', {'started_at_epoch': 200.0}),
                ('end_only', {'ended_at_epoch': 250.0}),
                ('dur_only', {'elapsed_seconds': 12.5}),
                ('implicit', {}),
            ]
            for label, env_fields in e2e_modes:
                m_run = root / f'run_{label}'
                m_run.mkdir()
                _write_json(m_run / 'state.json', {
                    'received_at_epoch': 180.0,
                    'invocations': [{'trace_id': 'i1', 'status': 'needs-agent', 'start_epoch': 180.0, 'end_epoch': 185.0}],
                    'stages': {}, 'status': 'needs-agent',
                })
                m_live = {
                    'tx': {
                        'task_id': 'tx', 'version_key': 'vk1', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                        'output_path': m_run / 'obs-tx.json', 'media_paths': [str(wavs[0])],
                        'validator': lambda d: isinstance(d, dict) and bool(d.get('ok')), 'postprocess': lambda d: d,
                    }
                }
                with patch.object(sr, '_capture_live_tasks', return_value=list(m_live.values())), \
                     patch('subscription_runner.time.time', return_value=190.0):
                    mp = sr.plan_stage('stage1', course=_write_json(root / f'c_{label}.json', {'source': {'rate': '25', 'frames': 100}}), run=m_run)
                mbid = mp['batches'][0]['obs_batch_id']
                mp_p = Path(mp['plan_path'])
                env_payload = {**env_fields, 'token_usage': {'input_tokens': 100, 'output_tokens': 50}, 'results': [{'task_id': 'tx', 'payload': {'ok': True}}]}
                with patch.object(sr, '_load_live_task_map', return_value=m_live):
                    with patch('subscription_runner.time.time', return_value=220.0):
                        r1 = sr.record_results(mp_p, env_payload, finalize=False)
                    perf_a = json.loads((m_run / 'observability' / 'performance.json').read_text())
                    ev_count_before = len(obs.events(m_run))
                    with patch('subscription_runner.time.time', return_value=320.0):
                        r2 = sr.record_results(mp_p, env_payload, finalize=False)
                    perf_b = json.loads((m_run / 'observability' / 'performance.json').read_text())
                self.assertTrue(r2['observability_batch'].get('deduplicated'), label)
                self.assertFalse((m_run / 'observability' / 'batches' / f'{mbid}-r2.json').exists(), label)
                self.assertEqual(len(obs.events(m_run)), ev_count_before, label)
                self.assertEqual(perf_a['agent_batch_union_seconds'], perf_b['agent_batch_union_seconds'], label)
                self.assertEqual(perf_a['total_tokens_observed'], perf_b['total_tokens_observed'], label)

            # (d) r9 -> r10 numeric progression (NOT lexicographical!) + post-r10 performance_report aggregation
            bid_r10 = obs.digest(['r10-test'])[:32]
            for att in range(1, 11):
                r_att = obs.record_subscription_batch(
                    run_dir, batch_id=bid_r10, stage='stage2', task_ids=['t_num'],
                    start_epoch=400.0 + att * 10, end_epoch=405.0 + att * 10,
                    payload_digest=f'payload-v{att}',
                    timing_key={'mode': 'explicit_bounds', 'start': 400.0 + att * 10, 'end': 405.0 + att * 10},
                    token_usage={'input_tokens': 100 * att, 'output_tokens': 50 * att},
                )
                self.assertEqual(r_att['attempt'], att)
            self.assertTrue((run_dir / 'observability' / 'batches' / f'{bid_r10}-r10.json').is_file())
            pr.generate(run_dir)
            perf_r10 = json.loads((run_dir / 'observability' / 'performance.json').read_text())
            r10_batches = [b for b in perf_r10['agent_batches'] if b['batch_id'] == bid_r10 or str(b['batch_id']).startswith(f'{bid_r10}-r')]
            self.assertEqual({b['attempt'] for b in r10_batches}, set(range(1, 11)))
            self.assertAlmostEqual(perf_r10['agent_batch_union_seconds'], 100.0, places=2)
            self.assertEqual(
                perf_r10['total_tokens_observed'],
                {'input_tokens': 15900, 'output_tokens': 5350, 'total_tokens': 21250},
            )

    def test_t16_explicit_cli_tokens_and_omitted_tokens_remain_null(self):
        """T16: CLI --usage-json / --model / --duration-seconds populate total_tokens_observed; omitted tokens keep None."""
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory(prefix='sub_t16_') as tmp:
            root = Path(tmp)
            run_dir = root / 'run'
            run_dir.mkdir()
            _write_json(run_dir / 'state.json', {'received_at_epoch': 100.0, 'invocations': [], 'stages': {}, 'status': 'needs-agent'})
            w = root / 'm0.wav'; w.write_bytes(b'wav')
            live_map = {
                't0': {
                    'task_id': 't0', 'version_key': 'vk1', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                    'output_path': root / 'obs-t0.json', 'media_paths': [str(w)],
                    'validator': lambda d: isinstance(d, dict) and bool(d.get('ok')), 'postprocess': lambda d: d,
                },
                't1': {
                    'task_id': 't1', 'version_key': 'vk1', 'schema_version': '2.0', 'normalizer_version': 'norm-v1',
                    'output_path': root / 'obs-t1.json', 'media_paths': [str(w)],
                    'validator': lambda d: isinstance(d, dict) and bool(d.get('ok')), 'postprocess': lambda d: d,
                },
            }
            course_p = _write_json(root / 'c.json', {'source': {'rate': '25', 'frames': 100}})
            with patch.object(sr, '_capture_live_tasks', return_value=list(live_map.values())):
                p = sr.plan_stage('stage1', course=course_p, run=run_dir, batch_size=1)
            in0 = _write_json(root / 'in0.json', [{'task_id': 't0', 'payload': {'ok': True}}])
            in1 = _write_json(root / 'in1.json', [{'task_id': 't1', 'payload': {'ok': True}}])
            with patch.object(sr, '_load_live_task_map', return_value=live_map), \
                 patch.object(sr, '_finalize_stage_if_complete', return_value=None), \
                 redirect_stdout(io.StringIO()):
                sr.main(['record', '--plan', p['plan_path'], '--input', str(in0), '--duration-seconds', '15.0', '--model', 'gemini-pro'])
            perf1 = json.loads((run_dir / 'observability' / 'performance.json').read_text())
            self.assertIsNone(perf1['total_tokens_observed'])
            self.assertAlmostEqual(perf1['agent_batch_union_seconds'], 15.0, places=2)

            with patch.object(sr, '_load_live_task_map', return_value=live_map), \
                 patch.object(sr, '_finalize_stage_if_complete', return_value=None), \
                 redirect_stdout(io.StringIO()):
                sr.main(['record', '--plan', p['plan_path'], '--input', str(in1), '--duration-seconds', '20.0',
                         '--model', 'gemini-pro', '--usage-json', '{"input_tokens": 300, "output_tokens": 50}'])
            perf2 = json.loads((run_dir / 'observability' / 'performance.json').read_text())
            self.assertEqual(perf2['total_tokens_observed']['total_tokens'], 350)
            self.assertIn('gemini-pro', perf2['agent_batches'][-1]['models'])


if __name__ == '__main__':
    unittest.main()
