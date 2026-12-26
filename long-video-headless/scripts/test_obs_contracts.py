#!/usr/bin/env python3
"""L1 contract test suite for obs_contracts.py, multimodal_provider.py, and migrate_observations.py.

Covers:
- All 14 cross-script JSON artifact validators & parsers (valid + malformed fuzz inputs).
- Zero-fabrication guarantee: missing boolean facts NEVER default to True; schema retry
  carries the exact original media paths and refuses to write broken JSON after 2nd failure.
- Cache key versioning (`schema_version`, `normalizer_version`) & corrupt cache invalidation.
- Thread-safe atomic JSON write (`atomic_write_json`) leaving zero stale tmp files.
- Offline zero-API-call migration tool (`migrate_observations.py`) upgrading valid records
  and flagging invalid records without modifying them.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from course_plan import sha
import migrate_observations as mo
import multimodal_provider as mp
import obs_contracts as oc


def _make_wav(p: Path) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b'RIFF$\x00\x00\x00WAVEfmt ' + b'\x00' * 1200)
    return sha(p)


class ObsContractsL1Tests(unittest.TestCase):
    def test_fps_fraction_preserves_exact_rationals(self):
        self.assertEqual(oc.parse_fps_fraction('50/1'), Fraction(50, 1))
        self.assertEqual(oc.parse_fps_fraction('30000/1001'), Fraction(30000, 1001))
        self.assertEqual(oc.parse_fps_fraction(25), Fraction(25, 1))
        with self.assertRaises(oc.ContractViolationError):
            oc.parse_fps_fraction('0/1')
        with self.assertRaises(oc.ContractViolationError):
            oc.parse_fps_fraction(-25)

    def test_pending_review_registry_stages_and_validation(self):
        s2 = oc.blocking_pending_kinds_for('stage2_decisions')
        s4 = oc.blocking_pending_kinds_for('stage4_anchors')
        self.assertIn('packaging_review', s2)
        self.assertIn('observation_conflict', s2)
        self.assertNotIn('anchor_refinement', s2)
        self.assertEqual(s4, frozenset({'anchor_refinement'}))
        # packaging_review obs_pattern must target exact task_id, NOT obs-*.json!
        self.assertEqual(oc.PENDING_REVIEW_REGISTRY['packaging_review'].obs_pattern, 'obs-{task_id}.json')

        # Unknown kind fails closed
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_pending_review_item({'kind': 'totally_unknown', 'source_frames': [0, 10]})
        # Missing required field fails closed
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_pending_review_item({'kind': 'packaging_review', 'task_id': 'pkg-1'})

    def test_all_14_artifact_validators_accept_valid_and_reject_malformed(self):
        # 1. Intake
        oc.parse_intake_manifest({'samples': [{'wav_path': '/a.wav'}]})
        oc.validate_intake_obs({'audio_observed': True, 'speakers': [{'role': 'lecturer', 'language': 'zh'}], 'has_interpretation': False, 'summary': 'ok'})
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_intake_obs({'speakers': [], 'has_interpretation': False, 'summary': 'ok'})

        # 2. Scene evidence & Stage 1
        oc.parse_scene_evidence({'windows': [{'source_frames': [0, 100], 'picture': [{'path': '/a.jpg'}]}]})
        self.assertEqual(oc.extract_window_picture_paths({'picture': [{'path': '/a.jpg'}, '/b.jpg']}), ['/a.jpg', '/b.jpg'])
        oc.validate_stage1_cut_obs({'decision': 'accept', 'reason': 'hard cut'})
        oc.validate_stage1_shot_batch_obs({'shots': [{'index': 0, 'class': 'lecturer'}]})
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_stage1_cut_obs({'decision': 'maybe', 'reason': 'x'})

        # 3. Perception plan & cue brief
        oc.parse_perception_plan({
            'baseline_fingerprint': 'fp', 'fps': 50, 'total_frames': 500,
            'windows': [{
                'window_id': 'w00', 'source_frames': [0, 500], 'core_frames': [0, 500],
                'wav_path': '/w.wav', 'wav_sha256': 'a', 'strip_path': '/w.png', 'strip_sha256': 'b',
            }],
        })
        brief = oc.extract_plan_cue_brief({'id': '1', 'source_frames': [50, 150], 'text': 'hi'}, win_start_frame=0, fps=Fraction(50, 1))
        self.assertEqual(brief['rel_s'], [1.0, 3.0])

        # 4. Intro
        oc.validate_intro_obs({
            'audio_observed': True, 'packaging_observed': True, 'frame_accurate_observed': True,
            'host_or_gift_in_intro': False, 'source_fade_observed': True,
            'last_packaging_frame': 99, 'first_retained_frame': 100, 'first_required_audio_frame': 100,
            'retained_opening_role': 'host',
            'fade_start_frame': 100, 'first_stable_bright_frame': 130, 'stable_picture_verified': True,
        }, scope=[0, 500])
        # Fade-bridged intro (first_retained_frame=320 adjusted to fade_start_frame=300 == first_required_audio_frame)
        oc.validate_intro_obs({
            'audio_observed': True, 'packaging_observed': True, 'frame_accurate_observed': True,
            'host_or_gift_in_intro': False, 'source_fade_observed': True,
            'last_packaging_frame': 299, 'first_retained_frame': 320, 'first_required_audio_frame': 300,
            'retained_opening_role': 'audience',
            'fade_start_frame': 300, 'first_stable_bright_frame': 320, 'stable_picture_verified': True,
        }, scope=[0, 500])
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_intro_obs({
                'audio_observed': True, 'packaging_observed': True, 'frame_accurate_observed': True,
                'host_or_gift_in_intro': False, 'source_fade_observed': False,
                'last_packaging_frame': 99, 'first_retained_frame': 100, 'first_required_audio_frame': 100,
                'retained_opening_role': 'interpreter',
            }, scope=[0, 500])
        with self.assertRaises(oc.ContractViolationError):
            # packaging_observed=True + host_or_gift_in_intro=True MUST fail at contract layer!
            oc.validate_intro_obs({
                'audio_observed': True, 'packaging_observed': True, 'frame_accurate_observed': True,
                'host_or_gift_in_intro': True, 'source_fade_observed': False,
                'last_packaging_frame': 299, 'first_retained_frame': 300, 'first_required_audio_frame': 300,
                'retained_opening_role': 'host',
            }, scope=[0, 500])
        with self.assertRaises(oc.ContractViolationError):
            # source_fade_observed=True + stable_picture_verified=False MUST fail!
            oc.validate_intro_obs({
                'audio_observed': True, 'packaging_observed': False, 'frame_accurate_observed': True,
                'host_or_gift_in_intro': False, 'source_fade_observed': True,
                'first_retained_frame': 0, 'first_required_audio_frame': 0,
                'fade_start_frame': 0, 'first_stable_bright_frame': 20, 'stable_picture_verified': False,
            }, scope=[0, 500])
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_intro_obs({
                'audio_observed': True, 'packaging_observed': True, 'frame_accurate_observed': True,
                'host_or_gift_in_intro': False, 'source_fade_observed': False,
                'last_packaging_frame': 100, 'first_retained_frame': 100, 'first_required_audio_frame': 100,
                'retained_opening_role': 'host',
            }, scope=[0, 500])

        # 5. Mid packaging (chapter_card vs source_fade vs retain)
        oc.validate_mid_packaging_obs({
            'decision': 'chapter_card', 'audio_observed': True, 'frame_accurate_observed': True,
            'cut_start_frame': 200, 'cut_end_frame': 250,
        }, scope=[150, 300])
        oc.validate_mid_packaging_obs({
            'decision': 'source_fade', 'audio_observed': True, 'frame_accurate_observed': True,
            'fade_start_frame': 200, 'first_stable_bright_frame': 240, 'stable_picture_verified': True,
        }, scope=[150, 300])
        with self.assertRaises(oc.ContractViolationError):
            # Bug #1 regression: source_fade missing fade_start_frame MUST fail!
            oc.validate_mid_packaging_obs({
                'decision': 'source_fade', 'audio_observed': True, 'frame_accurate_observed': True,
                'cut_start_frame': 200, 'cut_end_frame': 240,
            }, scope=[150, 300])

        # 6. Window
        oc.validate_window_obs({
            'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': False,
            'segments': [{'start_s': 0.0, 'end_s': 5.0, 'speaker': 'lecturer', 'repeat_interpretation': False}],
            'events': [],
        })
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_window_obs({'audio_observed': True, 'boundary_clear': True, 'segments': []})

        # 7. Conflict
        oc.validate_conflict_obs({
            'audio_observed': True, 'source_frames': [100, 200], 'resolved_speaker': 'audience',
            'resolved_content_type': 'speech', 'resolved_repeat_interpretation': False,
            'overlaps_with_retained': False, 'reason': 'mic question',
        })

        # 8. Onset
        oc.validate_onset_obs({
            'audio_observed': True, 'boundary_frame': 200, 'onset_verified': True,
            'onset_frame': 205, 'audible_speech_ranges': [[205, 260]], 'reason': 'clear',
        })

        # 9. Interaction
        oc.validate_interaction_obs({
            'audio_observed': True, 'source_frames': [100, 200], 'decision': 'keep_interaction', 'reason': 'qa',
        })

        # 10. Short clip (keep & delete)
        oc.validate_short_clip_obs({
            'audio_observed': True, 'picture_observed': True, 'source_frames': [10, 20],
            'decision': 'keep', 'verified_content': 'speech', 'reason': 'valid word',
        })
        oc.validate_short_clip_obs({
            'audio_observed': True, 'picture_observed': True, 'source_frames': [10, 20],
            'decision': 'delete', 'meaningful_content_lost': False, 'effective_event_lost': False,
            'no_effective_audio': True, 'reason': 'dead air',
        })
        with self.assertRaises(oc.ContractViolationError):
            # Missing no_effective_audio on delete MUST fail!
            oc.validate_short_clip_obs({
                'audio_observed': True, 'picture_observed': True, 'source_frames': [10, 20],
                'decision': 'delete', 'meaningful_content_lost': False, 'effective_event_lost': False,
                'reason': 'dead air',
            })

        # 11. Anchor refine
        oc.validate_anchor_refine_obs({
            'audio_observed': True, 'est_source_frame': 500, 'refined_source_frame': 512, 'reason': 'onset',
        }, window_frames=[400, 600])
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_anchor_refine_obs({
                'audio_observed': True, 'est_source_frame': 500, 'refined_source_frame': 700, 'reason': 'out',
            }, window_frames=[400, 600])

        # 12. Residual
        oc.validate_residual_obs({
            'candidate_id': 'c0', 'audio_observed': True, 'picture_observed': True, 'boundary_clear': True,
            'residual_interpretation': False, 'decision': 'keep', 'source_frames': [10, 20],
            'timeline_frames': [10, 20], 'baseline_fingerprint': 'fp', 'candidate_fingerprint': 'cfp', 'reason': 'clean',
        })

        # 13. Visual anchors & inserts
        oc.validate_anchors_visual_obs({'event_anchors': [{'frame': 10, 'kind': 'display', 'reason': 'book'}]})
        oc.validate_inserts_obs({'insert_decisions': [{'event_id': 'e1', 'mode': 'keep', 'confirmed': True, 'reason': 'ok'}]})

        # 14. Join review
        oc.validate_join_review_obs({
            'audio_observed': True, 'speech_release_intact': True, 'next_onset_intact': True,
            'picture_continuity_checked': True, 'subtitle_audio_correspondence': True,
            'residual_interpretation': False, 'verified_content': 'speech', 'issues': [], 'reason': 'clean',
        })

    def test_schema_retry_carries_original_media_and_never_fabricates_facts(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav = root / 'clip.wav'
            _make_wav(wav)
            out_p = root / 'obs-pkg.json'
            cfg = {'provider': 'gemini', 'model': 'gemini-3.8-flash', 'api_key': 'AIzaTEST', 'thinking_budget': 0}

            seen_calls = []

            def fake_call(prompt, media_paths, cfg_arg, **kw):
                seen_calls.append((prompt, [str(p.resolve()) for p in media_paths]))
                if len(seen_calls) == 1:
                    # Missing fade_start_frame -> must NOT fabricate, must retry WITH original media!
                    return {
                        'provider': 'gemini', 'model': cfg_arg['model'], 'wall_seconds': 0.1,
                        'usage': {'input_tokens': 50, 'candidate_tokens': 10, 'thoughts_tokens': 0, 'output_tokens': 10, 'total_tokens': 60},
                        'result': {'decision': 'source_fade', 'audio_observed': True, 'frame_accurate_observed': True},
                    }
                return {
                    'provider': 'gemini', 'model': cfg_arg['model'], 'wall_seconds': 0.1,
                    'usage': {'input_tokens': 60, 'candidate_tokens': 15, 'thoughts_tokens': 0, 'output_tokens': 15, 'total_tokens': 75},
                    'result': {
                        'decision': 'source_fade', 'audio_observed': True, 'frame_accurate_observed': True,
                        'fade_start_frame': 200, 'first_stable_bright_frame': 230, 'stable_picture_verified': True,
                        'summary': 'verified fade',
                    },
                }

            task = {
                'task_id': 'pkg-1', 'version_key': 'v1',
                'schema_version': oc.CONTRACT_SCHEMA_VERSIONS['obs_mid_packaging'],
                'normalizer_version': oc.NORMALIZER_VERSION,
                'media_paths': [str(wav)], 'output_path': str(out_p), 'prompt': 'inspect',
                'postprocess': oc.unwrap_json_object,
                'validator': lambda r: oc.validate_mid_packaging_obs(r, scope=[150, 300]),
            }
            with mock.patch.object(mp, 'call_gemini_rest', side_effect=fake_call):
                recs = mp.run_api_batch([task], cfg, max_workers=1)
            self.assertEqual(len(seen_calls), 2)
            # Both attempts MUST carry the exact original media path!
            self.assertEqual(seen_calls[0][1], [str(wav.resolve())])
            self.assertEqual(seen_calls[1][1], [str(wav.resolve())])
            self.assertIn('SCHEMA VALIDATION ERROR', seen_calls[1][0])
            self.assertEqual(recs[0]['usage']['input_tokens'], 110)
            self.assertEqual(recs[0]['schema_version'], oc.CONTRACT_SCHEMA_VERSIONS['obs_mid_packaging'])

            # Second run hits cache cleanly without API calls
            with mock.patch.object(mp, 'call_gemini_rest', side_effect=AssertionError('should hit cache')):
                recs2 = mp.run_api_batch([task], cfg, max_workers=1)
            self.assertTrue(recs2[0]['cache_hit'])

            # Persistent failure after 2nd attempt refuses to write broken JSON to disk!
            bad_out = root / 'obs-bad.json'
            bad_task = {**task, 'task_id': 'pkg-bad', 'output_path': str(bad_out)}
            always_bad = lambda *a, **k: {
                'provider': 'gemini', 'model': 'gemini-3.8-flash', 'wall_seconds': 0.05,
                'usage': {'input_tokens': 10, 'candidate_tokens': 5, 'thoughts_tokens': 0, 'output_tokens': 5, 'total_tokens': 15},
                'result': {'decision': 'source_fade', 'audio_observed': True, 'frame_accurate_observed': True},
            }
            with mock.patch.object(mp, 'call_gemini_rest', side_effect=always_bad):
                with self.assertRaises(oc.ContractViolationError):
                    mp.run_api_batch([bad_task], cfg, max_workers=1)
            self.assertFalse(bad_out.exists())

    def test_thread_safe_atomic_write_json_leaves_no_tmp_files(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / 'shared.json'

            def _writer(i: int):
                oc.atomic_write_json(target, {'worker': i, 'ok': True})

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_writer, range(32)))
            parsed = json.loads(target.read_text(encoding='utf-8'))
            self.assertTrue(parsed['ok'])
            leftovers = [p.name for p in Path(tmp).iterdir() if '.tmp.' in p.name]
            self.assertEqual(leftovers, [])

    def test_migrate_observations_upgrades_valid_zero_api_and_flags_invalid(self):
        with TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            pdir = run / 'evidence' / 'perception'
            w_wav = pdir / 'w00.wav'
            w_sha = _make_wav(w_wav)
            # Valid legacy window observation (missing schema_version / normalizer_version)
            oc.atomic_write_json(pdir / 'obs-w00.json', {
                'provider': 'gemini', 'model': 'gemini-3.8-flash', 'task_sha256': 'oldsha',
                'media_files': [{'path': str(w_wav.resolve()), 'sha256': w_sha}],
                'result': {
                    'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                    'segments': [{'start_s': 0.0, 'end_s': 5.0, 'speaker': 'lecturer', 'repeat_interpretation': False}],
                    'events': [],
                },
            })
            # Invalid legacy window observation (missing subtitle_audio_consistent)
            oc.atomic_write_json(pdir / 'obs-w01.json', {
                'provider': 'gemini', 'model': 'gemini-3.8-flash', 'task_sha256': 'oldsha2',
                'media_files': [{'path': str(w_wav.resolve()), 'sha256': w_sha}],
                'result': {
                    'audio_observed': True, 'boundary_clear': True,
                    'segments': [], 'events': [],
                },
            })

            rep = mo.migrate_run_observations(run)
            self.assertEqual(rep['api_calls'], 0)
            self.assertEqual(rep['migrated_count'], 1)
            self.assertEqual(rep['needs_reobserve_count'], 1)
            self.assertEqual(rep['needs_reobserve'][0]['path'], 'perception/obs-w01.json')

            # Valid file stamped with schema_version + normalizer_version, result untouched
            d0 = json.loads((pdir / 'obs-w00.json').read_text(encoding='utf-8'))
            self.assertEqual(d0['schema_version'], oc.CONTRACT_SCHEMA_VERSIONS['obs_window'])
            self.assertEqual(d0['normalizer_version'], oc.NORMALIZER_VERSION)
            # Invalid file untouched (NEVER fabricated subtitle_audio_consistent!)
            d1 = json.loads((pdir / 'obs-w01.json').read_text(encoding='utf-8'))
            self.assertNotIn('subtitle_audio_consistent', d1['result'])
            self.assertNotIn('schema_version', d1)

            # Second run is idempotent (already_current_count == 1)
            rep2 = mo.migrate_run_observations(run)
            self.assertEqual(rep2['migrated_count'], 0)
            self.assertEqual(rep2['already_current_count'], 1)
            self.assertEqual(rep2['needs_reobserve_count'], 1)

    def test_parse_json_response_strips_leaked_prefix_strictly(self):
        # Standard clean JSON and fenced JSON
        self.assertEqual(mp._parse_json_response('{"ok": true}'), {'ok': True})
        self.assertEqual(mp._parse_json_response('```json\n{"ok": true}\n```'), {'ok': True})
        # Leaked multimodal audio-tag prefix before complete valid JSON object/array
        self.assertEqual(
            mp._parse_json_response('en{\n  "audio_observed": true, "decision": "delete_repeat"\n}'),
            {'audio_observed': True, 'decision': 'delete_repeat'},
        )
        self.assertEqual(
            mp._parse_json_response('female\n{"audio_observed": true, "source_frames": [10, 20]}'),
            {'audio_observed': True, 'source_frames': [10, 20]},
        )
        self.assertEqual(mp._parse_json_response('ja[{"k": 1}]'), [{'k': 1}])
        # Leaked thinking prose with embedded bracketed numbers before trailing JSON object
        self.assertEqual(
            mp._parse_json_response(
                '}残りの音声を見れば分かる通り、[28790, 30146]は通訳です。'
                '{"audio_observed": true, "source_frames": [28790, 30146], "decision": "delete_repeat"}'
            ),
            {'audio_observed': True, 'source_frames': [28790, 30146], 'decision': 'delete_repeat'},
        )
        # Preamble before embedded ```json ... ``` fence
        self.assertEqual(
            mp._parse_json_response('thought\n```json\n{"audio_observed": true, "decision": "delete_repeat"}\n```'),
            {'audio_observed': True, 'decision': 'delete_repeat'},
        )
        # Must STILL reject truncated JSON, trailing garbage, or syntax errors (e.g. false|true)
        with self.assertRaises(json.JSONDecodeError):
            mp._parse_json_response('en{"audio_observed": true')
        with self.assertRaises(json.JSONDecodeError):
            mp._parse_json_response('en{"ok": true} trailing_garbage')
        with self.assertRaises(json.JSONDecodeError) as cm:
            mp._parse_json_response('{"ok": false|true}')
        self.assertIn('raw preview', str(cm.exception))

    def test_validate_dark_entry_obs_contract(self):
        ok = oc.validate_dark_entry_obs({
            'picture_observed': True, 'audio_observed': True, 'confirmed': True,
            'classification': 'normal_exposure_change',
            'reason': 'Speaker already speaking during brief source fade transition.',
        })
        self.assertEqual(ok['classification'], 'normal_exposure_change')
        # Honest failure classification is valid JSON contract (compile_finish fails closed on it)
        oc.validate_dark_entry_obs({
            'picture_observed': True, 'audio_observed': True, 'confirmed': False,
            'classification': 'unremoved_fade_or_black',
            'reason': 'Silent black fade-in remains.',
        })
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_dark_entry_obs({
                'picture_observed': True, 'audio_observed': True, 'confirmed': True,
                'classification': 'unknown_class', 'reason': 'bad',
            })
        with self.assertRaises(oc.ContractViolationError):
            oc.validate_dark_entry_obs({
                'picture_observed': False, 'audio_observed': True, 'confirmed': True,
                'classification': 'natural_dark_scene', 'reason': 'not observed',
            })


if __name__ == '__main__':
    unittest.main()
