"""Tests for headless_shared_base: zero-drift rational audio math, RC19 black-group split-cut mapping, and real FFmpeg Stage A/B export."""
from fractions import Fraction
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import opentimelineio as otio

from course_plan import sha
from course_workflow import write
import delivery_plan as dp
import headless_shared_base as hsb
from headless_timeline import make_snapshot, publish_timeline
import media_engine as me
from scene_detection import probe
import shared_padding as sp


class HeadlessSharedBaseTests(unittest.TestCase):
    def test_cumulative_boundary_audio_samples_zero_drift_at_2997fps_1000_spans(self):
        fps = Fraction(30000, 1001)
        sr = 48000
        total_frames = 1000
        naive_total = sum(round(Fraction(1 * sr, fps)) for _ in range(total_frames))
        exact_total = round(Fraction(total_frames * sr, fps))
        self.assertEqual(naive_total - exact_total, 400)

        cumulative_total = sum(
            hsb.cumulative_sample_boundary(i + 1, fps, sr) - hsb.cumulative_sample_boundary(i, fps, sr)
            for i in range(total_frames)
        )
        self.assertEqual(cumulative_total, exact_total)

        for test_fps in (Fraction(30000, 1001), Fraction(24000, 1001), Fraction(25, 1)):
            edges = [0, 1, 3, 17, 18, 99, 250, 1001, 2500]
            s = sum(
                hsb.cumulative_sample_boundary(b, test_fps, sr) - hsb.cumulative_sample_boundary(a, test_fps, sr)
                for a, b in zip(edges, edges[1:])
            )
            self.assertEqual(s, round(Fraction(edges[-1] * sr, test_fps)))

    def test_split_cut_mapping_and_rc19_black_group_ffmpeg_export_stage_a_and_b(self):
        with TemporaryDirectory() as tmp_str:
            root = Path(tmp_str).resolve()
            source = root / 'source.mov'
            subprocess.run(
                ['ffmpeg', '-nostdin', '-v', 'error',
                 '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=25',
                 '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
                 '-t', '7', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                 '-c:a', 'pcm_s16le', '-ac', '2', str(source)],
                check=True,
                timeout=60,
            )
            src_meta = probe(source)
            self.assertEqual(src_meta['frames'], 175)
            manifest = {
                'root': str(root),
                'project': 'headless-sb-fixture',
                'course': '测试课',
                'content': '演讲',
                'source': src_meta,
                'resolution': [320, 240],
                'timelines': {'01': '01', '02': '02', '03': '03'},
            }
            course_path = root / 'course.json'
            write(course_path, manifest)
            run = root / 'run'
            run.mkdir()
            caption = root / 'edited.srt'
            caption.write_text('1\n00:00:00,000 --> 00:00:04,000\n第一段\n\n2\n00:00:04,000 --> 00:00:05,000\n第二段\n', encoding='utf-8')

            scenes_path = run / 'scenes.json'
            write(scenes_path, {'course_sha256': sha(course_path), 'shots': [{'start': 0, 'end': 175}]})
            edit_path = run / 'edit.json'
            write(edit_path, {'frames': 125, 'scenes_sha256': sha(scenes_path)})

            otio_02 = run / '02.otio'
            snap_02 = make_snapshot(
                manifest, otio_02,
                [[0, 50, 0, 1], [60, 110, 50, 1], [130, 155, 100, 1]],
                caption, stage='02',
            )
            actual_02 = publish_timeline(otio_02, run / 'anchored.sdk.json', snap_02, caption)
            otio_02_sha_before = sha(otio_02)

            binding = {
                'project': manifest['project'],
                'content': manifest['content'],
                'project_id': actual_02['project_id'],
                'timeline_id': actual_02['timeline_id'],
                'fingerprint': actual_02['fingerprint'],
            }
            safe_points = [{
                'id': 'end-1', 'frame': 100, 'kind': 'lecture_sentence_end',
                'role': 'lecturer', 'confirmed': True, 'binding': binding,
                'source_cue_ids': ['1'], 'evidence_ref': 'synthetic end of cue 1',
            }]
            padding = sp.build_plan(
                binding, '25', 125,
                [{'binding': binding, 'language_code': 'id', 'interval_frames': [0, 100],
                  'safe_point_id': 'end-1', 'groups': [{'source_cue_ids': ['1'], 'target_lines': ['a' * 82]}]}],
                safe_points=safe_points,
                cue_ranges={'1': [0, 100], '2': [100, 125]},
            )
            self.assertEqual(padding['schema'], 1)
            self.assertEqual(len(padding['entries']), 1)
            self.assertGreater(padding['entries'][0]['frames'], 0)

            padding_path = run / 'padding-plan.json'
            write(padding_path, padding)

            # Verify legacy schema=2 is rejected explicitly
            with self.assertRaisesRegex(ValueError, '旧版减速/补画'):
                hsb.validate_headless_padding({**padding, 'schema': 2}, manifest, actual_02, binding)

            # Verify slice_segment_ops splits source ops cleanly across physical 02 cut [0,50)+[60,110) + black + [130,155)
            ops = hsb.slice_segment_ops(padding, actual_02, 0, padding['frames'], 48000)
            kinds = [op['kind'] for op in ops]
            self.assertEqual(kinds, ['source', 'black', 'source'])
            self.assertEqual(ops[0]['audio_mode'], 'source')
            self.assertEqual(ops[0]['physical_spans'], [[0, 50], [60, 110]])
            self.assertEqual(ops[1]['audio_mode'], 'silence')
            self.assertEqual(ops[2]['physical_spans'], [[130, 155]])

            # Derived read-only OTIO with RED black range marker; original 02.otio untouched.
            derived = hsb.ensure_derived_otio(run, manifest, actual_02, padding, padding_path)
            self.assertEqual(sha(otio_02), otio_02_sha_before)
            reopened = otio.adapters.read_from_file(str(derived['otio_path']))
            marker_colors = [m.color for m in reopened.tracks.markers]
            self.assertEqual(marker_colors, ['RED'])
            self.assertTrue(all(m.comment for m in reopened.tracks.markers))
            derived_again = hsb.ensure_derived_otio(run, manifest, actual_02, padding, padding_path)
            self.assertEqual(derived_again['receipt'], derived['receipt'])

            # Real FFmpeg Stage A (lossless) + Stage B (H.265 Main + AAC MOV) export & verification
            out_mov = root / 'shared-base-part1.mov'
            exported = hsb.export_segment(manifest, actual_02, padding, 0, padding['frames'], out_mov, binding=binding)
            self.assertTrue(out_mov.is_file())
            self.assertEqual(exported['stage_a_verification']['status'], 'stage-a-exact-passed')
            self.assertEqual(exported['stage_b_verification']['status'], 'stage-b-lossy-passed')
            self.assertEqual(exported['stage_a_verification']['frames'], padding['frames'])
            self.assertEqual(exported['stage_b_verification']['frames'], padding['frames'])
            self.assertEqual(exported['media']['video']['codec'], 'hevc')
            self.assertEqual(sha(otio_02), otio_02_sha_before)

            # Verify media_engine.export(..., base='padded') integrates with RC19 base-groups.json end-to-end
            review_mp4 = run / '02-review.mp4'
            review_mp4.write_bytes(b'synthetic-accepted-review')
            review_ready = {'binding': binding, 'preview': str(review_mp4), 'media': {'sha256': sha(review_mp4)}}
            write(run / 'review-ready.json', review_ready)
            write(run / 'human-acceptance.json', {
                'binding': binding, 'review_sha256': sha(run / 'review-ready.json'),
                'approved': True, 'evidence': 'synthetic review accepted',
            })
            stem = dp.delivery_name(manifest, ordinal=1)
            seg_video = root / '临时/共用底板/testrev' / (stem + '.mov')
            shared_plan_path = run / 'shared-segments.padding-test.json'
            write(shared_plan_path, {
                'binding': binding,
                'base_group': 'padded',
                'frames': padding['frames'],
                'source_frames': 125,
                'rate': '25',
                'padding_plan': dp.record(padding_path),
                'segments': [{
                    'ordinal': 1, 'frames': [0, padding['frames']],
                    'stem': stem, 'base_revision': 'testrev',
                    'naming_policy': 'course-content-part-language-v1',
                    'video': str(seg_video),
                }],
            })
            write(run / 'base-groups.json', {
                'binding': binding,
                'policy': 'two-base-groups-v1',
                'padding_plan': dp.record(padding_path),
                'groups': {
                    'original': {'language_codes': ['it'], 'languages': ['意大利语']},
                    'padded': {'language_codes': ['id'], 'languages': ['印尼语'], 'plan': dp.record(shared_plan_path)},
                },
            })
            approval_path = root / 'export-approval.json'
            write(approval_path, {
                'binding': binding, 'purpose': 'shared-base-export',
                'plan_sha256': sha(shared_plan_path), 'approved': True, 'human_reviewed': True,
                'evidence': 'synthetic export approval', 'segments': [1],
            })
            with patch('media_engine.context', return_value=(manifest, {}, {'frames': 125}, actual_02, caption, binding)), \
                 patch('media_engine.read_live', return_value=actual_02):
                first = me.export(course_path, run, approval_path, 1, base='padded')
                self.assertEqual(first['status'], 'needs-picture-review')
                self.assertTrue(seg_video.is_file())
                pic_ev = root / 'pic-evidence.json'
                write(pic_ev, {
                    'video_sha256': first['video']['sha256'],
                    'picture_without_subtitles': True,
                    'evidence': 'inspected decoded frames without subtitles',
                })
                final_receipt = me.export(course_path, run, approval_path, 1, picture_evidence=pic_ev, base='padded')
            self.assertEqual(final_receipt['status'], 'file-checks-passed')
            self.assertEqual(final_receipt['original_timeline_id'], binding['timeline_id'])
            self.assertEqual(final_receipt['original_fingerprint'], binding['fingerprint'])
            self.assertEqual(final_receipt['stage_a_verification']['status'], 'stage-a-exact-passed')
            self.assertEqual(final_receipt['stage_b_verification']['status'], 'stage-b-lossy-passed')
            self.assertEqual(sha(otio_02), otio_02_sha_before)


if __name__ == '__main__':
    unittest.main()
