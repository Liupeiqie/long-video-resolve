"""Regression tests for colleague field failures: FFmpeg 9, exFAT, remount st_dev, languages, 42s cap, and engines pin."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import api_batch_runner as abr
import boundary_adjudicator as ba
import course_plan as cp
import edit_finish as ef
import headless_timeline as ht
import media_engine as me
import observability as obs
import scene_detection as sd
import setup_env as se


class TestColleagueHardening(unittest.TestCase):
    def test_identity_omits_volatile_st_dev_and_accepts_legacy_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'sample.bin'
            f.write_bytes(b'hello-world')
            ident = sd.identity(f)
            self.assertNotIn('device', ident)
            self.assertEqual(set(ident.keys()), {'size', 'mtime_ns', 'inode'})
            # Legacy recorded identity with a different st_dev must still match via same_identity
            legacy = {**ident, 'device': 99999999}
            self.assertTrue(sd.same_identity(ident, legacy))
            self.assertFalse(sd.same_identity(ident, {**ident, 'size': ident['size'] + 1}))

    def test_safe_link_or_copy_and_publish_fallback_on_exfat_eopnotsupp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'src.bin'
            dst = root / 'dst.bin'
            src.write_bytes(b'abc123')

            def fake_link(_a, _b):
                raise OSError(errno.EOPNOTSUPP, 'Operation not supported')

            with patch('os.link', side_effect=fake_link):
                cp.safe_link_or_copy(src, dst, move=False)
                self.assertEqual(dst.read_bytes(), b'abc123')
                self.assertTrue(src.exists())
                # Existing destination must still raise FileExistsError (no silent overwrite)
                with self.assertRaises(FileExistsError):
                    cp.safe_link_or_copy(src, dst, move=False)

                # course_plan.publish and scene_detection.publish work cleanly without os.link
                j1 = root / 'plan.json'
                cp.publish(j1, {'ok': 1})
                self.assertEqual(json.loads(j1.read_text(encoding='utf-8')), {'ok': 1})
                # Identical re-publish succeeds; conflicting re-publish fails
                cp.publish(j1, {'ok': 1})
                with self.assertRaises(ValueError):
                    cp.publish(j1, {'ok': 2})

                j2 = root / 'scan.json'
                sd.publish(j2, b'{"cuts": []}\n', replace=False)
                self.assertEqual(j2.read_bytes(), b'{"cuts": []}\n')
                with self.assertRaises(FileExistsError):
                    sd.publish(j2, b'{"cuts": [1]}\n', replace=False)

    def test_appledouble_dot_underscore_files_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            batches = run / 'observability' / 'batches'
            events = run / 'observability' / 'events'
            batches.mkdir(parents=True)
            events.mkdir(parents=True)
            # Binary AppleDouble garbage that would crash json.loads / UTF-8 decode
            (batches / '._batch1.json').write_bytes(b'\x00\x05\x16\x07\xff\xfe\x80')
            (events / '._ev1.json').write_bytes(b'\x00\x05\x16\x07\xff\xfe\x80')
            (batches / 'b1.json').write_text(json.dumps({
                'batch_id': 'b1', 'stage': 'decisions', 'status': 'running', 'audio_capability': 'native_audio',
            }), encoding='utf-8')
            (events / 'e1.json').write_text(json.dumps({
                'event_id': 'e1', 'epoch': 1.0, 'monotonic_ns': 1, 'kind': 'test',
            }), encoding='utf-8')

            cap, bid = obs.verify_batch_audio_capability(run, 'decisions', {'audio_capability': 'native_audio'})
            self.assertEqual((cap, bid), ('native_audio', 'b1'))
            evs = obs.events(run)
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]['event_id'], 'e1')

    def test_ffmpeg_filter_complex_script_flag_detection(self):
        with patch.object(me, '_FILTER_SCRIPT_FLAG_CACHE', None):
            with patch('subprocess.check_output', return_value='ffmpeg version 9.0.2 Copyright (c) 2000-2026\n'):
                self.assertEqual(me.filter_complex_script_flag(), '-/filter_complex')
        with patch.object(me, '_FILTER_SCRIPT_FLAG_CACHE', None):
            with patch('subprocess.check_output', side_effect=[
                'ffmpeg version 8.1 Copyright (c) 2000-2026\n',
                '-filter_complex_script filename\n',
            ]):
                self.assertEqual(me.filter_complex_script_flag(), '-filter_complex_script')

    def test_resolve_course_languages_merges_source_languages_json_and_strings(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / 'source-languages.json').write_text(json.dumps({
                'languages': {
                    'lecturer': {'code': 'zh', 'confirmed': True},
                    'interpreter': {'code': 'en', 'confirmed': True},
                    'subtitle': {'code': 'zh', 'confirmed': True},
                }
            }), encoding='utf-8')
            course = {'source_languages': {'subtitle': 'zh'}}
            self.assertEqual(abr._resolve_course_languages(course, run), ('zh', 'en', 'zh'))
            # Bare string codes in course.json also work without source-languages.json
            course_str = {'source_languages': {'lecturer': 'bo', 'interpreter': 'en', 'subtitle': 'zh'}}
            self.assertEqual(abr._resolve_course_languages(course_str, None), ('bo', 'en', 'zh'))

    def test_engines_version_pinning_and_package_integrity(self):
        self.assertEqual(se.parse_version_tuple('ffmpeg version 9.0.2 Copyright (c)'), (9, 0, 2))
        self.assertEqual(se.parse_version_tuple('ffmpeg version n8.1-12-gabc'), (8, 1, 0))
        self.assertTrue(se.version_satisfies((8, 1, 0), '>=7.0,<10.0'))
        self.assertTrue(se.version_satisfies((9, 0, 2), '>=7.0,<10.0'))
        self.assertFalse(se.version_satisfies((6, 1, 1), '>=7.0,<10.0'))
        self.assertFalse(se.version_satisfies((10, 0, 0), '>=7.0,<10.0'))

        # Verify engine check fails fast when ffmpeg is out of range
        bad_bins = {
            'ffmpeg': {'ok': True, 'path': '/fake/ffmpeg', 'version': 'ffmpeg version 6.1.1'},
            'ffprobe': {'ok': True, 'path': '/fake/ffprobe', 'version': 'ffprobe version 6.1.1'},
        }
        res = se.check_engines(binaries=bad_bins, smoke_ffmpeg=False)
        self.assertFalse(res['ok'])
        self.assertTrue(any('ffmpeg' in f for f in res['failures']))

        # Verify PACKAGE.json integrity check detects modification
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'a.py').write_text('x = 1\n', encoding='utf-8')
            (root / 'PACKAGE.json').write_text(json.dumps({
                'version': '1.0.0-test',
                'engines': se.DEFAULT_ENGINES,
                'files': {'a.py': se.file_sha256(root / 'a.py')},
            }), encoding='utf-8')
            self.assertTrue(se.check_package_integrity(root)['ok'])
            (root / 'a.py').write_text('x = 2\n', encoding='utf-8')
            chk = se.check_package_integrity(root)
            self.assertFalse(chk['ok'])
            self.assertEqual(chk['modified'], ['a.py'])

    def test_verify_audio_falls_back_to_exact_full_pcm_on_ffmpeg9_short_window(self):
        # Simulate FFmpeg 9 fast-seek returning 9216 samples instead of 9600 while full PCM matches exactly
        sr = 48000
        rate = 50
        n_frames = 100
        total_samples = me.samples(n_frames, rate, sr)
        t = np.linspace(0.0, 2.0, total_samples, dtype=np.float32)
        wave_stereo = np.stack([0.2 * np.sin(2 * np.pi * 440 * t), 0.2 * np.cos(2 * np.pi * 440 * t)], axis=1)
        fake_info = {
            'streams': [
                {'codec_type': 'video', 'nb_frames': str(n_frames), 'avg_frame_rate': '50/1',
                 'start_time': '0', 'duration_ts': n_frames, 'time_base': '1/50'},
                {'codec_type': 'audio', 'sample_rate': str(sr), 'channels': 2,
                 'duration_ts': total_samples, 'time_base': f'1/{sr}'},
            ]
        }
        gray = np.full(14400, 128, dtype=np.int16)

        def fake_audio_at(path, frame, duration, _rate):
            # Dest returns 384 fewer samples under fast-seek (exact FFmpeg 9 AAC bug!)
            if str(path).endswith('dest.mp4'):
                return wave_stereo[:9216]
            return wave_stereo[:9600]

        with patch('media_engine.probe', return_value=fake_info), \
             patch('media_engine.image_at', return_value=gray), \
             patch('media_engine.audio_at', side_effect=fake_audio_at), \
             patch('media_engine._decode_full_pcm', return_value=wave_stereo), \
             patch('media_engine.sha', return_value='deadbeef'):
            out = me.verify(Path('src.mp4'), Path('dest.mp4'), [(0, n_frames)], rate)
            self.assertEqual(out['frames'], n_frames)
            self.assertLess(out['max_audio_relative_rms'], 0.01)

    def test_resolve_import_links_av_restores_marker_notes_and_selects_bin(self):
        class FakeClip:
            def __init__(self, start, end, tag):
                self._s, self._e, self.tag = start, end, tag
            def GetStart(self): return self._s
            def GetEnd(self): return self._e

        class FakeTL:
            def __init__(self):
                self.v = [FakeClip(0, 100, 'v0'), FakeClip(100, 250, 'v1')]
                self.a = [FakeClip(0, 100, 'a0'), FakeClip(100, 250, 'a1')]
                self.linked = []
                # Simulate Resolve OTIO importer stripping note & customData!
                self.markers = {
                    10: {'color': 'Blue', 'name': '主讲开口', 'note': '', 'duration': 1, 'customData': ''},
                }
            def GetItemListInTrack(self, kind, idx):
                return self.v if kind == 'video' else self.a
            def SetClipsLinked(self, items, flag):
                self.linked.append((items[0].tag, items[1].tag, flag))
                return True
            def GetMarkers(self):
                return dict(self.markers)
            def DeleteMarkerAtFrame(self, frame):
                self.markers.pop(int(frame), None)
                return True
            def AddMarker(self, frame, color, name, note, dur, cdata):
                self.markers[int(frame)] = {
                    'color': color, 'name': name, 'note': note, 'duration': dur, 'customData': cdata,
                }
                return True

        class FakeFolder:
            def __init__(self, name):
                self._name = name
                self._subs = []
            def GetName(self): return self._name
            def GetSubFolderList(self): return list(self._subs)

        class FakeMP:
            def __init__(self):
                self.root = FakeFolder('Master')
                self.current = self.root
            def GetRootFolder(self): return self.root
            def AddSubFolder(self, parent, name):
                f = FakeFolder(name)
                parent._subs.append(f)
                return f
            def SetCurrentFolder(self, f):
                self.current = f
                return True

        tl = FakeTL()
        self.assertEqual(ht._link_timeline_av(tl, tl.v), 2)
        self.assertEqual(tl.linked, [('v0', 'a0', True), ('v1', 'a1', True)])

        expected = {
            '10': {'color': 'Blue', 'name': '主讲开口', 'note': '保留原声', 'duration': 1, 'customData': 'rc16:anchor:1'},
            '120': {'color': 'Cyan', 'name': '掌声', 'note': '原声保护', 'duration': 50, 'customData': 'rc16:protect:2'},
        }
        restored = ht._restore_timeline_markers(tl, expected)
        self.assertEqual(restored, 2)
        self.assertEqual(tl.markers[10]['note'], '保留原声')
        self.assertEqual(tl.markers[10]['customData'], 'rc16:anchor:1')
        self.assertEqual(tl.markers[120]['duration'], 50)

        mp = FakeMP()
        self.assertEqual(ht._ensure_resolve_bin(mp, '问答'), '问答')
        self.assertEqual(mp.current.GetName(), '问答')
        # Re-selecting existing bin does not duplicate
        self.assertEqual(ht._ensure_resolve_bin(mp, '问答'), '问答')
        self.assertEqual(len(mp.root.GetSubFolderList()), 1)

    def test_text_only_finish_cannot_claim_final_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap = {
                'project_id': 'p1', 'timeline_id': 't1', 'fingerprint': 'fp1',
                'start': 0, 'end': 100, 'settings': {'timelineFrameRate': '25'},
                'tracks': {
                    'video': [{'start': 0, 'end': 100, 'src': 0, 'track': 1}],
                    'audio': [{'start': 0, 'end': 100, 'src': 0, 'track': 1}],
                    'subtitle': [],
                },
                'markers': {},
            }
            edit = {'frames': 100, 'baseline_fingerprint': 'base-fp', 'retained': [[0, 100, 0, 1]], 'joins': [], 'scenes_sha256': 's0'}
            readback = {
                'project_id': 'p1', 'timeline_id': 't1', 'baseline_fingerprint': 'base-fp', 'candidate_fingerprint': 'fp1',
                'mechanical_structure_pass': True, 'safe_deletions_verified': True,
                'speech_boundary_policy_verified': True, 'live_readback_verified': True,
                'content_evidence_pass': True,
            }
            cleanup_scan = {
                'fingerprint': 'fp1', 'timeline_id': 't1', 'video_items_scanned': 1,
                'short_audience': [], 'no_subtitle_regions': [], 'dark_entries': [],
            }
            for name, obj in [('snap.json', snap), ('edit.json', edit), ('rb.json', readback), ('scan.json', cleanup_scan)]:
                (root / name).write_text(json.dumps(obj), encoding='utf-8')
            review = {
                'policy': 'edit-finish-v1',
                'edit_sha256': cp.sha(root / 'edit.json'),
                'baseline_fingerprint': 'fp1',
                'candidate_fingerprint': 'fp1',
                'audio_capability': 'text_only', 'actual_listening_pass': False,
                'checks': [], 'repairable_issues_remaining': [], 'dark_entry_reviews': [], 'evidence_files': [],
            }
            (root / 'rev.json').write_text(json.dumps(review), encoding='utf-8')
            with patch('resolve_revision.read_live', return_value=snap), \
                 patch('edit_finish.fingerprint', return_value='fp1'):
                res = ef.check_finish(
                    root / 'edit.json', root / 'snap.json', root / 'rev.json', root / 'rb.json',
                    cleanup_scan=root / 'scan.json', live=True,
                )
            self.assertFalse(res['final_pass'])
            self.assertFalse(res['autonomous_edit_pass'])
            self.assertFalse(res['actual_listening_pass'])
            self.assertEqual(res['completion_state'], 'needs-listening')

    def test_import_aux_media_into_resolve_loads_protected_inserts_and_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            mov1 = run / '中插001.mov'
            mov2 = run / '观众001.mov'
            mov1.write_bytes(b'mov1')
            mov2.write_bytes(b'mov2')
            (run / 'protected-inserts.json').write_text(json.dumps({
                'policy': 'protected-inserts-v1',
                'inserts': [{
                    'asset_id': '中插001', 'event_id': 'ins-1', 'kind': 'insert', 'mode': 'replace',
                    'timeline_range': [50, 120], 'reason': '片尾掌声原声画',
                    'media': {'path': str(mov1)},
                }],
            }), encoding='utf-8')
            (run / 'aux-assets.json').write_text(json.dumps({
                'inserts': [],
                'audience': [{'asset_id': '观众001', 'media': {'path': str(mov2)}}],
            }), encoding='utf-8')

            class FakeFolder:
                def __init__(self, name):
                    self._name = name
                    self._subs = []
                def GetName(self): return self._name
                def GetSubFolderList(self): return list(self._subs)

            class FakeMP:
                def __init__(self):
                    self.root = FakeFolder('问答')
                    self.current = self.root
                    self.imported = []
                def GetCurrentFolder(self): return self.current
                def GetRootFolder(self): return self.root
                def AddSubFolder(self, parent, name):
                    f = FakeFolder(name)
                    parent._subs.append(f)
                    return f
                def SetCurrentFolder(self, f):
                    self.current = f
                    return True
                def ImportMedia(self, paths):
                    self.imported.append((self.current.GetName(), list(paths)))
                    return [object() for _ in paths]

            class FakeTL:
                def __init__(self):
                    self.markers = {}
                def GetMarkers(self): return dict(self.markers)
                def DeleteMarkerAtFrame(self, f): self.markers.pop(int(f), None); return True
                def AddMarker(self, f, color, name, note, dur, cdata):
                    self.markers[int(f)] = {'color': color, 'name': name, 'note': note, 'duration': dur, 'customData': cdata}
                    return True

            mp = FakeMP()
            tl = FakeTL()
            out = ht._import_aux_media_into_resolve(mp, mp.root, run, tl=tl)
            self.assertEqual(out['standalone_inserts_imported'], 1)
            self.assertEqual(out['standalone_audience_imported'], 1)
            self.assertEqual(mp.imported, [('中插素材', [str(mov1)]), ('观众素材', [str(mov2)])])
            self.assertIn(50, tl.markers)
            self.assertEqual(tl.markers[50]['color'], 'Blue')
            self.assertEqual(tl.markers[50]['duration'], 70)

    def test_safe_replace_handles_cross_volume_exdev(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'src.bin'
            dst = root / 'dst.bin'
            src.write_bytes(b'cross-device-payload')
            dst.write_bytes(b'old-data')
            real_replace = os.replace
            calls = []

            def fake_replace(a, b):
                calls.append((str(a), str(b)))
                if Path(a) == src and Path(b) == dst:
                    raise OSError(errno.EXDEV, 'Invalid cross-device link')
                return real_replace(a, b)

            with patch('os.replace', side_effect=fake_replace):
                cp.safe_replace(src, dst)
            self.assertEqual(dst.read_bytes(), b'cross-device-payload')
            self.assertFalse(src.exists())
            self.assertGreaterEqual(len(calls), 2)

    def test_audio_backend_preflight_blocks_missing_key_and_standalone_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            cfg_p = cfg_dir / 'provider.json'

            # 1. API backend configured without env or key file -> ready=False!
            cfg_p.write_text(json.dumps({'backend': 'api', 'provider': 'gemini'}), encoding='utf-8')
            clean_env = {k: '' for k in (
                'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY',
                'LV_AUDIO_ROUTE', 'LV_HEADLESS_BACKEND', 'LV_HOST_AUDIO_CAPABILITY',
                'CODEX_SANDBOX', 'CODEX_THREAD_ID', 'T3_CODE_SESSION', 'T3_THREAD_ID',
            )}
            with patch.dict(os.environ, {**clean_env, 'LV_HEADLESS_PROVIDER_CONFIG': str(cfg_p)}):
                res = se.check_provider_config()
                self.assertFalse(res['ready'])
                self.assertIn('API Key', res['blocking_reason'])

                # Adding gemini.key in the same config dir unlocks API route automatically (never leaks key!)
                (cfg_dir / 'gemini.key').write_text('AIza-test-secret-do-not-log\n', encoding='utf-8')
                res_ok = se.check_provider_config()
                self.assertTrue(res_ok['ready'])
                self.assertTrue(str(res_ok['api_key_source']).startswith('file:'))
                self.assertNotIn('AIza-test-secret-do-not-log', json.dumps(res_ok))

            # 2. Standalone Codex without T3 session and without API key -> ready=False!
            (cfg_dir / 'gemini.key').unlink()
            cfg_p.write_text(json.dumps({'backend': 'subscription'}), encoding='utf-8')
            with patch.dict(os.environ, {
                **clean_env,
                'LV_HEADLESS_PROVIDER_CONFIG': str(cfg_p),
                'CODEX_THREAD_ID': 'standalone-codex-123',
            }):
                res_codex = se.check_provider_config()
                self.assertFalse(res_codex['ready'])
                self.assertIn('Codex', res_codex['blocking_reason'])

                # Explicit t3-cross-provider route succeeds cleanly
                with patch.dict(os.environ, {'LV_AUDIO_ROUTE': 't3-cross-provider'}):
                    res_t3 = se.check_provider_config()
                    self.assertTrue(res_t3['ready'])
                    self.assertEqual(res_t3['active_backend'], 't3-cross-provider')

    def test_ffmpeg_capabilities_and_concat_single_quote_escaping(self):
        import headless_shared_base as hsb

        caps = se.probe_ffmpeg_capabilities()
        self.assertTrue(caps['ok'], f'Missing FFmpeg capabilities: {caps}')
        self.assertTrue(caps['required_encoders']['ffv1'])
        self.assertTrue(caps['required_encoders']['prores_ks'])
        self.assertTrue(caps['required_encoders']['aac'])
        self.assertTrue(len(caps['hevc_encoders']) >= 1)

        quoted = hsb._concat_quote(Path("/tmp/Buddha's Teaching/op 01.mkv"))
        self.assertEqual(quoted, "file '/tmp/Buddha'\\''s Teaching/op 01.mkv'\n")

        # Verify resolve_hevc_encoder falls back gracefully to libx265 when HW probe fails
        with patch.object(hsb, '_HEVC_ENCODER_CACHE', {}), \
             patch.object(hsb, '_smoke_test_hevc_encoder', return_value=False):
            self.assertEqual(hsb.resolve_hevc_encoder('auto'), 'libx265')


if __name__ == '__main__':
    unittest.main()
