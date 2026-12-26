"""Offline content contract regression: real entry points, no Resolve/HeyGen calls."""
from argparse import Namespace
from copy import deepcopy
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import content_contract as cc
import category_router as cr
from course_plan import load, sha


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')


def routed(subprofile='course.standard'):
    route = cc.build_content_route(video_subprofile=subprofile, source_video_sha256='a' * 64,
                                   srt_sha256='b' * 64, decision_source='intake_audio_00:00:10-00:00:20')
    return {k: route[k] for k in ('video_category', 'video_subprofile', 'interpretation')} | {'content_route': route}


class ContentContractTests(unittest.TestCase):
    def test_eight_subclasses_and_json_policies_agree(self):
        self.assertEqual(len(cc.CONTENT_CONTRACTS), 8)
        for sp, policy in cc.CONTENT_CONTRACTS.items():
            with self.subTest(sp=sp):
                doc = routed(sp)
                self.assertEqual(cc.resolve_content_route(doc), doc['content_route'])
                self.assertEqual(len(policy['policy_digest']), 64)
                profile = cr.load_profile(sp)
                for key, value in policy.items():
                    self.assertEqual(profile[key], value, key)
                for stage in policy['required_stages']:
                    cc.require_stage_allowed(doc['content_route'], stage)

    def test_filename_candidates_and_strict_formal_fields_are_distinct(self):
        for title, expected in {
            '第33届国际论坛.mp4': 'course', '开示讲话.mp4': 'course', '课题研究.mp4': 'course',
            'IraqArchive.mp4': 'course', 'A001.mp4': 'course', '法王开示.mp4': 'course',
            '开示演讲.mp4': 'speech', '大学演讲及现场问答.mp4': 'ambiguous_mixed',
            'QA session.mp4': 'qa', 'Q&A.mp4': 'qa', 'speech.mp4': 'speech',
            'lectureship.mp4': 'course',
        }.items():
            with self.subTest(title=title):
                self.assertEqual(cc.classify_filename_category(title), expected)
                self.assertIsNone(cc.canonical_category(title))
        for token, category in [('演讲2', 'speech'), ('问答1', 'qa'), ('第12课', 'course')]:
            self.assertEqual(cc.canonical_category(token), category)
        for token in ['第', '讲', '课', '开示讲话', '课题研究', 'IraqArchive', '某大学演讲与问答']:
            self.assertIsNone(cc.canonical_category(token))

    def test_reject_conflicting_fields_and_modified_route(self):
        for fields in [dict(content='演讲', video_subprofile='qa.direct_dialogue'),
                       dict(video_subprofile='speech.interpreted', interpretation='absent'),
                       dict(video_subprofile='course.standard', interpretation='present'),
                       dict(video_category='speech', content='课程')]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                cc.validate_content_fields(**fields)
        for field, value in [('policy_digest', 'x'), ('cut_scope', 'anything'),
                             ('source_video_sha256', 'x'), ('stage_permissions', {'stage3': True})]:
            doc = routed()
            doc['content_route'][field] = value
            # Source identity must agree with independent manifest hash too.
            doc['source_video_sha256'] = 'a' * 64
            with self.subTest(field=field), self.assertRaises(ValueError):
                cc.resolve_content_route(doc)

    def test_reject_interpretation_cuts_and_interpreter_ranges_at_make_edit(self):
        from course_plan import make_edit
        for edit in [{'turns': [{'action': 'delete', 'purpose': 'repeat_interpretation'}]},
                     {'confirmed_interpretation_ranges': [[10, 20]]},
                     {'turns': [{'action': 'keep', 'role_confirmed': True, 'actual_speakers': ['interpreter']}]},
                     {'turns': [{'action': 'delete', 'purpose': 'speech'}]}]:
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                cc.validate_edit_contract(routed()['content_route'], edit)
        with self.assertRaisesRegex(ValueError, 'repeat_interpretation'):
            make_edit(routed(), [], {'turns': [{'action': 'delete', 'purpose': 'repeat_interpretation'}]}, [])
        with self.assertRaisesRegex(ValueError, 'mic_gap'):
            cc.require_cut_purpose_allowed(routed()['content_route'], 'mic_gap')
        cc.require_cut_purpose_allowed(routed('qa.direct_dialogue')['content_route'], 'mic_gap')

    def test_initialize_persists_all_four_fields_and_cli_options(self):
        import course_plan as cp
        with TemporaryDirectory() as td:
            root=Path(td); video=root/'v.mp4'; srt=root/'s.srt'; video.write_bytes(b'v')
            srt.write_text('1\n00:00:00,000 --> 00:00:01,000\n正文\n', encoding='utf-8')
            args=Namespace(root=root/'projects', video=video, srt=srt, date='2026-12-11', date_reference='fixture',
                           place='城市', institution='学院', title='经论', content='课程', language='中文', part=None,
                           video_category='course', video_subprofile='course.ppt_heavy', interpretation='absent')
            streams={'streams': [{'codec_type': 'video', 'width': 320, 'height': 180},
                                 {'codec_type': 'audio', 'channels': 2}]}
            with patch.object(cp.scene, 'probe', return_value={'path': str(video), 'frames': 100, 'rate': '25'}), \
                 patch.object(cp, '_ffprobe_bin', return_value='ffprobe'), \
                 patch.object(cp.subprocess, 'run', return_value=Namespace(stdout=json.dumps(streams).encode(),returncode=0)):
                path=cp.initialize(args, report=False)
                doc=load(path)
                self.assertEqual(doc['video_subprofile'], 'course.ppt_heavy')
                self.assertEqual(doc['interpretation'], 'absent')
                self.assertEqual(cc.resolve_content_route(doc), doc['content_route'])
                args.video_subprofile='course.standard'
                with self.assertRaisesRegex(ValueError, 'already locked'): cp.initialize(args, report=False)
                self.assertEqual(load(path)['content_route'], doc['content_route'])
                args.interpretation='present'
                with self.assertRaises(ValueError): cp.initialize(args, report=False)

    def test_real_subscription_stage2_task_version_contains_policy_digest(self):
        import subscription_runner as sr
        with TemporaryDirectory() as td:
            root=Path(td); cp=root/'course.json'; wav=root/'sample.wav'; png=root/'sample.png'
            wav.write_bytes(b'audio'); png.write_bytes(b'image')
            plan={'baseline_fingerprint': 'fp', 'scenes_sha256': 'scene-hash', 'fps': 25, 'total_frames': 250,
                  'windows': [{'window_id': 'w1', 'source_frames': [0,250], 'core_frames': [0,250], 'core_rel_s': [0,10],
                               'duration_s': 10, 'wav_path': str(wav), 'wav_sha256': sha(wav), 'strip_path': str(png), 'strip_sha256': sha(png)}]}
            keys=[]
            for sp in ['course.standard', 'course.ppt_heavy']:
                doc=routed(sp); write(cp, doc)
                write(root/'evidence/perception/plan.json', {**plan, 'content_route': doc['content_route']})
                tasks=sr._capture_live_tasks('stage2', course=cp, run=root)
                self.assertEqual(len(tasks), 1)
                self.assertIn(doc['content_route']['policy_digest'], tasks[0]['version_key'])
                self.assertIn(sp, tasks[0]['prompt'])
                keys.append(tasks[0]['version_key'])
            self.assertNotEqual(*keys)

    def test_interpreted_delivery_requires_current_residual_without_cli_flag(self):
        import course_workflow as cw
        with TemporaryDirectory() as td:
            root=Path(td); cp=root/'course.json'
            doc={**routed('speech.interpreted'), 'root': str(root), 'project': 'p', 'timelines': {'02': 't'}}
            write(cp, doc)
            (root/'edited.srt').write_bytes(b'caption')
            write(root/'edit.json', {'pending': [], 'srt_sha256': sha(root/'edited.srt')})
            write(root/'anchored.sdk.json', {'timeline_id': 't', 'project_id': 'p', 'fingerprint': 'fp'})
            write(root/'anchor-report.json', {'anchors_verified': True, 'snapshot_sha256': sha(root/'anchored.sdk.json'),
                                            'candidate_fingerprint': 'fp', 'timeline_id': 't'})
            write(root/'finish-report.json', {'finish_pass': True, 'live_readback_verified': True, 'autonomous_edit_pass': True,
                                            'candidate_fingerprint': 'fp', 'timeline_id': 't', 'project_id': 'p',
                                            'edit_sha256': sha(root/'edit.json')})
            args=Namespace(course=cp, run=root, stage='rough_delivery', picture_repair=False)
            with patch.dict('os.environ', {'LV_ROUGH_OFFLINE_FIXTURE': '1'}):
                with self.assertRaises(FileNotFoundError): cw.run_stage(args)
                write(root/'residual-report.json', {'content_route': routed('qa.interpreted')['content_route']})
                with self.assertRaisesRegex(ValueError, 'Residual receipt'): cw.run_stage(args)
            self.assertFalse((root/'rough-delivery.json').exists())

    def test_portable_and_rough_reuse_preserve_authoritative_route(self):
        from course_relocate import export_portable, rebind_course
        from heygen_return import build_rough_cut_reuse
        with TemporaryDirectory() as td:
            root=Path(td); cp=root/'课程.course.json'; video=root/'v.mp4'; srt=root/'s.srt'
            video.write_bytes(b'v'); srt.write_bytes(b's')
            route=cc.build_content_route(video_subprofile='course.standard', source_video_sha256=sha(video), srt_sha256=sha(srt))
            doc={'content_route': route, 'source_video_sha256': sha(video), 'srt_sha256': sha(srt), 'root': str(root),
                 'content': '课程', 'source': {'path': str(video)}, 'srt': str(srt)}
            write(cp, doc)
            result=export_portable(root)
            self.assertEqual(result['content_route'], route)
            write(root/'edit.json', {'deleted': [], 'frames': 100})
            reuse=build_rough_cut_reuse(root, doc, {}, {'segments': [{'ordinal': 1, 'frames': [0,100]}]})
            self.assertEqual(reuse['content_route'], route)
            self.assertEqual(reuse['content_profile']['policy_digest'], route['policy_digest'])
            result['content_route']=routed('course.ppt_heavy')['content_route']
            write(root/'portable-manifest.json', result)
            with self.assertRaisesRegex(ValueError, 'Portable content_route'): rebind_course(root, video, source_srt=srt)

    def test_no_interpretation_direct_stage3_entrypoints_fail_before_media(self):
        import api_batch_runner as abr
        import subscription_runner as sr
        import deterministic_compiler as dc
        import stage3_gate as sg
        import stage3_shadow as ss
        import stage_router
        import course_workflow as cw
        with TemporaryDirectory() as td:
            root = Path(td); course = root / 'course.json'; write(course, routed())
            ns = Namespace(course=course, run=root, stage='residual_review')
            calls = [lambda: abr.cmd_stage3(ns), lambda: abr.cmd_stage3_recut(ns),
                     lambda: sr.plan_stage('stage3-recut', course=course, run=root),
                     lambda: sg.run_stage3_gate(course, root), lambda: ss.run_stage3_shadow(course, root),
                     lambda: dc.compile_residual(course, root), lambda: cw.run_stage(ns),
                     lambda: stage_router.route_request('residual_review', course=course, run=root)]
            for call in calls:
                with self.subTest(call=call), self.assertRaisesRegex(ValueError, 'forbids'):
                    call()
            self.assertEqual(list(root.iterdir()), [course])

    def test_semantic_keys_change_but_scene_and_acoustic_keys_do_not(self):
        from course_runner import Runner
        a, b = routed('course.standard'), routed('course.ppt_heavy')
        self.assertNotEqual(cc.semantic_version_key(a, 'stage2'), cc.semantic_version_key(b, 'stage2'))
        with self.assertRaises(ValueError):
            cc.require_observation_policy(b, {'version_key': cc.semantic_version_key(a, 'stage2')})
        cc.require_observation_policy(b, {'version_key': cc.semantic_version_key(b, 'stage2')})
        with TemporaryDirectory() as td:
            root = Path(td); path = root / 'course.json'; write(path, {'source': {'path': 'x'}})
            job = Runner(path, {'workflow': 'rough-cut', 'content_route': a['content_route']}, root / 'run', offline=True)
            job.state = {'stages': {}}; job.binding = {'source': {'path': 'x'}, 'course_sha256': 'old'}
            keys = {}
            for sid in ('scene_scan', 'scenes', 'audio_analysis', 'decisions'):
                step = {'id': sid, 'argv': [], 'binding_scope': 'source-audio'} if sid == 'audio_analysis' else {'id': sid, 'argv': []}
                keys[sid] = job.key(step)
            job.binding['course_sha256'] = 'new'
            job.config['content_route'] = b['content_route']
            for sid, old in keys.items():
                step = {'id': sid, 'argv': [], 'binding_scope': 'source-audio'} if sid == 'audio_analysis' else {'id': sid, 'argv': []}
                if sid == 'decisions': self.assertNotEqual(old, job.key(step))
                else: self.assertEqual(old, job.key(step))

    def test_reclassified_recut_cannot_resume_foreign_prepared_or_pending_wal(self):
        import subscription_runner as sr
        with TemporaryDirectory() as td:
            root=Path(td); cp=root/'course.json'; write(cp, routed('qa.interpreted'))
            pp=sr._plan_path_for('stage3-recut', run=root, probe_dir=None, round_idx=0)
            for phase in ('prepared', 'preparing'):
                write(pp, {'status': phase, 'content_route': routed('speech.interpreted')['content_route']})
                original=pp.read_bytes()
                with patch.object(sr, '_execute_recut_wal', side_effect=AssertionError('must not mutate foreign WAL')):
                    with self.assertRaisesRegex(ValueError, 'Stale recut content_route'):
                        sr.plan_stage('stage3-recut', course=cp, run=root)
                self.assertEqual(pp.read_bytes(), original)

    def test_ppt_plan_actually_samples_every_ten_seconds(self):
        from PIL import Image
        import stage4_visual_coverage as sv
        with TemporaryDirectory() as td:
            root = Path(td); cp = root / 'course.json'
            write(cp, {**routed('course.ppt_heavy'), 'source': {'path': 'dummy.mp4'}})
            write(root / 'edit.json', {'retained': [[0, 1500, 0, 1]]})
            write(root / '02.sdk.json', {'settings': {'timelineFrameRate': '25'}, 'start': 0, 'end': 1500, 'fingerprint': 'fp'})
            def decode(video, frames, fps, **kwargs):
                return [Image.new('RGB', (240, 135)) for _ in frames]
            with patch.object(sv, 'decode_exact_frame_rgb_batch', side_effect=decode):
                plan = sv.build_browsing_scan(cp, root, max_interval_s=99)
            self.assertEqual(plan['sampling_policy']['max_interval_s'], 10)
            frames = sorted(f for sh in plan['sheets'] for f in sh['sampled_output_frames'])
            self.assertIn(250, frames)
            self.assertLessEqual(max(b-a for a,b in zip(frames, frames[1:])), 250)
            self.assertEqual(plan['policy_digest'], routed('course.ppt_heavy')['content_route']['policy_digest'])

    def test_profile_and_resume_use_one_interpretation(self):
        import course_workflow as cw
        from course_runner import Runner
        with TemporaryDirectory() as td:
            root = Path(td); cp = root / 'course.json'
            write(cp, {**routed('course.ppt_heavy'), 'source': {'path': 'dummy.mp4'}})
            cfg = cw.profile(cp, 'unknown', render_review_mp4=False)
            self.assertEqual(cfg['interpretation'], 'absent')
            self.assertNotIn('residual_review', [s['id'] for s in cfg['stages']])
            argv = Runner(cp, cfg, root / 'run', offline=True).continuation()
            for flag, value in [('--category', 'course'), ('--subprofile', 'course.ppt_heavy'), ('--interpretation', 'absent')]:
                self.assertEqual(argv[argv.index(flag)+1], value)
            self.assertIn('--no-render-review-mp4', argv)
            with self.assertRaises(ValueError): cw.profile(cp, 'present')
            legacy=root/'legacy.course.json'; write(legacy, {'content': '课程', 'source': {'path': 'dummy.mp4'}})
            self.assertEqual(cw.profile(legacy, 'unknown')['interpretation'], 'absent')

    def test_production_config_rejects_forged_stage_graph(self):
        import course_runner as runner
        with TemporaryDirectory() as td:
            root = Path(td); cp = root / 'course.json'; cfg = root / 'config.json'
            write(cp, routed()); write(cfg, {'stages': [], 'allow_custom_stages': True})
            with patch.object(sys, 'argv', ['course_runner.py', '--course', str(cp), '--run', str(root), '--config', str(cfg)]), redirect_stderr(StringIO()) as err:
                self.assertEqual(runner.main(), 1)
            self.assertIn('forbids custom stages', err.getvalue())

    def test_batch_existing_manifest_rejects_row_and_top_level_overrides(self):
        import course_runner as runner
        with TemporaryDirectory() as td:
            root = Path(td); cp = root / 'course.json'; intake = root / 'intake.json'
            write(cp, {**routed(), 'root': str(root), 'content': '课程', 'source': {'path': 'a'}, 'srt': 's', 'project': 'p'})
            for top, row in [({'video_category': 'speech'}, {}), ({}, {'video_subprofile': 'qa.direct_dialogue'}), ({}, {'interpretation': 'present'})]:
                write(intake, {**top, 'clips': [{'course': str(cp), 'interpretation': 'absent', **row}]})
                pairs, failures = runner.intake_courses(intake)
                self.assertFalse(pairs)
                self.assertEqual(len(failures), 1)
                self.assertIn('conflict', failures[0]['error'].lower())

    def test_legacy_lock_requires_source_hashes_and_fields(self):
        from course_runner import lock_course_content
        with TemporaryDirectory() as td:
            root = Path(td); cp = root / 'course.json'; video=root/'v.mp4'; srt=root/'s.srt'
            video.write_bytes(b'video'); srt.write_bytes(b'srt')
            doc = {'root': str(root), 'source': {'path': str(video)}, 'srt': str(srt), 'content': '课程'}
            write(cp, doc)
            with self.assertRaisesRegex(ValueError, 'hash evidence'): lock_course_content(cp)
            doc.update(source_video_sha256=sha(video), srt_sha256=sha(srt)); write(cp, doc)
            route = lock_course_content(cp)
            self.assertEqual(load(cp)['content_route'], route)
            self.assertEqual(route['video_category'], 'course')
            video.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'): lock_course_content(cp)

    def test_batch_legacy_row_subclass_is_persisted_for_startup(self):
        import course_runner as runner
        with TemporaryDirectory() as td:
            root=Path(td); cp=root/'问答.course.json'; intake=root/'intake.json'
            video=root/'v.mp4'; srt=root/'s.srt'; video.write_bytes(b'v'); srt.write_bytes(b's')
            write(cp, {'root': str(root), 'project': 'p', 'content': '问答', 'interpretation': 'absent',
                       'source': {'path': str(video)}, 'srt': str(srt),
                       'source_video_sha256': sha(video), 'srt_sha256': sha(srt)})
            write(intake, {'clips': [{'course': str(cp), 'video_category': 'qa',
                                     'video_subprofile': 'qa.card_reading', 'interpretation': 'absent'}]})
            pairs, failures=runner.intake_courses(intake)
            self.assertFalse(failures); self.assertEqual(len(pairs), 1)
            self.assertEqual(load(cp)['content_route']['video_subprofile'], 'qa.card_reading')
            self.assertEqual(runner.lock_course_content(cp)['video_subprofile'], 'qa.card_reading')

    def test_batch_confirmation_pauses_only_the_conflicting_clip(self):
        import course_runner as runner
        with TemporaryDirectory() as td:
            root=Path(td); cp=root/'course.json'; intake=root/'intake.json'
            write(cp, {**routed(), 'root': str(root), 'project': 'p', 'content': '课程', 'source': {'path': 'v'}, 'srt': 's'})
            write(intake, {'clips': [{'needs_confirmation': True, 'conflicts': [{'kind': 'ambiguous_mixed'}]},
                                     {'course': str(cp), 'interpretation': 'absent'}]})
            pairs, failures=runner.intake_courses(intake)
            self.assertEqual(len(pairs), 1); self.assertEqual(pairs[0][2], 1)
            self.assertEqual(failures[0]['status'], 'needs-evidence')

    def test_heygen_precision_settings_unchanged(self):
        import heygen_upload as hu
        self.assertEqual(hu.REQUIRED_HEYGEN_PROOFREAD_SETTINGS, {
            'mode': 'precision', 'enable_video_stretching': False, 'enable_speech_enhancement': False,
            'disable_music_track': True, 'keep_background_sound': False, 'keep_the_same_format': True,
            'proofread_before_translate': True, 'generation_allowed': False})


