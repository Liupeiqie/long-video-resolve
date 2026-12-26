"""SRT-only failure recovery, configured rate floor and protected boundary tests."""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from fractions import Fraction
import unittest
from unittest.mock import patch
from regroup import regroup_failed
from merge_policy import language_policy,expected_duration,production_duration,verify_rate_floor
from subtitles import Cue,serialize,parse,merge,sha


def fixture():
    cues=[Cue('1',0,1000,('a'*100,)),Cue('2',2000,3000,('bb',)),
          Cue('3',20000,21000,('c'*10,)),Cue('4',25000,26000,('d'*10,))]
    groups=[{'cue_ids':[c.id],'sentence_reviewed':True,'voice_track':'lecturer','lip_sync_subject':'face'} for c in cues]
    common={'groups':groups,'layout':{'mode':'mono'},'anchors_ms':{},'fixed_anchor_points_ms':[],
            'merge_constraints':{'speakers_by_cue':{c.id:'lecturer' for c in cues},'protected_ranges_ms':[]}}
    policy=language_policy('x-test',{'rate':600,'counter':'unicode_letters_digits','rate_unit':'effective_characters_per_minute','check_duration_ms':90000})
    return serialize(cues),common,policy


class RegroupTests(unittest.TestCase):
    def test_only_failed_group_and_neighbour_are_regrouped_without_text_changes(self):
        data,common,policy=fixture();original=copy.deepcopy(common)
        with patch('subprocess.run',side_effect=AssertionError('no media')),patch('resolve_course.sdk',side_effect=AssertionError('no SDK')):
            groups,audit=regroup_failed(data,common,policy,{},30000)
        self.assertEqual([g['cue_ids'] for g in groups],[['1','2'],['3'],['4']])
        self.assertEqual(groups[1:],common['groups'][2:]);self.assertEqual(common,original)
        self.assertEqual(audit['failed_groups'],['1']);self.assertFalse(audit['media_decoded']);self.assertEqual(audit['sdk_calls'],0)
    def test_already_valid_groups_have_no_repair_windows(self):
        data,common,policy=fixture();policy['rate']=6000
        groups,audit=regroup_failed(data,common,policy,{},30000)
        self.assertEqual(groups,common['groups']);self.assertFalse(audit['changed']);self.assertEqual(audit['windows'],[])
    def test_hard_anchor_speaker_and_explicit_gaps_prevent_unsafe_merge(self):
        for kind in ('anchor','speaker','gap','region','voice'):
            data,common,policy=fixture();seams={}
            if kind=='anchor':common['fixed_anchor_points_ms']=[1000]
            if kind=='speaker':common['merge_constraints']['speakers_by_cue']['2']='audience'
            if kind=='gap':seams={'1':{'minimum_gap_ms':100,'evidence':'actual pause'}}
            if kind=='region':common['merge_constraints']['protected_ranges_ms']=[[1000,1800]]
            if kind=='voice':common['groups'][1]['voice_track']='other'
            groups,audit=regroup_failed(data,common,policy,seams,30000)
            self.assertFalse(audit['changed'],kind);self.assertTrue(audit['unresolved'],kind)
    def test_split_only_at_previously_approved_sentence_end(self):
        data,common,policy=fixture()
        cues=[Cue('1',0,59000,('a'*600,)),Cue('2',60000,119000,('b'*600,))]
        data=serialize(cues);common['groups']=[{'cue_ids':['1','2'],'sentence_reviewed':True}]
        common['merge_constraints']['speakers_by_cue']={'1':'lecturer','2':'lecturer'}
        unchanged,audit=regroup_failed(data,common,policy,{},125000)
        self.assertEqual(unchanged,common['groups']);self.assertTrue(audit['unresolved'])
        common['regroup_boundaries']=[{'cue_id':'1','sentence_reviewed':True,'evidence':'existing approved target-language sentence'}]
        groups,audit=regroup_failed(data,common,policy,{},125000)
        self.assertEqual([g['cue_ids'] for g in groups],[['1'],['2']]);self.assertTrue(audit['changed'])
    def test_confirmed_single_sentence_cannot_be_split(self):
        data,common,policy=fixture()
        common['merge_constraints'].update(single_sentence_cue_ids=['1','2'],sentence_ids_by_cue={'1':'sentence','2':'sentence'})
        groups,audit=regroup_failed(data,common,policy,{},30000)
        self.assertEqual(groups[0]['cue_ids'],['1','2'])
    def test_genuine_time_deficit_is_not_fixed_by_speedup_or_deletion(self):
        data,common,policy=fixture();common['groups']=common['groups'][:2]
        data=serialize(parse(data).cues[:2]);common['merge_constraints']['speakers_by_cue']={'1':'lecturer','2':'lecturer'}
        original=copy.deepcopy(policy)
        groups,audit=regroup_failed(data,common,policy,{},4000)
        self.assertEqual(groups,common['groups']);self.assertTrue(audit['unresolved']);self.assertEqual(policy,original)
    def test_search_is_bounded_and_does_not_fall_back_to_full_media(self):
        data,common,policy=fixture()
        groups,audit=regroup_failed(data,common,policy,{},30000,max_window_cues=1)
        self.assertEqual(audit['unresolved'][0]['code'],'regroup_window_bound');self.assertFalse(audit['changed'])
    def test_non_mongolian_parameters_are_not_invented_or_given_90_seconds(self):
        with self.assertRaisesRegex(ValueError,'缺少'):language_policy('x-test')
        value=language_policy('x-test',{'rate':500,'counter':'unicode_letters_digits','rate_unit':'effective_characters_per_minute','check_duration_ms':45000})
        self.assertEqual(value['check_duration_ms'],45000)
    def test_configured_duration_exception_is_not_unnecessarily_regrouped(self):
        data,common,policy=fixture();common['groups']=[{'cue_ids':['1','2','3','4'],'sentence_reviewed':True,'duration_exception_reason':'fixture reviewed full long sentence'}]
        policy['check_duration_ms']=1000
        groups,audit=regroup_failed(data,common,policy,{},30000)
        self.assertFalse(audit['failed_groups']);self.assertEqual(groups,common['groups'])


