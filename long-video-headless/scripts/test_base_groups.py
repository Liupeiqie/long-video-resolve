"""Two upload bases stay independent; no SDK, media or API is run."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest
import copy

import delivery_plan as d
from shared_black_group import make_change
from resolve_revision import fingerprint
import test_shared_base_workflow as legacy_workflow
from heygen_upload import validate_remote


class BaseGroups(unittest.TestCase):
    fixture=legacy_workflow.SharedBaseWorkflowTests.fixture

    def test_real_merge_classifies_only_failed_language_and_segments_each_group(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            course,run,inputs,review,source_review,dump,binding=self.fixture(Path(tmp),stack)
            r=d.load(review);review.write_text(__import__('json').dumps(r))
            measured=d.team_merge(course,run,*inputs['mn']);normal=d.team_merge(course,run,*inputs['it'])
            normal_data=d.bound_file(d.load(normal)['srt']).read_bytes()
            with patch('scene_detection.probe',side_effect=AssertionError('no scan or timing assets')):
                result=d.prepare_shared_padding(course,run,review,[Path(measured['path']),normal])
            self.assertEqual(result['base_groups']['original']['language_codes'],['it'])
            self.assertEqual(result['base_groups']['padded']['language_codes'],['mn'])
            self.assertEqual(d.load(d.bound_file(result['plan']))['schema'],1)
            self.assertEqual(d.prepare_shared_padding(course,run,review,[Path(measured['path']),normal])['plan'],result['plan'])
            with self.assertRaisesRegex(ValueError,'只有缺时语种'):
                d.team_merge(course,run,*inputs['it'],padding_plan_path=d.bound_file(result['plan']))
            padded=d.team_merge(course,run,*inputs['mn'],padding_plan_path=d.bound_file(result['plan']))
            chinese=d.prepare_source_merge(course,run,source_review)
            boundaries=dump('segments.json',{'binding':binding,'languages':['蒙古语','意大利语'],'natural_breaks':[]})
            original_plan=d.prepare_segments(course,run,boundaries,[normal],chinese)
            padded_plan=d.prepare_segments(course,run,boundaries,[padded],chinese,padding_plan_path=d.bound_file(result['plan']))
            self.assertEqual(d.load(original_plan)['frames'],500)
            self.assertGreater(d.load(padded_plan)['frames'],500)
            self.assertEqual(d.mov_plan_path(run,language='意大利语'),original_plan.resolve())
            self.assertEqual(d.mov_plan_path(run,language='蒙古语'),padded_plan.resolve())
            with self.assertRaisesRegex(ValueError,'指定 --base'):d.mov_plan_path(run)
            self.assertEqual(d.mov_plan_path(run,base='original'),original_plan.resolve())
            self.assertEqual(normal_data,d.bound_file(d.load(normal)['srt']).read_bytes())
            with self.assertRaisesRegex(ValueError,'禁止混入'):
                d.prepare_segments(course,run,boundaries,[normal,padded],chinese)

    def test_removed_strategy_parameters_are_rejected_before_any_padding_output(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            course,run,inputs,review,_,_,_=self.fixture(Path(tmp),stack)
            measured=d.team_merge(course,run,*inputs['mn']);ready=d.team_merge(course,run,*inputs['it'])
            original=d.load(review)
            for key in ('base_policy','picture_reviews','retime_exclusions'):
                review.write_text(__import__('json').dumps({**original,key:'removed'}))
                with self.subTest(key=key),self.assertRaisesRegex(ValueError,'旧底板策略参数已停用'):
                    d.prepare_shared_padding(course,run,review,[Path(measured['path']),ready])
            self.assertFalse((run/'base-groups.json').exists())
            self.assertFalse((run/'shared-padding').exists())

    def test_speed_picture_schema_and_executable_modules_are_removed(self):
        import shared_padding as padding
        from copy import deepcopy
        binding={'source':'offline'}
        valid=padding.build_plan(binding,'25',100,[],cue_ranges={'1':[0,100]})
        obsolete=deepcopy(valid);obsolete.update(schema=2,policy='shared-lecture-timing-v2')
        obsolete['plan_sha256']=padding._digest({k:v for k,v in obsolete.items() if k!='plan_sha256'})
        with self.assertRaisesRegex(ValueError,'版本不符'):padding.validate_plan(obsolete)
        with self.assertRaisesRegex(ValueError,'版本不符'):padding.map_frame(obsolete,0)
        for name in ('shared_timing.py','shared_base_timing.py','shared_picture_review.py'):
            self.assertFalse((Path(__file__).parent/name).exists())

    def test_native_changes_only_move_existing_items_and_reuse_one_black_file(self):
        before={'project_id':'p','timeline_id':'t','name':'black','settings':{},'track_meta':{},
                'start':0,'end':100,'markers':{},'sources':{},'tracks':{k:[] for k in ('video','audio','subtitle')}}
        for kind in ('video','audio'):
            before['tracks'][kind]=[{'start':a,'end':b,'src':a,'path':'/offline/source.mp4','track':1,'name':'source'}
                                    for a,b in [(0,50),(50,80),(80,100)]]
        before['fingerprint']=fingerprint(before)
        plan={'entries':[{'before_frame':50,'frames':10},{'before_frame':80,'frames':5}]}
        change=make_change(before,plan,{'path':'/offline/black.mov','sha256':'mock'})
        self.assertEqual(change['after']['end'],115)
        added=[o['row'] for o in change['operations'] if o['op']=='add']
        self.assertTrue(all(r['path']=='/offline/black.mov' for r in added))
        self.assertFalse(any(o['op']=='delete' for o in change['operations']))
        self.assertEqual(sorted(int(f) for f in change['after']['markers']),[50,90])

    def test_native_cut_conflict_names_exact_local_scope(self):
        snapshot={'tracks':{'video':[{'start':0,'end':100,'track':1}],'audio':[],'subtitle':[]}}
        with self.assertRaisesRegex(ValueError,"'frame': 50"):
            make_change(snapshot,{'entries':[{'before_frame':50,'frames':10}]},{'path':'/offline/black.mov'})

    def test_protected_original_sound_is_exported_for_replacement_even_if_marked_keep(self):
        from aux_media import insert_catalog
        asset={'event_id':'event','asset_id':'中插001','kind':'insert','source_frames':[0,50]}
        review={'insert_actions':[{'event_id':'event','mode':'keep','confirmed':True,'reason':'完整笑声',
                                  'evidence_ref':'bound source audio','protected_audio_kind':'laughter'}]}
        with patch('aux_media.auxiliary_scene_ranges',return_value=[]),patch('aux_media.auxiliary_layout',return_value=[asset]):
            catalog,boundaries=insert_catalog({}, {'retained':[[0,100,0,1]]}, [],review)
        self.assertEqual(catalog[0]['mode'],'replace')
        self.assertEqual(len(boundaries),1)
        self.assertEqual(boundaries[0]['components'],['video','audio'])
        self.assertEqual(boundaries[0]['timeline_range'],[0,50])

    def test_background_flag_requires_actual_false_not_missing_or_true(self):
        intent={'media_key':'k','account':'a','workspace':'w','video_sha256':'s'}
        remote={**intent,'asset_id':'asset','proofread_project_id':'project','remote_verified':True,'evidence':'readback'}
        for value in (None,True,'false'):
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,'背景声'):
                validate_remote(intent,{**remote,'keep_background_sound':value})
        validate_remote(intent,{**remote,'keep_background_sound':False})


class GroupedCompletion(unittest.TestCase):
    def test_each_language_must_match_its_own_group_not_just_two_known_base_ids(self):
        state={'request':{'requested_languages':['mn','it'],'parallel_workers':1,'actual_groups':1},
               'jobs_id':'j','shared_padding':{'sha256':'padded'},'padding_languages':['mn'],'groups':{},
               'languages':{'mn':{'status':'complete','proof':{'base_id':'padded'}},
                            'it':{'status':'complete','proof':{'base_id':'original-axis02'}}}}
        correct=d._merge_jobs_summary(state,Path('/offline/jobs.json'))
        self.assertTrue(correct['all_complete']);self.assertTrue(correct['shared_base_consistent'])
        state['languages']['mn']['proof']['base_id']='original-axis02'
        state['languages']['it']['proof']['base_id']='padded'
        wrong=d._merge_jobs_summary(state,Path('/offline/jobs.json'))
        self.assertFalse(wrong['all_complete']);self.assertFalse(wrong['shared_base_consistent'])

class NativeGroupAssets(unittest.TestCase):
    def test_one_native_duplicate_and_one_black_asset_across_two_insertions_and_resume(self):
        from unittest.mock import Mock
        from shared_black_group import ensure
        with TemporaryDirectory() as tmp:
            root=Path(tmp);movie=root/'source.mp4';movie.write_bytes(b'mock source')
            source=Mock();source.GetUniqueId.return_value='source-id'
            target=Mock();target.GetUniqueId.return_value='target-id';target.GetName.return_value='二号｜补黑共用｜abcdefghijkl'
            source.DuplicateTimeline.return_value=target
            target.GetTrackCount.return_value=1;target.GetIsTrackEnabled.return_value=False
            source_snapshot={'project_id':'p','timeline_id':'source-id','name':'二号','start':0,'end':100,'settings':{},
                'track_meta':{},'markers':{},'sources':{},'tracks':{k:[] for k in ('video','audio','subtitle')}}
            for kind in ('video','audio'):
                source_snapshot['tracks'][kind]=[{'start':a,'end':b,'src':a,'path':str(movie),'track':1,'name':'source'} for a,b in [(0,50),(50,80),(80,100)]]
            source_snapshot['fingerprint']=fingerprint(source_snapshot)
            before=copy.deepcopy(source_snapshot);before.update(timeline_id='target-id',name=target.GetName());before['fingerprint']=fingerprint(before)
            binding={'fingerprint':source_snapshot['fingerprint']}
            padding={'plan_sha256':'abcdefghijkl123456','rate':'25','frames':115,
                     'entries':[{'before_frame':50,'frames':10},{'before_frame':80,'frames':5}]}
            black=root/'black.mov';black.write_bytes(b'mock black')
            manifest={'timelines':{'02':'二号'},'course':'课','resolution':[1920,1080]}
            manager,project=Mock(),Mock();seen=[]
            def writer(change,*args):
                after=copy.deepcopy(change['after'])
                for row in after['tracks']['audio']:
                    if row['path']==str(black.resolve()):row['channel_mapping']={'track_mapping':{'1':{'channel_idx':[1,2],'mute':False}}}
                seen.append(after);return after
            with patch('shared_black_group.get_timeline',side_effect=[None,target]),patch('shared_base._display'),\
                 patch('shared_base._track_states',return_value={'video':[True],'audio':[True]}),\
                 patch('shared_base.black_dependency',return_value=black) as asset,\
                 patch('shared_base._folder'),patch('shared_black_group.work_dependencies'),\
                 patch('shared_black_group.save_current'),patch('shared_black_group.apply_delta',side_effect=writer) as apply,\
                 patch('shared_black_group.collect',side_effect=lambda p,t:source_snapshot if t is source else (seen[-1] if seen else before)):
                first=ensure(manager,project,source,manifest,root,binding,padding)
                second=ensure(manager,project,source,manifest,root,binding,padding)
                self.assertEqual(first['receipt_path'],second['receipt_path'])
                self.assertEqual(asset.call_count,1);self.assertEqual(asset.call_args.args[1],10)
                self.assertEqual(source.DuplicateTimeline.call_count,1);self.assertEqual(apply.call_count,1)


if __name__=='__main__':unittest.main()
