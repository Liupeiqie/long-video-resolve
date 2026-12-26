# coding: utf-8
"""Offline fixtures exercise real subprocesses; no video/Resolve project is touched."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from course_runner import Runner, atomic, preflight
from course_plan import make_edit, mapped_caption
from subtitles import Cue
from test_speech_junctions import scenario
from speech_junctions import check, artifact


class RunnerTests(unittest.TestCase):
    def fixture(self, root, fail=False):
        video=root/'source';video.write_bytes(b'source fixture')
        course=root/'course.json';atomic(course,{'source':{'path':str(video),'identity':{}},'srt':'fixture'})
        graph={'scene_scan':[],'audio_analysis':[],'resolve_01':['scene_scan'],
               'decisions':['audio_analysis','resolve_01'],'resolve_02':['decisions'],
               'resolve_03':['resolve_02'],'anchors':['resolve_02'],'readback':['anchors','resolve_03'],'finish_check':['readback']}
        stages=[]
        for name,needs in graph.items():
            out=str(root/(name+'.json'));counter=str(root/(name+'.count'))
            code='from pathlib import Path; p=Path(__import__("sys").argv[1]); c=Path(__import__("sys").argv[2]); n=int(c.read_text())+1 if c.exists() else 1; c.write_text(str(n)); '
            if fail and name=='decisions':code+='assert n>1, "simulated interruption"; '
            code+='p.write_text("{}")'
            stages.append({'id':name,'needs':needs,'kind':'file','attempts':1,'argv':['{python}','-c',code,out,counter],'outputs':[out]})
        return course,{'python':sys.executable,'required_modules':[],'models':[],'stages':stages}

    def execute(self, course, config, run, resume=False):
        with patch('course_runner.preflight',return_value={'source':'fixture'}):
            return Runner(course,config,run,resume,True).execute()

    def test_cache_hit_and_machine_time(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);c,config=self.fixture(p);run=p/'run'
            first=self.execute(c,config,run);second=self.execute(c,config,run,True)
            self.assertEqual(second['status'],'offline-verified');self.assertFalse(second['final_pass'])
            self.assertTrue(all((p/(x['id']+'.count')).read_text()=='1' for x in config['stages']))
            self.assertTrue(all(x['attempts'][-1]['status']=='cache-hit' for x in second['stages'].values()))
            self.assertTrue(all('seconds' in x['attempts'][-1] and x['attempts'][-1]['exit_code']==0 for x in second['stages'].values()))
            self.assertGreater(second['invocations'][-1]['machine_wall_seconds'],0)

    def test_resume_retries_only_failed_stage_and_downstream(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);c,config=self.fixture(p,True);run=p/'run'
            with self.assertRaises(ValueError):self.execute(c,config,run)
            self.assertFalse((p/'resolve_02.json').exists())
            final=self.execute(c,config,run,True)
            self.assertEqual((p/'decisions.count').read_text(),'2')
            self.assertEqual((p/'scene_scan.count').read_text(),'1')
            self.assertEqual((p/'audio_analysis.count').read_text(),'1')
            self.assertEqual(final['stages']['decisions']['attempts'][0]['exit_code'],1)

    def test_missing_cached_output_reruns_stage(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);c,config=self.fixture(p);run=p/'run';self.execute(c,config,run)
            (p/'audio_analysis.json').unlink();self.execute(c,config,run,True)
            self.assertEqual((p/'audio_analysis.count').read_text(),'2')

    def test_concurrent_stages_copy_on_publish_no_dict_race(self):
        # Stress concurrent stage execution + state.json serialization to catch dict mutation races.
        with tempfile.TemporaryDirectory() as d:
            for iteration in range(8):
                p=Path(d)/f'iter_{iteration}';p.mkdir()
                c,config=self.fixture(p)
                run=p/'run'
                state=self.execute(c,config,run)
                self.assertEqual(state['status'],'offline-verified')
                for s in state['stages'].values():
                    last=s['attempts'][-1]
                    self.assertEqual(last['status'],'passed')
                    self.assertIn('seconds',last)

    def test_wrong_dependency_order_rejected_before_compute(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);c,config=self.fixture(p);config['stages'][2]['needs']=[]
            with patch('course_runner.preflight') as probe,self.assertRaisesRegex(ValueError,'Wrong stage order'):
                Runner(c,config,p/'run',offline=True).execute()
            probe.assert_not_called()

    def test_missing_module_fails_before_source_hash(self):
        with patch('course_runner.shutil.which',return_value='binary'),patch('course_runner.subprocess.run') as command:
            command.return_value.returncode=1
            with self.assertRaisesRegex(ValueError,'Missing/unusable module'):
                preflight('unused',{'python':sys.executable,'required_modules':['missing_fixture_module'],'models':[]},True)

    def test_live_dependency_preflight_does_not_require_active_resolve(self):
        manifest = {'source':{'rate':'25','frames':100}, 'srt':'fixture.srt',
                    'timelines':{'01':'source','02':'rough','03':'aux'}}
        with patch('course_runner.shutil.which', return_value='binary'), \
                patch('course_runner.subprocess.run') as command, \
                patch('setup_env.check_provider_config', return_value={'ready': True}), \
                patch('setup_env.check_package_integrity', return_value={'ok': True, 'missing': [], 'modified': []}), \
                patch('course_runner.load', return_value=manifest), \
                patch('course_runner.check_source', return_value=[]), \
                patch('course_runner.frame_cues'), patch('course_runner.sha', return_value='fixture'), \
                patch('resolve_course.sdk', side_effect=AssertionError('Do not connect during dependency preflight')):
            command.return_value.returncode = 0
            preflight('course.json', {'python':sys.executable,'required_modules':[],'models':[]})
            imported = [call.args[0][-1] for call in command.call_args_list if '-c' in call.args[0]]
            self.assertNotIn('DaVinciResolveScript', imported)

    def test_missing_sdk_dependency_is_failure_not_temporary_pause(self):
        from course_runner import failure_status
        with patch('course_runner.shutil.which', return_value='binary'), \
                patch('course_runner.subprocess.run') as command, \
                patch('setup_env.check_provider_config', return_value={'ready': True}), \
                patch('setup_env.check_package_integrity', return_value={'ok': True, 'missing': [], 'modified': []}):
            command.return_value.returncode = 1
            with self.assertRaisesRegex(ValueError, 'Missing/unusable module opentimelineio') as error:
                preflight('unused', {'python':sys.executable,'required_modules':['opentimelineio'],'models':[]})
            self.assertEqual(failure_status(error.exception), 'failed')

    def test_disconnected_sdk_is_resumable_without_claiming_user_stop(self):
        import types
        from resolve_course import sdk, ResolveWritePaused
        from course_runner import failure_status
        fake = types.ModuleType('DaVinciResolveScript')
        fake.scriptapp = lambda name: None
        with patch.dict(sys.modules, {'DaVinciResolveScript':fake}):
            with self.assertRaises(ResolveWritePaused) as error:
                sdk()
            self.assertEqual(failure_status(error.exception), 'paused-resolve')
            self.assertNotIn('用户', str(error.exception))

    def test_unreadable_session_is_detected_in_sdk_worker(self):
        from unittest.mock import Mock
        from resolve_course import ResolveWritePaused, sdk_manager
        for version, manager in ((None, Mock()), ([21, 2], None)):
            with self.subTest(version=version, manager_available=manager is not None):
                session = Mock()
                session.GetVersion.return_value = version
                session.GetProjectManager.return_value = manager
                with patch('resolve_course.sdk', return_value=session), self.assertRaises(ResolveWritePaused) as error:
                    sdk_manager()
                self.assertTrue(error.exception.retryable)

    def test_sdk_timeout_records_unknown_write_and_owner_reconciles_before_reuse(self):
        from resolve_course import ResolveWritePaused
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); course, config = self.fixture(root)
            runner = Runner(course,config,root/'run')
            step = next(s for s in config['stages'] if s['id']=='resolve_01')
            fence = root/'fence.json'
            code = ('import json, os, time; from pathlib import Path; p=Path(os.environ["LV_RESOLVE_PROGRESS"]); '
                    'q=p.with_suffix(".tmp"); '
                    'q.write_text(json.dumps(dict(operation="save-project", mutates=True, started=time.monotonic()))); '
                    'q.replace(p); time.sleep(15)')
            from os import environ
            with patch('course_runner.sdk_uncertainty_path',return_value=fence), \
                    patch('course_runner.SDK_CALL_LIMITS',{'save-project':0.35}):
                with self.assertRaisesRegex(ResolveWritePaused,'save-project'):
                    runner.sdk_command([sys.executable,'-c',code],step,'same-input',dict(environ),
                                       phase='reconcile',timeout=4)
                self.assertEqual(json.loads(fence.read_bytes())['input_fingerprint'],'same-input')
                second = Runner(course,config,root/'other')
                with patch.object(second,'reconcile') as rejected, self.assertRaisesRegex(ResolveWritePaused,'待核对'):
                    second.recover_sdk()
                rejected.assert_not_called()
                with patch.object(runner,'key',return_value='same-input'), \
                        patch.object(runner,'reconcile',side_effect=ValueError('ambiguous')) as check:
                    with self.assertRaisesRegex(ResolveWritePaused,'ambiguous'):
                        runner.recover_sdk()
                    self.assertTrue(fence.is_file())
                    check.side_effect = None
                    check.return_value = False  # Adapter proved the missing operation can be safely applied.
                    runner.recover_sdk()
                    self.assertTrue(check.call_args.kwargs['recovering'])
                self.assertFalse(fence.exists())

    def test_connection_timeout_leaves_no_mutation_fence(self):
        from os import environ
        from resolve_course import ResolveWritePaused
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);course,config=self.fixture(root);runner=Runner(course,config,root/'run')
            fence=root/'fence.json'
            with patch('course_runner.sdk_uncertainty_path',return_value=fence), self.assertRaises(ResolveWritePaused):
                runner.sdk_command([sys.executable,'-c','import time; time.sleep(15)'],
                                   {'id':'resolve_01'},'fixture',dict(environ),phase='probe',timeout=0.15)
            self.assertFalse(fence.exists())

    def test_explicit_disconnect_after_write_still_requires_readback(self):
        from os import environ
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);course,config=self.fixture(root);runner=Runner(course,config,root/'run')
            fence=root/'fence.json'
            child = ('import json, os, time; from pathlib import Path; '
                     'Path(os.environ["LV_RESOLVE_PROGRESS"]).write_text(json.dumps('
                     'dict(operation="stage-write", mutates=True, started=time.monotonic()))); raise SystemExit(77)')
            with patch('course_runner.sdk_uncertainty_path',return_value=fence):
                result=runner.sdk_command([sys.executable,'-c',child],{'id':'anchors'},'fixture',dict(environ),
                                          phase='reconcile',timeout=3)
            self.assertEqual(result.returncode,77)
            self.assertEqual(json.loads(fence.read_bytes())['stage'],'anchors')

    def test_temporarily_disconnected_stage_retries_in_same_run(self):
        from resolve_course import ResolveWritePaused
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);course,config=self.fixture(root);runner=Runner(course,config,root/'run')
            from contextlib import nullcontext
            with patch('course_runner.run_lock',side_effect=lambda *a,**k:nullcontext()), \
                    patch('course_runner.time.sleep'), \
                    patch.object(runner,'_stage',side_effect=[ResolveWritePaused('disconnect',retryable=True),'ok']) as stage:
                self.assertEqual(runner.stage({'id':'resolve_01','kind':'sdk'}),'ok')
                self.assertEqual(stage.call_count,2)

    def test_untitled_project_is_not_saved_or_switched(self):
        from unittest.mock import Mock
        from resolve_course import ResolveWritePaused, select_project
        with tempfile.TemporaryDirectory() as d:
            manager=Mock()
            project=manager.GetCurrentProject.return_value
            project.GetName.return_value='Untitled Project'
            project.IsRenderingInProgress.return_value=False
            with patch('resolve_course.sdk_uncertainty_path',return_value=Path(d)/'fence'), \
                    self.assertRaisesRegex(ResolveWritePaused,'未命名工程'):
                select_project(manager,'course','bound-id')
            manager.SaveProject.assert_not_called()
            manager.LoadProject.assert_not_called()

    def test_same_project_name_does_not_override_registered_identity(self):
        from unittest.mock import Mock
        from resolve_course import select_project
        manager=Mock()
        current=manager.GetCurrentProject.return_value
        current.GetName.return_value='course'
        current.GetUniqueId.return_value='another-id'
        with self.assertRaisesRegex(ValueError,'registered-id.*another-id'):
            select_project(manager,'course','registered-id')
        manager.SaveProject.assert_not_called()
        manager.LoadProject.assert_not_called()
        manager.CreateProject.assert_not_called()

    def test_unknown_sdk_outcome_cannot_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);c,config=self.fixture(p);r=Runner(c,config,p/'run',offline=True)
            with self.assertRaisesRegex(ValueError,'reconcile_argv'):r.reconcile({},'key',{})

    def test_reconcile_requires_current_input_fingerprint(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);c,config=self.fixture(p);r=Runner(c,config,p/'run',offline=True)
            with patch.object(r,'sdk_command') as cmd:
                cmd.return_value.returncode=0;cmd.return_value.stdout=json.dumps({'complete':True,'input_fingerprint':'old'})
                with self.assertRaisesRegex(ValueError,'input_fingerprint'):r.reconcile({'reconcile_argv':['fixture']},'new',{})


class RuleTests(unittest.TestCase):
    def test_cue_id_normalized_and_intro_no_negative_time(self):
        cue=Cue(' 1 ',1,41,(' 原字  不改 ',))
        mapped=mapped_caption(cue,0,2,50)
        self.assertEqual((mapped.id,mapped.start,mapped.end,mapped.lines),('1',0,40,cue.lines))
        with self.assertRaises(ValueError):mapped_caption(cue,-1,2,50)

    def test_packaged_excerpt_intro_deleted_with_caption_archived(self):
        m,s,d,c=scenario('pause');d['turns']=[dict(start=0,end=150,speaker='lecturer',actual_speakers=['lecturer'],
            picture_subjects=['lecturer'],voice_tracks=['none'],lip_sync_subjects=['none'],purpose='packaged_intro',
            action='delete',reason='packaged excerpt with music',packaging_confirmed=True,main_course_speech=False,
            packaged_excerpt_or_music=True,protected=False,interaction=False,conflict=False,overlap=False,
            evidence={'audio':'fixture','picture':'fixture','semantic':'fixture'},intro_boundary_ref='intro'),
            dict(start=150,end=1000,speaker='lecturer',actual_speakers=['lecturer'],picture_subjects=['lecturer'],
                 voice_tracks=['lecturer'],lip_sync_subjects=['lecturer'],purpose='speech',action='keep',reason='main course')]
        c=[Cue('1',0,2000,('包装摘录',)),Cue('2',3000,5000,(' 保留  原文 ',))]
        with patch('edit_finish.artifact',return_value=dict(confirmed=True,evidence_ref='fixture',reviewed_range=[0,200],
                frame_accurate=True,first_retained_frame=150,last_packaging_frame=149,first_required_audio_frame=150,
                retained_opening_role='host',host_intro_and_gifts_preserved=True,packaging_absent_after_cut=True)):
            edit,caps=make_edit(m,s,d,c)
        self.assertEqual(edit['deleted'],[[0,150]]);self.assertEqual(caps[0].start,0)
        self.assertEqual(caps[0].lines,(' 保留  原文 ',));self.assertEqual(edit['archived_deleted_cues'][0]['cue_id'],'1')
        self.assertEqual(sum(b-a for a,b,_,_ in edit['retained']),edit['frames'])

    def test_joint_machine_evidence_does_not_claim_human_hearing(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);m,s,b,c=scenario('tail');b.update(baseline_fingerprint='fixture',review_mode='machine',evidence_files={})
            kinds={'a':'subtitle_audio_alignment','l':'machine_audio_review','r':'role_match_review',
                   'p':'continuous_picture_review','s':'semantic_review','raw':'raw_audio_analysis'}
            for ref,kind in kinds.items():
                data={'baseline_fingerprint':'fixture','evidence_ref':'offline-fixture','reviewed_range':[0,1000],
                      'subtitle_audio_matched':True,'confirmed':True,'method':'joint_machine_review','model':'fixture',
                      'observed_at':'fixture','boundary_certain':True,'last_word_and_release_preserved':True,
                      'actual_substantive_end_frame':350,'tail_nonsemantic_confirmed':True,
                      'subtitle_ref':'a','raw_audio_ref':'raw','voiceprint_ref':'r','continuous_picture_ref':'p','semantic_ref':'s'}
                f=p/(ref+'.json');atomic(f,data)
                from course_plan import sha
                b['evidence_files'][ref]={'kind':kind,'baseline_fingerprint':'fixture','path':str(f),'sha256':sha(f)}
            b['speech_junctions'][0].update(alignment_ref='a',listening_ref='l',role_match_ref='r',picture_ref='p',semantic_ref='s')
            edit,_=make_edit(m,s,b,c)
            self.assertTrue(edit['human_review_pending']);self.assertEqual(edit['speech_junctions_verified'][0]['review_mode'],'machine')
            b['evidence_files'].pop('raw')
            with self.assertRaises(ValueError):make_edit(m,s,b,c)


class MachineReceiptTests(unittest.TestCase):
    def test_export_machine_gate_rechecks_live_without_claiming_final(self):
        from resolve_revision import verify_machine_receipt
        report=dict(mechanical_structure_pass=True,content_evidence_pass=True,safe_deletions_verified=True,
            speech_boundary_policy_verified=True,live_readback_verified=True,project_id='p',timeline_id='t',
            candidate_fingerprint='fresh',actual_listening_pass=False,final_content_pass=False)
        with patch('resolve_revision.read_live',return_value={}),patch('resolve_revision.fingerprint',return_value='fresh'):
            self.assertTrue(verify_machine_receipt(report));self.assertFalse(report['final_content_pass'])
        with patch('resolve_revision.read_live',return_value={}),patch('resolve_revision.fingerprint',return_value='changed'):
            with self.assertRaisesRegex(ValueError,'timeline_changed'):verify_machine_receipt(report)
        report['content_evidence_pass']=False
        with self.assertRaisesRegex(ValueError,'machine_acceptance'):verify_machine_receipt(report)


class PendingReviewTests(unittest.TestCase):
    def test_retained_uncertain_regions_do_not_wait_or_claim_final(self):
        from resolve_revision import verify_machine_receipt
        report=dict(mechanical_structure_pass=True,content_evidence_pass=False,safe_deletions_verified=True,
            speech_boundary_policy_verified=True,live_readback_verified=True,project_id='p',timeline_id='t',
            candidate_fingerprint='fresh',final_content_pass=False,errors={'content_evidence':['unresolved_review_turns']})
        with patch('resolve_revision.read_live',return_value={}),patch('resolve_revision.fingerprint',return_value='fresh'):
            self.assertTrue(verify_machine_receipt(report));self.assertFalse(report['final_content_pass'])


if __name__=='__main__':unittest.main()
