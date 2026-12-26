"""Real merge/plan/segment pipeline on synthetic subtitles; no Resolve/media."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest
import copy

import delivery_plan as d
from shared_padding import validate_plan,map_frame
from merge_policy import language_policy,confirmed_profiles
from subtitles import Cue,serialize,parse,sha


class SharedBaseWorkflowTests(unittest.TestCase):
    def fixture(self,root,stack):
        def dump(name,obj):
            p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(obj));return p
        source=root/'source.srt';source.write_bytes(serialize([Cue('1',0,9000,('原文一',)),Cue('2',10000,19000,('原文二',))]))
        movie=root/'movie.mp4';movie.write_bytes(b'synthetic metadata, not media')
        binding={'source_srt_sha256':sha(source.read_bytes()),'fingerprint':'adopted-synthetic-02'}
        manifest={'root':str(root),'course':'测试课','content':'演讲','source':{'rate':'25','path':str(movie),'frames':500}}
        course=dump('course.json',manifest);run=root/'run';run.mkdir()
        scene=dump('run/scenes.json',{'course_sha256':d.sha(course),'shots':[{'start':0,'end':500}]})
        edit={'frames':500,'scenes_sha256':d.sha(scene)};dump('run/edit.json',edit)
        snap={'fingerprint':binding['fingerprint'],'markers':{'250':{'customData':'long-video-resolve:anchor:sentence'}},
              'tracks':{'video':[{'track':1,'start':0,'end':500,'src':0,'path':str(movie)}]}}
        stack.enter_context(patch('delivery_plan.context',return_value=(manifest,{},edit,snap,source,binding)))
        stack.enter_context(patch('delivery_plan.subtitle_boundaries',return_value=([250],[])))
        stack.enter_context(patch('delivery_plan._grouping_speech',return_value=([],[])))
        stack.enter_context(patch('delivery_plan._borrow_guard',return_value=lambda *a:None))
        stack.enter_context(patch('resolve_course.sdk',side_effect=AssertionError('no live SDK')))
        groups=[{'cue_ids':[str(i)],'sentence_reviewed':True,'voice_track':'lecturer','lip_sync_subject':'face'} for i in (1,2)]
        inputs={}
        for code,language,count in [('mn','蒙古语',150),('it','意大利语',20)]:
            target=root/(code+'.srt');target.write_bytes(serialize([Cue('1',0,9000,('a'*count,)),Cue('2',10000,19000,('b'*20,))]))
            team=dump(code+'-team.json',{'binding':binding,'status':'approved-final','version':'v1','language':language,'language_code':code,
                                        'srt':d.record(target)})
            review=dump(code+'-review.json',{'team_manifest_sha256':d.sha(team),'groups':groups,
                'merge_constraints':{'speakers_by_cue':{'1':'lecturer','2':'lecturer'},'protected_ranges_ms':[]}})
            inputs[code]=(team,review)
        dump('run/anchor-report.json',{'dialogue_mode_coverage_verified':True})
        point={'id':'end-1','frame':225,'binding':binding,'kind':'lecture_sentence_end','role':'lecturer','confirmed':True,
               'source_cue_ids':['1'],'evidence_ref':'synthetic confirmed complete lecture sentence'}
        review=dump('padding.json',{'binding':binding,'languages':['mn','it'],'safe_points':[point]})
        source_review=dump('source-review.json',{'binding':binding,'timing_reviewed':True,'evidence':'synthetic original source groups',
             'speakers_by_cue':{'1':'lecturer','2':'lecturer'},'groups':groups,'max_duration_ms':90000})
        return course,run,inputs,review,source_review,dump,binding

    def test_jobs_only_migrate_deficient_language_and_normal_proof_remains_adopted(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            course,run,inputs,review,source_review,dump,binding=self.fixture(Path(tmp),stack)
            measured=d.team_merge(course,run,*inputs['mn']);ready=d.team_merge(course,run,*inputs['it'])
            dispatch=dump('dispatch.json',{'binding':binding,'languages':{
                code:{'team':d.record(team),'review':d.record(rev)} for code,(team,rev) in inputs.items()}})
            d.merge_jobs_init(course,run,dispatch,languages=['mn','it'])
            def register(code,group,result,status):
                claim=d.merge_jobs_claim(course,run,group,group+'-agent',languages=[code])
                declaration=dump(code+'-'+status+'.json',{'language_code':code,'status':status,'claim_id':claim['claim_id']})
                return d.merge_jobs_record(course,run,group,group+'-agent',code,declaration,result,claim_id=claim['claim_id'])
            register('mn','pilot-mn',Path(measured['path']),'needs-shared-padding')
            register('it','group-1',ready,'ready')
            before=d.load(run/'merge-jobs.json')['languages']['it']
            planned=d.prepare_shared_padding(course,run,review,[Path(measured['path']),ready])
            path=d.bound_file(planned['plan']);state=d.merge_jobs_base(course,run,path)
            self.assertFalse(state['all_complete'])
            self.assertEqual(d.load(run/'merge-jobs.json')['languages']['it'],before)
            source_merge=d.prepare_source_merge(course,run,source_review)
            split=dump('split.json',{'binding':binding,'languages':['蒙古语','意大利语'],'natural_breaks':[]})
            original=d.prepare_segments(course,run,split,[ready],source_merge)
            self.assertEqual(d.load(original)['frames'],500)
            final=d.team_merge(course,run,*inputs['mn'],padding_plan_path=path)
            complete=register('mn','pilot-mn',final,'complete')
            self.assertTrue(complete['all_complete']);self.assertTrue(complete['shared_base_consistent'])
            self.assertTrue(d.merge_jobs_base(course,run,path)['all_complete'])
            padded=d.prepare_segments(course,run,split,[final],source_merge,padding_plan_path=path)
            self.assertEqual(d.load(padded)['frames'],550)
            self.assertEqual(d.mov_plan_path(run,language='意大利语'),original.resolve())
            self.assertEqual(d.mov_plan_path(run,language='蒙古语'),padded.resolve())

    def test_missing_language_cannot_publish_common_padding_plan(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            course,run,inputs,review,*_=self.fixture(Path(tmp),stack)
            measured=d.team_merge(course,run,*inputs['mn'])
            with self.assertRaisesRegex(ValueError,'全部语种'):d.prepare_shared_padding(course,run,review,[Path(measured['path'])])




    def test_no_deficit_does_not_read_new_context_or_prepare_media(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            course,run,inputs,review,_,dump,binding=self.fixture(Path(tmp),stack)
            team_path,review_path=inputs['mn'];team=d.load(team_path);target=d.bound_file(team['srt'])
            target.write_bytes(serialize([Cue('1',0,9000,('a'*20,)),Cue('2',10000,19000,('b'*20,))]))
            team['srt']=d.record(target);team_path.write_text(json.dumps(team));own=d.load(review_path)
            own['team_manifest_sha256']=d.sha(team_path);review_path.write_text(json.dumps(own))
            final=[d.team_merge(course,run,*inputs[code]) for code in ('mn','it')]
            with patch('scene_detection.probe',side_effect=AssertionError('unnecessary context work')):
                result=d.prepare_shared_padding(course,run,review,final)
            self.assertEqual(result['status'],'no-shared-padding-needed')
            self.assertIs(result['base_change_required'],False)

    def test_missing_safe_sentence_end_returns_agent_local_request(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            course,run,inputs,review,*_=self.fixture(Path(tmp),stack)
            measured=d.team_merge(course,run,*inputs['mn']);ready=d.team_merge(course,run,*inputs['it'])
            packet=d.load(review);packet['safe_points']=[];review.write_text(json.dumps(packet))
            result=d.prepare_shared_padding(course,run,review,[Path(measured['path']),ready])
            self.assertEqual(result['status'],'needs-padding-cut-review');self.assertEqual(result['source_cue_ids'],['1'])
            self.assertFalse((run/'active-shared-plan.json').exists())

    def test_base_versions_do_not_overwrite_previous_formal_segment_files(self):
        course={'root':'/offline','course':'课','content':'演讲'}
        from course_plan import delivery_name
        stem=delivery_name(course,ordinal=1)
        original={'stem':stem,'video':'/offline/临时/'+stem+'.mov','naming_policy':'course-content-part-language-v1','ordinal':1}
        newer={**original,'base_revision':'abcdef','video':'/offline/临时/共用底板/abcdef/'+stem+'.mov'}
        self.assertNotEqual(d.bottom_plate(course,original),d.bottom_plate(course,newer))

    def test_confirmed_locale_duration_override_does_not_change_other_languages(self):
        profiles=copy.deepcopy(confirmed_profiles());profiles['languages']['it']['check_duration_ms']=60000
        with patch('merge_policy.confirmed_profiles',return_value=profiles):
            self.assertEqual(language_policy('it')['check_duration_ms'],60000)
            self.assertEqual(language_policy('fr')['check_duration_ms'],120000)
            with self.assertRaisesRegex(ValueError,'冲突'):language_policy('it',{'check_duration_ms':150000})

    def test_active_new_base_does_not_orphan_existing_old_return_tasks(self):
        import heygen_return as returned
        with TemporaryDirectory() as tmp:
            root=Path(tmp);run=root/'run';run.mkdir();binding={'source':'synthetic'}
            old=run/'shared-segments.mov.json';old.write_text(json.dumps({'binding':binding,'segments':[{'ordinal':1}]}))
            new=run/'shared-segments.padding-abc.json';new.write_text(json.dumps({'binding':binding,'frames':999,'segments':[]}))
            (run/'active-shared-plan.json').write_text(json.dumps(d.record(new)))
            caption=run/'languages/蒙古语/v1/segments.mov.json';caption.parent.mkdir(parents=True)
            caption.write_text(json.dumps({'binding':binding,'shared_plan':d.record(old)}))
            request=root/'request.json';request.write_text(json.dumps({'language':'蒙古语','team_version':'v1','shared_plan_sha256':d.sha(old)}))
            with patch('heygen_return.context',return_value=({'root':str(root),'content':'演讲'},{},{},{},{},binding)),\
                 patch('heygen_return.registered_tasks',side_effect=RuntimeError('reached-registered-old-plan')) as selected:
                with self.assertRaisesRegex(RuntimeError,'reached-registered-old-plan'):
                    returned.receive(root/'course.json',run,request)
                self.assertEqual(selected.call_args.args[-1],old.resolve())


if __name__=='__main__':unittest.main()
