"""Unit and integration tests for 5.1 soft alignment review, 5.8 cut/short-shot pre-filtering,
and 5.9 subtitle timing auto-pass."""
from copy import deepcopy
from pathlib import Path
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPTS = Path(__file__).resolve().parent
VENDOR_FINE = SCRIPTS.parent / 'vendor' / 'long-video-resolve-fine-edit' / 'scripts'
VENDOR_RESOLVE = SCRIPTS.parent / 'vendor' / 'long-video-resolve' / 'scripts'
for p in (SCRIPTS, VENDOR_FINE, VENDOR_RESOLVE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from fine_edit import AlignmentSoftReview, align
from fine_headless import final_shot_stage, subtitle_timing_stage
from fine_runtime import Pending, Runtime, adopt, load, obs, record
from fine_timeline import (
    PROVENANCE,
    apply_cut_review,
    apply_subtitle_review,
    auto_subtitle_timing,
    prefilter_cut_items,
    rebind,
    subtitle_items,
    track_meta,
)
from resolve_revision import fingerprint


def _make_media(path: Path, seconds: float = 4.0, fps: int = 25):
    subprocess.run(
        [
            'ffmpeg', '-nostdin', '-v', 'error', '-y',
            '-f', 'lavfi', '-i', f'color=c=blue:s=320x180:r={fps}:d={seconds}',
            '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={seconds}',
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(path),
        ],
        check=True,
    )


def _base_snapshot(video_path: Path, main_frames=200, v1_clips=None, v3_clips=None, subtitles=None, markers=None):
    p = str(video_path.resolve())
    v1 = v1_clips or [{'path': p, 'name': video_path.name, 'start': 0, 'end': main_frames, 'src': 0, 'track': 1}]
    a1 = [{'path': p, 'name': video_path.name, 'start': c['start'], 'end': c['end'], 'src': c['src'],
           'track': 1, 'gain_db': 0, 'channel_mapping': {'track_mapping': {'1': {'channel_idx': [1, 2], 'mute': False}}}}
          for c in v1]
    tracks = {
        'video': list(v1) + list(v3_clips or []),
        'audio': a1,
        'subtitle': list(subtitles or []),
    }
    end = max([main_frames, *(r['end'] for r in tracks['video'])])
    snap = {
        'schema': 2,
        'provenance': PROVENANCE,
        'project_id': 'proj-1',
        'project_name': 'Fixture',
        'timeline_id': 'tl-1',
        'name': 'Fixture_过程',
        'start': 0,
        'end': end,
        'main_frames': main_frames,
        'settings': {'timelineFrameRate': '25', 'timelineResolutionWidth': '320', 'timelineResolutionHeight': '180'},
        'track_meta': track_meta(),
        'tracks': tracks,
        'sources': {},
        'markers': dict(markers or {}),
        'target_line_counts': {s['cue_id']: 1 for s in tracks['subtitle']},
    }
    return rebind(snap)


class FinePrefilterTests(unittest.TestCase):
    def test_59_auto_passes_clean_acoustic_edges_and_escalates_red_marker_edges(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'seg1.mp4'
            _make_media(vid, seconds=8.0, fps=25)
            p = str(vid.resolve())
            v1 = [
                {'path': p, 'name': vid.name, 'start': 0, 'end': 50, 'src': 0, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 50, 'end': 120, 'src': 70, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 120, 'end': 180, 'src': 140, 'track': 1},
            ]
            # Cue 1 ends at 48 (2 frames from cut 50, clean)
            # Cue 2 starts at 118 (2 frames from cut 120, touches Red marker at [117, 121])
            subs = [
                {'track': 1, 'start': 10, 'end': 48, 'src': None, 'path': None, 'name': 'Halo\n你好', 'cue_id': '1'},
                {'track': 1, 'start': 118, 'end': 160, 'src': None, 'path': None, 'name': 'Dunia\n世界', 'cue_id': '2'},
            ]
            snap_clean = _base_snapshot(vid, main_frames=180, v1_clips=v1, subtitles=subs)
            items = subtitle_items(snap_clean)
            self.assertGreaterEqual(len(items), 2)
            auto_dec, flagged = auto_subtitle_timing(snap_clean, items)
            self.assertEqual(flagged, [])
            self.assertEqual(set(auto_dec), {i['id'] for i in items})
            self.assertTrue(all(v['decision'] == 'keep' for v in auto_dec.values()))

            # Now place a Red marker overlapping the cut at 120
            snap_red = _base_snapshot(
                vid, main_frames=180, v1_clips=v1, subtitles=subs,
                markers={'117': {'color': 'Red', 'name': '疑点', 'duration': 4, 'note': 'uncertain'}},
            )
            items_red = subtitle_items(snap_red)
            auto_dec2, flagged2 = auto_subtitle_timing(snap_red, items_red)
            flagged_ids = {i['id'] for i in flagged2}
            self.assertIn('2-start', flagged_ids)
            self.assertIn('1-end', auto_dec2)

            # Applying partial review for ONLY flagged items merges with auto_decisions cleanly
            after = apply_subtitle_review(
                snap_red,
                {'decisions': {fid: {'decision': 'keep', 'evidence': 'Checked red edge'} for fid in flagged_ids}},
                items=items_red,
                auto_decisions=auto_dec2,
            )
            self.assertEqual(after['fingerprint'], fingerprint(after))

    def test_58_prefilter_auto_passes_cross_scene_joins_and_untouched_native_shorts(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'seg1.mp4'
            _make_media(vid, seconds=12.0, fps=25)
            p = str(vid.resolve())
            # Native scene cuts at source frames 30, 80, 120 (scene 1=[30,80] is 50f=2.0s untouched native short!)
            process = {
                'project_id': 'proj-1',
                'timeline_id': 'tl-1',
                'handoff_id': 'ho-1',
                'main_frames': 200,
                'placements': [{'media': {'path': p}, 'cuts': [30, 80, 120], 'range': [0, 300]}],
            }
            # V1 clips:
            # clip0: [0, 30] src=0..30 (scene 0)
            # clip1: [30, 80] src=30..80 (scene 1, untouched 50f native short!)
            # clip2: [80, 110] src=125..155 (scene 3 -> join at 80 is cross-scene 1->3! auto-pass!)
            # clip3: [110, 180] src=175..245 (scene 3 -> join at 110 is same-scene 3->3! flagged!)
            # clip4: [180, 190] src=245..255 (10f < 0.5s flash -> flagged!)
            v1 = [
                {'path': p, 'name': vid.name, 'start': 0, 'end': 30, 'src': 0, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 30, 'end': 80, 'src': 30, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 80, 'end': 110, 'src': 125, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 110, 'end': 180, 'src': 175, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 180, 'end': 190, 'src': 260, 'track': 1},
            ]
            snap = _base_snapshot(vid, main_frames=190, v1_clips=v1)
            short_shots = [
                {'path': p, 'scene': 1, 'frames': [30, 80], 'source_frames': [30, 80], 'duration_frames': 50},
                {'path': p, 'scene': 3, 'frames': [80, 110], 'source_frames': [125, 155], 'duration_frames': 30},
                {'path': p, 'scene': 3, 'frames': [180, 190], 'source_frames': [260, 270], 'duration_frames': 10},
            ]
            items, auto_dec, flagged = prefilter_cut_items(snap, process, short_shots)
            flagged_ids = {i['id'] for i in flagged}
            # Cross-scene join at 80 and untouched native short at [30,80] should be auto-passed
            self.assertIn('cut-80', auto_dec)
            self.assertEqual(auto_dec['cut-80']['source'], 'auto-cross-scene-join')
            self.assertIn('short-30', auto_dec)
            self.assertEqual(auto_dec['short-30']['source'], 'auto-untouched-native-short')
            # Same-scene jump cut at 110, sliced short at [80,110], and 10f flash at [180,190] MUST be flagged
            self.assertIn('cut-110', flagged_ids)
            self.assertIn('short-80', flagged_ids)
            self.assertIn('short-180', flagged_ids)

            # Applying partial review covering ONLY flagged items succeeds cleanly
            after = apply_cut_review(
                snap,
                {'decisions': {fid: {'decision': 'keep', 'evidence': 'Verified flagged cut'} for fid in flagged_ids}},
                items,
                auto_decisions=auto_dec,
            )
            self.assertEqual(after['fingerprint'], fingerprint(after))

    def test_58_final_short_scan_auto_resolves_v3_covered_and_carried_forward_shots(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / 'run'
            run.mkdir()
            vid = root / 'seg1.mp4'
            _make_media(vid, seconds=10.0, fps=25)
            p = str(vid.resolve())
            handoff = {
                'handoff_id': 'ho-1',
                'language': '印尼语',
                'binding': {'project_id': 'proj-1'},
                'segments': [{'ordinal': 1, 'video': {'path': p}, 'video_frames': 250}],
                'audience': [],
            }
            process = {
                'project_id': 'proj-1',
                'timeline_id': 'tl-1',
                'handoff_id': 'ho-1',
                'main_frames': 180,
                'placements': [{'media': {'path': p}, 'cuts': [50, 100], 'range': [0, 250]}],
            }
            # Short 1: [0, 50] untouched native (50f)
            # Short 2: [50, 80] sliced (30f), covered by V3 [50, 80]
            # Short 3: [80, 110] sliced (30f), carried forward from 5.8_cuts as keep
            # Long:    [110, 200] (90f >= 3s)
            v1 = [
                {'path': p, 'name': vid.name, 'start': 0, 'end': 50, 'src': 0, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 50, 'end': 80, 'src': 55, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 80, 'end': 110, 'src': 105, 'track': 1},
                {'path': p, 'name': vid.name, 'start': 110, 'end': 200, 'src': 140, 'track': 1},
            ]
            v3 = [{'path': p, 'name': vid.name, 'start': 50, 'end': 80, 'src': 10, 'track': 3}]
            snap = _base_snapshot(vid, main_frames=200, v1_clips=v1, v3_clips=v3)
            rt = Runtime(run, {'handoff_id': 'ho-1'})
            cuts_pf_path = run / 'shots' / 'cuts-pf.json'
            adopt(cuts_pf_path, {
                'kept_short_shots': {
                    '80:110': {'frames': [80, 110], 'source_frames': [105, 135], 'path': p,
                               'evidence': 'Reviewed in 5.8_cuts'},
                },
            })
            res = final_shot_stage(
                rt, snap, handoff, process, {'entries': []},
                run / 'reviews' / 'short-shots.json',
                cuts_prefilter=rt.ref(cuts_pf_path),
            )
            pf = load(res['prefilter']['path'])
            self.assertEqual(pf['total_short_shots'], 3)
            self.assertEqual(pf['auto_resolved_count'], 3)
            self.assertEqual(pf['flagged_count'], 0)
            sources = {tuple(r['frames']): r['source'] for r in pf['auto_resolutions']}
            self.assertEqual(sources[(0, 50)], 'auto-untouched-native-short')
            self.assertEqual(sources[(50, 80)], 'auto-v3-covered')
            self.assertEqual(sources[(80, 110)], 'carried-from-5.8-cuts')

    def test_51_soft_review_preserves_all_segments_and_adopts_without_rerunning_ctc(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            seg1 = root / 'seg1.mp4'
            seg2 = root / 'seg2.mp4'
            _make_media(seg1, seconds=4.0, fps=25)
            _make_media(seg2, seconds=4.0, fps=25)
            srt1 = root / 'seg1.srt'
            srt2 = root / 'seg2.srt'
            srt_body = (
                '1\n00:00:00,200 --> 00:00:01,000\nHalo satu\n你好一\n\n'
                '2\n00:00:01,200 --> 00:00:02,000\nHalo dua\n你好二\n\n'
                '3\n00:00:02,200 --> 00:00:03,200\nHalo tiga\n你好三\n'
            )
            srt1.write_text(srt_body, encoding='utf-8')
            srt2.write_text(srt_body, encoding='utf-8')

            # Fake CTC aligner that writes valid aligned.srt + report, logs needs-acoustic-review, and exits 1!
            counter_file = root / 'ctc_calls.txt'
            adapter_script = root / 'fake_ctc.py'
            adapter_script.write_text(
                f'''import hashlib, json, sys
from pathlib import Path
counter = Path({str(counter_file)!r})
counter.write_text((counter.read_text() if counter.exists() else "") + "call\\n")
audio, target, aligned, report = sys.argv[1:5]
Path(aligned).write_bytes(Path(target).read_bytes())
rep = {{
    "method": "acoustic",
    "language_code": "id",
    "audio_sha256": hashlib.sha256(Path(audio).read_bytes()).hexdigest(),
    "target_sha256": hashlib.sha256(Path(target).read_bytes()).hexdigest(),
    "checkpoints": {{
        "head": {{"cue_id": "1", "matched": True, "evidence": "ok"}},
        "middle": {{"cue_id": "2", "matched": False, "evidence": "low score"}},
        "tail": {{"cue_id": "3", "matched": True, "evidence": "ok"}},
    }},
}}
Path(report).write_text(json.dumps(rep), encoding="utf-8")
print("Review recommended for 1 cues (first 20 IDs): [2]; scores are not calibrated confidence")
print(json.dumps({{"status": "needs-acoustic-review", "raw_aligned": aligned, "report": report}}))
sys.exit(1)
''',
                encoding='utf-8',
            )
            cfg = root / 'adapter.json'
            cfg.write_text(json.dumps({
                'language_code': 'id',
                'method': 'acoustic',
                'version': 'test-1',
                'argv': [sys.executable, str(adapter_script), '{audio}', '{target}', '{aligned}', '{report}'],
            }), encoding='utf-8')

            handoff = {
                'handoff_id': 'ho-soft-51',
                'language': '印尼语',
                'language_code': 'id',
                'segments': [
                    {'ordinal': 1, 'video': record(seg1), 'srt': record(srt1),
                     'video_frames': 100, 'video_rate': '25',
                     'target_line_counts': {'1': 1, '2': 1, '3': 1}},
                    {'ordinal': 2, 'video': record(seg2), 'srt': record(srt2),
                     'video_frames': 100, 'video_rate': '25',
                     'target_line_counts': {'1': 1, '2': 1, '3': 1}},
                ],
            }
            run = root / 'run'
            review_path = run / 'reviews' / 'alignment-review.json'

            # First run: BOTH segments finish CTC in one pass (2 calls) and raise AlignmentSoftReview!
            with self.assertRaises(AlignmentSoftReview) as ctx:
                align(run, handoff, cfg, review_path=review_path)
            self.assertEqual(len(ctx.exception.items), 2)
            self.assertEqual([i['ordinal'] for i in ctx.exception.items], [1, 2])
            self.assertEqual(ctx.exception.items[0]['flagged_cues'], ['2'])
            self.assertEqual(len(counter_file.read_text().splitlines()), 2)

            # Second run without review: reuses persisted candidates (0 extra CTC calls!)
            with self.assertRaises(AlignmentSoftReview):
                align(run, handoff, cfg, review_path=review_path)
            self.assertEqual(len(counter_file.read_text().splitlines()), 2)

            # Submit localized alignment review for flagged cue 2 and resume -> adopts with 0 CTC re-runs!
            seg_reviews = {}
            for item in ctx.exception.items:
                seg_reviews[str(item['ordinal'])] = {
                    'candidate_sha256': item['candidate_aligned']['sha256'],
                    'audio_sha256': item['audio_sha256'],
                    'target_sha256': item['target_sha256'],
                    'checkpoints': {
                        'head': {'cue_id': '1', 'matched': True, 'evidence': 'verified head'},
                        'middle': {'cue_id': '2', 'matched': True, 'evidence': 'verified cue 2 locally'},
                        'tail': {'cue_id': '3', 'matched': True, 'evidence': 'verified tail'},
                    },
                    'flagged_cue_reviews': {
                        '2': {'decision': 'keep', 'evidence': 'Verified cue 2 onset against PCM'},
                    },
                }
            adopt(review_path, {'handoff_id': 'ho-soft-51', 'segments': seg_reviews})
            out = align(run, handoff, cfg, review_path=review_path)
            self.assertTrue(out.is_file())
            self.assertEqual(len(counter_file.read_text().splitlines()), 2)
            adopted = load(out)
            self.assertEqual(len(adopted['segments']), 2)

    def test_a1_local_voice_checks_separate_dips_short_words_and_pauses(self):
        import numpy as np
        from fine_a1_voice import local_voice_candidates
        from fine_local_volume import plan_a1_gains

        rate = 50
        nominal = np.zeros(460, dtype=bool)
        nominal[:220] = True
        nominal[252:330] = True
        nominal[385:] = True
        recovered = np.zeros_like(nominal)
        recovered[353:366] = True
        captions = nominal | recovered
        energy = np.full(len(nominal), 1e-12)
        energy[nominal] = .015
        energy[55:81] = .001
        energy[146:170] = .001
        energy[353:366] = .00015
        rows = local_voice_candidates(energy, nominal, recovered, captions,
                                      np.zeros(len(nominal), dtype=int), rate)
        for point in (66, 158):
            self.assertTrue(any(c['automatic'] and c['frames'][0]<=point<c['frames'][1] for c in rows))
        self.assertTrue(any(c['evidence']=='recovered' and c['frames']==[353,366] for c in rows))
        self.assertFalse(any(c['frames'][0]<=235<c['frames'][1] for c in rows))
        metrics = {'sample_peak_dbfs':-8, 'true_peak_dbtp':-8}
        clips = [{'start':0,'end':len(energy),'gain_db':0}]
        levels = {'speech_segments':[], 'speech_400ms_windows':[], 'metrics':metrics,
                  'a1_voice_candidates':rows}
        gains, checks = plan_a1_gains(levels, clips, np.sqrt(energy), energy, rate)
        self.assertTrue(any(x['frames'][0]<=66<x['frames'][1]<100 for x in gains))
        self.assertTrue(any(x['frames'][0]<=158<x['frames'][1]<202 for x in gains))
        self.assertTrue(all(gain['frames']!=[0,len(energy)] for gain in gains))
        self.assertEqual(len(checks),len(rows))

    def test_a1_speaking_turn_uses_rough_evidence_after_ripple(self):
        from fine_a1_turns import resolve_turns

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            marker = lambda tag: {'duration': 1, 'color': 'Purple', 'customData': tag, 'note': 'Reviewed onset'}
            marks = {'0': marker('host-opening'), '100': marker('audience1-onset'),
                     '150': marker('lecturer-smiles'),
                     '180': marker('lecturer-answer'), '210': marker('lecturer-answer-continuation')}
            path = base/'anchors.json'
            adopt(path, {'start': 3600, 'end': 4000, 'markers': marks})
            source = str(base/'return.mov')
            handoff = {'anchors': record(path), 'segments': [{'ordinal': 1, 'video': {'path': source}}]}
            first = {'track': 1, 'path': source, 'src': 0, 'start': 0, 'end': 100}
            other = {'track': 1, 'path': str(base/'restored.mov'), 'src': 100, 'start': 100, 'end': 110}
            last = {'track': 1, 'path': source, 'src': 120, 'start': 110, 'end': 390}
            snapshot = {'main_frames': 390, 'tracks': {'audio': [first, other, last]}}
            piece = {'ordinal': 1, 'rough_frames': [0, 400], 'return_frames': [0, 400], 'frame_sync': True}
            turns = resolve_turns(snapshot, handoff=handoff, source_reference={'pieces': [piece]})
            self.assertEqual([(r['frames'], r['speaker']) for r in turns],
                             [([0, 100], 'host'), ([110, 170], 'audience1'), ([170, 390], 'lecturer')])
            ambiguous = {**piece, 'frame_sync': False}
            self.assertEqual(resolve_turns(snapshot, handoff=handoff, source_reference={'pieces': [ambiguous]}), [])

    def test_a1_waseda_tamil_quiet_turn_and_matching_readback(self):
        import numpy as np
        from fine_a1_turns import compare_turns, measure_turns
        from fine_local_volume import plan_a1_gains

        # 50 fps, Waseda Tamil question at 00:02:28:02. Synthetic window values
        # reproduce the archived contrast, including the louder closing words.
        rate = 50
        spans = [([6587, 7210], 'lecturer'), ([7402, 10883], 'audience2'), ([10883, 11406], 'lecturer')]
        turns = [{'frames': frames, 'speaker': speaker, 'source': 'verified-a1-range'} for frames, speaker in spans]
        windows = [{'frames': [f, f + 20], 'lufs': level} for a, b, level in
                   [(6587, 7210, -20.07), (7402, 10564, -29.25),
                    (10564, 10883, -21.82), (10883, 11406, -18.97)]
                   for f in range(a, b - 19, 5)]
        before, candidates = measure_turns(turns, windows, rate)
        row, = [r for r in candidates if r['automatic_ranges']]
        self.assertEqual(row['id'], 'a1-turn:7402-10883')
        self.assertEqual(row['sections']['whole']['gaps_lu'], [9.18, 10.28])
        self.assertIn(row['frames'], row['automatic_ranges'])
        self.assertFalse(measure_turns(turns[1:], windows, rate)[1][0]['automatic_ranges'])
        one_weak_third = [{**w, 'lufs': -21} if 8562 <= w['frames'][0] < 10883 else w for w in windows]
        _, candidates_by_third = measure_turns(turns, one_weak_third, rate)
        early, = [r for r in candidates_by_third if r['automatic_ranges']]
        self.assertFalse(early['sections']['whole']['review'])
        self.assertEqual(early['automatic_ranges'], [[7402, 8562]])

        edges = [0, 7210, 7402, 8000, 10564, 10883, 11406]
        clips = [{'start': a, 'end': b, 'gain_db': 0} for a, b in zip(edges, edges[1:])]
        peaks = np.full(edges[-1], .05)
        levels = {'speech_segments': [{'frames': frames, 'median_400ms_lufs': level} for frames, level in
                                     [([6587, 7210], -20.07), ([7402, 10564], -29.25),
                                      ([10564, 10883], -21.82), ([10883, 11406], -18.97)]],
                  'speech_400ms_windows': windows, 'a1_voice_candidates': [], 'a1_turn_candidates': [row],
                  'metrics': {'sample_peak_dbfs': -8, 'true_peak_dbtp': -8}}
        oversampled = peaks.copy()
        oversampled[8080] = .3
        gains, checks = plan_a1_gains(levels, clips, peaks, peaks**2, rate, protected=[(7210, 7402)],
                                      turn_true_peaks=oversampled)
        self.assertEqual([g['frames'] for g in gains[:2]], [[7402, 8000], [8000, 10564]])
        self.assertLess(gains[1]['delta_db'], gains[0]['delta_db'])
        self.assertTrue(all(7402 <= a < b <= 10883 for a,b in (r['frames'] for r in gains)))
        self.assertTrue(checks[0]['needs_audition'])

        adjusted = [{**w, 'lufs': -21.0} if 7402 <= w['frames'][0] < 10883 else w for w in windows]
        after, residual = measure_turns(turns, windows, rate, readback=adjusted)
        self.assertEqual(residual, [])
        comparison = compare_turns(before, after)[1]
        self.assertEqual(comparison['references_matched'], [True, True])
        self.assertEqual(comparison['sections']['whole']['after_gaps_lu'], [.93, 2.03])
        after_missing, _ = measure_turns(turns, windows, rate,
                                         readback=[w for w in adjusted if w['frames'][0] != 7402])
        self.assertFalse(compare_turns(before, after_missing)[1]['sections']['whole']['matched'])

    def test_a1_waseda_tamil_short_cut_adjusts_the_louder_clip(self):
        import numpy as np
        from fine_a1_balance import measure_clip_balance
        from fine_local_volume import plan_a1_gains

        cut, end = 28943, 28962
        spans = [(28928, 28940, 1.24), (28940, cut, 2.89), (cut, end, 8.39), (end, 28968, 0)]
        clips = [{'start': a, 'end': b, 'src': a + 3526, 'gain_db': gain, 'path': 'return.mov', 'track': 1}
                 for a, b, gain in spans]
        energy = np.full(28968, 1e-12)
        energy[28928:cut] = 10 ** ((-19.96 + .691) / 10)
        energy[cut:end] = 10 ** ((-13.26 + .691) / 10)
        voiced = np.zeros_like(energy, dtype=bool)
        voiced[28928:end] = True
        snapshot = {'tracks': {'audio': clips}}
        initial = measure_clip_balance(snapshot, energy, voiced, voiced, 50, [], [], {})
        flagged, = [r for r in initial['a1_balance_candidates'] if r['automatic']]
        self.assertEqual(flagged['frame'], cut)
        self.assertAlmostEqual(flagged['delta_lu'], 6.70)
        self.assertEqual(flagged['requested_delta_db'], -5.5)
        levels = {**initial, 'speech_segments': [], 'speech_400ms_windows': [], 'a1_voice_candidates': [],
                  'metrics': {'sample_peak_dbfs': -4, 'true_peak_dbtp': -4}}
        plan, _ = plan_a1_gains(levels, clips, np.sqrt(energy), energy, 50)
        gain, = plan
        self.assertEqual((gain['frames'], gain['gain_db']), ([cut, end], 2.89))
        clips[2]['gain_db'] = gain['gain_db']
        energy[cut:end] *= 10 ** (-5.5 / 10)
        final = measure_clip_balance(snapshot, energy, voiced, voiced, 50, [], [], initial)
        self.assertEqual(len(final['a1_clip_measurements']), len(clips))
        self.assertEqual(len(final['a1_cut_measurements']), len(clips))
        matched = next(r for r in final['a1_cut_comparisons'] if r['frame'] == cut)
        self.assertAlmostEqual(matched['after_delta_lu'], 1.2)
        self.assertFalse(any(r['frame'] == cut for r in final['a1_balance_candidates']))

        # Both sides can be quiet in the mix. Level the weaker clip in that case.
        clips[2]['gain_db'] = 8.39
        energy[cut:end] *= 10 ** (5.5 / 10)
        relative_to_louder_program = measure_clip_balance(
            snapshot, energy, voiced, voiced, 50, [], [{'lufs': -10.}], {})
        quiet_join = next(r for r in relative_to_louder_program['a1_balance_candidates'] if r.get('frame') == cut)
        # The left-hand 160 ms window is spread across two clips. The join
        # remains visible and waits for a verified range that can cover it.
        self.assertFalse(quiet_join['automatic'])
        clips[0]['end'] = cut
        del clips[1]
        relative_to_louder_program = measure_clip_balance(
            snapshot, energy, voiced, voiced, 50, [], [{'lufs': -10.}], {})
        quiet_join = next(r for r in relative_to_louder_program['a1_balance_candidates'] if r.get('frame') == cut)
        self.assertEqual(quiet_join['frames'], [28928, 28943])
        self.assertEqual(quiet_join['requested_delta_db'], 7.15)

    def test_a1_sustained_loud_speech_can_be_reduced(self):
        import numpy as np
        from fine_a1_turns import measure_turns
        from fine_a1_voice import local_voice_candidates
        from fine_local_volume import plan_a1_gains

        spans = [([0, 200], -21.), ([200, 400], -13.), ([400, 600], -20.)]
        turns = [{'frames': frames, 'speaker': str(i), 'source': 'verified-a1-range'}
                 for i, (frames, _) in enumerate(spans)]
        windows = [{'frames': [f, f + 20], 'lufs': level} for (a, b), level in spans
                   for f in range(a, b - 19, 5)]
        _, candidates = measure_turns(turns, windows, 50)
        high, = [r for r in candidates if r['automatic_ranges']]
        self.assertEqual(high['sections']['whole']['gaps_lu'], [-8., -7.])
        self.assertEqual(high['automatic_scopes'][0]['direction'], -1)
        levels = {'speech_segments': [{'frames': f, 'median_400ms_lufs': v} for f, v in spans],
                  'speech_400ms_windows': windows, 'a1_turn_candidates': candidates,
                  'metrics': {'sample_peak_dbfs': -7, 'true_peak_dbtp': -7}, 'a1_voice_candidates': []}
        clips = [{'start': a, 'end': b, 'gain_db': 0} for (a, b), _ in spans]
        peaks = np.full(600, .2)
        plan, _ = plan_a1_gains(levels, clips, peaks, peaks**2, 50)
        adjusted, = plan
        self.assertEqual((adjusted['frames'], adjusted['delta_db']), ([200, 400], -5.5))

        energy = np.full(600, .01)
        energy[140:165] = .055
        mask = np.ones(600, dtype=bool)
        voice = local_voice_candidates(energy, mask, ~mask, mask, np.zeros(600, dtype=int), 50)
        self.assertTrue(any(row['automatic'] and max(row['gaps_lu']) < -4
                            and row['frames'][0] <= 150 < row['frames'][1] for row in voice))

    def test_53_volume_zone_grouping_and_safe_auto_gain_plan(self):
        from fine_local_volume import (
            group_local_candidates,
            local_level_candidates,
            local_review_complete,
            plan_a1_gains,
        )
        speech = [
            {'frames': [0, 100], 'windows': 15, 'median_400ms_lufs': -18.0, 'max_400ms_lufs': -16.5, 'sample_peak_dbfs': -1.5},
            {'frames': [110, 220], 'windows': 18, 'median_400ms_lufs': -26.5, 'max_400ms_lufs': -24.0, 'sample_peak_dbfs': -14.0},
            {'frames': [230, 340], 'windows': 18, 'median_400ms_lufs': -27.0, 'max_400ms_lufs': -24.5, 'sample_peak_dbfs': -14.5},
            {'frames': [350, 420], 'windows': 10, 'median_400ms_lufs': -37.0, 'max_400ms_lufs': -35.0, 'sample_peak_dbfs': -22.0},
            {'frames': [2000, 2120], 'windows': 18, 'median_400ms_lufs': -18.5, 'max_400ms_lufs': -17.0, 'sample_peak_dbfs': -6.0},
        ]
        windows = []
        for seg in speech:
            a, b = seg['frames']
            for x in range(a, b - 10, 5):
                windows.append({'frames': [x, x + 20], 'lufs': seg['median_400ms_lufs']})
        levels = {
            'speech_segments': speech,
            'speech_400ms_windows': windows,
            'cut_joints': [{'frame': 110, 'delta_lu': -8.5}],
            'standard': {'speech_peak_reference_dbfs': [-12, -6]},
        }
        import numpy as np
        peaks = np.zeros(speech[-1]["frames"][1])
        for row in speech:
            start,end = row['frames']
            peaks[start:end] = 10**(row['sample_peak_dbfs']/20)
        levels['metrics'] = {'sample_peak_dbfs': -1.5, 'true_peak_dbtp': -1.5}
        regions, assessed = plan_a1_gains(levels, [{'start':0,'end':len(peaks)}], peaks, peaks**2/2, 50)
        self.assertEqual(len(assessed), len(speech))
        self.assertTrue(any(r['kind']=='peak' and r['gain_db'] < -2 for r in regions))
        self.assertTrue(any(r['kind']=='speech' and r['frames'][0]>=340 for r in regions))

        cands = local_level_candidates(levels, rate=50)
        self.assertGreaterEqual(len(cands), 4)
        zones = group_local_candidates(cands, rate=50, merge_gap_seconds=10.0)
        self.assertLess(len(zones), len(cands))
        self.assertFalse(local_review_complete(cands, [], zones=zones, zone_decisions=[]))
        z_decs = [{'zone_id': z['zone_id'], 'result': 'adjust', 'evidence': 'Spot checked zone'} for z in zones]
        self.assertTrue(local_review_complete(cands, [], zones=zones, zone_decisions=z_decs))

    def test_standard_local_evidence_cli_interval_cutsheet_tail(self):
        from fine_probe_evidence import build_cut_sheets, probe_interval, probe_tail
        from PIL import Image
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'clip.mp4'
            _make_media(vid, seconds=4.0, fps=25)
            out = root / 'ev'
            r_int = probe_interval(vid, 25, 10, 50, out / 'int', base_video=vid)
            self.assertTrue(Path(r_int['json']).is_file())
            self.assertIn('contact_strip', r_int['data'])
            self.assertGreater(r_int['data']['return_audio']['exact']['rms_dbfs'], -30.0)

            r_tail = probe_tail(vid, 25, out / 'tail', tail_seconds=2.0)
            self.assertTrue(Path(r_tail['json']).is_file())
            self.assertGreater(r_tail['data']['last_audible_frame'], 50)

            ev_dir = out / 'cut_ev'
            ev_dir.mkdir(parents=True)
            img1 = ev_dir / 'a.jpg'
            img2 = ev_dir / 'b.jpg'
            Image.new('RGB', (160, 90), (100, 100, 100)).save(img1)
            Image.new('RGB', (160, 90), (102, 100, 100)).save(img2)
            ev_json = ev_dir / 'evidence.json'
            ev_json.write_text(json.dumps({
                'items': [{'id': 'cut-50', 'kind': 'join', 'frame': 50,
                           'pictures': [{'image': 'a.jpg'}, {'image': 'b.jpg'}]}],
            }), encoding='utf-8')
            r_cs = build_cut_sheets(ev_json, out / 'sheets')
            self.assertEqual(r_cs['data']['total_items'], 1)
            self.assertEqual(r_cs['data']['low_diff_count'], 1)
            self.assertEqual(len(r_cs['data']['sheets']), 1)

    def test_511_auto_assemble_titles_and_preflight_cache_and_tokens(self):
        from fine_headless import _auto_assemble_titles_review
        from fine_probe import cached_ref, exact_probe, probe_tool
        from performance_report import generate
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'seg.mp4'
            _make_media(vid, seconds=2.0, fps=25)
            snap = _base_snapshot(
                vid, main_frames=50,
                subtitles=[{'track': 1, 'start': 5, 'end': 35, 'src': None, 'path': None, 'name': 'Hi\n你好', 'cue_id': '1'}],
                markers={'36': {'color': 'Green', 'name': 'applause', 'duration': 10, 'note': 'applause'}},
            )
            run = root / 'run'
            ho_path = root / 'handoff.json'
            ho_path.write_text('{}', encoding='utf-8')
            rt = Runtime(run, {'handoff_id': 'ho-t', 'handoff': str(ho_path)})
            ho = {
                'handoff_id': 'ho-t',
                'title_source': {
                    'translation_source': {'status': 'approved-title-row'},
                    'text': {'target_course': {'topic': 'T', 'venue': 'V', 'date': '2026'}},
                },
            }
            assembled = _auto_assemble_titles_review(rt, ho, {}, snap, {'category': 'lecture'})
            self.assertIsNotNone(assembled)
            self.assertEqual(assembled['ending']['status'], 'applause')
            self.assertEqual(assembled['ending']['frame'], 36)

            # Preflight cached_ref + fast CFR packet-count verification
            cache = root / 'probe-cache'
            ref1 = cached_ref(rt, vid, cache)
            ref2 = cached_ref(rt, vid, cache)
            self.assertEqual(ref1['sha256'], ref2['sha256'])
            with rt.invocation():
                rt.attempt = {'subprocess_attempts': []}
                info, metrics = exact_probe(rt, ref1, probe_tool(), cache, ('return-01',), expected_frames=50)
                self.assertEqual(int(info['streams'][0]['nb_read_frames']), 50)
                self.assertFalse(metrics['cache_hit'])
                probes = [sub['probe'] for sub in rt.attempt.get('subprocess_attempts', []) if sub.get('probe')]
                self.assertIn('video-packets', probes)
                self.assertNotIn('video-frames', probes)

            # Direct token reporting via agent_end rolls up cleanly into performance.json
            req = obs.task_open(run, 'cut_review', 'test-cuts')
            b = obs.agent_begin(run, req['request_id'])
            obs.agent_end(run, b['batch_id'], 'submitted',
                          token_usage={'input_tokens': 12000, 'output_tokens': 1500},
                          token_source='antigravity-usage')
            generate(run)
            perf = load(run / 'observability' / 'performance.json')
            self.assertEqual(perf['token_usage']['total_tokens'], 13500)
            self.assertEqual(perf['token_usage']['source'], 'antigravity-usage')

    def test_51_parallel_alignment_runs_concurrently_and_preserves_order(self):
        import threading
        import time
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            seg1 = root / 'seg1.mp4'
            seg2 = root / 'seg2.mp4'
            _make_media(seg1, seconds=2.0, fps=25)
            _make_media(seg2, seconds=2.0, fps=25)
            srt_body = '1\n00:00:00,200 --> 00:00:01,200\nHalo satu\n你好一\n'
            srt1, srt2 = root / 'seg1.srt', root / 'seg2.srt'
            srt1.write_text(srt_body, encoding='utf-8')
            srt2.write_text(srt_body, encoding='utf-8')

            # Fake CTC aligner where seg1 sleeps longer than seg2 to prove concurrency + deterministic ordering.
            adapter_script = root / 'fake_parallel_ctc.py'
            adapter_script.write_text(
                '''import hashlib, json, sys, time
from pathlib import Path
audio, target, aligned, report = sys.argv[1:5]
if Path(audio).parent.parent.name == '01':
    time.sleep(0.35)
else:
    time.sleep(0.05)
Path(aligned).write_bytes(Path(target).read_bytes())
rep = {
    "method": "acoustic",
    "language_code": "id",
    "audio_sha256": hashlib.sha256(Path(audio).read_bytes()).hexdigest(),
    "target_sha256": hashlib.sha256(Path(target).read_bytes()).hexdigest(),
    "checkpoints": {
        "head": {"cue_id": "1", "matched": True, "evidence": "ok"},
        "middle": {"cue_id": "1", "matched": True, "evidence": "ok"},
        "tail": {"cue_id": "1", "matched": True, "evidence": "ok"},
    },
}
Path(report).write_text(json.dumps(rep), encoding="utf-8")
''',
                encoding='utf-8',
            )
            cfg = root / 'adapter.json'
            cfg.write_text(json.dumps({
                'language_code': 'id',
                'method': 'acoustic',
                'version': 'parallel-1',
                'argv': [sys.executable, str(adapter_script), '{audio}', '{target}', '{aligned}', '{report}'],
            }), encoding='utf-8')

            handoff = {
                'handoff_id': 'ho-par-51',
                'language': '印尼语',
                'language_code': 'id',
                'segments': [
                    {'ordinal': 1, 'video': record(seg1), 'srt': record(srt1),
                     'video_frames': 50, 'video_rate': '25', 'target_line_counts': {'1': 1}},
                    {'ordinal': 2, 'video': record(seg2), 'srt': record(srt2),
                     'video_frames': 50, 'video_rate': '25', 'target_line_counts': {'1': 1}},
                ],
            }
            active = 0
            max_active = 0
            lock = threading.Lock()
            from fine_edit import run_alignment_tool

            def tracking_runner(command, log_path, label, timeout, *, cwd=None):
                nonlocal active, max_active
                is_ctc = Path(command[0]).stem.lower() != 'ffmpeg'
                if is_ctc:
                    with lock:
                        active += 1
                        max_active = max(max_active, active)
                try:
                    run_alignment_tool(command, log_path, label, timeout, cwd=cwd)
                finally:
                    if is_ctc:
                        with lock:
                            active -= 1

            out = align(root / 'run', handoff, cfg, tool_runner=tracking_runner, workers=2)
            self.assertEqual(max_active, 2, 'Expected both segments to run CTC alignment concurrently')
            adopted = load(out)
            self.assertEqual([Path(s['aligned']['path']).parent.name for s in adopted['segments']], ['01', '02'])

    def test_51_52_scene_prefetch_overlaps_with_alignment(self):
        import threading
        import time
        from types import SimpleNamespace
        from unittest import mock
        import fine_headless as fh

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            vid = root / 'seg1.mp4'
            _make_media(vid, seconds=2.0, fps=25)
            srt = root / 'seg1.srt'
            srt.write_text('1\n00:00:00,200 --> 00:00:01,200\nHalo\n你好\n', encoding='utf-8')
            cfg = root / 'adapter.json'
            cfg.write_text(json.dumps({
                'language_code': 'id', 'method': 'acoustic', 'version': 'v1', 'argv': ['echo'],
            }), encoding='utf-8')
            ho_path = root / 'handoff.json'
            ho_path.write_text('{}', encoding='utf-8')
            handoff = {
                'handoff_id': 'ho-ov',
                'language': '印尼语',
                'language_code': 'id',
                'course': str(root / 'course.json'),
                'segments': [{'ordinal': 1, 'video': record(vid), 'srt': record(srt),
                              'video_frames': 50, 'video_rate': '25', 'target_line_counts': {'1': 1}}],
            }
            rt = Runtime(root / 'run', {'handoff_id': 'ho-ov', 'handoff': str(ho_path)})
            rt.workers = 2

            both_active = threading.Event()
            align_started = threading.Event()
            scan_started = threading.Event()

            def fake_align_stage(*args, **kwargs):
                align_started.set()
                if scan_started.wait(timeout=2.0):
                    both_active.set()
                raise Pending(root / 'run' / 'reviews' / 'alignment-review.json', 'stop after overlap check')

            def fake_scan_returns(run_dir, ho, *, workers=1, observer=None):
                scan_started.set()
                align_started.wait(timeout=2.0)
                time.sleep(0.05)
                rec_dir = Path(run_dir) / 'scenes' / '01'
                rec_dir.mkdir(parents=True, exist_ok=True)
                adopt(rec_dir / 'scan-receipt.json', {'ok': True})
                return []

            args = SimpleNamespace(
                handoff=ho_path, reviews=None, probe_cache=root / 'cache',
                stop_after=None, config=cfg, adapter_registry=None,
                align_workers=2, subtitle_selection=None, sentence_review=None,
                workers=2, probe_workers=2,
            )
            with mock.patch.object(fh, 'preflight', return_value={'media_grid': {}, 'files': [record(vid)]}), \
                 mock.patch.object(fh, 'alignment_stage', side_effect=fake_align_stage), \
                 mock.patch.object(fh, 'scan_returns', side_effect=fake_scan_returns):
                with rt.invocation():
                    fh.execute(rt, handoff, {'course': 'Test'}, args)

            self.assertEqual(rt.state['status'], 'needs-agent')
            self.assertTrue(both_active.is_set(), 'Expected 5.2 scan_returns to overlap with 5.1 alignment_stage')
            self.assertTrue((root / 'run' / 'scenes' / '01' / 'scan-receipt.json').is_file())

    def test_511_parallel_matte_boxes_preserves_deterministic_order(self):
        import threading
        import time
        import numpy as np
        from fine_overlay import matte_boxes

        class FakeRuntime:
            render_environment = {'ffmpeg': {'path': 'ffmpeg'}}

            def __init__(self):
                self.lock = threading.Lock()
                self.active = 0
                self.max_active = 0

            def command(self, argv, cwd=None, capture=False):
                # Extract audit-XXXX.ass index from -vf arg and sleep inversely so later batches finish first
                vf = argv[argv.index('-vf') + 1]
                batch_idx = int(vf.split('audit-')[1].split('.ass')[0])
                n_frames = int(argv[argv.index('-frames:v') + 1])
                with self.lock:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                try:
                    time.sleep(0.18 if batch_idx == 0 else 0.02)
                    # Encode unique frame index into pixel (0, global_idx) so ordering is strictly verifiable
                    buf = np.zeros((n_frames, 4, 64), dtype=np.uint8)
                    for local_i in range(n_frames):
                        global_i = batch_idx * 16 + local_i
                        buf[local_i, 0, global_i] = 255
                    return buf.tobytes()
                finally:
                    with self.lock:
                        self.active -= 1

        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            rt = FakeRuntime()
            events = [f'Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Cue {i}' for i in range(40)]
            masks = list(matte_boxes(rt, work, (64, 4), '[Events]\n', events))
            self.assertEqual(len(masks), 40)
            self.assertGreaterEqual(rt.max_active, 2, 'Expected matte_boxes to execute batches in parallel')
            for i, mask in enumerate(masks):
                cols = np.flatnonzero(mask[0])
                self.assertEqual(cols.tolist(), [i])

    def test_53_auto_gains_caps_non_speech_applause_peaks(self):
        import wave
        import numpy as np
        from fine_local_volume import plan_a1_gains

        with TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / 'a1.wav'
            sr = 48000
            total_s = 4
            buf = np.zeros((sr * total_s, 2), dtype=np.int32)
            # Put a loud -0.5 dBFS non-speech applause burst in seconds 2.0..3.0 (frames 100..150 at 50fps)
            amp = int(round((10 ** (-0.5 / 20.0)) * 2147483647))
            buf[sr * 2 : sr * 3, :] = amp
            with wave.open(str(wav_path), 'wb') as wf:
                wf.setnchannels(2)
                wf.setsampwidth(4)
                wf.setframerate(sr)
                wf.writeframes(buf.tobytes())

            levels = {
                'speech_segments': [
                    {'frames': [0, 50], 'windows': 10, 'median_400ms_lufs': -18.0,
                     'max_400ms_lufs': -16.5, 'sample_peak_dbfs': -6.0},
                ],
                'speech_400ms_windows': [],
            }
            from fine_media import frame_stats
            peaks, energy = frame_stats(wav_path, 200, 50)
            levels['metrics'] = {'sample_peak_dbfs': -.5, 'true_peak_dbtp': -.5}
            regions, _ = plan_a1_gains(levels, [{'start':0,'end':200}], peaks, energy, 50, protected=[[100,150]])
            self.assertEqual(len(regions), 1)
            cut = regions[0]
            self.assertLessEqual(cut['frames'][0], 100)
            self.assertGreaterEqual(cut['frames'][1], 150)
            self.assertLessEqual(cut['gain_db'], -3.4)


    def test_review_templates_emitted_with_prebound_fields(self):
        import json
        from fine_runtime import Runtime, Pending
        from fine_review_templates import build_review_template

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_path = root / 'snap-52.json'
            snap_path.write_text(json.dumps({
                'fingerprint': 'fp-52-abc',
                'tracks': {'subtitle': [{'end': 100}]},
                'markers': {'100': {'color': 'Green', 'duration': 50, 'note': 'applause'}},
            }), encoding='utf-8')
            handoff_path = root / 'handoff.json'
            handoff_path.write_text(json.dumps({'handoff_id': 'hid-999', 'language': '土耳其语'}), encoding='utf-8')
            binding = {'handoff_id': 'hid-999', 'handoff': str(handoff_path), 'handoff_sha256': 'hsha'}
            rt = Runtime(root / 'run', binding, workers=1)
            rt.state['stages']['5.2_assembly'] = {'attempts': [], 'result': {'snapshot': {'path': str(snap_path)}}}
            rt.state['stages']['5.7_restore'] = {'attempts': [], 'result': {'snapshot': {'path': str(snap_path)}}}
            rt.state['stages']['5.9_final_caption_gaps'] = {'attempts': [], 'result': {'snapshot': {'path': str(snap_path)}}}

            # 1) Runtime.invocation automatically embeds review_template + target_review_path in request-items
            cuts_review = root / 'run' / 'reviews' / 'cuts.json'
            with rt.invocation():
                rt.active_stage = '5.8_cuts'
                raise Pending(cuts_review, 'test cuts', [{'id': 'cut-100'}, {'id': 'short-200'}], 'needs-evidence')
            req = json.loads((root / 'run' / 'request-items' / '5.8_cuts.json').read_text(encoding='utf-8'))
            self.assertEqual(req['target_review_path'], str(cuts_review))
            tpl = req['review_template']
            self.assertEqual(tpl['handoff_id'], 'hid-999')
            self.assertEqual(tpl['candidate_fingerprint'], 'fp-52-abc')
            self.assertEqual(set(tpl['decisions']), {'cut-100', 'short-200'})

            # 2) Volume Pass 1 -> Pass 2 preserves Pass 1 fields and binds adjusted_measurement_sha256
            vol_path = root / 'run' / 'reviews' / 'volume.json'
            vol_path.parent.mkdir(parents=True, exist_ok=True)
            t1 = build_review_template('5.10_a1_volume', vol_path, [{
                'id': 'A1-level',
                'measurement': {'sha256': 'msha-1'},
                'review_zones': [{'zone_id': 'vol-zone-01'}],
                'recommended_auto_gains': {'auto_gain_regions': [{'frames': [0, 10], 'gain_db': -3.0}]},
            }], state=rt.state)
            self.assertEqual(t1['measurement_sha256'], 'msha-1')
            self.assertTrue(t1['use_recommended_auto_gains'])
            self.assertEqual(t1['zone_decisions'][0]['zone_id'], 'vol-zone-01')

            vol_path.write_text(json.dumps({**t1, 'evidence': 'real audition pass 1'}), encoding='utf-8')
            t2 = build_review_template('5.10_a1_volume', vol_path, [{
                'id': 'A1-adjusted',
                'measurement': {'sha256': 'msha-2'},
                'review_zones': [{'zone_id': 'vol-zone-01'}],
            }], state=rt.state)
            self.assertEqual(t2['evidence'], 'real audition pass 1')
            self.assertEqual(t2['adjusted_measurement_sha256'], 'msha-2')
            self.assertIsNone(t2['observed']['cut_joints_auditioned'])
            self.assertEqual(t2['adjusted_zone_decisions'][0]['result'], '<keep|adjust>')

            # 3) Titles template auto-detects closing applause Green marker
            tt = build_review_template('5.11_5.12_overlays', root / 'run' / 'reviews' / 'titles.json',
                                       [{'id': 'titles', 'content_route': {'category': 'lecture'}}], state=rt.state)
            self.assertEqual(tt['ending']['status'], 'applause')
            self.assertEqual(tt['ending']['frame'], 100)

    def test_closing_applause_ignores_laughter_and_requires_review_for_mixed_events(self):
        from fine_review_templates import closing_applause

        snapshot = {'tracks': {'subtitle': [{'end': 100}]}, 'main_frames': 160,
                    'markers': {'100': {'color': 'Green', 'note': 'laughter'}}}
        self.assertEqual(closing_applause(snapshot)['status'], 'no-applause')
        snapshot['markers']['120'] = {'color': 'Green', 'note': 'applause'}
        self.assertEqual(closing_applause(snapshot)['frame'], 120)
        snapshot['markers']['100']['note'] = 'laughter；applause'
        self.assertIsNone(closing_applause(snapshot))
        snapshot['markers']['100']['note'] = '现场声类型待确认'
        self.assertIsNone(closing_applause(snapshot))

    def test_58_finishing_blocks_empty_cutaways_on_pink_flash_and_supports_shared_master_audience(self):
        import json
        from fine_headless import finishing_stage
        from fine_timeline import PROVENANCE
        from fine_runtime import Runtime, Pending
        from delivery_plan import record
        from resolve_revision import fingerprint

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            aud_file = root / 'master.mp4'
            aud_file.write_bytes(b'fake-master-video-bytes')
            aud_ref = record(aud_file)
            # Two distinct audience clips sharing ONE master source file (exact UCLA pattern!)
            handoff = {
                'handoff_id': 'hid-pink',
                'audience': [
                    {'media': aud_ref, 'source_frames': [100, 300], 'asset_frames': [100, 300], 'source_rate': '50'},
                    {'media': aud_ref, 'source_frames': [500, 750], 'asset_frames': [500, 750], 'source_rate': '50'},
                ],
            }
            ho_path = root / 'handoff.json'
            ho_path.write_text(json.dumps(handoff), encoding='utf-8')
            rt = Runtime(root / 'run', {'handoff_id': 'hid-pink', 'handoff': str(ho_path), 'handoff_sha256': 'x'}, workers=1)
            snap = {
                'settings': {'timelineFrameRate': '50', 'timelineResolutionWidth': '1920', 'timelineResolutionHeight': '1080'},
                'start': 0, 'end': 500, 'main_frames': 500, 'track_meta': {}, 'sources': {},
                'provenance': PROVENANCE, 'project_id': 'p1', 'timeline_id': 't1', 'name': 'tl',
                'markers': {
                    '200': {'color': 'Pink', 'name': 'short-shot', 'duration': 14, 'note': '0.28s flash cut'},
                },
                'tracks': {
                    'video': [{'track': 1, 'start': 0, 'end': 500, 'src': 0, 'path': str(aud_file)}],
                    'audio': [{'track': 1, 'start': 0, 'end': 500, 'src': 0, 'path': str(aud_file)}],
                    'subtitle': [{'track': 1, 'start': 150, 'end': 260, 'name': 'cue1'}],
                },
            }
            snap['fingerprint'] = fingerprint(snap)
            rev_path = root / 'run' / 'reviews' / 'finishing.json'
            rev_path.parent.mkdir(parents=True, exist_ok=True)

            # 1) Empty cutaways MUST be rejected when an uncovered Pink flash marker exists
            rev_path.write_text(json.dumps({
                'handoff_id': 'hid-pink', 'candidate_fingerprint': snap['fingerprint'],
                'fades': {}, 'cutaways': [], 'evidence': 'tried to skip',
            }), encoding='utf-8')
            with self.assertRaises(Pending) as ctx:
                finishing_stage(rt, snap, handoff, {'restored_audio': {}}, rev_path)
            self.assertIn('缺补镜或保留原镜头', str(ctx.exception))
            self.assertEqual(len(ctx.exception.items[0]['uncovered_pink_markers']), 1)

            # A verified original shot can stay on either marker color without V3.
            for color, decision in (('Pink', 'audience-question'), ('Yellow', 'applause'),
                                    ('Yellow', 'minor-motion'), ('Pink', 'host-speech')):
                snap['markers']['200']['color'] = color
                snap['fingerprint'] = fingerprint(snap)
                rev_path.write_text(json.dumps({
                    'handoff_id': 'hid-pink', 'candidate_fingerprint': snap['fingerprint'],
                    'fades': {}, 'cutaways': [], 'host_speech': [
                        {'frames': [190, 232], 'evidence': 'moderator on microphone'}
                    ] if decision == 'host-speech' else [], 'marker_review': {
                        '200': {'decision': decision, 'evidence': 'verified original shot'}
                    },
                }), encoding='utf-8')
                kept = finishing_stage(rt, snap, handoff, {'restored_audio': {}}, rev_path)
                kept_ref = json.loads(Path(kept['finishing']['path']).read_text(encoding='utf-8'))
                self.assertEqual(kept_ref['retained_cuts'][0]['decision'], decision)
                self.assertFalse(kept_ref['cutaways'])
                if decision == 'host-speech':
                    self.assertEqual(kept_ref['host_speech'][0]['frames'], [190, 232])

            # 2) Valid V3 cutaway from shared-master audience clip #2 covers [200, 214] cleanly!
            snap['markers']['200']['color'] = 'Pink'
            snap['fingerprint'] = fingerprint(snap)
            rev_path.write_text(json.dumps({
                'handoff_id': 'hid-pink', 'candidate_fingerprint': snap['fingerprint'],
                'fades': {}, 'evidence': 'covered 14f flash with audience cutaway #2',
                'cutaways': [{
                    'id': 'cover-flash-200',
                    'media': aud_ref,
                    'frames': [150, 260],
                    'source_frames': [520, 630],
                    'safe_timeline_frames': [140, 270],
                    'safe_source_frames': [500, 750],
                    'cover_frames': [200, 214],
                    'picture_verified': True,
                    'evidence': 'Audience listening reaction covers 14f flash cleanly.',
                }],
            }), encoding='utf-8')
            res = finishing_stage(rt, snap, handoff, {'restored_audio': {}}, rev_path)
            after = json.loads(Path(res['snapshot']['path']).read_text(encoding='utf-8'))
            v3 = [c for c in after['tracks']['video'] if c['track'] == 3]
            self.assertEqual(len(v3), 1)
            self.assertEqual((v3[0]['start'], v3[0]['end']), (150, 260))

    def test_opening_and_closing_turns_auto_level_when_outer_side_has_no_unlabeled_speech(self):
        from fine_a1_turns import measure_turns

        rate = 50
        turns = [
            {'frames': [0, 400], 'speaker': 'host', 'source': 'verified-a1-range'},
            {'frames': [400, 900], 'speaker': 'lecturer', 'source': 'verified-a1-range'},
            {'frames': [900, 1400], 'speaker': 'audience1', 'source': 'verified-a1-range'},
            {'frames': [1400, 1900], 'speaker': 'lecturer', 'source': 'verified-a1-range'},
        ]
        windows = [
            {'frames': [f, f + 20], 'lufs': level}
            for a, b, level in [
                (0, 400, -14.5),       # loud opening host
                (400, 900, -21.0),     # normal lecturer
                (900, 1400, -20.5),    # normal audience
                (1400, 1900, -26.0),   # quiet closing lecturer
            ]
            for f in range(a, b - 19, 10)
        ]
        rows, _ = measure_turns(turns, windows, rate)
        self.assertIn([0, 400], rows[0]['automatic_ranges'])
        self.assertEqual(rows[0]['automatic_scopes'][0]['direction'], -1)
        self.assertIn([1400, 1900], rows[-1]['automatic_ranges'])
        self.assertEqual(rows[-1]['automatic_scopes'][0]['direction'], 1)
        # Adding unlabeled speech after the closing turn keeps the closing turn blocked.
        extra_tail = [*windows, {'frames': [1920, 1940], 'lufs': -20.0}]
        rows_tail, _ = measure_turns(turns, extra_tail, rate)
        self.assertEqual(rows_tail[-1]['automatic_ranges'], [])

    def test_58_cuts_detects_duplicate_source_overlap_and_emits_sky_marker(self):
        from fine_headless import _uncovered_sky_markers, reviewed_cut_exceptions

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip = root / 'seg05_ta.mp4'
            clip.write_bytes(b'stub')
            p_res = str(clip.resolve())
            snap = {
                'provenance': PROVENANCE, 'start': 0, 'end': 600, 'main_frames': 600,
                'settings': {'timelineFrameRate': '50'},
                'sources': {}, 'markers': {},
                'tracks': {
                    'video': [
                        {'track': 1, 'start': 0, 'end': 300, 'src': 100, 'path': p_res, 'audio_links': [[0, 300]]},
                        # Jumps backward from src 400 to src 275 -> 125f duplicate overlap across scene cut 350!
                        {'track': 1, 'start': 300, 'end': 600, 'src': 275, 'path': p_res, 'audio_links': [[300, 600]]},
                    ],
                    'audio': [
                        {'track': 1, 'start': 0, 'end': 300, 'src': 100, 'path': p_res, 'gain_db': 0},
                        {'track': 1, 'start': 300, 'end': 600, 'src': 275, 'path': p_res, 'gain_db': 0},
                    ],
                    'subtitle': [],
                },
            }
            snap['fingerprint'] = fingerprint(snap)
            process = {'placements': [{'media': {'path': p_res}, 'cuts': [350], 'range': [0, 1000]}]}
            items, auto_dec, flagged = prefilter_cut_items(snap, process, [])
            # Even though left_src=399 (scene 1) and right_src=275 (scene 0) are in different scenes,
            # backward overlap MUST NEVER auto-pass!
            self.assertEqual(auto_dec, {})
            self.assertEqual(len(flagged), 1)
            self.assertEqual(flagged[0]['flag_reason'], 'duplicate-source-overlap')
            self.assertEqual(flagged[0]['duplicate_overlap']['overlap_frames'], 125)
            self.assertEqual(flagged[0]['duplicate_range'], [300, 425])

            after = apply_cut_review(snap, {'decisions': {
                'cut-300': {'decision': 'sky', 'evidence': '源帧 [275, 400) 重复播放 125 帧'}
            }}, items)
            self.assertIn('300', after['markers'])
            m = after['markers']['300']
            self.assertEqual(m['color'], 'Sky')
            self.assertEqual(m['name'], 'duplicate')
            self.assertEqual(m['duration'], 125)

            skies = _uncovered_sky_markers(after)
            self.assertEqual(len(skies), 1)
            self.assertEqual(skies[0]['frames'], [300, 425])
            retained = reviewed_cut_exceptions([], [], after, [], {}, False, skies=skies)
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0]['color'], 'Sky')


if __name__ == '__main__':
    unittest.main()
