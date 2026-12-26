"""Approved profiles and actual SRT/frame/XLSX gates; synthetic inputs only."""
import copy
import io
import json
from contextlib import ExitStack,redirect_stderr
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from merge_policy import language_policy,rate_failures,verify_rate_floor,frame_fitted_end
from subtitles import Cue,serialize,parse,merge,sha
from regroup import regroup_failed


class ApprovedRatesTests(unittest.TestCase):
    def test_all_eleven_confirmed_rates_use_the_single_character_counter(self):
        expected={'uk':750,'it':750,'mg':780,'he':650,'fr':803,'my':420,'tr':770,'de':850,'ta':450,'mn':750,'id':750}
        for code,rate in expected.items():
            with self.subTest(code=code):
                policy=language_policy(code)
                self.assertEqual(policy,{'rate':rate,'counter':'unicode_letters_digits',
                    'rate_unit':'effective_characters_per_minute','check_duration_ms':120000})
                self.assertEqual(language_policy(code.upper()+'-XX'),policy)
        self.assertEqual(language_policy('iw'),language_policy('he'))
        self.assertEqual(language_policy('in'),language_policy('id'))

    def test_stale_or_word_rate_cannot_override_a_confirmed_character_rate(self):
        for code in ('fr','mn','id','ta'):
            for config in ({'rate':1},{'check_duration_ms':150000},{'counter':'whitespace_words'}):
                with self.subTest(code=code,config=config),self.assertRaisesRegex(ValueError,'冲突'):language_policy(code,config)

    def test_other_language_still_requires_explicit_parameters(self):
        with self.assertRaisesRegex(ValueError,'缺少'):language_policy('zz')
        self.assertEqual(language_policy('zz',{'rate':100,'counter':'whitespace_words','rate_unit':'words_per_minute','check_duration_ms':45000})['rate'],100)

    def test_rate_uses_final_target_text_not_chinese_punctuation_or_spaces(self):
        policy=language_policy('fr');cue=Cue('1',0,1000,('a !!!  ','中文不能帮助法语达标'*20))
        rows=rate_failures([cue],policy,{'1':1},25,'法语')
        self.assertEqual(rows[0]['units'],1);self.assertEqual(rows[0]['actual_rate'],60)
        self.assertEqual(rows[0]['minimum_rate'],803);self.assertEqual(rows[0]['timecode'],'00:00:00,000')

    def test_exact_threshold_passes_and_one_frame_below_fails(self):
        cue=Cue('1',0,60000,('a'*803,));policy=language_policy('fr')
        self.assertTrue(verify_rate_floor([cue],policy,{'1':1},25,'法语'))
        row=rate_failures([Cue('1',0,60040,cue.lines)],policy,{'1':1},25,'法语')[0]
        self.assertLess(row['actual_rate'],803);self.assertEqual(row['frames'],[0,1501])

    def test_millisecond_pass_but_frame_window_failure_is_detected_and_fitted(self):
        policy=language_policy('fr');cue=Cue('1',0,74,('a',))
        self.assertTrue(verify_rate_floor([cue],policy,{'1':1}))
        with self.assertRaisesRegex(ValueError,'低于'):verify_rate_floor([cue],policy,{'1':1},25,'法语')
        end=frame_fitted_end(0,74,1,policy,25)
        self.assertEqual(end,40);self.assertTrue(verify_rate_floor([Cue('1',0,end,('a',))],policy,{'1':1},25))

    def test_fractional_frame_rates_remain_exact(self):
        for fps in ('24000/1001','30000/1001','50'):
            end=frame_fitted_end(1,749,10,language_policy('fr'),fps)
            self.assertTrue(verify_rate_floor([Cue('1',1,end,('abcdefghij',))],language_policy('fr'),{'1':1},fps))

    def test_merge_preserves_text_and_anchors_while_fitting_only_end(self):
        data=serialize([Cue('1',1000,1100,('a','原文'))]);policy=language_policy('fr')
        plan={'source_sha256':sha(data),'target_language':'fr','language_policy':policy,**policy,
            'frame_rate':'25','mode':'rate','layout':{'mode':'bilingual','target_line_count':1},
            'groups':[{'cue_ids':['1'],'sentence_reviewed':True}],'anchors_ms':{'1':1000},
            'fixed_anchor_points_ms':[1000],'merge_constraints':{'speakers_by_cue':{'1':'lecturer'},'protected_ranges_ms':[]},'end_limit_ms':2000}
        out,report=merge(data,plan);cue=parse(out).cues[0]
        self.assertEqual(cue.start,1000);self.assertEqual(cue.lines,('a','原文'));self.assertEqual(cue.end,1040)
        self.assertTrue(verify_rate_floor([cue],policy,report['layout']['target_line_counts'],25))

    def test_ninety_second_continuous_group_splits_only_at_reviewed_sentence(self):
        cues=[Cue('1',0,60000,('a'*800,)),Cue('2',61000,125000,('b'*800,))]
        common={'groups':[{'cue_ids':['1','2'],'sentence_reviewed':True}], 'layout':{'mode':'mono'},
            'merge_constraints':{'speakers_by_cue':{'1':'lecturer','2':'lecturer'},'protected_ranges_ms':[]},
            'regroup_boundaries':[{'cue_id':'1','sentence_reviewed':True,'evidence':'approved complete sentence'}]}
        groups,audit=regroup_failed(serialize(cues),common,language_policy('fr'),{},130000)
        self.assertEqual([g['cue_ids'] for g in groups],[['1'],['2']]);self.assertFalse(audit['unresolved'])
        common['regroup_boundaries']=[]
        self.assertTrue(regroup_failed(serialize(cues),common,language_policy('fr'),{},130000)[1]['unresolved'])

    def test_actual_frame_checker_rejects_a_millisecond_only_pass(self):
        from check_merge_constraints import check
        source=serialize([Cue('1',0,1000,('原文',))]);target=serialize([Cue('1',0,74,('a','原文'))])
        result=check(source,target,{'source_sha256':sha(source),'target_sha256':sha(target),'target_language':'fr',
            'groups':[{'cue_ids':['1']}],'speakers_by_cue':{'1':'lecturer'},'anchors_ms':[],
            'protected_ranges_ms':[],'duration_ms':1000,'target_line_counts':{'1':1},'frame_rate':'25'})
        self.assertIn('1:below_confirmed_language_frame_rate',result['errors'])


