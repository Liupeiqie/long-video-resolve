#!/usr/bin/env python3
"""Red-card regression tests for P0 Editorial Hard-Gates, shot-level join inspection, and anti-flash snaps."""
from __future__ import annotations

from fractions import Fraction
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import types
import unittest
from unittest import mock

import numpy as np

import api_batch_runner as abr
import boundary_adjudicator as ba
import editorial_qc as eqc
import joins_evidence as je
from obs_contracts import ContractViolationError, validate_join_review_obs


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


class EditorialP0HardGateTests(unittest.TestCase):
    def test_01_joins_evidence_measures_true_camera_shot_not_merged_retained_block(self):
        # Old Oslo bug: [3991, 4006) (15f=0.30s truncated translator shot) merged with [4006, 6978)
        # into ONE 59.74s retained span [3991, 6978). Shot-level inspection MUST report next_frames=15, NOT 2987!
        edit = {
            'retained': [
                [3354, 3423, 2740, 1],
                [3991, 6978, 2809, 1],
            ],
            'joins': [2809],
        }
        shots = [
            {'start': 0, 'end': 3354, 'class': 'lecturer'},
            {'start': 3354, 'end': 3660, 'class': 'audience'},
            {'start': 3660, 'end': 4006, 'class': 'lecturer'},
            {'start': 4006, 'end': 4168, 'class': 'audience'},
            {'start': 4168, 'end': 7000, 'class': 'lecturer'},
        ]
        info = je._adjacent_shot_info(edit, shots, 2809)
        self.assertEqual(info['prev_frames'], 69)
        self.assertEqual(info['next_frames'], 15)
        self.assertTrue(info['prev_truncated'])
        self.assertTrue(info['next_truncated'])
        self.assertFalse(info['same_shot_jump_cut'])

        # Same-shot jump cut detection: deletion splits one camera shot [1000, 2000) into two pieces
        edit_jc = {
            'retained': [
                [1000, 1400, 0, 1],
                [1500, 2000, 400, 1],
            ],
            'joins': [400],
        }
        shots_jc = [{'start': 0, 'end': 2500, 'class': 'audience'}]
        info_jc = je._adjacent_shot_info(edit_jc, shots_jc, 400)
        self.assertTrue(info_jc['same_shot_jump_cut'])
        self.assertEqual(info_jc['prev_frames'], 400)
        self.assertEqual(info_jc['next_frames'], 500)

    def test_02_joins_evidence_sample_positions_guarantees_every_short_shot_sampled(self):
        # A 6-frame flash sliver sitting at [1040, 1046) inside window [850, 1150) around join=1000
        shot_runs = [
            {'shot': 0, 'output_range': [800, 1000], 'rows': []},
            {'shot': 1, 'output_range': [1000, 1040], 'rows': []},
            {'shot': 2, 'output_range': [1040, 1046], 'rows': []},  # tiny 6f flash shot!
            {'shot': 3, 'output_range': [1046, 1200], 'rows': []},
        ]
        pts = je._sample_positions(850, 1150, 1000, count=12, shot_runs=shot_runs)
        self.assertEqual(len(pts), 12)
        self.assertTrue(any(1040 <= p < 1046 for p in pts), f'Tiny shot [1040,1046) missed by sampling: {pts}')
        self.assertIn(1000, pts)

    def test_03_editorial_qc_catches_opening_sandwiched_island_and_cut_flash_sliver_both_sides(self):
        # 1) Sandwiched opening title card [459, 699) + RIGHT-side flash [3991, 4006) + LEFT-side flash [5000, 5012)
        edit = {
            'frames': 1200,
            'rate': '50',
            'deleted': [[0, 459], [699, 854], [3423, 3991], [5012, 5400]],
            'retained': [
                [459, 699, 0, 1],       # 4.80s sandwiched uncaptioned opening title card -> P0!
                [854, 1500, 240, 1],    # live host + lecture
                [3991, 4006, 886, 1],   # 0.30s right-edge truncated flash -> P0!
                [4006, 4168, 901, 1],   # audience
                [5000, 5012, 1063, 1],  # 0.24s left-edge truncated flash before cut -> P0!
                [5400, 5525, 1075, 1],  # intact lecture end
            ],
            'joins': [240, 886, 1075],
        }
        scenes = {
            'shots': [
                {'start': 0, 'end': 459, 'class': 'insert'},
                {'start': 459, 'end': 854, 'class': 'insert'},
                {'start': 854, 'end': 1500, 'class': 'lecturer'},
                {'start': 1500, 'end': 3660, 'class': 'audience'},
                {'start': 3660, 'end': 4006, 'class': 'lecturer'},
                {'start': 4006, 'end': 5000, 'class': 'audience'},
                {'start': 5000, 'end': 5400, 'class': 'lecturer'},
                {'start': 5400, 'end': 5525, 'class': 'lecturer'},
            ],
        }
        snap = {
            'settings': {'timelineFrameRate': '50'},
            'tracks': {'subtitle': [{'start': 240, 'end': 380, 'name': '尊贵的堪布'}]},
            'markers': {
                '500': {'name': '不配音', 'duration': 3, 'customData': 'long-video-resolve:no-subtitle:no-dub-500-503'},
                '503': {'name': '堪布实际开口', 'duration': 1, 'customData': 'long-video-resolve:anchor:no-dub-500-503-onset'},
                '514': {'name': '原声/删剪后恢复开口：lecturer', 'duration': 1, 'customData': 'long-video-resolve:anchor:spk-514'},
            },
        }
        qc = eqc.analyze_editorial_qc(edit=edit, scenes=scenes, snap=snap, fps=50.0, pixel_check=False)
        self.assertFalse(qc['p0_pass'])
        codes = [d['code'] for d in qc['p0_defects']]
        self.assertIn('opening_sandwiched_island', codes)
        flashes = [d for d in qc['p0_defects'] if d['code'] == 'cut_flash_sliver']
        self.assertEqual(len(flashes), 2)
        self.assertEqual({d['frames'] for d in flashes}, {15, 12})
        # Micro no-dub marker (3f) + stacked 3 markers within 0.60s flagged; 1f onset anchor NOT falsely flagged!
        mi_codes = [m['code'] for m in qc['marker_issues']]
        self.assertEqual(mi_codes.count('micro_no_dub_gap_marker'), 1)
        self.assertIn('stacked_markers_cluster', mi_codes)

    def test_04_static_card_detector_distinguishes_title_card_from_tripod_camera(self):
        rng = np.random.default_rng(42)
        # Digital static dark-red title card: near-zero frame diff
        card = np.full((50, 72, 128), 14.0, dtype=np.float32)
        self.assertIsNotNone(eqc._check_static_card(card, require_non_black=False))
        self.assertIsNotNone(eqc._check_static_card(card, require_non_black=True))
        # Natural fade-to-black (mean_luma < 8.0) MUST NOT trigger outro_static_card
        black = np.full((50, 72, 128), 2.0, dtype=np.float32)
        self.assertIsNone(eqc._check_static_card(black, require_non_black=True))
        # Locked-off tripod live camera: subtle sensor noise (~0.40 mean abs diff) MUST NOT trigger static card
        base = np.full((50, 72, 128), 95.0, dtype=np.float32)
        live = np.clip(base + rng.normal(0.0, 0.55, size=base.shape), 0, 255).astype(np.float32)
        self.assertIsNone(eqc._check_static_card(live, require_non_black=False))

    def test_05_boundary_adjudicator_left_edge_flash_snap_and_short_clip_backdoor_blocked(self):
        # 1) Left-edge anti-flash snap: shot [2000, 2500) has cut starting at 2015 (15f=0.30s left sliver!)
        db = np.full(3000, -50.0, dtype=np.float32)
        ctx = types.SimpleNamespace(
            fps=Fraction(50),
            total_frames=3000,
            shots=[
                {'start': 1500, 'end': 2000, 'class': 'audience'},
                {'start': 2000, 'end': 2500, 'class': 'lecturer'},
            ],
            cues=[],
            db=db,
        )
        win_records = [{'window_id': 'w01', 'source_frames': [1000, 2900], 'obs_path': '/tmp/w01.json'}]
        cand_res = {
            'raw_segments': [
                {'start': 1850, 'end': 2015, 'speaker': 'audience', 'content_type': 'laughter', 'repeat_interpretation': False, 'overlaps_with_retained': False},
                {'start': 2015, 'end': 2480, 'speaker': 'interpreter', 'content_type': 'speech', 'repeat_interpretation': True, 'overlaps_with_retained': False},
            ],
            'raw_events': [
                {'source_frames': [1850, 2015], 'kind': 'laughter', 'speaker': 'audience', 'summary': 'laughter'},
            ],
        }
        rel_f, ca, cb, nxt_f = ba._snap_cut_flash_edges(
            ctx, win_records, cand_res,
            release_f=2010, cut_a=2015, cut_b=2480, next_onset_f=2480, typ='repeat_interpretation',
        )
        self.assertEqual(ca, 2000)
        self.assertEqual(rel_f, 2000)

        # 2) Short-clip backdoor closure: refuse `keep` on a 0.30s truncated flash sliver when laughter continues >=0.80s
        ctx_s = types.SimpleNamespace(
            fps=Fraction(50),
            total_frames=4500,
            shots=[
                {'start': 0, 'end': 3660, 'class': 'audience'},
                {'start': 3660, 'end': 4006, 'class': 'lecturer'},
                {'start': 4006, 'end': 4500, 'class': 'audience'},
            ],
            cues=[],
            db=np.full(4500, -30.0, dtype=np.float32),
        )
        win_res_s = {'win_records': [{'window_id': 'w01', 'source_frames': [0, 4500], 'obs_path': '/tmp/w01.json', 'strip_path': '/tmp/w01.png'}]}
        onset_res_s = {'cuts': [], 'cut_spans': [[3423, 3991]]}
        role_res_s = {
            'retained_events': [{'source_frames': [3991, 4066], 'purpose': 'laughter', 'reason': 'audience laughs'}],
            'laughter_events': [{'source_frames': [3991, 4066]}],
            'retained_roles': [],
        }
        bad_short_obs = [(
            Path('/tmp/obs-short-f003991-004006.json'),
            {'source_frames': [3991, 4006], 'decision': 'keep', 'verified_content': 'laughter', 'reason': 'background laughter'},
        )]
        s_res = ba._phase6b_route_short_clips(ctx_s, win_res_s, onset_res_s, role_res_s, bad_short_obs)
        self.assertEqual(s_res['local_keeps'], [])
        self.assertTrue(any('flash_sliver_cannot_keep_for_background_reaction' in p['reason'] for p in s_res['pending']))

    def test_06_obs_contracts_blocks_contradictory_opening_title_card_pass(self):
        # Exact old Oslo bug: AI admitted "Intro title card smoothly transitions into the hall at 4.80s" with issues=[]!
        bad_opening = {
            'item_id': 'opening:0',
            'audio_observed': True,
            'speech_release_intact': True,
            'next_onset_intact': True,
            'picture_continuity_checked': True,
            'subtitle_audio_correspondence': True,
            'residual_interpretation': False,
            'verified_content': 'speech',
            'issues': [],
            'reason': 'Intro title card smoothly transitions into the hall at 4.80s with clean speech onset.',
        }
        with self.assertRaises(ContractViolationError):
            validate_join_review_obs(bad_opening)

        # Explicit opening_packaging_absent=False with empty issues MUST also fail
        bad_flag = {**bad_opening, 'opening_packaging_absent': False, 'reason': 'Packaging remains at frame 0.'}
        with self.assertRaises(ContractViolationError):
            validate_join_review_obs(bad_flag)

        # Clean opening explicitly confirming no title card MUST pass
        good_opening = {
            **bad_opening,
            'opening_packaging_absent': True,
            'reason': 'Live lecture hall opens directly at 00:00:00 with no title card and clean host speech onset.',
        }
        self.assertEqual(validate_join_review_obs(good_opening)['opening_packaging_absent'], True)

    def test_07_api_batch_runner_stage6_v3_prompts_enforce_p0_opening_and_flash_rules(self):
        with TemporaryDirectory() as td:
            run = Path(td)
            jr = run / 'evidence' / 'join-review'
            jr.mkdir(parents=True, exist_ok=True)
            wav_p = jr / 'k0.wav'
            png_p = jr / 'k0.png'
            wav_p.write_bytes(b'wav')
            png_p.write_bytes(b'png')
            _write(jr / 'manifest.json', {
                'edit_sha256': 'abc123',
                'items': [
                    {
                        'item_id': 'opening:0', 'key': 'k0', 'join_frame': None,
                        'output_range': [0, 300], 'join_audio_relative_s': 0.0,
                        'flash_risk': False, 'wav_path': str(wav_p), 'strip_path': str(png_p), 'cues': [],
                    },
                    {
                        'item_id': 'join:2809', 'key': 'k1', 'join_frame': 2809,
                        'output_range': [2659, 2959], 'join_audio_relative_s': 3.0,
                        'prev_clip_seconds': 1.38, 'next_clip_seconds': 0.30,
                        'prev_shot_truncated': True, 'next_shot_truncated': True,
                        'flash_risk': True, 'wav_path': str(wav_p), 'strip_path': str(png_p), 'cues': [],
                    },
                ],
            })
            ns = types.SimpleNamespace(
                run=str(run), course=None, prepare_only=False, provider='gemini', model='gemini-3.8-flash',
                api_key='fake', base_url='', max_workers=2, timeout=60, retries=1,
            )
            captured = []
            with mock.patch.object(abr, 'run_api_batch', side_effect=lambda ts, *a, **kw: captured.extend(ts) or []):
                abr.cmd_stage6(ns)
            by_id = {t['meta']['item_id']: t for t in captured}
            self.assertIn('opening_packaging_absent', by_id['opening:0']['prompt'])
            self.assertIn('opening_packaging_leak', by_id['opening:0']['prompt'])
            self.assertIn('cut_flash_sliver', by_id['join:2809']['prompt'])
            self.assertIn('next=0.3s', by_id['join:2809']['prompt'])
            self.assertTrue(by_id['opening:0']['version_key'].endswith(':stage6-v3'))

    def test_08_real_oslo_redcard_replay_blocks_old_bad_and_passes_new_fixed(self):
        env_base = os.environ.get('LVH_OSLO_QA_FIXTURE_ROOT', '').strip()
        if not env_base:
            self.skipTest('External real Oslo Q&A run artifacts not configured (set LVH_OSLO_QA_FIXTURE_ROOT)')
        base = Path(env_base)
        r_old = base / '2017.11.30. 挪威 奥斯陆大学【藏传佛教的学习与修行】-中文' / '临时' / '问答' / 'rough-cut'
        r_new = base / 'review-f7889d0' / '2017.11.30. 挪威 奥斯陆大学【藏传佛教的学习与修行】-中文' / '临时' / '问答' / 'rough-cut'
        if not (r_old / 'edit.json').is_file() or not (r_new / 'edit.json').is_file():
            self.skipTest('External real Oslo Q&A run artifacts not present on this machine')

        e_old = json.loads((r_old / 'edit.json').read_text(encoding='utf-8'))
        sc_old = json.loads((r_old / 'scenes.json').read_text(encoding='utf-8'))
        sn_old = json.loads((r_old / 'anchored.sdk.json').read_text(encoding='utf-8'))
        qc_old = eqc.analyze_editorial_qc(edit=e_old, scenes=sc_old, snap=sn_old, srt_path=r_old / 'edited.srt', fps=50.0, pixel_check=False)
        self.assertFalse(qc_old['p0_pass'])
        old_codes = {d['code'] for d in qc_old['p0_defects']}
        self.assertIn('opening_sandwiched_island', old_codes)
        self.assertIn('cut_flash_sliver', old_codes)
        self.assertEqual(je._adjacent_shot_info(e_old, sc_old['shots'], 2809)['next_frames'], 15)

        e_new = json.loads((r_new / 'edit.json').read_text(encoding='utf-8'))
        sc_new = json.loads((r_new / 'scenes.json').read_text(encoding='utf-8'))
        sn_new = json.loads((r_new / 'anchored.sdk.json').read_text(encoding='utf-8'))
        qc_new = eqc.analyze_editorial_qc(edit=e_new, scenes=sc_new, snap=sn_new, srt_path=r_new / 'edited.srt', fps=50.0, pixel_check=False)
        self.assertTrue(qc_new['p0_pass'], f'Unexpected P0 defects on fixed Oslo run: {qc_new["p0_defects"]}')
        self.assertEqual(qc_new['marker_issues'], [])

    def test_09_plain_chinese_anchor_names_and_four_color_scheme(self):
        # 1) Plain Chinese names (zero English role enums)
        self.assertEqual(ba._chinese_speaker_anchor_name('opening', 'host'), '主持人开场')
        self.assertEqual(ba._chinese_speaker_anchor_name('host', 'audience'), '观众开始提问')
        self.assertEqual(ba._chinese_speaker_anchor_name('audience', 'lecturer'), '堪布开始回答')
        self.assertEqual(ba._chinese_speaker_anchor_name('lecturer', 'audience'), '回答结束·观众发言')
        self.assertEqual(ba._chinese_speaker_anchor_name('lecturer', 'lecturer', same_role_resume=True), '堪布恢复讲话')
        for a, b in [('opening', 'host'), ('host', 'audience'), ('audience', 'lecturer'), ('lecturer', 'audience'), ('lecturer', 'lecturer')]:
            lbl = ba._chinese_speaker_anchor_name(a, b, same_role_resume=(a == b))
            for eng in ('host', 'audience', 'lecturer', 'opening'):
                self.assertNotIn(eng, lbl)

        # 2) Semantic 4-color scheme in course_workflow.prepare_anchors (Blue / Cyan / Pink / Purple / Cream)
        import course_workflow as cw
        from resolve_revision import fingerprint
        with TemporaryDirectory() as td:
            run = Path(td)
            snap = {
                'project_id': 'p1', 'timeline_id': 't1', 'name': '02', 'start': 0, 'end': 500,
                'provenance': 'headless-otio-readback',
                'settings': {'timelineFrameRate': '50'},
                'track_meta': {'video': [{'index': 1}], 'audio': [{'index': 1}], 'subtitle': [{'index': 1}]},
                'sources': {'/tmp/v.mp4': {'size': 1}},
                'tracks': {'video': [], 'audio': [], 'subtitle': [{'start': 10, 'end': 40, 'name': '大家好'}]},
                'markers': {},
            }
            snap['fingerprint'] = fingerprint(snap)
            _write(run / '02.sdk.json', snap)
            (run / 'edited.srt').write_text('1\n00:00:00,200 --> 00:00:00,800\n大家好\n', encoding='utf-8')
            ev_p = run / 'ev.json'
            _write(ev_p, {'baseline_fingerprint': snap['fingerprint'], 'confirmed': True, 'evidence_ref': 'ev'})
            ev_sha = cw.sha(ev_p)
            onset_p = run / 'onset.json'
            _write(onset_p, {'baseline_fingerprint': snap['fingerprint'], 'confirmed': True, 'evidence_ref': 'on'})
            _write(run / 'scope.json', {'evidence_files': {'on1': {'path': str(onset_p), 'sha256': cw.sha(onset_p), 'kind': 'raw_audio_analysis', 'baseline_fingerprint': snap['fingerprint']}}})
            _write(run / 'scenes.json', {'shots': []})
            edit = {
                'baseline_fingerprint': snap['fingerprint'], 'frames': 500, 'deleted': [], 'retained': [],
                'confirmed_interpretation_ranges': [],
                'no_dub_gaps': [{'source_frames': [200, 225], 'timeline_frames': [200, 225], 'onset_ref': 'on1'}],
            }
            _write(run / 'edit.json', edit)
            _write(run / 'reviews' / 'anchors.json', {
                'baseline_fingerprint': snap['fingerprint'],
                'edit_sha256': cw.sha(run / 'edit.json'),
                'coverage': {'frames': [0, 500], 'speakers': True, 'interaction_resume': True, 'display_and_specific_gestures': True, 'dialogue_mode_transitions': True},
                'feedback': [],
                'required_user_anchor_frames': [],
                'dialogue_transitions': [],
                'insert_actions': [],
                'zero_anchor_reason': '',
                'evidence_files': {'ev1': {'path': str(ev_p), 'sha256': ev_sha, 'kind': 'anchor_boundary_review', 'baseline_fingerprint': snap['fingerprint']}},
                'anchors': [
                    {'frame': 10, 'kind': 'speaker_boundary', 'event_id': 'spk-10', 'name': '主持人开场', 'color': 'Blue', 'evidence_ref': 'ev1', 'evidence': '主持人开场'},
                    {'frame': 50, 'kind': 'interaction_resume', 'event_id': 'spk-50', 'name': '堪布恢复讲话', 'color': 'Pink', 'evidence_ref': 'ev1', 'evidence': '堪布恢复讲话'},
                    {'frame': 100, 'kind': 'no_subtitle_interaction', 'duration': 40, 'event_id': 'ns-100', 'name': '现场笑声（不配音）', 'color': 'Cyan', 'evidence_ref': 'ev1', 'evidence': '现场笑声'},
                    {'frame': 300, 'kind': 'display', 'event_id': 'vis-300', 'name': '举起展示玻璃杯', 'color': 'Purple', 'evidence_ref': 'ev1', 'evidence': '展示玻璃杯'},
                    {'frame': 400, 'kind': 'user_requested', 'event_id': 'u-400', 'name': '人工白标', 'evidence_ref': 'ev1', 'evidence': '用户指定'},
                ],
            })
            cw.prepare_anchors(run)
            sc = json.loads((run / 'anchor-scope.json').read_text(encoding='utf-8'))
            by_f = {a['frame']: a['marker'] for a in sc['anchors']}
            self.assertEqual(by_f[10]['color'], 'Blue')
            self.assertEqual(by_f[50]['color'], 'Pink')
            self.assertEqual(by_f[100]['color'], 'Cyan')
            self.assertEqual(by_f[200]['color'], 'Cyan')
            self.assertEqual(by_f[200]['name'], '开口前空档（不配音）')
            self.assertEqual(by_f[225]['color'], 'Pink')
            self.assertEqual(by_f[225]['name'], '堪布开口')
            self.assertEqual(by_f[300]['color'], 'Purple')
            self.assertEqual(by_f[400]['color'], 'Cream')


if __name__ == '__main__':
    unittest.main()
