"""Offline regressions for parallel dispatch, audio-safe fades and edit recovery."""
from fractions import Fraction
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
import boundary_adjudicator as ba
import course_plan as cp
import course_workflow as cw
import headless_timeline as ht
import stage_router
import subscription_runner as sr
import scene_detection as scene


class LatencyFixTests(unittest.TestCase):
    def test_recorded_tibetan_playback_is_not_inferred_live_recitation(self):
        seg = {'start':100, 'end':300, 'content_type':'archival_playback',
               'speaker':'other', 'language':'bo', 'summary':'预录制片尾回向偈及莲师心咒'}
        self.assertEqual(ba._norm_role('other', 'bo'), 'other')
        self.assertEqual(ba.detect_protected_tibetan_and_mantra_events([seg], [], 25), [])
        live = {**seg, 'content_type':'mantra', 'speaker':'lecturer'}
        self.assertTrue(ba.detect_protected_tibetan_and_mantra_events([live], [], 25))

    def test_verified_nonlive_card_can_remove_recorded_playback_only(self):
        archive = {'start':100, 'end':300, 'content_type':'archival_playback',
                   'speaker':'other', 'overlaps_with_retained':False}
        event = {'source_frames':[100,300], 'kind':'archival_playback'}
        card = {'id':'tail', 'purpose':'chapter_card', 'source_frames':[100,300],
                'packaging_caption_only':True, 'audio_observed':True, 'boundary_verified':True}
        for overrides, live, blocked in [({},False,False), ({'boundary_verified':False},False,True),
                                         ({'packaging_caption_only':False},False,True), ({},True,True),
                                         ({'packaging_caption_only':False, 'prerecorded_end_card':True},False,False),
                                         ({'packaging_caption_only':False, 'prerecorded_end_card':True},True,True)]:
            with self.subTest(overrides=overrides, live=live):
                segments=[archive]+([{'start':150,'end':170,'content_type':'mantra','speaker':'lecturer'}] if live else [])
                result={'mid_packaging_cuts':[{**card,**overrides}], 'pending':[]}
                ba._check_packaging_audio_conflicts({'raw_segments':segments,'raw_events':[event]},result)
                self.assertEqual(bool(result['pending']),blocked)
                self.assertEqual(bool(result['mid_packaging_cuts']),not blocked)
        result={'mid_packaging_cuts':[card], 'pending':[]}
        overlap={**archive, 'overlaps_with_retained':True}
        ba._check_packaging_audio_conflicts({'raw_segments':[archive,overlap],'raw_events':[]},result)
        self.assertTrue(result['pending'])

    def test_changed_edit_archives_downstream_and_preserves_source_evidence(self):
        with TemporaryDirectory() as td:
            run = Path(td)
            files = ['reviews/anchors.json', 'evidence/anchors/obs.json', 'anchors.json',
                     'evidence/join-review/manifest.json', 'finish-report.json',
                     'reviews/decisions.json', 'evidence/perception/obs-w00.json', '01.sdk.json']
            for name in files:
                p = run/name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(name)
            cw.write(run/'reviews/anchors.json', {'edit_sha256':'same'})
            original={name:(run/name).read_text() for name in files}
            self.assertIsNone(cw.archive_edit_dependents(run, 'same', 'same'))
            dest = cw.archive_edit_dependents(run, 'old', 'new')
            for name in files[:5]:
                self.assertFalse((run/name).exists())
                self.assertEqual((dest/name).read_text(), original[name])
            for name in files[5:]: self.assertTrue((run/name).is_file())
            self.assertIsNone(cw.archive_edit_dependents(run, 'old', 'new'))

    def test_stale_anchor_leftover_is_recovered_even_when_edit_is_unchanged(self):
        with TemporaryDirectory() as td:
            run=Path(td); (run/'reviews').mkdir()
            cw.write(run/'reviews/anchors.json', {'edit_sha256':'previous'})
            dest=cw.archive_edit_dependents(run, 'current', 'current')
            self.assertIsNotNone(dest)
            self.assertFalse((run/'reviews/anchors.json').exists())
            self.assertEqual(cp.load(dest/'archive.json')['old_edit_sha256'], 'previous')

    def test_resolve_null_project_fails_immediately_with_modal_and_library_diagnosis(self):
        pm = SimpleNamespace(LoadProject=Mock(return_value=None), CreateProject=Mock(return_value=None))
        with self.assertRaisesRegex(ValueError, '软件更新.*项目库'):
            ht._open_resolve_project(pm, 'lesson')
        pm.LoadProject.assert_called_once_with('lesson')
        pm.CreateProject.assert_called_once_with('lesson')
        project = object(); pm.LoadProject.return_value = project; pm.CreateProject.reset_mock()
        self.assertIs(ht._open_resolve_project(pm, 'lesson'), project)
        pm.CreateProject.assert_not_called()

    def test_audio_cut_native_contract_keeps_true_visual_measurement(self):
        turn = {'purpose':'source_fade', 'action':'delete', 'start':362, 'end':384,
                'role_confirmed':True, 'protected':False, 'interaction':False, 'overlap':False, 'conflict':False}
        proof = {'confirmed':True, 'evidence_ref':'obs', 'source_fade_range':[362,384],
                 'first_stable_bright_frame':425, 'reviewed_range':[0,600],
                 'stable_picture_verified':True, 'frame_accurate':True,
                 'audio_preserving_cut':True, 'retained_audio_frame':384, 'clipped_audio_frames':0,
                 'crosses_first_subtitle':False, 'crosses_first_required_audio':False, 'boundary_verified':True}
        with patch('speech_junctions.artifact', return_value=proof):
            self.assertTrue(cp.verified_source_fade(turn, {}))
            for key, bad in [('clipped_audio_frames', 1), ('retained_audio_frame', 425), ('boundary_verified', False)]:
                with self.subTest(key=key), patch.dict(proof, {key:bad}):
                    with self.assertRaisesRegex(ValueError, 'source_fade_boundaries'):
                        cp.verified_source_fade(turn, {})

    def test_stage_router_delivers_bounded_parallel_commands(self):
        with TemporaryDirectory() as td:
            course = Path(td)/'course.json'; course.write_text('{}')
            step = stage_router._build_route_step('decisions', course=course, run=Path(td))
            self.assertEqual(step['subscription_plan_argv'][-2:], ['--batch-size','3'])
            self.assertEqual(step['perception_dispatch']['max_concurrency'], 4)
            self.assertFalse(step['perception_dispatch']['coordinator_reads_media'])
            self.assertIn('--max-workers', step['api_batch_argv'])

    def test_packaging_cannot_override_explicit_chant_but_written_words_are_not_audio(self):
        for kind, blocked in [('mantra', True), ('speech', True), ('silence', False)]:
            with self.subTest(kind=kind):
                windows={'raw_segments':[{'start':100, 'end':200, 'content_type':kind,
                                          'speaker':'lecturer' if kind=='speech' else 'other',
                                          'summary':'片尾硬字幕回向偈与心咒'}], 'raw_events':[]}
                result={'mid_packaging_cuts':[{'id':'tail', 'purpose':'chapter_card', 'window_ids':['pkg-01'], 'source_frames':[100,200]}], 'pending':[]}
                ba._check_packaging_audio_conflicts(windows, result)
                self.assertEqual(bool(result['pending']), blocked)
                if blocked:
                    from obs_contracts import validate_pending_review_item
                    validate_pending_review_item(result['pending'][0])
                    self.assertEqual(result['pending'][0]['task_id'], 'pkg-01')
                self.assertEqual(bool(result['mid_packaging_cuts']), not blocked)

    def test_outro_plan_covers_bright_long_tail_without_luma_trigger(self):
        with TemporaryDirectory() as td:
            root=Path(td); run=root/'run'; run.mkdir()
            video=root/'video.mp4'; video.write_bytes(b'video')
            srt=root/'s.srt'; srt.write_text('1\n00:00:00,000 --> 00:00:08,000\n正文\n')
            course=root/'course.json'
            course.write_text(json.dumps({'source':{'path':str(video),'rate':'25','frames':2000,'identity':scene.identity(video)}, 'srt':str(srt),'srt_sha256':cp.sha(srt)}))
            cw.write(run/'01.sdk.json', {'fingerprint':'fp', 'end':2000, 'settings':{'timelineFrameRate':'25'}})
            cw.write(run/'scenes.json', {'shots':[{'start':0,'end':2000,'class':'lecturer'}]})
            ac=run/'evidence/acoustics'; ac.mkdir(parents=True)
            cw.write(ac/'silence-valleys.json', {'valleys':[]})
            def wav(pcm, fps, a, b, path):
                path.write_bytes(b'wav'); return (b-a)/fps
            def strip(video, frames, fps, lo, path, **kw): path.write_bytes(b'png')
            with patch.object(ba, 'extract_pcm_and_rms', return_value=(np.zeros(100),np.ones(2000),25,2000)), \
                 patch.object(ba, '_detect_fade_candidates', return_value=[]), \
                 patch.object(ba, 'decode_exact_frame_rgb_batch', return_value=[]), \
                 patch.object(ba, '_scan_luma_range', return_value=[{'mean_luma':50.0}]), \
                 patch.object(ba, '_write_wav_slice', side_effect=wav), \
                 patch.object(ba, '_build_frame_strip', side_effect=strip):
                plan=ba.plan_perception(course, run)
            tails=[t for t in plan['packaging_tasks'] if t['kind']=='outro_packaging']
            self.assertGreater(len(tails),1)
            self.assertEqual(tails[0]['candidate_range'][0],200)
            self.assertEqual(tails[-1]['candidate_range'][1],2000)
            for left,right in zip(tails,tails[1:]): self.assertEqual(left['candidate_range'][1],right['candidate_range'][0])
            for t in tails:
                self.assertLessEqual(t['duration_s'],42)
                self.assertLessEqual(t['source_frames'][0],t['candidate_range'][0])
                self.assertGreaterEqual(t['source_frames'][1],t['candidate_range'][1])
            # Existing strict packaging contract allows retaining an actual uncaptioned chant.
            for t in tails:
                cw.write(run/'evidence/perception'/f'obs-{t["task_id"]}.json', {
                    'media_files':[{'path':t['wav_path'],'sha256':t['wav_sha256']}, {'path':t['strip_path'],'sha256':t['strip_sha256']}],
                    'result':{'decision':'retain','audio_observed':True,'frame_accurate_observed':True,'summary':'实际藏文念诵，保留原声画'}})
            ctx=SimpleNamespace(plan=plan, perc_dir=run/'evidence/perception', run_dir=run, cues=[])
            self.assertEqual(ba._phase2_adjudicate_packaging(ctx)['mid_packaging_cuts'],[])

if __name__ == '__main__': unittest.main()
