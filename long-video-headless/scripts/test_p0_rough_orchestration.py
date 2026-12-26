"""Unit and regression tests for P0 rough-orchestration stability & performance fixes (B1, B4, B5, P3, P4)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import time
import unittest
import urllib.error
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import api_batch_runner as abr
import course_plan as cp
import delivery_plan as dp
import evidence_integrity as ei
import heygen_api_upload as hau
import heygen_return as hr
import heygen_upload as hu
import interpretation_review as ir
import observability as obs
import performance_report as pr
import shared_padding as sp
import subscription_runner as sr
from subtitles import Cue, serialize


def _write_test_wav(path: Path, samples: list[int], rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack(f'<{len(samples)}h', *samples))


def _read_wav_samples(path: Path) -> tuple[int, list[int]]:
    with wave.open(str(path), 'rb') as wf:
        raw = wf.readframes(wf.getnframes())
        count = len(raw) // 2
        return wf.getframerate(), list(struct.unpack(f'<{count}h', raw))


class P0RoughOrchestrationTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # B1: evidence_integrity 02_output interval check + caching
    # ------------------------------------------------------------------
    def test_b1_02_output_claim_out_of_range_rejected_and_in_range_accepted(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            obs_file = root / 'obs-02.json'
            obs_data = {
                'contract': 'raw-perception-observation-v1',
                'obs_id': 'obs-02-test',
                'axis': '02_output',
                'output_range': [100, 200],
                'result': {'output_range': [100, 200], 'ok': True},
            }
            obs_file.write_text(json.dumps(obs_data), encoding='utf-8')

            # Verify _extract_obs_declared_span recognizes '02_output' (previously broken by '02_timeline' typo).
            self.assertEqual(ei._extract_obs_declared_span(obs_data, '02_output'), (100, 200))

            # In-range claim must pass.
            good_claim = ei.build_obs_claim(
                conclusion_kind='residual_verdict',
                subject_id='res-1',
                interval=[120, 180],
                coordinate_axis='02_output',
                obs_path=obs_file,
                version_binding={'axis': '02_output'},
                matched_record={'ok': True},
            )
            ei.validate_obs_claim(good_claim, expected_axis='02_output', require_full_coverage=True)

            # Out-of-range 02_output claim (beyond 150-frame boundary tolerance) MUST now be rejected!
            bad_claim = ei.build_obs_claim(
                conclusion_kind='residual_verdict',
                subject_id='res-2',
                interval=[500, 700],
                coordinate_axis='02_output',
                obs_path=obs_file,
                version_binding={'axis': '02_output'},
                matched_record={'ok': True},
            )
            with self.assertRaises(ei.ObservationIntegrityError):
                ei.validate_obs_claim(bad_claim, expected_axis='02_output', require_full_coverage=True)

    def test_b1_cached_sha_and_replay_manifest_cache_invalidation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / 'sample.bin'
            f.write_bytes(b'version-1')
            h1 = ei.cached_sha(f)
            self.assertEqual(h1, hashlib.sha256(b'version-1').hexdigest())
            with patch.object(ei, 'sha', side_effect=AssertionError('must hit sha cache')):
                self.assertEqual(ei.cached_sha(f), h1)
            f.write_bytes(b'version-2-longer')
            h2 = ei.cached_sha(f)
            self.assertEqual(h2, hashlib.sha256(b'version-2-longer').hexdigest())
            self.assertNotEqual(h1, h2)

            # Replay manifest cache lookup and invalidation on update.
            run_dir = root / 'run'
            exp_dir = run_dir / 'evidence' / 'replay-expected'
            exp_dir.mkdir(parents=True)
            obs_path = run_dir / 'evidence' / 'perception' / 'obs-a.json'
            obs_path.parent.mkdir(parents=True)
            obs_path.write_text('{}', encoding='utf-8')
            manifest = exp_dir / 'batch1.json'
            manifest.write_text(json.dumps({
                'entries': [{'obs_path': str(obs_path), 'obs_sha256': h1}],
            }), encoding='utf-8')
            hit1 = ei.lookup_replay_expected_entry(run_dir, obs_path)
            self.assertIsNotNone(hit1)
            self.assertEqual(hit1['obs_sha256'], h1)
            manifest.write_text(json.dumps({
                'entries': [{'obs_path': str(obs_path), 'obs_sha256': h2, 'updated': True}],
            }), encoding='utf-8')
            hit2 = ei.lookup_replay_expected_entry(run_dir, obs_path)
            self.assertIsNotNone(hit2)
            self.assertEqual(hit2['obs_sha256'], h2)

    # ------------------------------------------------------------------
    # B4: subscription_runner multi-batch stage2-followups + ledger lock + merge claim lease
    # ------------------------------------------------------------------
    def test_b4_subscription_stage2_followups_multibatch_no_stale_deadlock(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            course = root / 'course.json'
            course.write_text(json.dumps({
                'course_id': 'demo',
                'source': {'path': str(root / 'src.mp4'), 'rate': '25', 'frames': 2000},
            }), encoding='utf-8')
            run = root / 'run'
            (run / 'evidence' / 'perception').mkdir(parents=True)
            (run / 'reviews').mkdir(parents=True)
            (run / 'state.json').write_text(json.dumps({'status': 'ok'}), encoding='utf-8')

            out1 = run / 'evidence' / 'perception' / 'obs-f1.json'
            out2 = run / 'evidence' / 'perception' / 'obs-f2.json'
            media1 = run / 'evidence' / 'f1.wav'
            media2 = run / 'evidence' / 'f2.wav'
            media1.write_bytes(b'wav1')
            media2.write_bytes(b'wav2')

            def fake_capture(stage, **kwargs):
                def _mk_task(tid: str, out_p: Path, med_p: Path, vk: str):
                    def _finalize(parsed, model_name):
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        out_p.write_text(json.dumps({
                            'contract': 'raw-perception-observation-v1',
                            'task_id': tid,
                            'version_key': vk,
                            'model': model_name,
                            'result': parsed,
                            'media_files': [{'path': str(med_p), 'sha256': dp.sha(med_p), 'bytes': med_p.stat().st_size}],
                        }), encoding='utf-8')
                    def _validator(parsed):
                        return parsed
                    return {
                        'id': tid,
                        'task_id': tid,
                        'stage': stage,
                        'prompt': f'prompt-{tid}',
                        'media_paths': [str(med_p)],
                        'output_path': str(out_p),
                        'version_key': vk,
                        'schema_version': 'test-schema-v1',
                        'normalizer_version': 'test-norm-v1',
                        'expected_contract': 'raw-perception-observation-v1',
                        'validator': _validator,
                        'finalize': _finalize,
                    }
                return [
                    _mk_task('f1', out1, media1, 'vk-f1-base'),
                    _mk_task('f2', out2, media2, 'vk-f2-base'),
                ]

            with patch.object(sr, '_capture_live_tasks', side_effect=fake_capture), \
                 patch.object(sr, '_finalize_stage_if_complete', return_value={'stage': 'stage2-followups', 'ok': True}):
                plan = sr.plan_stage('stage2-followups', course=course, run=run, batch_size=1)
                plan_path = Path(plan['plan_path'])
                self.assertEqual(len(plan['tasks']), 2)
                self.assertEqual(len(plan['batches']), 2)

                # Batch 1 writes out1 into evidence/perception/obs-f1.json.
                r1 = sr.record_results(plan_path, [{
                    'task_id': 'f1',
                    'version_key': 'vk-f1-base',
                    'model': 'test-model',
                    'audio_capability': 'native_audio',
                    'payload': {'ok': 1},
                }])
                self.assertTrue(r1['ok'])
                self.assertEqual(r1['recorded_count'], 1)
                self.assertTrue(out1.is_file())

                # Batch 2 MUST succeed without plan_stale_upstream_changed or plan_stale_version_key!
                r2 = sr.record_results(plan_path, [{
                    'task_id': 'f2',
                    'version_key': 'vk-f2-base',
                    'model': 'test-model',
                    'audio_capability': 'native_audio',
                    'payload': {'ok': 2},
                }])
                self.assertTrue(r2['ok'])
                self.assertEqual(r2['recorded_count'], 1)
                self.assertTrue(out2.is_file())

                ver = sr.verify_plan(plan_path)
                self.assertTrue(ver['ok'])
                self.assertEqual(ver['missing'], [])
                self.assertEqual(ver['invalid'], [])
                self.assertEqual(ver['plan_drifts'], [])

    def test_b4_api_batch_ledger_concurrent_append_no_corruption(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / 'run'
            run_dir.mkdir()
            n_threads = 8
            per_thread = 25

            def worker(tid: int):
                for i in range(per_thread):
                    abr._append_ledger(run_dir, {'tid': tid, 'seq': i, 'payload': 'x' * 120})

            with ThreadPoolExecutor(max_workers=n_threads) as pool:
                list(pool.map(worker, range(n_threads)))

            ledger = run_dir / 'observability' / 'api-ledger.jsonl'
            lines = ledger.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), n_threads * per_thread)
            parsed = [json.loads(line) for line in lines]
            self.assertEqual(len({(r['tid'], r['seq']) for r in parsed}), n_threads * per_thread)

    def test_b4_merge_jobs_claim_ttl_expiry_and_dead_pid_reclaim(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            run = root / 'run'
            run.mkdir()
            jobs = run / 'merge-jobs.json'
            source = [Cue('1', 0, 10000, ('原文一',)), Cue('2', 30000, 40000, ('原文二',))]
            raw = serialize(source)
            chinese = root / 'source.srt'
            chinese.write_bytes(raw)
            binding = {'source_srt_sha256': dp.sha(chinese), 'adopted_axis': 'synthetic-02'}
            manifest = {'root': str(root), 'content': '演讲', 'source': {'rate': '25', 'frames': 1500}}
            course = root / 'course.json'
            course.write_text(json.dumps(manifest), encoding='utf-8')
            snapshot = {'markers': {}}
            edit = {'frames': 1500}
            stack.enter_context(patch('delivery_plan.context', return_value=(
                manifest, {}, edit, snapshot, chinese, binding)))
            stack.enter_context(patch('delivery_plan.subtitle_boundaries', return_value=([0], [])))
            stack.enter_context(patch('delivery_plan._grouping_speech', return_value=([], [])))

            _, groups, _ = dp.merge_group_policy()
            codes = [c for g in groups for c in g['languages']]
            inputs = {}
            for code in codes:
                t_srt = root / f'{code}.srt'
                t_srt.write_bytes(serialize([Cue(c.id, c.start, c.end, ((code * 50)[:50],)) for c in source]))
                team = root / f'{code}-team.json'
                team.write_text(json.dumps({
                    'binding': binding, 'status': 'approved-final', 'version': 'v1',
                    'language_code': code, 'language': code, 'srt': dp.record(t_srt),
                }), encoding='utf-8')
                review = root / f'{code}-review.json'
                review.write_text(json.dumps({
                    'team_manifest_sha256': dp.sha(team),
                    'groups': [{'cue_ids': [c.id], 'sentence_reviewed': True, 'role': 'lecturer'} for c in source],
                    'merge_constraints': {'speakers_by_cue': {'1': 'lecturer', '2': 'lecturer'}, 'protected_ranges_ms': []},
                }), encoding='utf-8')
                inputs[code] = {'team': dp.record(team), 'review': dp.record(review)}
            plan = root / 'dispatch.json'
            plan.write_text(json.dumps({'binding': binding, 'languages': inputs}), encoding='utf-8')

            dp.merge_jobs_init(course, run, plan, jobs)
            first = dp.merge_jobs_claim(course, run, 'pilot-mn', 'worker-a', jobs, claim_ttl_seconds=60)
            self.assertTrue(first['claimed'])

            denied = dp.merge_jobs_claim(course, run, 'pilot-mn', 'worker-b', jobs, claim_ttl_seconds=60)
            self.assertFalse(denied['claimed'])
            self.assertEqual(denied['reason'], 'group-already-claimed')

            # Case 1: TTL expiry allows worker-b to reclaim and resets stuck running language cleanly.
            st = dp.load(jobs)
            st['groups']['pilot-mn']['claim']['claimed_epoch'] = time.time() - 120
            jobs.write_text(json.dumps(st), encoding='utf-8')
            reclaimed = dp.merge_jobs_claim(course, run, 'pilot-mn', 'worker-b', jobs, claim_ttl_seconds=60)
            self.assertTrue(reclaimed['claimed'])
            self.assertEqual(reclaimed['worker'], 'worker-b')
            self.assertEqual(reclaimed['reclaimed_from']['reason'], 'lease-expired')
            self.assertEqual(reclaimed['reclaimed_from']['previous_worker'], 'worker-a')
            self.assertIn('mn', reclaimed['languages'])

            # Case 2: Dead local PID allows immediate reclaim even before TTL expiry.
            with patch.object(dp, '_pid_alive', return_value=False):
                reclaimed2 = dp.merge_jobs_claim(course, run, 'pilot-mn', 'worker-c', jobs, claim_ttl_seconds=3600)
            self.assertTrue(reclaimed2['claimed'])
            self.assertEqual(reclaimed2['worker'], 'worker-c')
            self.assertEqual(reclaimed2['reclaimed_from']['reason'], 'worker-pid-dead')
            st_after = dp.load(jobs)
            reclaim_events = [h for h in st_after['history'] if h.get('event') == 'claim_reclaimed']
            self.assertEqual(len(reclaim_events), 2)

    # ------------------------------------------------------------------
    # B5: HeyGen proxy tunnel, S3 PUT retry, proofread crash recovery, HTTP Range resume
    # ------------------------------------------------------------------
    def test_b5_heygen_https_proxy_tunnel_and_s3_put_retry(self):
        client = hau.HeyGenV3Client('test-key')
        fake_conn = MagicMock()
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://alice:secret@proxy.internal:8443', 'NO_PROXY': ''}, clear=False), \
             patch('heygen_api_upload.proxy_bypass', return_value=False), \
             patch('heygen_api_upload.http.client.HTTPSConnection', return_value=fake_conn) as mock_cls:
            conn = client._open_https_connection('api.heygen.com', 443, timeout=30)
            self.assertIs(conn, fake_conn)
            mock_cls.assert_called_once()
            args, _ = mock_cls.call_args
            self.assertEqual(args[0], 'proxy.internal')
            self.assertEqual(args[1], 8443)
            fake_conn.set_tunnel.assert_called_once()
            t_args, t_kwargs = fake_conn.set_tunnel.call_args
            self.assertEqual(t_args[0], 'api.heygen.com')
            self.assertEqual(t_args[1], 443)
            self.assertIn('Proxy-Authorization', t_kwargs['headers'])

        # S3 PUT retries transient OSError & HTTP 503, succeeds on attempt 3.
        with TemporaryDirectory() as tmp:
            f = Path(tmp) / 'clip.mov'
            f.write_bytes(b'0123456789')
            attempts = {'n': 0}

            def make_conn(*args, **kwargs):
                c = MagicMock()
                attempts['n'] += 1
                n = attempts['n']
                if n == 1:
                    c.endheaders.side_effect = OSError('connection reset')
                elif n == 2:
                    resp = MagicMock(status=503)
                    resp.read.return_value = b'slow down'
                    c.getresponse.return_value = resp
                else:
                    resp = MagicMock(status=200)
                    resp.read.return_value = b''
                    c.getresponse.return_value = resp
                return c

            with patch.object(client, '_open_https_connection', side_effect=make_conn), \
                 patch('heygen_api_upload.time.sleep') as mock_sleep:
                status = client.put_presigned_file(
                    'https://s3.example.com/bucket/key', f, {}, content_type='video/quicktime', retries=3
                )
            self.assertEqual(status, 200)
            self.assertEqual(attempts['n'], 3)
            self.assertEqual(mock_sleep.call_count, 2)

            # Non-retryable 403 fails immediately without sleeping.
            attempts['n'] = 0
            def make_403(*args, **kwargs):
                attempts['n'] += 1
                c = MagicMock()
                resp = MagicMock(status=403)
                resp.read.return_value = b'SignatureDoesNotMatch'
                c.getresponse.return_value = resp
                return c

            with patch.object(client, '_open_https_connection', side_effect=make_403), \
                 patch('heygen_api_upload.time.sleep') as mock_sleep:
                with self.assertRaises(hau.HeyGenApiError) as cm:
                    client.put_presigned_file(
                        'https://s3.example.com/bucket/key', f, {}, content_type='video/quicktime', retries=3
                    )
            self.assertEqual(cm.exception.http_status, 403)
            self.assertEqual(attempts['n'], 1)
            self.assertEqual(mock_sleep.call_count, 0)

    def test_b5_heygen_proofread_crash_recovery_skips_duplicate_create(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / 'seg01.mov'
            video.write_bytes(b'video-bytes')
            srt = root / 'zh.srt'
            srt.write_text('1\n00:00:00,000 --> 00:00:01,000\n你好\n', encoding='utf-8')
            course = {'root': str(root), 'content': '测试课', 'course': '测试课'}
            course_path = root / 'course.json'
            course_path.write_text(json.dumps(course), encoding='utf-8')
            media_key = 'a' * 64
            folder = hu.ledger(course, media_key)
            folder.mkdir(parents=True, exist_ok=True)
            intent = {
                'schema': 3,
                'action': 'upload-video-and-create-proofread',
                **hu.proofread_contract(),
                'account': 'acct-1',
                'workspace': 'ws-1',
                'media_key': media_key,
                'ordinal': 1,
                'initial_language': 'mn',
                'video': dp.record(video),
                'video_sha256': dp.sha(video),
                'source_srt': dp.record(srt),
            }
            intent_path = folder / 'intent.json'
            intent_path.write_text(json.dumps(intent), encoding='utf-8')

            # Pre-seed journal as if process crashed right after create_proofread before writing proofread.json.
            (folder / 'api-upload-journal.json').write_text(json.dumps({
                'schema': 1,
                'media_key': media_key,
                'video_asset_id': 'vid-asset-1',
                'video_completed': True,
                'srt_asset_id': 'srt-asset-1',
                'srt_completed': True,
                'proofread_project_id': 'pr-existing-999',
                'status': 'proofread-created',
                'proofread_settings': dict(hu.REQUIRED_HEYGEN_PROOFREAD_SETTINGS),
            }), encoding='utf-8')

            api = MagicMock()
            api.create_direct_upload.side_effect = AssertionError('must NOT re-upload assets')
            api.create_proofread.side_effect = AssertionError('must NOT create duplicate proofread project')

            res = hau.execute_intent_upload(course_path, intent_path, account='acct-1', client=api)

            self.assertEqual(res['proofread_project_id'], 'pr-existing-999')
            self.assertEqual(res['status'], 'uploaded-and-registered')
            self.assertFalse(res['generation_started'])
            self.assertTrue((folder / 'proofread.json').is_file())
            api.create_proofread.assert_not_called()

    def test_b5_heygen_return_range_resume_206_200_416_and_sha_parity(self):
        full_payload = b'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789' * 200
        expected_sha = hashlib.sha256(full_payload).hexdigest()
        basis = {'task_id': 't1', 'language': 'mn'}

        class FakeResp:
            def __init__(self, status: int, data: bytes, headers: dict[str, str] | None = None):
                self.status = status
                self._buf = io.BytesIO(data)
                self.headers = headers or {}
            def read(self, n=-1):
                return self._buf.read(n)

        # Case 1: HTTP 206 resume from pre-existing partial .video.mp4.download file.
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'video.mp4'
            receipt = Path(tmp) / 'receipt.json'
            partial = dest.with_name('.' + dest.name + '.download')
            split = 1000
            partial.write_bytes(full_payload[:split])
            seen_ranges = []

            def fake_fetch(req, reader, *, timeout, attempts=3):
                rng = req.headers.get('Range')
                seen_ranges.append(rng)
                self.assertEqual(rng, f'bytes={split}-')
                return reader(FakeResp(
                    206,
                    full_payload[split:],
                    {'Content-Range': f'bytes {split}-{len(full_payload) - 1}/{len(full_payload)}'},
                ))

            fake_mi = {
                'streams': [
                    {'codec_type': 'video', 'width': 1920, 'height': 1080, 'nb_frames': '250', 'avg_frame_rate': '25/1'},
                    {'codec_type': 'audio', 'sample_rate': '48000', 'channels': 2},
                ],
                'format': {'duration': '10.0', 'format_name': 'mov,mp4,m4a,3gp,3g2,mj2', 'tags': {'major_brand': 'isom'}},
            }
            with patch('heygen_return.fetch', side_effect=fake_fetch), \
                 patch('heygen_return.media_info', return_value=fake_mi):
                info = hr.download('https://cdn.example.com/v.mp4', dest, receipt, basis, None)
            self.assertEqual(seen_ranges, [f'bytes={split}-'])
            self.assertEqual(info['video']['sha256'], expected_sha)
            self.assertEqual(dest.read_bytes(), full_payload)
            self.assertFalse(partial.exists())

        # Case 2: Server ignores Range and returns 200 -> full overwrite, exact SHA-256.
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'video2.mp4'
            receipt = Path(tmp) / 'receipt2.json'
            partial = dest.with_name('.' + dest.name + '.download')
            partial.write_bytes(b'stale-partial-prefix')

            with patch('heygen_return.fetch', side_effect=lambda req, reader, **kw: reader(FakeResp(200, full_payload))), \
                 patch('heygen_return.media_info', return_value=fake_mi):
                info = hr.download('https://cdn.example.com/v2.mp4', dest, receipt, basis, None)
            self.assertEqual(info['video']['sha256'], expected_sha)
            self.assertEqual(dest.read_bytes(), full_payload)

        # Case 3: HTTP 416 Range Not Satisfiable -> deletes stale .download and retries full download.
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'video3.mp4'
            receipt = Path(tmp) / 'receipt3.json'
            partial = dest.with_name('.' + dest.name + '.download')
            partial.write_bytes(b'oversized' * 2000)
            calls = {'n': 0}

            def fake_416_then_200(req, reader, *, timeout, attempts=3):
                calls['n'] += 1
                if calls['n'] == 1:
                    raise urllib.error.HTTPError(req.full_url, 416, 'Range Not Satisfiable', {}, None)
                self.assertIsNone(req.headers.get('Range'))
                return reader(FakeResp(200, full_payload))

            with patch('heygen_return.fetch', side_effect=fake_416_then_200), \
                 patch('heygen_return.media_info', return_value=fake_mi), \
                 patch('heygen_return.time.sleep'):
                info = hr.download('https://cdn.example.com/v3.mp4', dest, receipt, basis, None)
            self.assertEqual(calls['n'], 2)
            self.assertEqual(info['video']['sha256'], expected_sha)
            self.assertEqual(dest.read_bytes(), full_payload)

    # ------------------------------------------------------------------
    # P3: PaddingMap, direct WAV slicing, DeletedFrameMap, interpretation_review, borrow_guard
    # ------------------------------------------------------------------
    def test_p3_padding_map_equivalence_tamper_guard_and_speed(self):
        binding = {'adopted_axis': 'demo-axis'}
        safe_points = []
        cue_ranges = {}
        needs = []
        for i in range(40):
            f_start = i * 200
            f_end = f_start + 180
            cid = str(i + 1)
            cue_ranges[cid] = [f_start, f_end]
            safe_points.append({
                'id': f'sp-{i}',
                'frame': f_end,
                'kind': 'lecture_sentence_end',
                'role': 'lecturer',
                'confirmed': True,
                'evidence_ref': f'ev-{i}',
                'source_cue_ids': [cid],
                'binding': binding,
            })
            needs.append({
                'binding': binding,
                'language_code': 'id',
                'interval_frames': [f_start, f_end],
                'safe_point_id': f'sp-{i}',
                'groups': [{'source_cue_ids': [cid], 'target_lines': ['a' * (120 + (i % 5) * 10)]}],
            })
        plan = sp.build_plan(binding, '25', 10000, needs, anchors=[0], safe_points=safe_points, cue_ranges=cue_ranges)
        pm = sp.compile_padding_map(plan, binding)

        for f in range(0, 10001, 50):
            expected_after = f + sum(e['frames'] for e in plan['entries'] if e['before_frame'] <= f)
            expected_before = f + sum(e['frames'] for e in plan['entries'] if e['before_frame'] < f)
            self.assertEqual(pm.map_frame(f, 'after'), expected_after)
            self.assertEqual(pm.map_frame(f, 'before'), expected_before)
            self.assertEqual(sp.map_frame(plan, f, 'after'), expected_after)
            ms = round(Fraction(f * 1000) / 25)
            mapped_ms = pm.map_ms(ms, 'after')
            self.assertEqual(pm.inverse_ms(mapped_ms), ms)

        t0 = time.monotonic()
        for f in range(0, 10000, 5):
            sp.map_frame(plan, f, 'after')
        self.assertLess(time.monotonic() - t0, 0.5)

        tampered = deepcopy(plan)
        tampered['entries'][0]['frames'] += 1
        with self.assertRaisesRegex(ValueError, '内容校验'):
            sp.map_frame(tampered, 500)

    def test_p3_wav_slice_and_stitched_join_direct_wave_zero_ffmpeg(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / 'run'
            src_wav = run / 'evidence-audio' / 'source-original.wav'
            # 3 seconds @ 16kHz = 48000 samples
            samples = [(i % 1000) - 500 for i in range(48000)]
            _write_test_wav(src_wav, samples, rate=16000)
            video = root / 'source.mp4'
            video.write_bytes(b'dummy-video')

            slice_out = run / 'evidence' / 'slices' / 's1.wav'
            stitched_out = run / 'evidence' / 'slices' / 'join1.wav'

            # Direct wave slicing MUST NOT invoke ffmpeg subprocess at all!
            with patch('api_batch_runner.subprocess.run', side_effect=AssertionError('ffmpeg must not be called')):
                abr._extract_wav_slice(str(video), slice_out, 0.5, 0.75)
                abr._extract_stitched_join_wav(str(video), stitched_out, 0.25, 0.5, 1.5, 0.5)

            sr1, got1 = _read_wav_samples(slice_out)
            self.assertEqual(sr1, 16000)
            self.assertEqual(got1, samples[8000:20000])

            sr2, got2 = _read_wav_samples(stitched_out)
            self.assertEqual(sr2, 16000)
            self.assertEqual(got2, samples[4000:12000] + samples[24000:32000])

            # Fallback path (no source-original.wav): verify -ss appears BEFORE -i for fast seek!
            other_out = root / 'other' / 'join_fallback.wav'
            abr._ffmpeg_bin()  # warm cached binary discovery before patching subprocess.run
            recorded_cmds = []

            def fake_ffmpeg(cmd, **kwargs):
                recorded_cmds.append(cmd)
                _write_test_wav(Path(cmd[-1]), [0] * 160, rate=16000)
                return MagicMock(returncode=0)

            with patch('api_batch_runner.subprocess.run', side_effect=fake_ffmpeg):
                abr._extract_stitched_join_wav(str(video), other_out, 10.0, 2.0, 20.0, 2.0)
            self.assertEqual(len(recorded_cmds), 1)
            cmd = recorded_cmds[0]
            ss_indices = [i for i, tok in enumerate(cmd) if tok == '-ss']
            i_indices = [i for i, tok in enumerate(cmd) if tok == '-i']
            self.assertEqual(len(ss_indices), 2)
            self.assertEqual(len(i_indices), 2)
            self.assertLess(ss_indices[0], i_indices[0])
            self.assertLess(ss_indices[1], i_indices[1])

    def test_p3_deleted_frame_map_equivalence(self):
        deleted = [[i * 30, i * 30 + 10] for i in range(1, 300)]
        dmap = cp.DeletedFrameMap(deleted)
        for f in range(0, 9500, 7):
            naive = f - sum(max(0, min(f, b) - a) for a, b in deleted)
            self.assertEqual(dmap.map(f), naive)
            self.assertEqual(cp.mapped(f, deleted), naive)
        for a, b in [(0, 25), (25, 35), (30, 40), (40, 60), (45, 55), (9000, 9100)]:
            naive_ov = any(a < y and x < b for x, y in deleted)
            naive_cov = any(x <= a and b <= y for x, y in deleted)
            self.assertEqual(dmap.overlaps_any(a, b), naive_ov)
            self.assertEqual(dmap.covers_span(a, b), naive_cov)

    def test_p3_interpretation_review_bisect_equivalence(self):
        # Touching speech intervals [0, 100] and [100, 200] MUST NOT trigger crossing at frame=100!
        speech = [(0, 100), (100, 200), (250, 350)]
        captions = [(0, 100), (120, 260), (320, 400)]
        got = list(ir.gap_boundary_signals(speech, captions, 400, '25'))
        self.assertEqual(got, [
            (95, 145, 'subtitle_gap_boundary'),
            (235, 285, 'subtitle_gap_boundary'),
            (295, 345, 'subtitle_gap_boundary'),
        ])

        review = {
            'turns': [
                {'start': 0, 'end': 100, 'action': 'keep', 'actual_speakers': ['lecturer']},
                {'start': 80, 'end': 200, 'action': 'keep', 'actual_speakers': ['host']},
                {'start': 200, 'end': 300, 'action': 'keep', 'actual_speakers': ['lecturer'], 'role_precision': 'coarse'},
            ],
            'caption_groups': [
                {'source_indices': [0], 'output_indices': [0, 1], 'turn_mapping_reviewed': True,
                 'turn_evidence_ref': 'ev', 'segments': [{'a': 1}]},
            ],
        }
        before = {'tracks': {'subtitle': [
            {'start': 50, 'end': 120},
            {'start': 60, 'end': 130},
            {'start': 210, 'end': 290},
        ]}}
        pend = ir.role_pending(review, before)
        self.assertEqual(len(pend), 2)
        self.assertEqual(pend[0]['source_frames'], [200, 300])
        self.assertEqual(pend[1]['cue_index'], 1)
        self.assertEqual(pend[1]['roles'], ['host', 'lecturer'])

    def test_p3_delivery_plan_interval_helpers_equivalence(self):
        a = [(0, 10), (10, 20), (30, 50), (60, 80)]
        b = [(5, 15), (18, 35), (45, 70)]
        ma, _ = dp._merge_intervals(a)
        mb, _ = dp._merge_intervals(b)
        got = dp._intersect_sorted_ranges(ma, mb)
        self.assertEqual(got, [(5, 15), (18, 20), (30, 35), (45, 50), (60, 70)])
        m_got, s_got = dp._merge_intervals(got)
        self.assertTrue(dp._covers_merged(m_got, s_got, 5, 15))
        self.assertFalse(dp._covers_merged(m_got, s_got, 5, 16))
        self.assertTrue(dp._covers_merged(m_got, s_got, 62, 68))

    # ------------------------------------------------------------------
    # P4: observability runtime_metadata cache + deferred traced_cli report
    # ------------------------------------------------------------------
    def test_p4_runtime_metadata_caches_hashes_and_reloads_from_disk(self):
        with TemporaryDirectory() as tmp:
            reg = Path(tmp) / 'obs-reg'
            with patch.dict(os.environ, {'LV_OBSERVABILITY_REGISTRY': str(reg)}, clear=False):
                obs._RUNTIME_SHA_MEM_CACHE.clear()
                obs._RUNTIME_FFMPEG_MEM_CACHE.clear()
                m1 = obs.runtime_metadata()
                self.assertTrue(m1['code_signature'])
                self.assertTrue((reg / 'runtime-metadata-cache.json').is_file())

                with patch.object(obs, 'sha', side_effect=AssertionError('must hit mem cache')):
                    m2 = obs.runtime_metadata()
                self.assertEqual(m1['code_signature'], m2['code_signature'])

                obs._RUNTIME_SHA_MEM_CACHE.clear()
                obs._RUNTIME_FFMPEG_MEM_CACHE.clear()
                with patch.object(obs, 'sha', side_effect=AssertionError('must hit disk cache')):
                    m3 = obs.runtime_metadata()
                self.assertEqual(m1['code_signature'], m3['code_signature'])

    def test_p4_traced_cli_defers_html_generation_while_emitting_events(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            run = base / 'run'
            run.mkdir()
            obs.atomic(run / 'state.json', {'received_at_epoch': 100, 'stages': {}, 'invocations': [], 'status': 'ok'})
            with patch.dict(os.environ, {
                'LV_OBSERVABILITY_REGISTRY': str(base / 'reg'),
                'CODEX_THREAD_ID': '',
                'LV_OBSERVABILITY_EAGER_REPORT': '',
            }, clear=False):
                self.assertEqual(obs.traced_cli(lambda: 42, 'delivery_plan.py', ['merge', '--run', str(run)]), 42)
                evs = obs.events(run)
                self.assertEqual([e['kind'] for e in evs], ['external_command_begin', 'external_command_end'])
                self.assertFalse((run / 'observability' / 'performance.html').exists())

                pr.generate(run)
                perf = obs.load(run / 'observability' / 'performance.json')
                self.assertEqual(len(perf['external_commands']), 1)
                self.assertEqual(perf['external_commands'][0]['status'], 'passed')
                self.assertTrue((run / 'observability' / 'performance.html').is_file())


if __name__ == '__main__':
    unittest.main()
