"""Full cross-skill RC19 fine-edit handoff compatibility & tamper-rejection test matrix.

Tests every RC19 two-base-group mode (original group + black-padded group) produced by
long-video-headless against the real fine-edit consumer (`fine_edit.read_handoff`), plus
a comprehensive tamper-rejection suite covering corrupted video hashes, shifted insert
anchors, broken segment ranges, duplicate task_ids, and corrupted padding_plan hashes.
"""
from __future__ import annotations

from contextlib import ExitStack
from fractions import Fraction
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import delivery_plan as d
import heygen_return as h
from resolve_revision import digest
from scene_detection import identity
import shared_padding as sp
from subtitles import Cue, serialize
import test_shared_base_workflow as workflow


class RC18FineHandoffCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._fine_tmp = None
        cls._added_paths = []
        cls.fine = None
        root = Path(d.__file__).resolve().parents[2]
        candidates = [
            root / 'long-video-resolve-fine-edit/scripts/fine_edit.py',
            root / 'long-video-fine-edit-headless/vendor/long-video-resolve-fine-edit/scripts/fine_edit.py',
        ]
        path = next((p for p in candidates if p.is_file()), None)
        if path is None:
            for ref in ('origin/resolve', 'origin/rc18'):
                proc = subprocess.run(
                    ['git', '-C', str(root), 'archive', '--format=tar', ref, 'long-video-resolve-fine-edit/scripts'],
                    capture_output=True,
                )
                if proc.returncode == 0 and proc.stdout:
                    cls._fine_tmp = TemporaryDirectory()
                    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode='r:') as tf:
                        tf.extractall(cls._fine_tmp.name, filter='data')
                    extracted = Path(cls._fine_tmp.name) / 'long-video-resolve-fine-edit/scripts/fine_edit.py'
                    if extracted.is_file():
                        path = extracted
                        break
        if path is not None:
            before = list(sys.path)
            spec = importlib.util.spec_from_file_location('fine_rc19_compat_consumer', path)
            cls.fine = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.fine)
            cls._added_paths = [p for p in sys.path if p not in before]

    @classmethod
    def tearDownClass(cls):
        for p in getattr(cls, '_added_paths', []):
            while p in sys.path:
                sys.path.remove(p)
        if getattr(cls, '_fine_tmp', None) is not None:
            cls._fine_tmp.cleanup()
            cls._fine_tmp = None

    def _run_handoff_scenario(self, mode: str, *, with_aux: bool = False):
        """Build a full headless rough-cut -> merge -> RC19 two-base-group -> heygen_return handoff."""
        with TemporaryDirectory() as tmp_str, ExitStack() as stack:
            root = Path(tmp_str).resolve()
            course, run, inputs, padding_review, source_review, dump, binding = workflow.SharedBaseWorkflowTests().fixture(root, stack)
            manifest, rough, edit, snapshot, chinese, _ = d.context(course, run)
            manifest.update(project='compat-course')
            manifest['source']['frames'] = edit['frames']
            course.write_text(json.dumps(manifest))
            scene = dump('run/scenes.json', {'course_sha256': d.sha(course), 'shots': [{'start': 0, 'end': edit['frames']}]})
            edit['scenes_sha256'] = d.sha(scene)
            dump('run/edit.json', edit)

            snapshot.update(project_id='p-compat', timeline_id='t02-compat', start=0, end=500)
            snapshot['markers']['225'] = {'customData': 'long-video-resolve:anchor:insert-before'}
            snapshot['fingerprint'] = d.fingerprint(snapshot)
            binding.update(
                project=manifest['project'], content=manifest['content'],
                project_id='p-compat', timeline_id='t02-compat', fingerprint=snapshot['fingerprint'],
            )
            anchors = dump('run/anchors.sdk.json', snapshot)
            insert = {
                'event_id': 'insert-1', 'source_frames': [225, 250],
                'before': {'frame': 225, 'cue_id': '1', 'event_id': 'insert-before'},
                'after': {'frame': 250, 'cue_id': '2', 'event_id': 'insert-after'},
                'axis02_frames': [225, 250], 'axis03_frames': [0, 25], 'mode': 'replace',
            }
            rough.update(anchor_snapshot=str(anchors), insert_boundaries=[insert] if with_aux else [])

            mn_chars = {
                'none': 20,           # both languages fit original base
                'black_only': 140,    # mn needs black padding, it stays on original base
                'black_with_aux': 160,
            }[mode]

            for code, (team_path, review_path) in inputs.items():
                team = d.load(team_path)
                if code == 'mn':
                    target = Path(team['srt']['path'])
                    target.write_bytes(serialize([
                        Cue('1', 0, 9000, ('a' * mn_chars,)),
                        Cue('2', 10000, 19000, ('b' * 20,)),
                    ]))
                    team['srt'] = d.record(target)
                team['binding'] = binding
                team_path.write_text(json.dumps(team))
                rev = d.load(review_path)
                rev['team_manifest_sha256'] = d.sha(team_path)
                review_path.write_text(json.dumps(rev))

            pr = d.load(padding_review)
            pr['binding'] = binding
            for pt in pr['safe_points']:
                pt['binding'] = binding
            padding_review.write_text(json.dumps(pr))

            sr_doc = d.load(source_review)
            sr_doc['binding'] = binding
            source_review.write_text(json.dumps(sr_doc))

            stack.enter_context(patch('delivery_plan.subtitle_boundaries', return_value=([225, 250], [])))
            stack.enter_context(patch('heygen_return.context', return_value=(manifest, rough, edit, snapshot, chinese, binding)))

            plan_path = None
            padding = None
            source_merge = d.prepare_source_merge(course, run, source_review)
            split_review = dump('split.json', {'binding': binding, 'languages': ['蒙古语', '意大利语'], 'natural_breaks': []})

            if mode == 'none':
                final = {c: d.team_merge(course, run, *inputs[c]) for c in ('mn', 'it')}
                total_frames = 500
                shared_path = d.prepare_segments(course, run, split_review, list(final.values()), source_merge)
            else:
                measured = d.team_merge(course, run, *inputs['mn'])
                ready = d.team_merge(course, run, *inputs['it'])
                self.assertEqual(measured['status'], 'needs-shared-padding')
                planned = d.prepare_shared_padding(course, run, padding_review, [Path(measured['path']), ready])
                self.assertEqual(planned['status'], 'shared-padding-planned')
                self.assertEqual(planned['base_groups']['original']['language_codes'], ['it'])
                self.assertEqual(planned['base_groups']['padded']['language_codes'], ['mn'])
                plan_path = d.bound_file(planned['plan'])
                padding = sp.validate_plan(d.load(plan_path), binding)
                self.assertGreater(padding['entries'][0]['frames'], 0)
                total_frames = padding['frames']
                # RC19 two-base-groups: only deficient mn uses padding_plan_path; it stays on original base!
                final = {
                    'mn': d.team_merge(course, run, *inputs['mn'], padding_plan_path=plan_path),
                    'it': ready,
                }
                orig_shared = d.prepare_segments(course, run, split_review, [final['it']], source_merge)
                self.assertEqual(d.load(orig_shared)['base_group'], 'original')
                shared_path = d.prepare_segments(
                    course, run, split_review, [final['mn']], source_merge,
                    padding_plan_path=plan_path,
                )
                self.assertEqual(d.load(shared_path)['base_group'], 'padded')

            shared = d.load(shared_path)
            seg = shared['segments'][0]

            video = Path(seg['video'])
            video.parent.mkdir(parents=True, exist_ok=True)
            video.write_bytes(b'synthetic-bottom-plate-' + mode.encode())
            export = {
                'status': 'file-checks-passed', 'binding': binding, 'ordinal': 1, 'frames': seg['frames'],
                'plan_sha256': d.sha(shared_path), 'video': d.record(video), 'bytes': video.stat().st_size,
                'picture_without_subtitles': True,
                'media': {'mime_type': d.MOV_MIME, 'video': {'codec': 'hevc', 'profile': 'Main'}},
            }
            d.adopt(d.segment_receipt(run / 'verified-exports', '01', shared_path), export)

            if with_aux:
                ins_asset = root / 'assets/insert.mov'
                aud_asset = root / 'assets/audience.mov'
                ins_asset.parent.mkdir(parents=True, exist_ok=True)
                ins_asset.write_bytes(b'synthetic-insert-asset')
                aud_asset.write_bytes(b'synthetic-audience-asset')
                axis = {'status': 'structural-pass', 'project_id': 'p-compat', 'timeline_id': 't03-compat'}
                d.adopt(run / '03.receipt.json', axis)
                aud_row = {'event_id': 'aud-1', 'source_frames': [0, 25], 'axis03_frames': [25, 50], 'kind': 'audience'}
                d.adopt(run / 'aux-plan.json', {'binding': binding, 'axis03': axis, 'assets': [dict(insert, kind='insert'), aud_row]})
                d.adopt(run / 'aux-assets.json', {
                    'binding': binding, 'axis03': axis,
                    'inserts': [dict(insert, media=d.record(ins_asset))],
                    'audience': [dict(aud_row, media=d.record(aud_asset))],
                })
            else:
                d.adopt(run / '03.receipt.json', {'status': 'no-audience-or-inserts'})

            receipt = d.load(final['mn'])
            version = receipt['team_version']
            captions = d.load(d.segment_receipt(run / 'languages/蒙古语' / version, 'segments', shared_path))
            caption = captions['segments'][0]
            request = {
                'binding': binding, 'language': '蒙古语', 'team_version': version,
                'generation': 'human-clicked', 'account': 'account-test', 'platform_language': 'Mongolian',
                'shared_plan_sha256': d.sha(shared_path),
                'segments': [{
                    'ordinal': 1, 'task_id': f'compat-{mode}-1', 'proofread_project_id': 'proj-1',
                    'evidence': 'synthetic generation', 'base_sha256': export['video']['sha256'],
                    'final_srt_sha256': caption['srt']['sha256'],
                }],
            }
            req_path = dump('return-request.json', request)
            ret_video = root / 'xx视频素材' / d.delivery_name(manifest, ordinal=1, language='蒙古语', extension='.mp4')
            ret_video.parent.mkdir(parents=True, exist_ok=True)
            ret_video.write_bytes(b'synthetic-return-mp4-' + mode.encode())
            obs = identity(ret_video)
            basis = {
                'binding': binding, 'account': 'account-test', 'language': '蒙古语', 'team_version': version,
                'ordinal': 1, 'frames': seg['frames'], 'task_id': f'compat-{mode}-1',
                'proofread_project_id': 'proj-1', 'base_sha256': export['video']['sha256'],
                'final_srt_sha256': caption['srt']['sha256'],
            }
            parked = {
                'basis': basis, 'video': dict(d.record(ret_video), identity=obs), 'identity': obs,
                'video_frames': total_frames, 'video_rate': '25',
                'duration_seconds': str(Fraction(total_frames, 25)), 'platform_caption_available': True,
            }
            d.adopt(root / '临时/演讲/fine-edit/蒙古语/returns/01.json', parked)
            with patch('heygen_return.api_status', side_effect=AssertionError('no network')), \
                 patch('heygen_return.download', side_effect=AssertionError('use parked download')):
                result = h.receive(course, run, req_path, account='account-test')
            self.assertEqual(result['status'], 'handoff-ready')
            handoff_path = Path(result['handoff'])
            if self.fine is None:
                self.skipTest('fine_edit.py unavailable outside git monorepo')
            handoff, loaded_course = self.fine.read_handoff(handoff_path)
            self.assertEqual(loaded_course['project'], 'compat-course')
            if mode == 'none':
                self.assertIsNone(handoff.get('padding_plan'))
            else:
                self.assertEqual(handoff['padding_plan'], d.record(plan_path))
            if with_aux:
                self.assertEqual(handoff['axis03']['status'], 'structural-pass')
                self.assertEqual(len(handoff['inserts']), 1)
                self.assertEqual(len(handoff['audience']), 1)

            if mode == 'black_with_aux' and with_aux:
                raw_handoff = d.load(handoff_path)

                def _rewrite_signed(mutated):
                    body = {k: v for k, v in mutated.items() if k != 'handoff_id'}
                    body['handoff_id'] = digest(body)
                    handoff_path.write_text(json.dumps(body))

                bad1 = json.loads(json.dumps(raw_handoff))
                bad1['language'] = '法语'
                handoff_path.write_text(json.dumps(bad1))
                with self.assertRaisesRegex(ValueError, '完整性校验失败'):
                    self.fine.read_handoff(handoff_path)

                bad2 = json.loads(json.dumps(raw_handoff))
                bad2['inserts'][0]['before']['frame'] += 1
                _rewrite_signed(bad2)
                with self.assertRaisesRegex(ValueError, '中插原二号／派生帧位'):
                    self.fine.read_handoff(handoff_path)

                bad3 = json.loads(json.dumps(raw_handoff))
                bad3['segments'][0]['frames'] = [0, total_frames - 1]
                _rewrite_signed(bad3)
                with self.assertRaisesRegex(ValueError, '漏段、串段'):
                    self.fine.read_handoff(handoff_path)

                bad4 = json.loads(json.dumps(raw_handoff))
                bad4['segments'].append(dict(bad4['segments'][0], ordinal=2))
                _rewrite_signed(bad4)
                with self.assertRaisesRegex(ValueError, '漏段、串段或重复任务'):
                    self.fine.read_handoff(handoff_path)

                bad5 = json.loads(json.dumps(raw_handoff))
                bad5['padding_plan']['sha256'] = '0' * 64
                _rewrite_signed(bad5)
                with self.assertRaisesRegex(ValueError, '共同补黑计划引用与共用底板不一致'):
                    self.fine.read_handoff(handoff_path)

                handoff_path.write_text(json.dumps(raw_handoff))
                ret_video.write_bytes(b'TAMPERED-RETURN-VIDEO-BYTES')
                with self.assertRaises(ValueError):
                    d.bound_file(raw_handoff['segments'][0]['video'])

    def test_matrix_no_padding(self):
        self._run_handoff_scenario('none', with_aux=False)

    def test_matrix_black_group_only(self):
        self._run_handoff_scenario('black_only', with_aux=False)

    def test_matrix_two_base_groups_with_inserts_audience_and_tamper_rejection(self):
        self._run_handoff_scenario('black_with_aux', with_aux=True)


if __name__ == '__main__':
    unittest.main()
