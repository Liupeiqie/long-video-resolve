#!/usr/bin/env python3
"""Regression tests covering all Red-Team Split-Brain Contract Audit findings (P0, P1, P2)."""
from __future__ import annotations

import errno
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import types

import api_batch_runner as abr
import boundary_adjudicator as ba
import course_plan as cp
import delivery_plan as dp
import deterministic_compiler as dc
import evidence_integrity as ei
import headless_shared_base as hsb
import headless_timeline as ht
import multimodal_provider as mp
import obs_contracts as oc
import recut_reconcile as rr


def _write(p: Path, doc: dict) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return p


class RedTeamAuditRegressionTests(unittest.TestCase):
    def test_01_p0_1_valid_local_delete_span_enforces_boundary_review_predicates(self):
        cues = [{'start': 100, 'end': 200, 'text': '你好世界'}]
        # empty role with no_effective_audio=False MUST be rejected
        self.assertFalse(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': False, 'boundary_role': 'empty'},
            300, 310, cues, 50.0, [],
        ))
        # release role with measured_audio_end_frame > sa MUST be rejected
        self.assertFalse(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': False, 'boundary_role': 'release', 'measured_audio_end_frame': 305},
            300, 310, cues, 50.0, [],
        ))
        # onset role requires lecturer_onset_frame >= sb AND audible_speech_ranges covering it
        self.assertFalse(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': False, 'boundary_role': 'onset', 'lecturer_onset_frame': 310, 'audible_speech_ranges': []},
            300, 310, cues, 50.0, [],
        ))
        self.assertTrue(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': False, 'boundary_role': 'onset', 'lecturer_onset_frame': 310, 'audible_speech_ranges': [[310, 360]]},
            300, 310, cues, 50.0, [],
        ))
        # cue overlap without valid caption_tail_trim MUST be rejected
        self.assertFalse(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': True, 'boundary_role': 'empty'},
            180, 200, cues, 50.0, [],
        ))
        self.assertTrue(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': True, 'boundary_role': 'empty', 'caption_tail_trim': [180, 200]},
            180, 200, cues, 50.0, [],
        ))

    def test_02_p1_1_residual_recut_decision_is_rejected_not_silently_kept(self):
        with TemporaryDirectory(prefix='rt_p1_1_') as td:
            run = Path(td)
            rdir = run / 'evidence' / 'residual'
            wav = rdir / 'c1.wav'
            wav.parent.mkdir(parents=True, exist_ok=True)
            wav.write_bytes(b'RIFF0000WAVE')
            _write(run / 'edit.json', {'deleted': []})
            _write(rdir / 'obs-res-c1.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [{'path': str(wav.resolve()), 'sha256': cp.sha(wav)}],
                'result': {
                    'candidate_id': 'c1', 'audio_observed': True, 'picture_observed': True,
                    'residual_interpretation': False, 'boundary_clear': True,
                    'decision': 'recut', 'issues': [], 'reason': 'needs recut',
                    'source_frames': [100, 150], 'timeline_frames': [100, 150],
                    'baseline_fingerprint': 'fp1', 'candidate_fingerprint': 'cfp1',
                    'edit_sha256': cp.sha(run / 'edit.json'),
                },
            })
            idx = {'candidate_fingerprint': 'cfp1', 'candidates': [{'id': 'c1'}]}
            with self.assertRaises(ei.ObservationIntegrityError):
                dc._load_residual_observations(run, 'fp1', idx)

    def test_03_p1_4_validate_anchor_refine_accepts_skip_anchor_without_refined_frame(self):
        d = oc.validate_anchor_refine_obs(
            {'audio_observed': True, 'est_source_frame': 500, 'refined_source_frame': None, 'skip_anchor': True, 'reason': 'brief filler only'},
            window_frames=[400, 600],
        )
        self.assertTrue(d['skip_anchor'])

    def test_04_p1_5_recut_reconcile_includes_local_deletes_in_deleted_hash(self):
        with TemporaryDirectory(prefix='rt_p1_5_') as td:
            run = Path(td)
            app = run / 'evidence' / 'approved-boundaries.json'
            base = {'revision': 0, 'cuts': [{'source_frames': [100, 200]}], 'local_deletes': [], 'retained_roles': [], 'speaker_anchors': []}
            _write(app, base)
            r1 = rr.commit_boundary_revision(run, {**base, 'local_deletes': [{'source_frames': [500, 520]}]}, reason='add ld1')
            self.assertTrue(r1['changed'])
            _write(app, {**base, 'local_deletes': [{'source_frames': [500, 520]}], 'recut_history': r1['recut_history'], 'revision': r1['revision']})
            r2 = rr.commit_boundary_revision(run, {**base, 'local_deletes': [{'source_frames': [500, 520]}, {'source_frames': [800, 820]}]}, reason='add ld2')
            self.assertTrue(r2['changed'])
            self.assertNotEqual(r1['deleted_hash'], r2['deleted_hash'])

    def test_05_p1_6_import_aux_media_preserves_existing_verified_markers(self):
        with TemporaryDirectory(prefix='rt_p1_6_') as td:
            run = Path(td)
            mov = run / 'ins1.mov'
            mov.write_bytes(b'MOV')
            _write(run / 'aux-assets.json', {
                'inserts': [{'asset_id': 'ins1', 'event_id': 'ev1', 'timeline_range': [1000, 1400], 'media': {'path': str(mov)}, 'reason': 'insert'}],
                'audience': [],
            })
            markers = {1000: {'color': 'Yellow', 'name': 'Verified Speaker', 'note': 'keep me', 'duration': 1, 'customData': 'rc16:speaker'}}
            deleted_calls = []

            class _FakeTL:
                def GetMarkers(self):
                    return dict(markers)
                def DeleteMarkerAtFrame(self, f):
                    deleted_calls.append(f)
                    markers.pop(f, None)
                    return True
                def AddMarker(self, f, color, name, note, dur, cdata):
                    markers[f] = {'color': color, 'name': name, 'note': note, 'duration': dur, 'customData': cdata}
                    return True

            class _FakeMP:
                def GetRootFolder(self): return None
                def ImportMedia(self, paths): return list(paths)

            ht._import_aux_media_into_resolve(_FakeMP(), None, run, tl=_FakeTL())
            self.assertEqual(deleted_calls, [])
            self.assertEqual(markers[1000]['customData'], 'rc16:speaker')

    def test_06_p2_4_safe_link_or_copy_handles_windows_einval_and_winerror_1(self):
        with TemporaryDirectory(prefix='rt_p2_4_') as td:
            src = Path(td) / 'src.bin'
            dst = Path(td) / 'dst.bin'
            src.write_bytes(b'exfat-windows-payload')
            err = OSError(errno.EINVAL, 'Incorrect function')
            err.winerror = 1
            with mock.patch('os.link', side_effect=err):
                cp.safe_link_or_copy(src, dst, move=False)
            self.assertTrue(dst.is_file())
            self.assertEqual(dst.read_bytes(), b'exfat-windows-payload')

    def test_07_p2_2_nvenc_smoke_test_includes_preset_p5(self):
        seen_cmds = []

        def _fake_ff(args, **kwargs):
            seen_cmds.append(list(map(str, args)))
            raise RuntimeError('stop after capture')

        with mock.patch.object(hsb, '_ffmpeg', side_effect=_fake_ff):
            self.assertFalse(hsb._smoke_test_hevc_encoder('hevc_nvenc'))
        self.assertTrue(seen_cmds)
        self.assertIn('-preset', seen_cmds[0])
        self.assertIn('p5', seen_cmds[0])

    def test_08_p2_3_evidence_integrity_respects_lv_ffmpeg_bin_and_non_darwin_hw_guard(self):
        with mock.patch.dict('os.environ', {'LV_FFMPEG_BIN': '/custom/bin/ffmpeg-9'}):
            self.assertEqual(ei._ffmpeg_bin(), '/custom/bin/ffmpeg-9')
        with mock.patch('sys.platform', 'win32'):
            self.assertFalse(ei._should_use_hw_decode(1000, force_hw=True))

    def test_09_stage3_recut_reobserves_overlapping_interaction_and_short_keep_overrides(self):
        with TemporaryDirectory(prefix='rt_stage3_recut_') as td:
            root = Path(td)
            run = root / 'run'
            course_p = _write(root / 'course.json', {
                'source': {'path': str(root / 'src.mp4'), 'rate': '50', 'frames': 1000},
                'languages': {'lecturer': 'bo', 'interpreter': 'en', 'subtitle': 'zh'},
            })
            _write(run / 'edit.json', {'deleted': [[0, 50], [200, 300]]})

            # Window w00 media + plan
            w_wav = run / 'evidence' / 'perception' / 'media' / 'w00.wav'
            w_png = run / 'evidence' / 'perception' / 'media' / 'w00.png'
            w_wav.parent.mkdir(parents=True, exist_ok=True)
            w_wav.write_bytes(b'RIFF0000WAVE')
            w_png.write_bytes(b'\x89PNG\r\n\x1a\n')
            _write(run / 'evidence' / 'perception' / 'plan.json', {
                'schema': 'perception-plan-v1',
                'baseline_fingerprint': 'fp1',
                'scenes_sha256': 'sc1',
                'fps': 50.0,
                'total_frames': 1000,
                'windows': [{
                    'window_id': 'w00',
                    'source_frames': [0, 500],
                    'core_frames': [0, 500],
                    'core_rel_s': [0.0, 10.0],
                    'duration_s': 10.0,
                    'wav_path': str(w_wav),
                    'wav_sha256': cp.sha(w_wav),
                    'strip_path': str(w_png),
                    'strip_sha256': cp.sha(w_png),
                    'cues': [],
                }],
            })
            _write(run / 'evidence' / 'perception' / 'obs-w00.json', {
                'schema': 'multimodal-observation-v1',
                'result': {'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True, 'segments': [], 'events': []},
            })

            # Overlapping obs-inter (keep_interaction -> MUST re-observe), non-overlapping obs-inter (keep -> skip), already-deleted obs-inter (skip)
            i_wav1 = run / 'evidence' / 'interaction-review' / 'inter-f000100-000150.wav'
            i_wav2 = run / 'evidence' / 'interaction-review' / 'inter-f000400-000450.wav'
            i_wav3 = run / 'evidence' / 'interaction-review' / 'inter-f000110-000130.wav'
            i_wav1.parent.mkdir(parents=True, exist_ok=True)
            for wf in (i_wav1, i_wav2, i_wav3):
                wf.write_bytes(b'RIFF0000WAVE')
            _write(run / 'evidence' / 'interaction-review' / 'obs-inter-f000100-000150.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [{'path': str(i_wav1), 'sha256': cp.sha(i_wav1)}],
                'result': {'audio_observed': True, 'source_frames': [100, 150], 'decision': 'keep_interaction', 'reason': 'stale keep'},
            })
            _write(run / 'evidence' / 'interaction-review' / 'obs-inter-f000400-000450.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [{'path': str(i_wav2), 'sha256': cp.sha(i_wav2)}],
                'result': {'audio_observed': True, 'source_frames': [400, 450], 'decision': 'keep_interaction', 'reason': 'untouched'},
            })
            _write(run / 'evidence' / 'interaction-review' / 'obs-inter-f000110-000130.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [{'path': str(i_wav3), 'sha256': cp.sha(i_wav3)}],
                'result': {'audio_observed': True, 'source_frames': [110, 130], 'decision': 'delete_repeat', 'reason': 'already deleted'},
            })

            # Overlapping obs-short (keep -> MUST re-observe) + already-delete obs-short (skip)
            s_wav1 = run / 'evidence' / 'short-review' / 'short-f000100-000150.wav'
            s_png1 = run / 'evidence' / 'short-review' / 'short-f000100-000150.png'
            s_wav1.parent.mkdir(parents=True, exist_ok=True)
            s_wav1.write_bytes(b'RIFF0000WAVE')
            s_png1.write_bytes(b'\x89PNG\r\n\x1a\n')
            _write(run / 'evidence' / 'short-review' / 'obs-short-f000100-000150.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [
                    {'path': str(s_wav1), 'sha256': cp.sha(s_wav1)},
                    {'path': str(s_png1), 'sha256': cp.sha(s_png1)},
                ],
                'result': {
                    'audio_observed': True, 'picture_observed': True, 'source_frames': [100, 150],
                    'picture_path': str(s_png1), 'decision': 'keep', 'verified_content': 'speech', 'reason': 'stale keep',
                },
            })
            _write(run / 'evidence' / 'short-review' / 'obs-short-f000120-000140.json', {
                'schema': 'multimodal-observation-v1',
                'media_files': [{'path': str(s_wav1), 'sha256': cp.sha(s_wav1)}],
                'result': {
                    'audio_observed': True, 'picture_observed': True, 'source_frames': [120, 140],
                    'decision': 'delete', 'meaningful_content_lost': False, 'effective_event_lost': False,
                    'no_effective_audio': True, 'reason': 'already deleted',
                },
            })

            # Stage 3 flagged residual covering [100, 150)
            _write(run / 'evidence' / 'residual' / 'obs-res-c1.json', {
                'schema': 'multimodal-observation-v1',
                'result': {
                    'candidate_id': 'c1', 'source_frames': [100, 150],
                    'residual_interpretation': True, 'decision': 'recut',
                    'issues': ['residual_interpretation'], 'reason': 'English interpreter voice leaked',
                },
            })

            def _fake_run_api_batch(tasks, cfg, max_workers=4):
                out = []
                for t in tasks:
                    tid = t['task_id']
                    if tid == 'w00':
                        res = {
                            'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                            'segments': [{'start_s': 2.0, 'end_s': 3.0, 'speaker': 'interpreter', 'language': 'en',
                                          'content_type': 'repeat_interpretation', 'repeat_interpretation': True,
                                          'overlaps_with_retained': False, 'summary': 'en interp'}],
                            'events': [], 'dialogue_transitions': [], 'uncertainties': [],
                        }
                    elif tid == 'inter-f000100-000150':
                        res = t['validator']({
                            'audio_observed': True, 'source_frames': [100, 150],
                            'decision': 'delete_repeat', 'reason': 're-listened English interpreter',
                        })
                    elif tid == 'short-f000100-000150':
                        res = t['validator']({
                            'audio_observed': True, 'picture_observed': True, 'source_frames': [100, 150],
                            'picture_path': str(s_png1), 'decision': 'delete', 'verified_content': 'none',
                            'audible_speech_ranges': [], 'meaningful_content_lost': False,
                            'effective_event_lost': False, 'no_effective_audio': True,
                            'boundary_role': 'empty', 'reason': 'residual interpreter speech',
                        })
                    else:
                        raise AssertionError(f'Unexpected re-observed task_id: {tid}')
                    rec = {
                        'schema': 'multimodal-observation-v1', 'task_id': tid,
                        'media_files': [{'path': p, 'sha256': cp.sha(Path(p))} for p in t['media_paths']],
                        'result': res,
                    }
                    _write(Path(t['output_path']), rec)
                    out.append(rec)
                return out

            args = types.SimpleNamespace(
                course=str(course_p), run=str(run), max_workers=2, prepare_only=False,
                provider='gemini', model='gemini-3.8-flash', api_key='dummy', base_url='',
                timeout_s=30, max_retries=1,
            )
            with mock.patch.object(abr, 'run_api_batch', side_effect=_fake_run_api_batch):
                summary = abr.cmd_stage3_recut(args)

            self.assertEqual(summary['reobserved_windows'], ['w00'])
            self.assertEqual(summary['reobserved_interactions'], ['obs-inter-f000100-000150.json'])
            self.assertEqual(summary['reobserved_shorts'], ['obs-short-f000100-000150.json'])
            self.assertEqual(cp.load(run / 'evidence' / 'interaction-review' / 'obs-inter-f000100-000150.json')['result']['decision'], 'delete_repeat')
            self.assertEqual(cp.load(run / 'evidence' / 'short-review' / 'obs-short-f000100-000150.json')['result']['decision'], 'delete')
            self.assertTrue((run / 'evidence' / 'residual' / 'archive' / 'round-01' / 'pre-recut-obs' / 'obs-inter-f000100-000150.json').is_file())
            self.assertTrue((run / 'evidence' / 'residual' / 'archive' / 'round-01' / 'pre-recut-obs' / 'obs-short-f000100-000150.json').is_file())
            self.assertTrue((run / 'evidence' / 'residual' / 'archive' / 'round-01' / 'post-recut-obs' / 'obs-inter-f000100-000150.json').is_file())
            self.assertTrue((run / 'evidence' / 'residual' / 'archive' / 'round-01' / 'post-recut-obs' / 'obs-short-f000100-000150.json').is_file())

    def test_10_validate_interaction_obs_canonicalizes_aliases(self):
        d1 = oc.validate_interaction_obs({'audio_observed': True, 'source_frames': [10, 20], 'decision': 'cut_repeat_interpretation', 'reason': 'en'})
        self.assertEqual(d1['decision'], 'delete_repeat')
        d2 = oc.validate_interaction_obs({'audio_observed': True, 'source_frames': [10, 20], 'decision': 'retain_interaction', 'reason': 'qa'})
        self.assertEqual(d2['decision'], 'keep_interaction')

    def test_11_empty_local_delete_clears_coarse_laughter_spillover_without_blocking_interaction(self):
        laugh_ev = [{'purpose': 'laughter', 'source_frames': [55415, 55540]}]
        inter_ev = [{'purpose': 'interaction', 'source_frames': [55415, 55540]}]
        # Verified local empty delete (no_effective_audio=True, effective_event_lost=False) clears coarse laughter spillover
        self.assertTrue(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': True, 'boundary_role': 'empty'},
            55510, 55543, [], 50.0, laugh_ev,
        ))
        # Non-empty local delete (no_effective_audio=False) MUST still be blocked by laughter overlap
        self.assertFalse(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': False, 'boundary_role': 'onset',
             'lecturer_onset_frame': 55543, 'audible_speech_ranges': [[55543, 55600]]},
            55510, 55543, [], 50.0, laugh_ev,
        ))
        # Protected interaction turn MUST still be blocked even when no_effective_audio=True
        self.assertFalse(ba._valid_local_delete_span(
            {'meaningful_content_lost': False, 'effective_event_lost': False, 'no_effective_audio': True, 'boundary_role': 'empty'},
            55510, 55543, [], 50.0, inter_ev,
        ))

    def test_12_gemini_thinking_config_reserves_max_output_tokens_headroom(self):
        captured = []

        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({
                    'candidates': [{'content': {'parts': [{'text': '{"ok": true}'}]}}],
                    'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5, 'totalTokenCount': 15},
                }).encode('utf-8')

        class _FakeOpener:
            def open(self, req, timeout=0):
                captured.append(json.loads(req.data.decode('utf-8'))['generationConfig'])
                return _FakeResp()

        cfg = {'provider': 'gemini', 'model': 'gemini-3.8-flash', 'api_key': 'k', 'base_url': 'https://example.invalid/v1beta', 'timeout_s': 10, 'max_retries': 1}
        with mock.patch.object(mp, '_make_opener', return_value=_FakeOpener()), mock.patch.object(mp, '_resolve_api_key', return_value='k'):
            mp.call_gemini_rest('hello', [], cfg, max_output_tokens=1024, thinking_budget=256)
            mp.call_gemini_rest('hello', [], cfg, max_output_tokens=1024, thinking_level='high')
        self.assertGreaterEqual(captured[0]['maxOutputTokens'], 1280)
        self.assertGreaterEqual(captured[1]['maxOutputTokens'], 4096)

    def test_13_rebind_merged_junction_reads_subproof_kind_from_registry_not_body(self):
        with TemporaryDirectory(prefix='rt_rebind_') as td:
            root = Path(td)
            pdir = root / 'source-evidence'
            join_p = _write(root / 'obs-local-join-f000100-000500.json', {'result': {'junction_verified': True}})
            reg: dict = {}
            ver_bind = {'baseline_fingerprint': 'fp1'}
            proof = dc._make_proofer(pdir, reg, 'fp1', expected_version=ver_bind)
            claim = ei.build_obs_claim(
                conclusion_kind='cut_decision', subject_id='cut-1', interval=[100, 200],
                coordinate_axis='01_source', version_binding=ver_bind, obs_path=join_p,
                matched_record={'cut_id': 'cut-1'},
            )
            raw = proof('cut-1-audio', 'raw_audio_analysis', 'a', confirmed_flag=True, obs_claims=[claim], reviewed_range=[90, 250], source_frames=[100, 200])
            role = proof('cut-1-role', 'role_match_review', 'r', confirmed_flag=True, obs_claims=[claim], reviewed_range=[90, 250], actual_speaker='interpreter')
            pic = proof('cut-1-pic', 'continuous_picture_review', 'p', confirmed_flag=True, obs_claims=[claim], reviewed_range=[90, 250])
            sem = proof('cut-1-sem', 'semantic_review', 's', confirmed_flag=True, obs_claims=[claim], reviewed_range=[90, 250])
            align = proof('cut-1-align', 'subtitle_audio_alignment', 'al', confirmed_flag=True, obs_claims=[claim], reviewed_range=[90, 250], raw_audio_ref=raw)
            listen = proof(
                'cut-1-joint', 'machine_audio_review', 'j', confirmed_flag=True, obs_claims=[claim],
                reviewed_range=[90, 250], method='joint_machine_review', model='flash', observed_at='2026-01-01T00:00:00Z',
                actual_substantive_end_frame=100, boundary_certain=True, last_word_and_release_preserved=True,
                subtitle_ref=align, raw_audio_ref=raw, voiceprint_ref=role, continuous_picture_ref=pic, semantic_ref=sem,
            )
            left_j = {'delete_range': [100, 200], 'actual_substantive_end_frame': 100, 'alignment_ref': align, 'listening_ref': listen}
            right_j = {'delete_range': [300, 500], 'actual_substantive_end_frame': 300, 'alignment_ref': align, 'listening_ref': listen}
            cctx = types.SimpleNamespace(pdir=pdir, ver_bind=ver_bind)
            out = dc._rebind_merged_junction(
                cctx, proof, 'lj-000100-000500', left_j, right_j, [left_j, right_j], 100, 500, join_p,
                {'reason': 'merged bridge verified'},
            )
            self.assertEqual(out['delete_range'], [100, 500])
            self.assertEqual(reg['lj-000100-000500-raw_audio_ref']['kind'], 'raw_audio_analysis')
            self.assertEqual(reg['lj-000100-000500-voiceprint_ref']['kind'], 'role_match_review')
            self.assertEqual(reg['lj-000100-000500-continuous_picture_ref']['kind'], 'continuous_picture_review')
            self.assertEqual(reg['lj-000100-000500-semantic_ref']['kind'], 'semantic_review')
            rebound_raw = cp.load(pdir / 'lj-000100-000500-raw_audio_ref.json')
            self.assertEqual(rebound_raw['reviewed_range'], [90, 500])
            self.assertEqual(rebound_raw['source_frames'], [100, 500])

    def test_14_refine_right_edge_does_not_pull_back_across_loud_interpreter_speech_before_laughter(self):
        import numpy as np
        db = np.full(600, -22.0, dtype=float)
        # Internal breath pause at [365, 372] (0.88s before laughter at 415)
        db[365:373] = -46.0
        # Local dip right at laughter boundary 415 (not a deep -40 dB valley)
        db[415] = -29.5
        cut_b, next_on = ba._refine_right_edge(
            100, 415, 'repeat_interpretation',
            db=db, valleys=[[365, 372]], ctc_tokens=[], shot_cuts=[371],
            cues=[], protected_spans=[[415, 540]],
            voice_matches=[{'start': 350, 'end': 450, 'scores': [['interpreter', 0.35], ['lecturer', 0.15]], 'best_margin': 0.20}],
            next_retained_start=415, fps=50.0, total_frames=600,
        )
        self.assertEqual(cut_b, 415)
        self.assertEqual(next_on, 415)

    def test_15_make_turn_sets_protected_false_on_ordinary_keep_speech_and_true_on_events(self):
        scenes = [{'start': 0, 'end': 500, 'class': 'lecturer'}]
        t_speech = dc._make_turn(scenes, 0, 100, 'lecturer', 'keep', 'speech', 'normal lecture')
        t_lecture = dc._make_turn(scenes, 100, 200, 'lecturer', 'keep', 'lecture', 'normal lecture')
        t_laugh = dc._make_turn(scenes, 200, 300, 'audience', 'keep', 'laughter', 'audience laughs')
        t_inter = dc._make_turn(scenes, 300, 400, 'audience', 'keep', 'interaction', 'live qa')
        t_del = dc._make_turn(scenes, 400, 500, 'interpreter', 'delete', 'repeat_interpretation', 'repeat')
        self.assertFalse(t_speech['protected'])
        self.assertFalse(t_lecture['protected'])
        self.assertTrue(t_laugh['protected'])
        self.assertTrue(t_inter['protected'])
        self.assertFalse(t_del['protected'])

    def test_16_subtitle_boundaries_excludes_visual_only_display_and_gesture_anchors_while_keeping_speech_anchors(self):
        with TemporaryDirectory(prefix='rt_vis_anc_') as td:
            run = Path(td)
            _write(run / 'scope.json', {'turns': []})
            _write(run / 'anchor-report.json', {'dialogue_boundary_frames': []})
            _write(run / 'reviews' / 'anchors.json', {
                'anchors': [
                    {'frame': 4893, 'kind': 'display', 'event_id': 'vis-4893', 'name': '戴手套'},
                    {'frame': 6750, 'kind': 'specific_gesture', 'event_id': 'vis-6750', 'name': '举杯'},
                    {'frame': 8668, 'kind': 'speaker_boundary', 'event_id': 'spk-8668', 'name': '换说话人'},
                    {'frame': 9000, 'kind': 'insert_boundary', 'event_id': 'ins-9000', 'name': '中插'},
                ],
            })
            snap = {
                'markers': {
                    '4893': {'customData': 'long-video-resolve:anchor:vis-4893'},
                    '6750': {'customData': 'long-video-resolve:anchor:vis-6750'},
                    '8668': {'customData': 'long-video-resolve:anchor:spk-8668'},
                    '9000': {'customData': 'long-video-resolve:anchor:ins-9000'},
                    '9500': {'color': 'Cream', 'customData': 'long-video-resolve:user-anchor:u1'},
                },
            }
            pts, _prot = dp.subtitle_boundaries(run, {'deleted': []}, snap, [])
            self.assertNotIn(4893, pts)
            self.assertNotIn(6750, pts)
            self.assertIn(8668, pts)
            self.assertIn(9000, pts)
            self.assertIn(9500, pts)

    def test_17_phase6a_clips_laughter_retained_events_outside_captioned_cues_while_preserving_laughter_events(self):
        from fractions import Fraction
        ctx = types.SimpleNamespace(
            fps=Fraction(50),
            total_frames=3000,
            cues=[{'id': '7', 'start': 2078, 'end': 2288, 'text': '请问什么是证悟'}],
        )
        cand_res = {
            'raw_segments': [
                {'start': 2078, 'end': 2288, 'speaker': 'audience', 'language': 'zh',
                 'content_type': 'speech', 'repeat_interpretation': False,
                 'overlaps_with_retained': False, 'summary': 'question'},
            ],
            'raw_events': [
                {'source_frames': [2175, 2375], 'kind': 'laughter', 'speaker': 'audience',
                 'summary': 'Audience chuckles', 'window_id': 'w01', 'obs_path': '/tmp/obs-w01.json'},
            ],
        }
        onset_res = {'cuts': [], 'cut_spans': [], 'pre_speech_gaps': [], 'onsets': {}}
        res = ba._phase6a_build_retained_roles_and_events(ctx, cand_res, onset_res)
        # Full laughter span stays in laughter_events (protects against deletion)
        self.assertEqual([e['source_frames'] for e in res['laughter_events']], [[2175, 2375]])
        # Only uncaptioned portion [2288, 2375) enters retained_events (never poisons captioned cue 7!)
        self.assertEqual([e['source_frames'] for e in res['retained_events']], [[2288, 2375]])

    def test_18_source_inherit_supports_protocol_b_acoustic_anchor_bindings(self):
        from subtitles import Cue, merge as merge_srt, parse as parse_srt, serialize, sha as srt_sha
        cues = [
            Cue('10', 52800, 54800, ('前一句',)),
            Cue('11', 58760, 62000, ('这一句字幕早出现二十毫秒',)),
        ]
        raw = serialize(cues)
        plan = {
            'source_sha256': srt_sha(raw),
            'mode': 'source-inherit',
            'layout': {'mode': 'mono'},
            'frame_rate': '50',
            'max_duration_ms': 90000,
            'groups': [{'cue_ids': ['10'], 'sentence_reviewed': True}, {'cue_ids': ['11'], 'sentence_reviewed': True}],
            'fixed_anchor_points_ms': [58780],
            'acoustic_anchor_bindings': [{
                'cue_id': '11',
                'event_id': 'spk-2939',
                'source_frame': 4121,
                'axis02_frame': 2939,
                'onset_ms': 58780,
                'relation': 'late_onset_preroll',
                'evidence_ref': 'anchor-2939',
                'evidence_sha256': 'a' * 64,
            }],
            'merge_constraints': {
                'speakers_by_cue': {'10': 'lecturer', '11': 'lecturer'},
                'protected_ranges_ms': [],
            },
        }
        out_bytes, _audit = merge_srt(raw, plan)
        merged = parse_srt(out_bytes).cues
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[1].start, 58780)
        self.assertEqual(merged[1].end, 62000)

    def test_19_borrow_picture_windows_by_role_decouples_from_heygen_role_bindings(self):
        from merge_policy import interaction_segment_errors
        constraints = {
            'borrow_picture_windows_by_role': {
                'lecturer': {'mode': 'on_screen', 'evidence_ref': 'ev1', 'allowed_ranges_ms': [[0, 10000]], 'forbidden_ranges_ms': []},
            },
        }
        # Pre-HeyGen merge using borrow_picture_windows_by_role MUST NOT require HeyGen voice/face role_bindings
        self.assertEqual(interaction_segment_errors('lecturer', 0, 5000, None, None, constraints), [])
        # Legacy picture_windows_by_role STILL enforces HeyGen role_bindings
        legacy = {'picture_windows_by_role': constraints['borrow_picture_windows_by_role']}
        self.assertIn('missing_role_voice_face_binding', interaction_segment_errors('lecturer', 0, 5000, None, None, legacy))

    def test_20_phase2_merges_sandwiched_opening_title_card_into_packaged_intro(self):
        from fractions import Fraction
        with TemporaryDirectory() as td:
            root = Path(td)
            perc = root / 'evidence' / 'perception'
            perc.mkdir(parents=True, exist_ok=True)
            wav_p = root / 'intro.wav'
            strip_p = root / 'intro.png'
            wav_p.write_bytes(b'wav-bytes')
            strip_p.write_bytes(b'png-bytes')
            wav_sha = ba.sha(wav_p)
            strip_sha = ba.sha(strip_p)
            _write(perc / 'obs-intro.json', {
                'media_files': [
                    {'path': str(wav_p), 'sha256': wav_sha},
                    {'path': str(strip_p), 'sha256': strip_sha},
                ],
                'result': {
                    'audio_observed': True,
                    'packaging_observed': True,
                    'last_packaging_frame': 458,
                    'first_retained_frame': 459,
                    'first_required_audio_frame': 746,
                    'host_or_gift_in_intro': False,
                    'frame_accurate_observed': True,
                    'retained_opening_role': 'host',
                    'source_fade_observed': True,
                    'fade_start_frame': 699,
                    'first_stable_bright_frame': 854,
                    'stable_picture_verified': True,
                    'summary': 'montage then title card then fade',
                    'picture_summary': 'title slide 459..699 then fade 699..854',
                },
            })
            ctx = types.SimpleNamespace(
                run_dir=root,
                perc_dir=perc,
                fps=Fraction(50),
                total_frames=2000,
                cues=[{'id': '1', 'start': 746, 'end': 986, 'text': '尊贵的堪布'}],
                plan={
                    'intro_task': {
                        'source_frames': [0, 1200],
                        'wav_path': str(wav_p), 'wav_sha256': wav_sha,
                        'strip_path': str(strip_p), 'strip_sha256': strip_sha,
                    },
                    'packaging_tasks': [],
                },
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(len(res['opening_cuts']), 2)
            self.assertEqual(res['opening_cuts'][0]['source_frames'], [0, 699])
            self.assertEqual(res['opening_cuts'][0]['last_packaging_frame'], 698)
            self.assertEqual(res['opening_cuts'][0]['first_retained_frame'], 699)
            self.assertEqual(res['opening_cuts'][1]['source_frames'], [699, 746])
            self.assertEqual(res['opening_end'], 746)

            # Safety guard: if a subtitle cue sits inside [459, 699), do NOT swallow it!
            ctx.cues = [{'id': '0', 'start': 500, 'end': 600, 'text': '现场开场白'}, {'id': '1', 'start': 746, 'end': 986, 'text': '尊贵的堪布'}]
            res_guarded = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res_guarded['opening_cuts'][0]['source_frames'], [0, 459])

    def test_21_phase4_snaps_short_deleted_shot_tail_flash_to_shot_cut_preserving_laughter(self):
        from fractions import Fraction
        import numpy as np
        db = np.full(5000, -50.0, dtype=np.float32)
        db[3430:3985] = -20.0
        db[3991:4066] = -26.0
        db[4121:4400] = -18.0
        ctx = types.SimpleNamespace(
            fps=Fraction(50),
            total_frames=5000,
            course={'source': {'path': '/tmp/fake.mp4'}},
            shots=[
                {'start': 3354, 'end': 3660, 'class': 'audience'},
                {'start': 3660, 'end': 4006, 'class': 'lecturer'},
                {'start': 4006, 'end': 4168, 'class': 'audience'},
            ],
            shot_cuts=[3354, 3660, 4006, 4168],
            cues=[{'id': '2', 'start': 4121, 'end': 4350, 'text': '开悟和证悟'}],
            db=db,
            valleys=[],
            ctc_tokens=[],
            voice_matches=[],
        )
        win_res = {
            'win_records': [{'window_id': 'w01', 'source_frames': [3000, 4800], 'obs_path': '/tmp/obs-w01.json', 'audio_observed': True, 'boundary_clear': True}],
            'win_by_id': {'w01': {'window_id': 'w01', 'source_frames': [3000, 4800], 'obs_path': '/tmp/obs-w01.json', 'audio_observed': True, 'boundary_clear': True}},
        }
        pkg_res = {'opening_cuts': [], 'mid_packaging_cuts': []}
        cand_res = {
            'protected_spans': [[3991, 4066]],
            'raw_events': [{'source_frames': [3991, 4066], 'kind': 'laughter', 'speaker': 'audience', 'summary': 'laughter', 'window_id': 'w01', 'obs_path': '/tmp/obs-w01.json'}],
            'raw_segments': [
                {'start': 3423, 'end': 3991, 'speaker': 'interpreter', 'content_type': 'speech', 'repeat_interpretation': True, 'overlaps_with_retained': False, 'summary': 'interp'},
                {'start': 3991, 'end': 4066, 'speaker': 'audience', 'content_type': 'laughter', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'laughter'},
                {'start': 4121, 'end': 4400, 'speaker': 'lecturer', 'content_type': 'speech', 'repeat_interpretation': False, 'overlaps_with_retained': False, 'summary': 'lec'},
            ],
            'merged_dels': [{'start': 3423, 'end': 3991, 'purpose': 'repeat_interpretation', 'summary': 'interp', 'window_ids': ['w01'], 'obs_paths': ['/tmp/obs-w01.json']}],
        }
        res = ba._phase4_refine_and_coalesce_cuts(ctx, win_res, pkg_res, cand_res)
        self.assertEqual(len(res['cuts']), 1)
        self.assertEqual(res['cuts'][0]['source_frames'][1], 4006)

        # Safety guard: if overlapping event is `interaction`, do NOT snap across it
        cand_res_inter = {**cand_res, 'raw_events': [{**cand_res['raw_events'][0], 'kind': 'interaction'}]}
        res_inter = ba._phase4_refine_and_coalesce_cuts(ctx, win_res, pkg_res, cand_res_inter)
        self.assertLessEqual(res_inter['cuts'][0]['source_frames'][1], 3991)

    def test_22_phase5_suppresses_micro_pregap_under_10f_and_phase7_dedupes_same_speaker_resume(self):
        from fractions import Fraction
        import numpy as np
        db = np.full(1000, -55.0, dtype=np.float32)
        db[203:280] = -20.0
        db[624:700] = -20.0
        ctx = types.SimpleNamespace(
            fps=Fraction(50),
            total_frames=1000,
            cues=[],
            db=db,
        )
        win_res = {
            'win_records': [{'window_id': 'w00', 'source_frames': [0, 1000], 'obs_path': '/tmp/obs-w00.json', 'audio_observed': True, 'boundary_clear': True}],
            'win_by_id': {'w00': {'window_id': 'w00', 'source_frames': [0, 1000], 'obs_path': '/tmp/obs-w00.json', 'audio_observed': True, 'boundary_clear': True}},
        }
        pkg_res = {'opening_cuts': [], 'opening_end': 0, 'mid_packaging_cuts': []}
        cand_res = {'protected_spans': []}
        refined_res = {
            'cuts': [
                {
                    'id': 'cut-000-rep', 'source_frames': [100, 200], 'purpose': 'repeat_interpretation',
                    'next_speaker': 'lecturer', 'actual_next_onset_frame': 203,
                    'onset_edge': {'frame': 203, 'found': True, 'status': 'found'},
                    'audio_observed': True, 'boundary_verified': True,
                },
                {
                    'id': 'cut-001-rep', 'source_frames': [500, 600], 'purpose': 'repeat_interpretation',
                    'next_speaker': 'lecturer', 'actual_next_onset_frame': 624,
                    'onset_edge': {'frame': 624, 'found': True, 'status': 'found'},
                    'audio_observed': True, 'boundary_verified': True,
                },
            ],
            'cut_meta': {
                'cut-000-rep': {'next_seg': {'speaker': 'lecturer'}, 'cut_aud_ok': True, 'cut_bnd_ok': True},
                'cut-001-rep': {'next_seg': {'speaker': 'lecturer'}, 'cut_aud_ok': True, 'cut_bnd_ok': True},
            },
        }
        onset_res = ba._phase5_verify_outer_onsets(ctx, win_res, pkg_res, cand_res, refined_res, [])
        # 3-frame micro-gap [200, 203) MUST NOT emit a pre_speech_gap, yet onset at 200 stays verified & covered
        self.assertEqual([pg['source_frames'] for pg in onset_res['pre_speech_gaps']], [[600, 624]])
        self.assertIn('200', onset_res['onsets'])
        self.assertTrue(onset_res['onsets']['200']['onset_verified'])
        self.assertTrue(any(a <= 200 < b for a, b in onset_res['onsets']['200']['audible_speech_ranges']))

        # Phase 7 dedupe: same-speaker resume within <=0.60s (11f) of pregap onset is deduped; cross-speaker kept
        with TemporaryDirectory() as td:
            p7_ctx = types.SimpleNamespace(
                run_dir=Path(td), fps=Fraction(50), total_frames=1000,
                cues=[], db=db, pcm=np.zeros(16000, dtype=np.float32), ctc_tokens=[],
            )
            fake_raw = [
                {'source_frame': 635, 'est_source_frame': 635, 'from_speaker': 'lecturer', 'to_speaker': 'lecturer',
                 'kind': 'interaction_resume', 'method': 'ctc_rms_onset', 'needs_agent_refinement': False},
                {'source_frame': 635, 'est_source_frame': 635, 'from_speaker': 'audience', 'to_speaker': 'lecturer',
                 'kind': 'interaction_resume', 'method': 'ctc_rms_onset', 'needs_agent_refinement': False},
            ]
            with mock.patch.object(ba, '_build_speaker_anchors', return_value=fake_raw):
                a_res = ba._phase7_build_and_refine_anchors(p7_ctx, {'raw_segments': []}, {'opening_end': 0}, onset_res)
            self.assertEqual(len(a_res['speaker_anchors']), 1)
            self.assertEqual(a_res['speaker_anchors'][0]['from_speaker'], 'audience')

    def test_23_stage4_layer2_verify_prompt_includes_captions_and_worn_clothing_exclusions(self):
        with TemporaryDirectory() as td:
            run = Path(td)
            anc = run / 'evidence' / 'anchors'
            anc.mkdir(parents=True, exist_ok=True)
            sh_p = anc / 'sheet-000.png'
            ev_p = anc / 'vevt-000.png'
            sh_p.write_bytes(b'png')
            ev_p.write_bytes(b'png')
            _write(run / '02.sdk.json', {'settings': {'timelineFrameRate': '50'}})
            (run / 'edited.srt').write_text(
                '1\n00:01:36,000 --> 00:01:39,000\n就像《超体》里面的意识状态\n',
                encoding='utf-8',
            )
            _write(anc / 'visual-browse-plan.json', {
                'baseline_fingerprint': 'fp1', 'edit_sha256': 'e1',
                'sheets': [{'sheet_id': 'sheet-000', 'path': str(sh_p), 'output_frames': [4700, 5000], 'sampled_output_frames': [4800, 4900]}],
            })
            _write(anc / 'event-verify-plan.json', {
                'baseline_fingerprint': 'fp1', 'edit_sha256': 'e1',
                'candidates': [{'event_candidate_id': 'vevt-000', 'path': str(ev_p), 'verify_window': [4860, 4920], 'sampled_output_frames': [4893], 'hints': ['戴手套']}],
            })
            ns = types.SimpleNamespace(
                run=str(run), prepare_only=False, provider='gemini', model='gemini-3.8-flash',
                api_key='fake', base_url='', max_workers=2, timeout=60, retries=1,
            )
            captured = []
            def _fake_batch(ts, *a, **kw):
                captured.extend(ts)
                return []
            with mock.patch.object(abr, 'run_api_batch', side_effect=_fake_batch):
                try:
                    abr.cmd_stage4(ns)
                except Exception:
                    pass
            l2 = [t for t in captured if (t.get('meta') or {}).get('kind') == 'verify_event']
            self.assertEqual(len(l2), 1)
            self.assertIn('就像《超体》里面', l2[0]['prompt'])
            self.assertIn('gloves/mittens', l2[0]['prompt'])
            self.assertEqual(l2[0].get('thinking_budget'), 256)
            self.assertTrue(l2[0]['version_key'].endswith(':stage4-v3'))


if __name__ == '__main__':
    unittest.main()
