"""Regression checks for cross-run media preflight and interval accounting."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import errno
import json
import os
import subprocess
import sys
import time
import unittest
import wave
from unittest.mock import patch
import numpy as np

from fine_runtime import Pending, Runtime, bound_file, fingerprint, obs, wait_for_lock
from fine_media import (AUDIO_MEASUREMENT_CACHE, audio_report, classify_silence, measurement_path,
                        silence_measurements, write_measurements)
from fine_probe import exact_probe, probe_inputs
from fine_edit import scan_returns
from performance_report import generate


class PerformanceRegressions(unittest.TestCase):
    def test_packaged_assets_invalidate_only_the_scope_that_reads_them(self):
        files = {
            'scripts/fine_headless.py': 'runner',
            'references/execution.md': 'approved rules',
            'references/observability.md': 'observability docs',
            'PACKAGE.json': 'full manifest',
            'assets/rc19-subtitle-styles.json': 'caption styles',
            'assets/static-titles/mn/target.png': 'image',
        }
        signatures = obs.stage_cache_signatures(files)
        self.assertEqual(signatures, obs.stage_cache_signatures({
            **files, 'PACKAGE.json': 'new manifest', 'references/observability.md': 'new docs'}))
        for name in ('assets/rc19-subtitle-styles.json', 'assets/static-titles/mn/target.png'):
            changed = obs.stage_cache_signatures({**files, name: 'new style'})
            self.assertEqual(changed['core'], signatures['core'])
            self.assertNotEqual(changed['overlay'], signatures['overlay'])
        for name in ('references/execution.md', 'assets/new-input.json', 'scripts/new-helper.py'):
            changed = obs.stage_cache_signatures({**files, name: 'changed'})
            self.assertNotEqual(changed['core'], signatures['core'])
            self.assertNotEqual(changed['overlay'], signatures['overlay'])

    def test_pending_request_carries_rule_sections_without_changing_decisions(self):
        from fine_review_templates import _RULES
        from fine_runtime import PACKAGE

        for rules in _RULES.values():
            for relative, *headings in rules:
                document = (PACKAGE / relative).read_text(encoding='utf-8')
                for heading in headings:
                    self.assertIn(heading, [line.lstrip('# ') for line in document.splitlines()
                                            if line.startswith('#')])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            rt = Runtime(root, {'handoff_id': 'fixture-handoff'})
            current = {'fingerprint': 'fixture-snapshot'}
            output = root / 'reviews' / 'titles.json'
            item = {'id': 'titles', 'reason': 'Fixture only'}
            command = {'cwd': str(root), 'argv': ['python', 'fine_headless.py', '--handoff', 'handoff.json']}
            snapshot = root / 'input-snapshot.json'
            obs.atomic(snapshot, current)
            with rt.invocation(resume=command):
                rt.state['stages']['5.10_a1_volume'] = {'result': {'snapshot': rt.ref(snapshot)}, 'attempts': []}
                rt.stage('5.11_5.12_overlays', [], lambda: rt.review(output, current, [item]))
            request = obs.load(root / 'request-items' / '5.11_5.12_overlays.json')
            self.assertEqual(request['items'], [item])
            self.assertEqual(request['target_review_path'], str(output))
            self.assertEqual(request['review_context']['handoff_id'], 'fixture-handoff')
            self.assertEqual(request['review_context']['resume'], command)
            self.assertEqual(request['review_context']['input_snapshot'],
                             rt.state['stages']['5.10_a1_volume']['result']['snapshot'])
            self.assertIn('5.12 正文字幕样式', [r.get('heading') for r in request['review_context']['rules']])
            self.assertFalse(output.exists())

    def test_local_evidence_picture_reuses_verified_bytes_only(self):
        from fine_evidence import render_picture

        with TemporaryDirectory() as directory:
            root = Path(directory)
            master = root / 'master.mkv'
            master.write_bytes(b'master')
            picture = root / 'picture.mp4'
            rt = Runtime(root, {})
            rt.render_environment = {'ffmpeg': {'path': 'test-encoder'}}

            def encode(argv):
                Path(argv[-1]).write_bytes(b'encoded')

            with patch.object(rt, 'command', side_effect=encode) as command:
                first = render_picture(rt, master, picture)
                self.assertEqual(render_picture(rt, master, picture), first)
                self.assertEqual(command.call_count, 1)
                picture.write_bytes(b'truncated')
                self.assertEqual(render_picture(rt, master, picture)['sha256'], first['sha256'])
                self.assertEqual(command.call_count, 2)
                master.write_bytes(b'new snapshot')
                render_picture(rt, master, picture)
                self.assertEqual(command.call_count, 3)

    def test_busy_shared_ctc_slot_is_not_removed_on_timeout(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            slot = root / 'ctc-0.lock'
            rt = Runtime(root / 'run', {}, resource_root=root)
            rt.attempt = {'executor_queue_seconds': 0}
            with wait_for_lock(slot), patch('fine_runtime.RESOURCE_WAIT_SECONDS', 0):
                with self.assertRaisesRegex(TimeoutError, 'ctc resource slot'), rt.resource('ctc'):
                    self.fail('The busy slot must stay locked')
                self.assertTrue(slot.exists())
                self.assertIsNone(rt.attempt['resource_slot'])
            with rt.resource('ctc'):
                self.assertEqual(rt.attempt['resource_slot'], str(slot))

    def test_volume_report_repairs_only_statistics(self):
        from fine_runtime import load

        with TemporaryDirectory() as directory:
            rt = Runtime(Path(directory), {})
            snapshot = {'main_frames': 12, 'settings': {'timelineFrameRate': '25'},
                        'tracks': {'audio': []}, 'fingerprint': 'fixture'}
            report, tracks = audio_report(rt, snapshot)
            original = load(report)
            wav_paths = [Path(ref['path']) for ref in tracks.values()]

            def wav_state():
                return [(obs.sha(path), path.stat().st_mtime_ns) for path in wav_paths]

            saved = wav_state()
            missing_window_peak = {**original, 'windows': [
                {k: v for k, v in row.items() if k != 'peak_dbfs'} for row in original['windows']]}
            stale_tracks = {**original, 'tracks': {**tracks, 'A1': {**tracks['A1'], 'sha256': 'old'}}}
            for bad in (None, missing_window_peak, stale_tracks, {**original, 'version': -1}):
                if bad is None:
                    report.write_bytes(b'{')
                else:
                    obs.atomic(report, bad)
                self.assertEqual(audio_report(Runtime(rt.run, {}), snapshot), (report, tracks))
                self.assertEqual(load(report), original)
                self.assertEqual(wav_state(), saved)
                with patch('fine_media.frame_stats', side_effect=AssertionError('Valid report should be reused')):
                    self.assertEqual(audio_report(Runtime(rt.run, {}), snapshot), (report, tracks))

    def test_volume_requires_bound_audition_and_adjusted_readback(self):
        from fine_headless import volume_stage
        from fine_timeline import PROVENANCE

        with TemporaryDirectory() as directory:
            rt = Runtime(Path(directory), {'handoff_id': 'current'})
            clip = {'track':1, 'start':0, 'end':50}
            snapshot = {'provenance':PROVENANCE, 'start':0, 'end':50, 'main_frames':50,
                        'settings':{'timelineFrameRate':'50'},
                        'tracks':{'audio':[clip], 'video':[dict(clip)], 'subtitle':[]}}
            snapshot['fingerprint'] = fingerprint(snapshot)
            review = rt.run/'volume-review.json'
            obs.atomic(review, {'handoff_id':'old', 'candidate_fingerprint':snapshot['fingerprint'],
                               'gains_db':{'0':99}})
            refs = []
            for name in ('initial', 'adjusted', 'pcm', 'audio', 'vad', 'measurement'):
                path = rt.run/(name+'.json')
                obs.atomic(path, {'type':name})
                refs.append(rt.ref(path))
            initial, adjusted, pcm, audio, vad, measurement = refs

            def measurement_result(ref, peak):
                return ref, {'metrics': {'sample_peak_dbfs': peak, 'true_peak_dbtp': peak},
                             'speech_distribution': {'uneven_review_trigger':True,'p20_lufs':-25,'p80_lufs':-17},
                             'sample_peak_pass':peak<=-3,'adjusted_true_peak_pass':True,
                             'speech_segments':[], 'speech_400ms_windows':[], 'local_candidates':[], 'cut_joints':[], 'vad_report':vad,
                             'measurement_metadata':measurement}

            data = {'handoff_id':'current','candidate_fingerprint':snapshot['fingerprint'],
                    'measurement_sha256':initial['sha256'],'gains_db':{'0':-2.05},
                    'verification_method':'human_audition',
                    'observed':{'uneven_regions_auditioned':True},
                    'level_decision':'locally_adjusted_and_remeasured','evidence':'Fixture audition'}
            def measure(rt, candidate, pcm, *, adjusted=False, comparison_basis=None):
                return measurement_result(refs[int(adjusted)], -3.05 if adjusted else -1)
            with patch('fine_headless.render_pcm', return_value=pcm), patch(
                    'fine_headless.measure_a1_level',side_effect=measure), patch('fine_headless.audio_report',
                    return_value=(Path(audio['path']), {'A1':pcm,'A2':pcm})) as report, patch(
                    'fine_headless.frame_stats', return_value=(__import__('numpy').zeros(50),)*3):
                with rt.invocation():
                    rt.attempt={}
                    with self.assertRaises(Pending):
                        volume_stage(rt,snapshot,review)
                    with patch('fine_headless.measure_a1_level',return_value=measurement_result(initial,-5)):
                        scanned = volume_stage(rt,snapshot,review)
                        receipt = obs.load(scanned['volume_decision']['path'])
                        self.assertEqual(receipt['volume_review_status'], 'ignored-stale')
                        self.assertTrue(receipt['a1_audition_due'])
                        obs.atomic(review, {**data, 'gains_db': {}, 'level_decision':'natural_dynamics_accepted'})
                        unchanged = volume_stage(rt,snapshot,review)
                        receipt = obs.load(unchanged['volume_decision']['path'])
                        self.assertEqual(receipt['audition_review'], rt.ref(review))
                        self.assertEqual(receipt['gain_source'], 'unchanged')
                    candidate = {'id': 'quiet-relative-to-adjacent-speech:0-50', 'frames': [0, 50],
                                 'reason':'quiet-relative-to-adjacent-speech'}
                    _, local_only = measurement_result(initial, -5)
                    local_only['speech_distribution']['uneven_review_trigger'] = False
                    local_only['local_candidates'] = [candidate]
                    with patch('fine_headless.measure_a1_level', return_value=(initial, local_only)):
                        obs.atomic(review, {**data, 'gains_db': {}, 'level_decision': 'natural_dynamics_accepted'})
                        with self.assertRaises(Pending) as requested:
                            volume_stage(rt, snapshot, review)
                        self.assertEqual(requested.exception.items[0]['local_candidates'], [candidate])
                        obs.atomic(review, {**data, 'gains_db': {}, 'level_decision': 'natural_dynamics_accepted',
                                            'local_decisions': [{**candidate, 'result': 'keep', 'evidence': 'Fixture audition'}]})
                        result = volume_stage(rt, snapshot, review)
                        self.assertEqual(obs.load(result['volume_decision']['path'])['audition_review'], rt.ref(review))
                    report.reset_mock()
                    obs.atomic(review,data)
                    with self.assertRaises(Pending):
                        volume_stage(rt,snapshot,review)
                    report.assert_not_called()
                    data['adjusted_measurement_sha256']=adjusted['sha256']
                    data['observed'].update(adjusted_distribution_remeasured=True,sync_verified=True,cut_joints_auditioned=True)
                    obs.atomic(review,data)
                    result=volume_stage(rt,snapshot,review)
                    trend = {'id': 'across-speech-trend:0-50', 'frames': [0, 50], 'reason': 'across-speech-trend'}
                    _, before = measurement_result(initial, -5)
                    _, after = measurement_result(adjusted, -5)
                    before['local_candidates'] = [trend]
                    before['speech_400ms_windows'] = [
                        {'frames': [0, 10], 'lufs': -20}, {'frames': [20, 30], 'lufs': -22},
                        {'frames': [40, 50], 'lufs': -24},
                    ]
                    data['local_decisions'] = [{'id': trend['id'], 'result': 'adjust', 'evidence': 'Fixture'}]
                    data['adjusted_local_decisions'] = [{'id': trend['id'], 'result': 'keep', 'evidence': 'Fixture'}]
                    obs.atomic(review, data)
                    after['comparison_400ms_windows'] = [
                        {**w, 'lufs': w['lufs'] + gain}
                        for w, gain in zip(before['speech_400ms_windows'], (4, 3, 1))
                    ]
                    with patch('fine_headless.measure_a1_level', side_effect=[(initial, before), (adjusted, after)]):
                        with self.assertRaises(Pending) as pending:
                            volume_stage(rt, snapshot, review)
                    self.assertEqual(pending.exception.items[0]['worsened_trends'], [trend['id']])
            decisions=obs.load(result['volume_decision']['path'])
            self.assertEqual(decisions['gain_source'],'bound-review')
            self.assertEqual(decisions['gains'][0]['after_db'],-2.05)

    def test_post_edit_gain_includes_very_quiet_short_speech_and_excludes_ambience(self):
        import numpy as np
        from fine_local_volume import plan_a1_gains

        speech = [
            {'frames':[5,45], 'median_400ms_lufs':-22},
            {'frames':[55,67], 'median_400ms_lufs':None},
            {'frames':[80,120], 'median_400ms_lufs':-36},
            {'frames':[155,195], 'median_400ms_lufs':-21},
        ]
        peaks = np.full(200, .12)
        peaks[55:67] = .02
        peaks[80:120] = .025
        peaks[124:150] = .9
        clips = [{'start':0,'end':124,'gain_db':2}, {'start':124,'end':150,'fade_in_frames':8},
                 {'start':150,'end':200}]
        levels = {'speech_segments':speech,'speech_400ms_windows':[],
                  'metrics':{'sample_peak_dbfs':-.92,'true_peak_dbtp':-.8}}
        regions, reviewed = plan_a1_gains(levels,clips,peaks,peaks**2/2,50,protected=[[124,150]])
        self.assertEqual(len(reviewed),len(speech))
        self.assertEqual(reviewed[1]['measurement'],'short-window-energy')
        self.assertEqual([row['result'] for row in reviewed],['within-context','adjust','adjust','within-context'])
        self.assertTrue(any(r['frames']==[124,150] and r['gain_db']<0 for r in regions))
        self.assertTrue(all(r['gain_db']>r['delta_db'] for r in regions if r['kind']=='speech'))

    def test_local_level_finds_quiet_speech_despite_a_loud_peak(self):
        from fine_local_volume import local_level_candidates
        from fine_sound_level import distribution

        speech = [{'frames': [0, 60], 'median_400ms_lufs': -21, 'sample_peak_dbfs': -5},
                  {'frames': [61, 120], 'median_400ms_lufs': -25, 'sample_peak_dbfs': -3.34}]
        windows = [{'frames': [a, a+20], 'lufs': -21} for a in range(0, 35, 5)]
        windows += [{'frames': [a, a+20], 'lufs': -21 if a < 77 else -29}
                    for a in range(62, 99, 5)]
        levels = {'speech_segments': speech, 'speech_400ms_windows': windows, 'cut_joints': [],
                  'standard': {'speech_peak_reference_dbfs': [-12, -6]}}
        self.assertFalse(distribution(speech)['uneven_review_trigger'])
        self.assertEqual([r['reason'] for r in local_level_candidates(levels)], ['within-speech-change'])
        speech[1]['median_400ms_lufs'] = -25.1
        candidates = local_level_candidates(levels)
        self.assertEqual([r['reason'] for r in candidates],
                         ['quiet-relative-to-adjacent-speech', 'within-speech-change'])
        self.assertTrue(all(r['frames'] == [61, 120] for r in candidates))

    def test_cross_utterance_trend_and_same_window_recheck(self):
        from fine_local_volume import compare_local_levels, speech_trends

        before = [{'frames': [50*i + offset, 50*i + offset + 20], 'lufs': level}
                  for i, level in enumerate([-22]*3 + [-23.3]*3 + [-25.4]*4)
                  for offset in (0, 5, 10)]
        # The complete ten-second range has an audible slope shorter phrases would miss.
        self.assertEqual(list(speech_trends(before, 50)), [])
        before.append({'frames': [480, 500], 'lufs': -25.4})
        trends = list(speech_trends(before, 50))
        self.assertEqual(trends, [([0, 500], [-22, -23.3, -25.4])])
        candidate = {'id': 'across-speech-trend:0-500', 'frames': [0, 500], 'reason': 'across-speech-trend'}
        revised = [{**w, 'lufs': w['lufs'] + (4 if w['frames'][0] < 300 else 2)} for w in before]
        comparisons = compare_local_levels({'speech_400ms_windows': before},
                                           {'comparison_400ms_windows': revised, 'speech_400ms_windows': []},
                                           [candidate])
        self.assertTrue(comparisons[0]['trend_worsened'])
        self.assertEqual(comparisons[0]['before_lufs'], [-22, -23.3, -25.4])
        self.assertEqual(comparisons[0]['after_lufs'], [-18, -19.3, -23.4])

    def test_pending_history_keeps_each_invocations_original_items(self):
        with TemporaryDirectory() as directory:
            run = Path(directory)
            for issue in ('first', 'second'):
                rt = Runtime(run, {})
                evidence = run / f'{issue}.json'
                item = {'id': issue, 'language': 'tr', 'path': str(evidence)}

                def request():
                    raise Pending(evidence, issue, [item], 'needs-evidence')

                with rt.invocation():
                    rt.stage('5.2_source_reference', [issue], request)
            rt = Runtime(run, {})
            with rt.invocation():
                rt.stage('5.2_source_reference', ['resolved'], lambda: {'files': []})
                rt.state['status'] = 'assembled'
            state = obs.load(rt.state_path)
            self.assertEqual(state['status'], 'assembled')
            self.assertNotIn('pending', state)
            for issue, invocation in zip(('first', 'second'), state['invocations']):
                pending = invocation['pending']
                report = Path(pending['frame_locations'][0]['report'])
                self.assertEqual(report.parent.name, invocation['trace_id'])
                self.assertEqual(obs.load(report)['items'],
                                 [{'id': issue, 'language': 'tr', 'path': str(run / f'{issue}.json')}])
                immutable = obs.load(pending['observability']['items_path'])
                self.assertEqual(immutable['items'][0]['id'], issue)
            current = rt.run / 'request-items' / '5.2_source_reference.json'
            self.assertEqual(obs.load(current)['items'][0]['id'], 'second')

    def test_resume_diagnostics_describe_only_the_current_invocation(self):
        with TemporaryDirectory() as directory:
            run = Path(directory)

            def retry(name, action):
                rt = Runtime(run, {})
                with rt.invocation(dispatch_id=name):
                    running = obs.load(rt.state_path)
                    self.assertNotIn('error', running)
                    self.assertNotIn('pending', running)
                    rt.stage('example', [name], action)
                    rt.state['status'] = 'checked'

            def fail():
                raise ValueError('fixture failure')

            def wait():
                raise Pending(run / 'evidence.json', 'fixture evidence', kind='needs-evidence')

            for dispatch_id, action, expected in [
                ('first-failure', fail, 'failed'), ('first-wait', wait, 'needs-evidence'),
                ('second-failure', fail, 'failed'), ('second-wait', wait, 'needs-evidence'),
                ('resumed', lambda: {'files': []}, 'checked'),
            ]:
                with self.subTest(dispatch_id=dispatch_id):
                    if expected == 'failed':
                        with self.assertRaisesRegex(ValueError, 'fixture failure'):
                            retry(dispatch_id, action)
                    else:
                        retry(dispatch_id, action)
                    state = obs.load(run / 'state.json')
                    invocation = state['invocations'][-1]
                    self.assertEqual(state['status'], expected)
                    self.assertEqual(invocation['status'], expected)
                    self.assertEqual(invocation['dispatch_id'], dispatch_id)
                    self.assertEqual('error' in state, expected == 'failed')
                    self.assertEqual('pending' in state, expected == 'needs-evidence')
                    self.assertEqual(invocation.get('error'), state.get('error'))
                    self.assertEqual(invocation.get('pending'), state.get('pending'))
            self.assertEqual(state['invocations'][0]['error'], 'fixture failure')
            self.assertEqual(state['invocations'][1]['pending']['reason'], 'fixture evidence')

    def test_restart_after_process_death_during_stage_commit(self):
        worker = """