class EntryTests(unittest.TestCase):
    def context(self,stack,root,*,language='法语',code='fr',bad=False):
        import delivery_plan as d
        from test_regroup import fixture
        data,common,_=fixture();run=root/'run';run.mkdir();chinese=root/'source.srt'
        src=serialize([Cue(c.id,c.start,c.end,('中文'+c.id,)) for c in parse(data).cues]);chinese.write_bytes(src)
        target=root/'final.srt';target.write_bytes(data)
        binding={'source_srt_sha256':sha(src)};manifest={'root':str(root),'content':'演讲','source':{'rate':'25'}}
        def dump(name,value):
            p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(value));return p
        course=dump('course.json',manifest)
        team=dump('team.json',{'binding':binding,'status':'approved-final','version':'v1','language':language,
                'language_code':code,'srt':{'path':str(target),'sha256':sha(data)}})
        review=dump('review.json',{'team_manifest_sha256':d.sha(team),'groups':common['groups'],
            'merge_constraints':common['merge_constraints']})
        dump('run/anchor-report.json',{'dialogue_mode_coverage_verified':True})
        stack.enter_context(patch('delivery_plan.context',return_value=(manifest,{}, {'frames':750},{'markers':{}},chinese,binding)))
        stack.enter_context(patch('delivery_plan.subtitle_boundaries',return_value=([],[])))
        stack.enter_context(patch('delivery_plan._grouping_speech',return_value=([],[])))
        stack.enter_context(patch('delivery_plan._borrow_guard',return_value=lambda *args:None))
        stack.enter_context(patch('resolve_course.sdk',side_effect=AssertionError('no SDK')))
        return course,run,team,review

    def test_default_team_merge_reuses_same_validated_groups_for_srt_and_excel(self):
        import delivery_plan as d
        from xlsx_io import read_xlsx
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args=self.context(stack,Path(tmp));receipt=d.load(d.team_merge(*args))
            srt=d.bound_file(receipt['srt']).read_bytes();cues=parse(srt).cues
            self.assertTrue(verify_rate_floor(cues,language_policy('fr'),receipt['target_line_counts'],25))
            cells=read_xlsx(io.BytesIO(d.bound_file(receipt['xlsx']).read_bytes()),'Export')['cells']
            for i,cue in enumerate(cues,2):
                self.assertEqual(cells['D'+str(i)],f'{cue.start/1000:.3f}');self.assertEqual(cells['E'+str(i)],f'{cue.end/1000:.3f}')
                self.assertEqual(cells['G'+str(i)],'\n'.join(cue.lines[:receipt['target_line_counts'][cue.id]]))

    def test_failed_safety_timing_reports_language_times_actual_and_reason_without_excel(self):
        import delivery_plan as d
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args=self.context(stack,Path(tmp))
            stack.enter_context(patch('delivery_plan.planned_rate_windows',return_value=([0,20000,25000],[],[
                {'source_cue_ids':['1','2'],'reason':'protected onset prevents borrowing','code':'no_safe_window'}])))
            with patch('merged_workbook.companion',side_effect=AssertionError('failed language must not produce workbook')):
                result=d.team_merge(*args)
            self.assertEqual(result['status'],'needs-review');row=result['warnings'][0]
            self.assertEqual(row['language'],'法语');self.assertEqual(row['minimum_rate'],803)
            self.assertIn('actual_rate',row);self.assertIn('timecode',row);self.assertIn('protected',row['reason'])

    def test_stale_known_language_policy_is_local_warning(self):
        import delivery_plan as d
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args=self.context(stack,Path(tmp));review=d.load(args[3]);review['language_policy']={'rate':600};args[3].write_text(json.dumps(review))
            result=d.team_merge(*args)
            self.assertEqual(result['status'],'needs-review');self.assertEqual(result['warnings'][0]['language'],'法语')
            self.assertFalse(list(args[1].rglob('merge.json')))

    def test_excel_target_rechecks_final_srt_frame_density_and_blocks_upload_table(self):
        from test_heygen_xlsx import UploadWorkbookTests
        from heygen_xlsx import transfer_speakers
        from course_plan import sha as file_sha
        fixture=UploadWorkbookTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        spec=fixture.plan['target'];path=Path(spec['segments']['path']);manifest=json.loads(path.read_text())
        manifest.update(language_code='fr',speech_policy=language_policy('fr'),frame_rate='25');path.write_text(json.dumps(manifest))
        spec['segments']['sha256']=file_sha(path)
        with self.assertRaisesRegex(ValueError,'低于.*803'):transfer_speakers(fixture.reference,fixture.target,fixture.plan)

    def test_segment_batch_skips_bad_language_and_reuses_other_language(self):
        import delivery_plan as d
        from test_heygen_upload import UploadTests
        fixture=UploadTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        receipt=d.load(fixture.languages[0]);path=Path(receipt['srt']['path']);cues=parse(path.read_bytes()).cues
        path.write_bytes(serialize([Cue(c.id,c.start,c.end,('a',*c.lines[1:])) for c in cues]));receipt['srt']=d.record(path)
        fixture.languages[0].write_text(json.dumps(receipt))
        other=Path(fixture.languages[1]).parent/'segments.json';before=other.read_bytes()
        with redirect_stderr(io.StringIO()) as notices:
            plan=d.prepare_segments(fixture.course,fixture.run,fixture.segments_review,fixture.languages,fixture.source_merge)
        self.assertEqual(plan,fixture.plan);self.assertEqual(other.read_bytes(),before)
        self.assertIn('must_notify_user',notices.getvalue())
        warnings=list(fixture.run.glob('segment-rate-warnings-*.json'));self.assertTrue(warnings)
        self.assertEqual(d.load(warnings[0])['excluded_languages'],['蒙语'])

if __name__=='__main__':unittest.main()