class ProbeAndReviewTests(unittest.TestCase):
    def test_probe_interpretation_tristate_reuses_existing_evidence(self):
        from intake_probe import interpretation_evidence as detect
        sample = {'asr_hint': {'text': '中文讲解', 'language_probability': .99}, 'duration_s': 10,
                  'first_active_frame': 1, 'source_frames': [0, 250], 'start_s': 0}
        self.assertEqual(detect([], set(), 1, [], 0)['state'], 'unknown')
        self.assertEqual(detect([sample] * 2, {'zh'}, 1, [], 0)['state'], 'unknown')
        self.assertEqual(detect([sample] * 3, {'zh'}, 1, [], 0)['state'], 'absent')
        self.assertEqual(detect([sample] * 3, {'zh', 'en'}, .5, [], 0)['state'], 'present')
        self.assertEqual(detect([], set(), .5, [{}] * 5, 31)['state'], 'unknown')
        self.assertEqual(detect([sample], {'zh'}, .5, [{}] * 5, 31)['state'], 'unknown')
        self.assertEqual(detect([sample]*3, {'zh'}, .5, [{}] * 5, 31)['state'], 'present')

    def test_probe_templates_unconfirmed_and_tibetan_dictionary_cues(self):
        import intake_probe as ip
        with TemporaryDirectory() as td:
            root=Path(td); v=root/'法王开示.mp4'; srt=root/'a.srt'; v.write_bytes(b'video')
            srt.write_text('1\n00:00:00,000 --> 00:01:00,000\n顶礼上师 皈依\n', encoding='utf-8')
            with patch('scene_detection.probe', return_value={'rate': '25', 'frames': 1500}), \
                 patch.object(ip.subprocess, 'check_output', return_value=json.dumps({'streams': []}).encode()), \
                 patch.object(ip.subprocess, 'run'), patch.object(ip, '_audio_rms_summary', return_value={'duration_s': 10, 'first_active_frame': 1}):
                result=ip.probe_intake(v, srt, root/'out', asr_model='none')
            self.assertEqual(result['advisory_interpretation_hint']['state'], 'unknown')
            self.assertTrue(result['needs_confirmation'])
            self.assertGreater(result['profile_recommendation']['subtitled_tibetan_clues_count'], 0)
            self.assertTrue(all(x['confirmed'] is False for x in result['intake_template']['clips'][0]['source_languages'].values()))
        clues=cr.detect_subtitled_tibetan_recitation_clues([{'cue_id': 'c1', 'text': '皈依上师', 'start_frame': 5, 'end_frame': 10}])
        self.assertEqual(clues[0]['cue_id'], 'c1')

    def test_probe_only_anomalies_need_confirmation(self):
        normal=cr.recommend_profile_from_probe('法王开示.mp4', 'a.srt', has_interpretation_hint=False)
        self.assertEqual(normal['recommended_category'], 'course'); self.assertFalse(normal['needs_confirmation'])
        for v, hint in [('法王开示.mp4', True), ('大学演讲及现场问答.mp4', False), ('A001.mp4', None)]:
            with self.subTest(v=v):
                result=cr.recommend_profile_from_probe(v, 'a.srt', has_interpretation_hint=hint)
                self.assertTrue(result['needs_confirmation']); self.assertTrue(result['conflicts'])

    def test_intake_rejects_empty_and_inconsistent_speakers(self):
        from obs_contracts import validate_intake_obs
        for speakers, interpreted in [([], False), ([{'role': 'interpreter', 'language': 'en'}], False),
                                     ([{'role': 'lecturer', 'language': 'zh'}], True), ([{'role': 'alien'}], False)]:
            with self.subTest(speakers=speakers), self.assertRaises(ValueError):
                validate_intake_obs({'audio_observed': True, 'speakers': speakers, 'has_interpretation': interpreted, 'summary': 'observed'})

    def test_single_question_and_card_reading_sections(self):
        import review_report as rr
        subs=[{'start': 0, 'end': 100, 'name': '第一个问题：如何修行？'}, {'start': 100, 'end': 1000, 'name': '回答内容'}]
        marks={'0': {'name': '念纸条问题', 'color': 'Blue'}, '100': {'name': '堪布开始回答', 'color': 'Blue'}}
        for sp in ['qa.card_reading', 'qa.direct_dialogue']:
            doc=routed(sp)
            tr=rr.transform_markers_for_resolve_review(marks, subs, 1000, 25, content_route=doc['content_route'])
            self.assertTrue(any('【Q01】' in m['name'] for _,m in tr['ordered_markers']))
        self.assertFalse(rr.should_build_qa_hierarchy(None, course_doc={}))
        self.assertTrue(rr.should_build_qa_hierarchy(True, course_doc={}))
        self.assertTrue(rr.should_build_qa_hierarchy(None, project_name='大学问答'))
        from headless_timeline import _scene01_v1_name
        self.assertEqual(_scene01_v1_name(None), 'V1 保留正片')

    def test_zero_anchor_reason_bound_to_policy_and_observation_window(self):
        import deterministic_compiler as dc
        with TemporaryDirectory() as td:
            root=Path(td); cp=root/'course.json'; doc=routed('speech.solo_direct'); write(cp, doc)
            write(root/'02.sdk.json', {'fingerprint': 'fp', 'timeline_id': 't', 'content_route': doc['content_route'], 'start': 0, 'end': 500, 'settings': {'timelineFrameRate': '25'}, 'markers': {}, 'tracks': {'subtitle': []}})
            write(root/'edit.json', {'deleted': [], 'no_dub_gaps': [], 'retained': [[0,500,0,1]], 'confirmed_interpretation_ranges': []})
            write(root/'scenes.json', {'shots': []}); write(root/'scope.json', {'turns': []})
            write(root/'evidence/approved-boundaries.json', {'content_route': doc['content_route'], 'speaker_anchors': [], 'dialogue_transitions': [], 'retained_events': []})
            png=root/'browse.png'; png.write_bytes(b'frame')
            obs=root/'evidence/anchors/obs-anchors-visual.json'
            observation={'version_key': cc.semantic_version_key(doc, 'stage4'), 'baseline_fingerprint': 'fp', 'edit_sha256': sha(root/'edit.json'), 'media_files': [{'path': str(png), 'sha256': sha(png), 'output_frames': [0,500]}],
                         'result': {'event_anchors': [], 'zero_anchor_reason': '00:00-00:20 静态讲法，无特殊动作', 'zero_anchor_windows': [{'output_frames': [0,500], 'reason': '静态讲法'}]}}
            write(obs, observation); out=dc.compile_anchors(cp, root)
            proof=load(Path(out['output']))['zero_anchor_evidence']
            self.assertEqual(proof['policy_digest'], doc['content_route']['policy_digest'])
            self.assertEqual(proof['observation_sha256'], sha(obs)); self.assertEqual(proof['output_frames'], [0,500])
            import anchor_review
            review={**load(Path(out['output'])), 'snapshot_sha256': sha(root/'02.sdk.json'), 'timeline_id': 't'}
            review_path=root/'anchor-review.json'; write(review_path, review)
            self.assertTrue(anchor_review.validate(root/'02.sdk.json', review_path)['anchors_verified'])
            review['zero_anchor_evidence']['output_frames']=[0,250]; write(review_path, review)
            with self.assertRaisesRegex(ValueError, 'window or hash'): anchor_review.validate(root/'02.sdk.json', review_path)
            write(obs, {**observation, 'edit_sha256': 'old edit'})
            with self.assertRaisesRegex(ValueError, 'different 02 edit'): dc.compile_anchors(cp, root)
            observation['version_key']='old'; write(obs, observation)
            with self.assertRaisesRegex(ValueError, 'policy_digest'): dc.compile_anchors(cp, root)

    def test_adjudicate_ignores_stage1_obs_while_enforcing_stage2_and_followup_policy(self):
        import numpy as np
        import boundary_adjudicator as ba
        import scene_detection as sd
        import subscription_runner as sr
        with TemporaryDirectory() as td:
            root = Path(td)
            video = root / 'lesson.mp4'; video.write_bytes(b'video-bytes')
            srt = root / 'lesson.srt'
            srt.write_text('1\n00:00:00,000 --> 00:00:10,000\n正文开示内容\n', encoding='utf-8')
            route = cc.build_content_route(
                video_subprofile='course.standard',
                source_video_sha256=sha(video),
                srt_sha256=sha(srt),
                decision_source='intake_audio_00:00:10-00:00:20',
            )
            course_doc = {
                **{k: route[k] for k in ('video_category', 'video_subprofile', 'interpretation')},
                'content_route': route,
                'source': {'path': str(video), 'rate': '25', 'frames': 250, 'identity': sd.identity(video)},
                'srt': str(srt),
                'source_video_sha256': sha(video),
                'srt_sha256': sha(srt),
                'languages': {'lecturer': 'zh', 'interpreter': 'none', 'subtitle': 'zh'},
            }
            cp = root / 'course.json'; write(cp, course_doc)
            run = root / 'run'
            perc = run / 'evidence' / 'perception'
            ac = run / 'evidence' / 'acoustics'
            perc.mkdir(parents=True, exist_ok=True)
            ac.mkdir(parents=True, exist_ok=True)
            write(run / '01.sdk.json', {'fingerprint': 'fp01', 'start': 0, 'end': 250, 'settings': {'timelineFrameRate': '25'}})
            write(run / 'scenes.json', {'shots': [{'start': 0, 'end': 250, 'class': 'lecturer'}]})
            np.save(ac / 'source-mix.npy', np.zeros(160000, dtype=np.float32))
            np.save(ac / 'source-frame-rms.npy', np.full(250, 0.1, dtype=np.float32))
            write(ac / 'acoustics-summary.json', {'fps': 25, 'total_frames': 250, 'frame_rms_db': [-20.0] * 250, 'silence_valleys': []})

            intro_wav = perc / 'intro.wav'; intro_wav.write_bytes(b'wav-intro')
            intro_png = perc / 'intro.png'; intro_png.write_bytes(b'png-intro')
            w0_wav = perc / 'w00.wav'; w0_wav.write_bytes(b'wav-w00')
            w0_png = perc / 'w00.png'; w0_png.write_bytes(b'png-w00')
            plan_doc = {
                'schema': 'perception-plan-v2',
                'content_route': route,
                'baseline_fingerprint': 'fp01',
                'scenes_sha256': sha(run / 'scenes.json'),
                'fps': 25,
                'total_frames': 250,
                'intro_task': {
                    'task_id': 'intro', 'kind': 'opening_intro', 'source_frames': [0, 250],
                    'wav_path': str(intro_wav), 'wav_sha256': sha(intro_wav),
                    'strip_path': str(intro_png), 'strip_sha256': sha(intro_png),
                },
                'packaging_tasks': [],
                'windows': [{
                    'window_id': 'w00', 'source_frames': [0, 250], 'core_frames': [0, 250],
                    'core_rel_s': [0.0, 10.0], 'duration_s': 10.0,
                    'wav_path': str(w0_wav), 'wav_sha256': sha(w0_wav),
                    'strip_path': str(w0_png), 'strip_sha256': sha(w0_png),
                    'cues': [{'id': '1', 'start': 0, 'end': 250, 'text': '正文开示内容'}],
                }],
            }
            write(perc / 'plan.json', plan_doc)

            # Stage 1 visual observations live in evidence/perception/ WITHOUT :policy:<digest>
            s1_jpg = run / 'shot0.jpg'; s1_jpg.write_bytes(b'jpg')
            write(perc / 'obs-stage1-shots-0000.json', {
                'task_id': 'stage1-shots-0000',
                'version_key': 'scan123::stage1-v2',
                'media_files': [{'path': str(s1_jpg), 'sha256': sha(s1_jpg)}],
                'result': {'shots': [{'index': 0, 'class': 'lecturer', 'evidence': 'speaker'}]},
            })
            write(perc / 'obs-stage1-cut-0000100.json', {
                'task_id': 'stage1-cut-0000100',
                'version_key': 'scan123::stage1-v2',
                'media_files': [{'path': str(s1_jpg), 'sha256': sha(s1_jpg)}],
                'result': {'frame': 100, 'action': 'reject', 'reason': 'flash'},
            })

            # Record real Stage 2 observations via subscription_runner (stamps :policy:<digest>)
            s2_plan = sr.plan_stage('stage2', course=cp, run=run)
            rec_out = sr.record_results(Path(s2_plan['plan_path']), [
                {
                    'task_id': 'intro',
                    'payload': {
                        'audio_observed': True, 'packaging_observed': False,
                        'last_packaging_frame': None, 'first_retained_frame': 0,
                        'first_required_audio_frame': 0, 'host_or_gift_in_intro': False,
                        'frame_accurate_observed': True, 'retained_opening_role': 'lecturer',
                        'source_fade_observed': False, 'fade_start_frame': None,
                        'first_stable_bright_frame': None, 'stable_picture_verified': False,
                        'summary': '直接开讲', 'picture_summary': '现场主讲',
                    },
                },
                {
                    'task_id': 'w00',
                    'payload': {
                        'audio_observed': True, 'boundary_clear': True, 'subtitle_audio_consistent': True,
                        'segments': [{
                            'start_s': 0.0, 'end_s': 10.0, 'speaker': 'lecturer',
                            'language': 'zh', 'content_type': 'speech',
                            'repeat_interpretation': False, 'overlaps_with_retained': False,
                            'summary': '中文开示',
                        }],
                        'events': [], 'dialogue_transitions': [], 'uncertainties': [],
                    },
                },
            ])
            self.assertTrue(rec_out['ok'])
            self.assertTrue(rec_out['finalized'])

            # adjudicate MUST pass even with Stage 1 obs-stage1-*.json in evidence/perception/
            approved = ba.adjudicate(cp, run)
            self.assertEqual(approved['content_route'], route)
            self.assertEqual(approved['cuts'], [])

            # Stale Stage 2 followup obs MUST still be rejected fail-closed
            ar_wav = run / 'evidence' / 'anchors' / 'media' / 'ar.wav'
            ar_wav.parent.mkdir(parents=True, exist_ok=True); ar_wav.write_bytes(b'ar-wav')
            ar_obs = run / 'evidence' / 'anchors' / 'obs-anchor-refine-f000050.json'
            write(ar_obs, {
                'version_key': 'fp01:followup-v3:r0:policy:' + '0' * 64,
                'media_files': [{'path': str(ar_wav), 'sha256': sha(ar_wav)}],
                'result': {'audio_observed': True, 'est_source_frame': 50, 'refined_source_frame': 50, 'skip_anchor': False, 'reason': 'stale'},
            })
            with self.assertRaisesRegex(ValueError, 'policy_digest'):
                ba.adjudicate(cp, run)
            ar_obs.unlink()

            # Stale Stage 2 window obs MUST still be rejected fail-closed
            w0_obs = perc / 'obs-w00.json'
            orig_w0 = load(w0_obs)
            write(w0_obs, {**orig_w0, 'version_key': 'fp01:scenes:stage2-v2:policy:' + '0' * 64})
            with self.assertRaisesRegex(ValueError, 'policy_digest'):
                ba.adjudicate(cp, run)

    def test_course_standard_stage4_and_stage6_subscription_and_compiler_chain(self):
        from PIL import Image
        import anchor_review
        import deterministic_compiler as dc
        import stage4_visual_coverage as sv
        import subscription_runner as sr
        with TemporaryDirectory() as td:
            root = Path(td)
            video = root / 'lesson.mp4'; video.write_bytes(b'video-bytes')
            srt = root / 'lesson.srt'
            srt.write_text('1\n00:00:00,000 --> 00:00:10,000\n正文开示内容\n', encoding='utf-8')
            route = cc.build_content_route(
                video_subprofile='course.standard',
                source_video_sha256=sha(video),
                srt_sha256=sha(srt),
                decision_source='intake_audio_00:00:10-00:00:20',
            )
            course_doc = {
                **{k: route[k] for k in ('video_category', 'video_subprofile', 'interpretation')},
                'content_route': route,
                'source': {'path': str(video), 'rate': '25', 'frames': 250},
                'srt': str(srt),
                'source_video_sha256': sha(video),
                'srt_sha256': sha(srt),
            }
            cp = root / 'course.json'; write(cp, course_doc)
            run = root / 'run'
            write(run / 'edit.json', {'deleted': [], 'no_dub_gaps': [], 'retained': [[0, 250, 0, 1]], 'confirmed_interpretation_ranges': []})
            write(run / 'scenes.json', {'shots': [{'start': 0, 'end': 250, 'class': 'lecturer'}]})
            write(run / 'scope.json', {'turns': []})
            write(run / 'edited.srt', {})
            (run / 'edited.srt').write_text('1\n00:00:00,000 --> 00:00:10,000\n正文开示内容\n', encoding='utf-8')
            snap02 = {
                'fingerprint': 'fp02', 'timeline_id': 't02', 'content_route': route,
                'start': 0, 'end': 250, 'settings': {'timelineFrameRate': '25'},
                'markers': {}, 'tracks': {'subtitle': []},
            }
            write(run / '02.sdk.json', snap02)
            write(run / 'anchored.sdk.json', snap02)
            write(run / 'evidence/approved-boundaries.json', {
                'content_route': route, 'speaker_anchors': [], 'dialogue_transitions': [], 'retained_events': [],
            })

            # Stage 4: browse -> subscription plan/record/finalize (without --course!) -> compile_anchors -> anchor_review
            from contextlib import redirect_stdout
            with patch.object(sv, 'decode_exact_frame_rgb_batch', side_effect=lambda v, frs, fps, **kw: [Image.new('RGB', (240, 135)) for _ in frs]):
                sv.build_browsing_scan(cp, run)
            with redirect_stdout(StringIO()):
                self.assertEqual(sr.main(['plan', '--stage', 'stage4', '--run', str(run)]), 0)
            s4_plan_p = sr._plan_path_for('stage4', run=run, probe_dir=None, round_idx=0)
            s4_plan = load(s4_plan_p)
            s4_items = [
                {'task_id': t['task_id'], 'payload': {'event_anchors': [], 'zero_anchor_reason': '全程静态开示，无特殊展示或同步手势'}}
                for t in s4_plan['tasks']
            ]
            s4_rec = sr.record_results(s4_plan_p, s4_items)
            self.assertTrue(s4_rec['ok'] and s4_rec['finalized'])
            vis_doc = load(run / 'evidence/anchors/obs-anchors-visual.json')
            self.assertIn(f":policy:{route['policy_digest']}", vis_doc['version_key'])

            anc_out = dc.compile_anchors(cp, run)
            anc_bundle = load(Path(anc_out['output']))
            review_p = run / 'anchor-review.json'
            write(review_p, {**anc_bundle, 'snapshot_sha256': sha(run / 'anchored.sdk.json'), 'timeline_id': 't02'})
            self.assertTrue(anchor_review.validate(run / 'anchored.sdk.json', review_p)['anchors_verified'])

            # Stage 6: subscription plan/record/verify WITHOUT --course (reads content_route from anchored.sdk.json)
            jr_dir = run / 'evidence/join-review'
            owav = jr_dir / 'opening.wav'; opng = jr_dir / 'opening.png'
            jr_dir.mkdir(parents=True, exist_ok=True); owav.write_bytes(b'wav'); opng.write_bytes(b'png')
            write(jr_dir / 'manifest.json', {
                'edit_sha256': sha(run / 'edit.json'),
                'items': [{
                    'item_id': 'opening:0', 'key': 'opening-0', 'output_range': [0, 50],
                    'join_audio_relative_s': 0.0, 'wav_path': str(owav), 'wav_sha256': sha(owav),
                    'strip_path': str(opng), 'strip_sha256': sha(opng),
                }],
            })
            with redirect_stdout(StringIO()):
                self.assertEqual(sr.main(['plan', '--stage', 'stage6', '--run', str(run)]), 0)
            s6_plan_p = sr._plan_path_for('stage6', run=run, probe_dir=None, round_idx=0)
            s6_rec = sr.record_results(s6_plan_p, [{
                'task_id': 'opening-0',
                'payload': {
                    'item_id': 'opening:0', 'audio_observed': True, 'opening_packaging_absent': True,
                    'speech_release_intact': True, 'next_onset_intact': True,
                    'picture_continuity_checked': True, 'subtitle_audio_correspondence': True,
                    'residual_interpretation': False, 'verified_content': 'speech',
                    'issues': [], 'reason': '开场即现场正文',
                },
            }])
            self.assertTrue(s6_rec['ok'] and s6_rec['finalized'])
            self.assertTrue(sr.verify_plan(s6_plan_p)['ok'])


if __name__ == '__main__':
    unittest.main()