from pathlib import Path
import os, sys
from fine_runtime import Runtime, obs, wait_for_lock

run, stop = Path(sys.argv[1]), sys.argv[2]
run.mkdir(parents=True, exist_ok=True)
with wait_for_lock(run / '.fine-headless.lock'):
    rt = Runtime(run, {'handoff_id': 'fixture'})
    def stage():
        with (run / 'executions.txt').open('a', encoding='utf-8') as handle:
            handle.write('executed\\n')
        output = run / 'timeline.json'
        if stop == 'during-write':
            output.with_suffix('.partial').write_text('{', encoding='utf-8')
            os._exit(42)
        obs.atomic(output, {'clips': [[0, 10], [10, 20]]})
        if stop == 'before-commit':
            os._exit(42)
        return {'files': [rt.ref(output)]}
    with rt.invocation():
        rt.stage('timeline', ['same inputs'], stage)
        if stop == 'after-commit':
            os._exit(42)
        rt.state['status'] = 'checked'
"""
        with TemporaryDirectory() as directory:
            for stop in ('during-write', 'before-commit', 'after-commit'):
                with self.subTest(stop=stop):
                    run = Path(directory)/stop
                    command = [sys.executable, '-B', '-c', worker, str(run)]
                    cwd = Path(__file__).resolve().parent
                    failed = subprocess.run([*command, stop], cwd=cwd, timeout=20)
                    self.assertEqual(failed.returncode, 42)
                    subprocess.run([*command, 'resume'], cwd=cwd, check=True, timeout=20)
                    state = obs.load(run/'state.json')
                    first, last = state['stages']['timeline']['attempts']
                    self.assertEqual(state['invocations'][0]['status'], 'interrupted')
                    self.assertNotIn('end_epoch', state['invocations'][0])
                    committed = stop == 'after-commit'
                    self.assertEqual(first['status'], 'passed' if committed else 'interrupted')
                    self.assertEqual(last['status'], 'cache-hit' if committed else 'passed')
                    self.assertEqual((run/'executions.txt').read_text().splitlines(),
                                     ['executed'] * (1 if committed else 2))
                    self.assertEqual(obs.load(run/'timeline.json'), {'clips': [[0, 10], [10, 20]]})

    def test_damaged_generated_snapshot_is_rebuilt_under_same_fingerprint(self):
        with TemporaryDirectory() as directory:
            def replay():
                rt = Runtime(Path(directory), {})
                with rt.invocation():
                    result = rt.stage('scene', ['fixture'], lambda: {
                        'files': [rt.snapshot('scene', {'tracks': {'audio': [], 'video': []}})]})
                    rt.state['status'] = 'checked'
                return result['files'][0], rt.state['stages']['scene']['attempts'][-1]['status']

            first, _ = replay()
            Path(first['path']).write_text('{', encoding='utf-8')
            repaired, status = replay()
            self.assertEqual(status, 'passed')
            self.assertEqual(repaired['sha256'], first['sha256'])
            self.assertEqual(replay()[1], 'cache-hit')

    def test_snapshot_provenance_preserves_legacy_reference_and_recovers_only_verified_bytes(self):
        with TemporaryDirectory() as directory:
            runtime = Runtime(Path(directory), {})
            original = {'tracks': {}, 'provenance': {'source': 'first'}}
            original['fingerprint'] = fingerprint(original)
            legacy = runtime.run/'timeline'/f"scene-{original['fingerprint']}.json"
            obs.atomic(legacy, original)
            first = runtime.ref(legacy)
            runtime.state['stages']['scene'] = {'result': {'files': [first]}}
            changed = {**original, 'provenance': {'source': 'second'}}
            second = runtime.snapshot('scene', changed)
            self.assertNotEqual(first['path'], second['path'])
            self.assertEqual(obs.load(bound_file(first)), original)
            self.assertEqual(obs.load(bound_file(second)), changed)

            legacy.write_bytes(b'{')
            self.assertEqual(runtime.snapshot('scene', changed), second)
            self.assertEqual(legacy.read_bytes(), b'{')
            repaired = runtime.snapshot('scene', original)
            self.assertEqual(repaired['path'], first['path'])
            self.assertEqual(repaired['sha256'], first['sha256'])
            self.assertEqual(obs.load(bound_file(first)), original)
            self.assertEqual(obs.load(bound_file(second)), changed)

            legacy.unlink()
            self.assertEqual(runtime.snapshot('scene', original)['sha256'], first['sha256'])
            self.assertEqual(obs.load(bound_file(first)), original)

            runtime.state['stages'].clear()
            legacy.write_bytes(b'{')
            unbound = runtime.snapshot('scene', original)
            self.assertNotEqual(unbound['path'], first['path'])
            self.assertEqual(legacy.read_bytes(), b'{')

    def test_lock_open_permission_error_is_not_retried(self):
        path = Path('denied.lock')
        failure = PermissionError(errno.EACCES, 'Access denied', str(path))
        with patch.object(Path, 'open', side_effect=failure) as opened, patch('time.sleep') as sleep:
            with self.assertRaises(PermissionError) as caught:
                with wait_for_lock(path):
                    self.fail('permission denied')
        self.assertEqual(caught.exception.filename, str(path))
        opened.assert_called_once()
        sleep.assert_not_called()

    def test_contended_lock_waits_beyond_windows_native_retry_limit(self):
        worker = """