class RateFloorTests(unittest.TestCase):
    def policy(self):return language_policy('x-test',{'rate':130,'counter':'whitespace_words','rate_unit':'words_per_minute','check_duration_ms':90000})
    def test_millisecond_quantization_never_reduces_rate_or_makes_overfull_window_pass(self):
        policy=self.policy();self.assertEqual(expected_duration(3,130),1385);self.assertEqual(production_duration(3,130),1384)
        cues=[Cue('1',0,3000,('uno dos tres',))];data=serialize(cues)
        plan={'source_sha256':sha(data),'target_language':'x-test','language_policy':policy,**policy,'mode':'rate',
              'layout':{'mode':'mono'},'groups':[{'cue_ids':['1'],'sentence_reviewed':True}],
              'anchors_ms':{},'fixed_anchor_points_ms':[],'merge_constraints':{'speakers_by_cue':{'1':'lecturer'},'protected_ranges_ms':[]},'end_limit_ms':1385}
        output,report=merge(data,plan);parsed=parse(output).cues
        self.assertEqual(parsed[0].end,1384);self.assertTrue(verify_rate_floor(parsed,policy,report['layout']['target_line_counts']))
        self.assertGreaterEqual(Fraction(3*60000,parsed[0].end),130)
        plan['end_limit_ms']=1384
        with self.assertRaisesRegex(ValueError,'超窗'):merge(data,plan)
    def test_inherited_slow_preview_cannot_be_used_as_final_target_srt(self):
        with self.assertRaisesRegex(ValueError,'低于'):verify_rate_floor([Cue('1',0,10000,('uno dos tres',))],self.policy(),{'1':1})
    def test_rate_is_counted_on_target_lines_only(self):
        cues=[Cue('1',0,2000,('one','很长的中文不能充当目标语字数'))]
        with self.assertRaisesRegex(ValueError,'低于'):verify_rate_floor(cues,self.policy(),{'1':1})
    def test_independent_checker_rejects_one_millisecond_below_floor(self):
        from check_merge_constraints import check
        source=serialize([Cue('1',0,2000,('原文',))])
        target=serialize([Cue('1',0,1385,('uno dos tres','原文'))])
        manifest={'source_sha256':sha(source),'target_sha256':sha(target),'target_language':'x-test',
            'language_policy':self.policy(),'groups':[{'cue_ids':['1']}],
            'speakers_by_cue':{'1':'lecturer'},'anchors_ms':[],'protected_ranges_ms':[],
            'duration_ms':2000,'target_line_counts':{'1':1}}
        self.assertIn('1:below_confirmed_language_rate',check(source,target,manifest)['errors'])
        target=serialize([Cue('1',0,1384,('uno dos tres','原文'))]);manifest['target_sha256']=sha(target)
        self.assertEqual(check(source,target,manifest)['status'],'pass')


class TeamMergeEntryTests(unittest.TestCase):
    def test_default_team_entry_regroups_then_reuses_bound_cache_without_sdk(self):
        from delivery_plan import team_merge
        from contextlib import ExitStack
        data,common,policy=fixture()
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);run=root/'run';run.mkdir()
            def dump(name,value):
                p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(value));return p
            src=serialize([Cue(c.id,c.start,c.end,('中文'+c.id,)) for c in parse(data).cues])
            chinese=root/'source.srt';chinese.write_bytes(src)
            target=root/'final.srt';target.write_bytes(data)
            binding={'source_srt_sha256':sha(src)}
            manifest={'root':str(root),'content':'演讲','source':{'rate':'50'}}
            course=dump('course.json',manifest)
            team=dump('team.json',{'binding':binding,'status':'approved-final','version':'v1','language':'法语',
                'language_code':'x-test','srt':{'path':str(target),'sha256':sha(data)}})
            from course_plan import sha as file_sha
            review=dump('review.json',{'team_manifest_sha256':file_sha(team),'groups':common['groups'],
                'merge_constraints':common['merge_constraints'],'language_policy':policy})
            dump('run/anchor-report.json',{'dialogue_mode_coverage_verified':True})
            stack.enter_context(patch('delivery_plan.context',return_value=(manifest,{}, {'frames':1500},{'markers':{}},chinese,binding)))
            stack.enter_context(patch('delivery_plan.subtitle_boundaries',return_value=([],[])))
            stack.enter_context(patch('delivery_plan._grouping_speech',return_value=([],[])))
            stack.enter_context(patch('delivery_plan._borrow_guard',return_value=lambda *args:None))
            sdk=stack.enter_context(patch('resolve_course.sdk',side_effect=AssertionError('no SDK')))
            result=team_merge(course,run,team,review);receipt=json.loads(result.read_text())
            self.assertTrue(receipt['rate_floor_verified']);self.assertEqual(receipt['groups'][0]['cue_ids'],['1','2'])
            self.assertTrue(receipt['regroup_audit']);self.assertEqual(len(list(run.rglob('auto-regroup-*.json'))),1)
            with patch('regroup.regroup_failed',side_effect=AssertionError('reuse cached local result')):
                self.assertEqual(team_merge(course,run,team,review),result)
            sdk.assert_not_called()

if __name__=='__main__':unittest.main()
