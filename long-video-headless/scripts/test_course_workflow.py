"""Rough-cut routing and evidence contracts with synthetic inputs only."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from course_plan import caption_frame_map, course_run_directory, load, sha
from course_runner import Runner, ReviewPending, batch_status, execute_courses, intake_courses
from course_workflow import compile_decisions, profile, source_merge, write
from resolve_course import AUX_AUDIO_POLICY, ResolveWritePaused, anchor_marker
from resolve_revision import fingerprint, predicted, validate
from resolve_safety import REGION
from scene_detection import identity
from subtitles import Cue, parse, serialize


class CourseWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def make_course(self, name):
        video = self.root/(name+'.mp4')
        video.write_bytes(name.encode())
        course = self.root/(name+'.json')
        write(course, {'source':{'path':str(video)}, 'srt':name+'.srt',
                       'root':str(self.root/(name+'-project')), 'content':'演讲'})
        return course

    def test_default_branches_and_priority(self):
        course = self.make_course('course')
        absent = profile(course, 'absent', 2)
        stages = {s['id']:s for s in absent['stages']}
        self.assertNotIn('audio_analysis', stages)
        self.assertNotIn('faster_whisper', absent['required_modules'])
        self.assertIn('--no-interpretation', stages['decisions']['argv'])
        self.assertIn('rough_delivery', stages['resolve_03']['needs'])
        self.assertNotIn('subtitle_merge', stages)
        self.assertEqual(set(stages['rough_delivery']['needs']), {'finish_check', 'anchors', 'decisions'})
        self.assertNotIn('subtitle_merge', stages['finish_check']['needs'])
        self.assertNotIn('resolve_03', stages['readback']['needs'])
        for mode in ('present', 'unknown'):
            with self.subTest(mode=mode):
                cfg = profile(course, mode)
                self.assertTrue(any(s['id']=='audio_analysis' for s in cfg['stages']))
                self.assertIn('faster_whisper', cfg['required_modules'])


    def test_isolated_courses_resume_only_missing_review_and_its_dependents(self):
        script = ('import json, sys; from pathlib import Path; '
                  'p=Path(sys.argv[1]); p.write_text(json.dumps({"stage":sys.argv[2], '
                  '"finish_catalog":{"joins":[{"id":"join:49","frame":49}]}}))')
        jobs = []
        for name in ('一', '二'):
            course = self.make_course(name)
            run = self.root/name
            config = profile(course, 'absent', 2)
            for step in config['stages']:
                step.pop('reconcile_argv', None)
                step['kind'] = 'file'
                step['argv'] = ['{python}', '-c', script, step['outputs'][0], step['id']]
                step['outputs'] = step['outputs'][:1]
                step['evidence_inputs'] = []
            job = Runner(course, config, run, offline=True)
            reviews = run/'reviews'
            reviews.mkdir()
            for name in ('scenes','decisions','anchors','finish'):
                if run.name != '二' or name != 'finish':
                    write(reviews/(name+'.json'), {})
            jobs.append(job)
        with patch('course_runner.preflight', return_value={}):
            first, second = execute_courses(jobs)
            self.assertEqual(first['status'], 'offline-verified')
            self.assertEqual(second['status'], 'needs-agent')
            self.assertEqual(second['requests'][0]['stage'], 'finish_check')
            self.assertEqual(second['requests'][0]['frame_locations'][0]['preview'], [{'id':'join:49','frame':49}])
            self.assertFalse((jobs[1].run/'rough-delivery.json').exists())
            write(jobs[1].run/'reviews/finish.json', {})
            jobs[1].resume = True
            resumed, = execute_courses(jobs[1:])
        self.assertEqual(resumed['status'], 'offline-verified')
        state = jobs[1].state['stages']
        for stage in ('scene_scan','resolve_01','resolve_02','anchors'):
            self.assertEqual(state[stage]['attempts'][-1]['status'], 'cache-hit', (stage,state[stage]))
        self.assertLessEqual(state['rough_delivery']['attempts'][0]['end'],
                             state['resolve_03']['attempts'][0]['start'])

    def test_pending_reports_give_local_frames_and_resume_argv(self):
        for stage, filename, field, row in (
            ('residual_review', 'residual-report.json', 'repeat',
             {'source_frames':[200,230], 'timeline_frames':[50,80], 'outcome':'repeat'}),
            ('picture_plan', 'short-picture-pending.json', 'candidates',
             {'source_ranges':[[230,241]], 'output_range':[80,91], 'audio_uncertain':True}),
        ):
            with self.subTest(stage=stage):
                course = self.make_course(stage)
                job = Runner(course, profile(course, 'present'), course_run_directory(load(course)))
                report = job.run/filename
                write(report, {field:[row]})

                def advance(steps, files, sdk):
                    # The only exercised stage asks for local evidence.
                    return Runner.advance(job, [{'id':stage, 'kind':'file'}], files, sdk)

                with patch('course_runner.preflight', return_value={}), patch.object(job, 'advance', side_effect=advance), \
                        patch.object(job, 'stage', side_effect=ReviewPending(report)):
                    result, = execute_courses([job])
                self.assertEqual(result['status'], 'needs-evidence')
                self.assertEqual(result['blocking_stage'], stage)
                self.assertEqual(result['next_action'], 'resolve-evidence')
                self.assertEqual(result['requests'][0]['frame_locations'][0]['preview'], [row])
                self.assertEqual(result['resume_argv'][2:], ['--course', str(course.resolve()), '--run', str(job.run),
                                                            '--interpretation', 'present', '--category', 'speech', '--subprofile', 'speech.interpreted', '--resume'])
                self.assertEqual(load(job.state_path)['requests'], result['requests'])
                self.assertEqual(batch_status([result]), ('in-progress', 76))

    def test_each_course_must_pass_both_receipts(self):
        jobs = []
        for name in ('演讲', '问答'):
            course = self.make_course(name)
            job = Runner(course, profile(course, 'absent', batch_size=2), course_run_directory(load(course)))
            write(job.run/'finish-report.json', {'final_pass':True, 'live_readback_verified':True,
                'project_id':'p', 'timeline_id':name+'02', 'candidate_fingerprint':name+'fingerprint'})
            write(job.run/'rough-delivery.json', {'completion_state':'autonomous-pass',
                'timeline_id':name+'02', 'candidate_fingerprint':name+'fingerprint'})
            write(job.run/'01.sdk.json', {'timeline_id':name+'01', 'project_id':'p',
                                         'fingerprint':name+'01-fingerprint'})
            write(job.run/'scenes.json', {'shots':[{'start':0,'end':10,
                                                  'class':'lecturer' if name=='演讲' else 'audience'}]})
            write(job.run/'edit.json', {'confirmed_interpretation_ranges':[] if name=='演讲' else [[0,10]]})
            write(job.run/'03.receipt.json', {'status':'no-audience-or-inserts'})
            jobs.append(job)
        def actual(project_id,timeline_id):
            return {'fingerprint':'auxiliary' if timeline_id=='问答03' else timeline_id[:-2]+'fingerprint'}
        with patch('course_runner.preflight', return_value={}), patch.object(Runner, 'advance', return_value=[]), patch('resolve_revision.read_live',side_effect=actual):
            lecture, qa = execute_courses(jobs)
            self.assertEqual(lecture['status'], 'delivered')
            self.assertEqual(qa['status'], 'failed')
            self.assertEqual(batch_status([lecture, qa]), ('failed', 1))
            lecture_state = jobs[0].state_path.read_bytes()
            write(jobs[1].run/'03.receipt.json', {'status':'structural-pass', 'project_id':'p',
                'timeline_id':'问答03', 'parent_timeline_id':'问答01', 'fingerprint':'auxiliary',
                'parent_fingerprint':'问答01-fingerprint','scene_sha256':sha(jobs[1].run/'scenes.json'),
                'audio_policy':AUX_AUDIO_POLICY,'source_ranges':[[0,10,2]],
                'layout_policy':'packed-assets-v1','assets':__import__('resolve_course').auxiliary_layout([[0,10,2]])})
            qa_job = Runner(jobs[1].course, profile(jobs[1].course, 'absent'), jobs[1].run, resume=True)
            new_qa, = execute_courses([qa_job])
        self.assertEqual(new_qa['auxiliary']['status'], 'structural-pass')
        argv=qa_job.config['stages'][0]['argv']
        self.assertEqual(argv[argv.index('--workers')+1],'4')
        self.assertEqual(qa_job.scene_workers,4)
        self.assertEqual(batch_status([lecture, new_qa]), ('delivered', 0))
        self.assertEqual(jobs[0].state_path.read_bytes(), lecture_state)

    def test_batch_exit_distinguishes_paused_and_review_work(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from course_runner import main

        course = self.make_course('input')
        args = ['course_runner.py', '--course', str(course), '--run', str(course_run_directory(load(course)))]
        for status, expected in (('delivered', 0), ('needs-agent', 76), ('needs-evidence', 76),
                                 ('paused-resolve', 75), ('failed', 1)):
            with self.subTest(status=status):
                output = StringIO()
                with patch.object(sys, 'argv', args), redirect_stdout(output), \
                        patch('course_runner.lock_course_content'), \
                        patch('course_runner.execute_courses', return_value=[{'status':status}]):
                    self.assertEqual(main(), expected)
                self.assertEqual(json.loads(output.getvalue())['courses'], [{'status':status, 'clip':1}])

    def test_merge_reuses_actual_region_and_point_anchors(self):
        run = self.root
        (run/'reviews').mkdir()
        write(run/'reviews/anchors.json', {})
        path = run/'edited.srt'
        write(path, serialize([Cue('1',100,300,('甲  … ',)), Cue('2',320,400,('乙。',)),
                               Cue('3',800,1000,('丙',))]))
        snapshot = run/'anchored.sdk.json'
        marker = anchor_marker({'frame':12, 'kind':'no_subtitle_interaction', 'name':'互动',
                                'evidence':'fixture', 'event_id':'exchange', 'duration':5}, 50)
        self.assertEqual(marker['customData'], REGION+'exchange')
        write(snapshot, {'timeline_id':'test', 'fingerprint':'test', 'settings':{'timelineFrameRate':'25'},
                         'markers':{'12':marker, '8':{'customData':'long-video-resolve:anchor:change'}}})
        def group(*ids):
            return {'cue_ids':list(ids), 'sentence_reviewed':True}
        plan = {'srt_sha256':sha(path), 'anchor_review_sha256':sha(run/'reviews/anchors.json'),
                'groups':[group('1'),group('2'),group('3')], 'speakers_by_cue':dict.fromkeys('123','lecturer')}
        output, receipt = source_merge(run, snapshot, plan)
        self.assertEqual([c.lines for c in parse(output).cues], [('甲  … ',),('乙。',),('丙',)])
        self.assertEqual(receipt['plan']['merge_constraints']['protected_ranges_ms'], [[480,680]])
        for groups in ([group('1','2'),group('3')], [group('1'),group('2','3')]):
            with self.assertRaisesRegex(ValueError, '合并边界检查失败'):
                source_merge(run, snapshot, {**plan, 'groups':groups})


    def test_fade_captions_share_available_window_without_losing_a_cue(self):
        self.assertEqual(caption_frame_map([(10,30),(32,55),(60,90)], [[0,36]], [[0,36]], 90),
                         [(0,0,10),(1,10,20),(2,24,54)])
        with self.assertRaisesRegex(ValueError, 'No room'):
            caption_frame_map([(10,30)], [[0,36]], [[0,36]], 0)

    def test_fade_bound_to_real_caption_compiler_and_independent_readback(self):
        root = self.root
        (root/'reviews').mkdir()
        video = root/'fixture.mp4'
        video.write_bytes(b'fixture')
        srt = root/'source.srt'
        write(srt, serialize([Cue('1',200,800,('原文一 ',)), Cue('2',800,1600,('原文二',))]))
        course = root/'course.json'
        write(course, {'source':{'path':str(video), 'identity':identity(video), 'rate':'25', 'frames':250},
                       'srt':str(srt), 'srt_sha256':sha(srt)})
        scenes = root/'scenes.json'
        write(scenes, {'course_sha256':sha(course),'shots':[{'start':0,'end':250,'class':'lecturer'}]})
        row = {'track':1,'start':0,'end':250,'src':0,'path':str(video),'name':'fixture.mp4'}
        route = {'track_mapping':{'1':{'channel_idx':[1,2],'mute':False}}}
        original = {'provenance':'resolve-sdk-live','start':0,'end':250,'timeline_id':'fixture-01','project_id':'fixture',
                    'settings':{'timelineFrameRate':'25'},'sources':{str(video):identity(video)},'markers':{},
                    'track_meta':{'audio':[{'subtype':'stereo'}]},
                    'tracks':{'video':[{**row,'audio_links':[[0,250]]}],
                              'audio':[{**row,'channel_mapping':route}],
                              'subtitle':[{'track':1,'start':5,'end':20,'name':'原文一 '},
                                          {'track':1,'start':20,'end':40,'name':'原文二'}]}}
        original['fingerprint'] = fingerprint(original)
        snapshot = root/'01.sdk.json'
        write(snapshot, original)
        proof = root/'proof.json'
        write(proof, {'baseline_fingerprint':original['fingerprint'],'reviewed_range':[0,30],
                      'confirmed':True,'evidence_ref':'fixture','source_fade_range':[0,25],
                      'first_stable_bright_frame':25,'stable_picture_verified':True,'frame_accurate':True})
        common = {'speaker':'lecturer','actual_speakers':['lecturer'],'picture_subjects':['lecturer'],
                  'voice_tracks':['unconfigured'],'lip_sync_subjects':['unconfigured'],'role_confirmed':True,
                  'reason':'synthetic fixture', **dict.fromkeys(('overlap','protected','conflict','interaction'),False)}
        review = {'baseline_fingerprint':original['fingerprint'], 'baseline_snapshot_sha256':sha(snapshot),
                  'scenes_sha256':sha(scenes),'review_mode':'machine','speech_boundary_policy':'subtitle-audio-junction-v1',
                  'evidence_files':{'fade':{'path':str(proof),'sha256':sha(proof), 'kind':'source_fade_review',
                                            'baseline_fingerprint':original['fingerprint']}},
                  'turns':[{**common,'start':0,'end':25,'action':'delete','purpose':'source_fade','source_fade_ref':'fade',
                            'evidence':dict.fromkeys(('audio','picture','semantic'),'fade')},
                           {**common,'start':25,'end':250,'action':'keep','purpose':'speech'}]}
        from test_edit_finish import evidence
        for ref, kind in (('gap-audio','raw_audio_analysis'), ('gap-picture','continuous_picture_review'),
                          ('gap-semantics','semantic_review')):
            evidence(review,root,ref,kind,dict(confirmed=True,evidence_ref='synthetic speech fixture',
                                              reviewed_range=[40,250]))
        evidence(review,root,'gap-keep','subtitle_gap_review',dict(confirmed=True,evidence_ref='fixture',
            source_frames=[40,250],reviewed_range=[40,250],subtitle_audio_matched=True,decision='keep',
            method='joint_machine_review',boundaries_verified=True,exception_type='substantive_speech',
            retained_content='Synthetic fixture includes speech after the final caption',
            audio_ref='gap-audio',picture_ref='gap-picture',semantic_ref='gap-semantics'))
        evidence(review,root,'actual-onset','raw_audio_analysis',dict(confirmed=True,evidence_ref='synthetic onset fixture',
            reviewed_range=[20,250],method='joint_machine_review',onset_verified=True,onset_is_estimate=False,
            onset_speaker='lecturer',lecturer_onset_frame=25,audible_speech_ranges=[[25,250]]))
        review['turns'][1]['onset_ref']='actual-onset'
        review['turns'][1]['gap_exception_ref'] = 'gap-keep'
        write(root/'reviews/decisions.json', review)
        compile_decisions(course, root, True)
        scope = load(root/'scope.json')
        candidate = predicted(original, scope)
        result = validate(original, candidate, scope)
        self.assertTrue(result['safe_deletions_verified'], result['errors'])
        self.assertEqual([(r['start'],r['end'],r['name']) for r in candidate['tracks']['subtitle']],
                         [(0,7,'原文一 '),(7,15,'原文二')])
        candidate['tracks']['subtitle'][0]['name'] = '损失'
        self.assertFalse(validate(original, candidate, scope)['mechanical_structure_pass'])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires local FFmpeg')
    def test_real_scene_scan_on_synthetic_clip_and_independent_intake_failure(self):
        root = self.root
        video = root/'fixture.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=blue:size=320x240:rate=25',
                        '-f','lavfi','-i','anullsrc=channel_layout=stereo:sample_rate=48000',
                        '-t','2','-c:v','libx264','-c:a','aac',str(video)], check=True, timeout=30)
        srt = root/'source.srt'
        write(srt, serialize([Cue('1',80,840,('测试',))]))
        intake = root/'intake.json'
        clip = {'date':'2026-01-02','date_reference':'fixture', 'place':'测试','institution':'测试',
                'title':'测试','content':'演讲','language':'蒙语','video':str(video),'srt':str(srt),
                'interpretation':'absent'}
        write(intake, {'root':str(root/'project'), 'clips':[{**clip,'part':1},
                       {**clip,'part':2,'video':str(root/'missing.mp4')}]})
        pairs, failures = intake_courses(intake)
        self.assertEqual([r['clip'] for r in failures], [2])
        (course, mode, _), = pairs
        self.assertEqual({p.name for p in course.parent.iterdir() if p.is_dir()},
                         {'xx资料', 'xx视频素材', 'xx音频素材', 'xx模版文件', 'xx经堂场景', '临时'})
        self.assertTrue((course.parent/'临时'/'字幕').is_dir())
        (course.parent/'xx资料').rename(course.parent/'资料')
        rerun_pairs, _ = intake_courses(intake)
        self.assertEqual(rerun_pairs,pairs)
        self.assertTrue((course.parent/'资料').is_dir())
        self.assertFalse((course.parent/'xx资料').exists())
        run = course_run_directory(load(course))
        runner = Runner(course, profile(course, mode), run)
        with patch('course_runner.preflight', return_value={'synthetic_fixture':True}):
            first = runner.execute()
        self.assertEqual(first['requests'][0]['stage'], 'scenes')
        scan = load(run/'scan.json')
        self.assertEqual(scan['source']['frames'], 50)
        self.assertEqual(scan['coverage'][0]['decoded'], 50)
        self.assertFalse((run/'speech.json').exists())


if __name__ == '__main__':
    unittest.main()