from pathlib import Path
import sys, time
from fine_runtime import wait_for_lock
path = Path(sys.argv[1])
with wait_for_lock(path):
    path.with_suffix('.ready').touch()
    time.sleep(11)
"""
        with TemporaryDirectory() as directory:
            path = Path(directory)/'lease.lock'
            cmd = [sys.executable, '-B', '-c', worker, str(path)]
            with subprocess.Popen(cmd, cwd=Path(__file__).resolve().parent) as holder:
                try:
                    deadline = time.monotonic() + 8
                    while not path.with_suffix('.ready').is_file():
                        self.assertIsNone(holder.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.02)
                    started = time.monotonic()
                    with wait_for_lock(path):
                        self.assertGreater(time.monotonic()-started, 10)
                    self.assertEqual(holder.wait(timeout=3), 0)
                finally:
                    if holder.poll() is None:
                        holder.kill()

    def test_silence_reuses_volume_peak_and_computes_sliding_rms(self):
        with TemporaryDirectory() as directory:
            runtime = Runtime(Path(directory), {})
            snapshot = {'fingerprint': 'timeline', 'settings': {'timelineFrameRate': '50'},
                        'main_frames': 30}
            a1 = {'path': 'a.wav', 'sha256': 'first'}
            a2 = {'path': 'b.wav', 'sha256': 'second'}
            peak = np.full(30, 0.25)
            per_frame_energy = np.full(30, 0.0625)
            sliding = np.full(30, 0.125)
            with patch('fine_media.render_pcm', side_effect=[a1, a2]), patch(
                    'fine_media.frame_stats', return_value=(peak, per_frame_energy)) as stats, patch(
                    'fine_media.sliding_rms', return_value=sliding) as rms:
                _, tracks = audio_report(runtime, snapshot)
                measured = silence_measurements(snapshot, tracks, runtime.run / AUDIO_MEASUREMENT_CACHE)
            self.assertEqual([c.args[0] for c in stats.call_args_list], ['a.wav', 'b.wav'])
            self.assertEqual([c.args[0] for c in rms.call_args_list], ['a.wav', 'b.wav'])
            np.testing.assert_array_equal(measured[0][0], peak)
            np.testing.assert_array_equal(measured[0][1], sliding)

    def test_silence_measurements_reuse_track_content_and_recover_from_corrupt_cache(self):
        with TemporaryDirectory() as directory:
            cache = Path(directory)
            snapshot = {'settings': {'timelineFrameRate': '50'}, 'main_frames': 30}
            tracks = {'A1': {'path': 'a.wav', 'sha256': 'first'},
                      'A2': {'path': 'b.wav', 'sha256': 'first'}}
            values = np.zeros(30)
            windows = np.full(30, np.inf)
            windows[0] = 0
            with patch('fine_media.frame_stats', return_value=(values, values)) as peaks, patch(
                    'fine_media.sliding_rms', return_value=windows) as rms:
                silence_measurements(snapshot, tracks, cache)
                (entry,) = cache.glob('*.npz')
                silence_measurements(snapshot, tracks, cache)
                self.assertEqual(peaks.call_count, 1)
                self.assertEqual(rms.call_count, 1)
                tracks['A2']['sha256'] = 'second'
                silence_measurements(snapshot, tracks, cache)
                self.assertEqual(peaks.call_args.args[0], 'b.wav')
                self.assertEqual(peaks.call_count, 2)
                entry.write_bytes(b'invalid cache')
                silence_measurements(snapshot, tracks, cache)
                self.assertEqual(peaks.call_args.args[0], 'a.wav')
                self.assertEqual(peaks.call_count, 3)

    def test_invalid_measurements_recover_the_same_silence_markers(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            pcm = root / 'silent.wav'
            with wave.open(str(pcm), 'wb') as output:
                output.setparams((2, 4, 48000, 0, 'NONE', 'not compressed'))
                output.writeframes(bytes(48000 * 8))
            rt = Runtime(root / 'run', {})
            ref = rt.ref(pcm)
            tracks = {'A1': ref, 'A2': ref}
            snapshot = {'main_frames': 50, 'settings': {'timelineFrameRate': '50'}, 'tracks': {'subtitle': []}}
            cold = classify_silence(snapshot, tracks, [])
            self.assertEqual((cold['0']['color'], cold['0']['duration']), ('Blue', 50))
            cache = root / 'cache'
            path = measurement_path(cache, ref, 50, 50)
            peak, rms = silence_measurements(snapshot, tracks, cache)[0]
            for field, frame, value in [('peak', 0, np.nan), ('peak', 0, -1), ('rms', 20, np.inf),
                                         ('rms', 20, np.nan), ('rms', 21, 0)]:
                arrays = {'peak': peak.copy(), 'rms': rms.copy()}
                arrays[field][frame] = value
                write_measurements(path, **arrays)
                restored = silence_measurements(snapshot, tracks, cache)
                self.assertEqual(classify_silence(snapshot, tracks, [], measurements=restored), cold)
                with patch('fine_media.frame_stats') as measure_peak, patch('fine_media.sliding_rms') as measure_rms:
                    silence_measurements(snapshot, tracks, cache)
                measure_peak.assert_not_called()
                measure_rms.assert_not_called()
            write_measurements(path, peak=peak)
            with patch('fine_media.frame_stats') as measure_peak:
                updated = silence_measurements(snapshot, tracks, cache)
            measure_peak.assert_not_called()
            np.testing.assert_array_equal(updated[0][1], rms)

    def test_a1_vad_rebuilds_malformed_speech_cache(self):
        from fine_speech_silence import speech_scan

        with TemporaryDirectory() as directory:
            root = Path(directory)
            rt = Runtime(root / 'run', {})
            pcm = root / 'audio.bin'
            pcm.write_bytes(b'fixture')
            a1 = rt.ref(pcm)
            snapshot = {'main_frames': 50, 'fingerprint': 'fixture', 'settings': {'timelineFrameRate': '50'}}
            expected = [{'start': 0, 'end': 8000}]
            with patch('fine_speech_silence.subprocess.check_output', return_value=bytes(16000 * 2)), patch(
                    'faster_whisper.vad.get_speech_timestamps', return_value=expected) as vad:
                path, speech = speech_scan(rt, snapshot, a1)
                self.assertEqual(speech, expected)
                valid = obs.load(path)
                for bad_speech in (None, [{'start': -1, 'end': 100}], [{'start': 5, 'end': 20000}],
                                   [{'start': 0, 'end': 9000}, {'start': 8000, 'end': 10000}]):
                    obs.atomic(path, {**valid, 'speech': bad_speech, 'digest': obs.digest(bad_speech)})
                    previous = vad.call_count
                    self.assertEqual(speech_scan(rt, snapshot, a1), (path, expected))
                    self.assertEqual(vad.call_count, previous + 1)
                path.write_bytes(b'{')
                self.assertEqual(speech_scan(rt, snapshot, a1), (path, expected))
                vad.reset_mock()
                self.assertEqual(speech_scan(rt, snapshot, a1), (path, expected))
                vad.assert_not_called()

    def test_probe_cache_is_bound_to_content_and_tool(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            source, copy = base/'a.mp4', base/'b.mp4'
            source.write_bytes(b'source')
            copy.write_bytes(b'source')
            tool = ('ffprobe', 'version-a')
            cache = base/'shared'
            runtime = Runtime(base/'first', {})
            runtime.attempt = {}
            metadata = {'streams': [{'index': 0, 'codec_type': 'video',
                                     'avg_frame_rate': '25/1', 'r_frame_rate': '25/1'},
                                    {'index': 1, 'codec_type': 'audio'}]}
            counts = {'streams': [{'index': 0, 'nb_read_frames': '42'}]}
            output = [json.dumps(x).encode() for x in (metadata, counts)]
            with patch.object(runtime, 'command', side_effect=output) as command:
                result = probe_inputs(runtime, [('return-01', runtime.ref(source)),
                                      ('audience-01', runtime.ref(copy))], tool, cache, 2)
            self.assertEqual(command.call_count, 2)
            self.assertEqual(result['return-01'], result['audience-01'])
            self.assertEqual(result['return-01']['streams'][0]['nb_read_frames'], '42')
            next_run = Runtime(base/'next', {})
            with patch.object(next_run, 'command', side_effect=AssertionError('unexpected probe')):
                self.assertTrue(exact_probe(next_run, next_run.ref(copy), tool, cache)[1]['cache_hit'])
            with patch.object(next_run, 'command', side_effect=output):
                self.assertFalse(exact_probe(next_run, next_run.ref(copy), ('ffprobe', 'version-b'), cache)[1]['cache_hit'])
            copy.write_bytes(b'different source')
            with patch.object(next_run, 'command', side_effect=output):
                self.assertFalse(exact_probe(next_run, next_run.ref(copy), tool, cache)[1]['cache_hit'])

    def test_preflight_benchmark_checks_actual_cache_work_and_matching_grid(self):
        from fine_benchmark import compare

        first = {'case':'fixture', 'state_status':'checked', 'code_signature':'signature',
                 'conditions':{'cache_policy':'cold', 'machine_label':'test'},
                 'preflight':{'status':'passed', 'workers':2, 'grid':{'return-01':{'frames':42}},
                              'seconds':10, 'media_checked':1, 'cache_hits':0, 'decode_calls':1}}
        second = {**first, 'conditions':{**first['conditions'], 'cache_policy':'warm'},
                  'preflight':{**first['preflight'], 'seconds':1, 'cache_hits':1, 'decode_calls':0}}
        result = compare(first, second)
        self.assertTrue(result['performance_comparison_valid'])
        self.assertEqual(result['preflight_seconds_new_minus_old'], -9)
        for change in ({'decode_calls':1}, {'workers':1}, {'grid':{'return-01':{'frames':43}}},
                       {'status':'cache-hit'}):
            changed = {**second, 'preflight':{**second['preflight'], **change}}
            self.assertFalse(compare(first, changed)['performance_comparison_valid'])

    def test_parallel_probe_rebuilds_incomplete_cache_once(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            source = base/'source.mov'
            source.write_bytes(b'fixture')
            runtime_a, runtime_b = Runtime(base/'first', {}), Runtime(base/'second', {})
            ref = runtime_a.ref(source)
            cache = base/'shared'
            cache.mkdir()
            tool = ('ffprobe', 'fixture')
            metadata = {'streams': [{'index': 0, 'codec_type': 'video',
                                     'avg_frame_rate': '25/1', 'r_frame_rate': '25/1'},
                                    {'index': 1, 'codec_type': 'audio'}]}
            counts = {'streams': [{'index': 0, 'nb_read_frames': '42'}]}
            output = [json.dumps(row).encode() for row in (metadata, counts)]
            with patch.object(runtime_a, 'command', side_effect=output):
                exact_probe(runtime_a, ref, tool, cache)
            (entry,) = cache.glob('*.json')
            for damage in ('missing-count', 'missing-rate', 'zero-rate', 'missing-nominal', 'missing-audio', 'edited-count'):
                with self.subTest(damage=damage):
                    stored = obs.load(entry)
                    video = stored['streams'][0]
                    if damage == 'missing-count':
                        video.pop('nb_read_frames')
                    elif damage == 'missing-rate':
                        video.pop('avg_frame_rate')
                    elif damage == 'zero-rate':
                        video['avg_frame_rate'] = '0/0'
                    elif damage == 'missing-nominal':
                        video.pop('r_frame_rate')
                    elif damage == 'missing-audio':
                        stored['streams'].pop()
                    else:
                        video['nb_read_frames'] = '43'
                    if damage != 'edited-count':
                        # The payload also has to pass structural checks even when its digest matches.
                        stored['streams_digest'] = obs.digest(stored['streams'])
                    obs.atomic(entry, stored)
                    if damage == 'missing-audio':
                        self.assertTrue(exact_probe(runtime_a, ref, tool, cache, ('audience-01',))[1]['cache_hit'])
                    barrier = Barrier(2, timeout=5)

                    def probe(runtime):
                        barrier.wait()
                        return exact_probe(runtime, ref, tool, cache, ('return-01',))

                    with patch.object(Runtime, 'command', side_effect=output) as command:
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            first, second = pool.map(probe, [runtime_a, runtime_b])
                    self.assertEqual(command.call_count, 2)
                    self.assertEqual(first[0], second[0])
                    self.assertEqual(first[0]['streams'][0]['nb_read_frames'], '42')
                    self.assertEqual(sorted(row[1]['cache_hit'] for row in (first, second)), [False, True])
                    self.assertTrue(exact_probe(runtime_a, ref, tool, cache, ('return-01',))[1]['cache_hit'])

    def test_scene_receipt_accepts_path_alias_but_rejects_new_media(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            runtime = Runtime(base/'run', {})
            source = base/'source.mp4'
            source.write_bytes(b'original')
            original = runtime.ref(source)
            runtime.run = obs.io_path(runtime.run)
            handoff = {'handoff_id': 'test', 'segments': [{'ordinal': 1, 'video': original}]}
            folder = runtime.run/'scenes'/'01'
            folder.mkdir(parents=True)
            scan = folder/'scan.json'
            obs.atomic(scan, {'source': {'identity': original['identity']}})
            scan_ref = runtime.ref(scan)
            if os.name == 'nt':
                original = {**original, 'path': str(obs.io_path(source))}
                scan_ref = {**scan_ref, 'path': str(scan).removeprefix('\\\\?\\')}
            obs.atomic(folder/'scan-receipt.json', {'basis': {'handoff_id': 'test', 'video': original,
                       'identity': original['identity']}, 'scan': scan_ref})
            with patch('fine_edit.scan_video', side_effect=AssertionError('unexpected rescan')):
                self.assertEqual(len(scan_returns(runtime.run, handoff)), 1)
                source.write_bytes(b'now another file')
                handoff['segments'][0]['video'] = runtime.ref(source)
                with self.assertRaises(ValueError):
                    scan_returns(runtime.run, handoff)

    def test_overlapping_external_work_is_attributed_once(self):
        with TemporaryDirectory() as directory:
            run = Path(directory)
            obs.atomic(run/'state.json', {'received_at_epoch': 110, 'invocations': [
                {'start_epoch': 110, 'end_epoch': 120}, {'start_epoch': 150, 'end_epoch': 160}]})
            for kind, a, b in [('ctc', 100, 131), ('asr', 125, 140)]:
                with patch.object(obs.time, 'time', return_value=b):
                    obs.emit(run, 'external_command_end', operation=kind, start_epoch=a, seconds=b-a)
            generate(run)
            result = obs.load(run/'observability'/'performance.json')
            self.assertEqual(result['workflow_observed_wall_seconds'], 60)
            self.assertEqual(result['external_work_union_seconds'], 40)
            self.assertEqual(result['unattributed_wall_seconds'], 10)
            self.assertEqual(result['runner_gaps'][0]['attributed_seconds'], 20)
