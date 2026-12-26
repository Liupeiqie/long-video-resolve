"""Persisted real-Agent dispatch contracts; no course, media, SDK or network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import delivery_plan as d
from merge_policy import expected_duration,language_policy
from subtitles import Cue,serialize,sha,translate,merge


class MergeJobDispatchTests(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        temporary=self.stack.enter_context(TemporaryDirectory());self.root=Path(temporary)
        self.run=self.root/'run';self.run.mkdir();self.jobs=self.run/'merge-jobs.json'
        self.source=[Cue('1',0,10000,('原文一',)),Cue('2',30000,40000,('原文二',))]
        self.raw=serialize(self.source);self.chinese=self.root/'source.srt';self.chinese.write_bytes(self.raw)
        self.binding={'source_srt_sha256':sha(self.raw),'adopted_axis':'synthetic-02'}
        self.manifest={'root':str(self.root),'content':'演讲','source':{'rate':'25','frames':1500}}
        self.course=self.write('course.json',self.manifest)
        self.snapshot={'markers':{}};self.edit={'frames':1500}
        self.stack.enter_context(patch('delivery_plan.context',return_value=(
            self.manifest,{},self.edit,self.snapshot,self.chinese,self.binding)))
        self.stack.enter_context(patch('delivery_plan.subtitle_boundaries',return_value=([0],[])))
        self.stack.enter_context(patch('delivery_plan._grouping_speech',return_value=([],[])))
        _,groups,_=d.merge_group_policy();self.codes=[c for g in groups for c in g['languages']]
        self.inputs={}
        for code in self.codes:
            target=self.root/(code+'.srt');target.write_bytes(serialize([
                Cue(c.id,c.start,c.end,((code*100)[:100],)) for c in self.source]))
            team=self.write(code+'-team.json',{'binding':self.binding,'status':'approved-final','version':'v1',
                'language_code':code,'language':code,'srt':d.record(target)})
            review=self.write(code+'-review.json',{'team_manifest_sha256':d.sha(team),
                'groups':[{'cue_ids':[c.id],'sentence_reviewed':True,'role':'lecturer'} for c in self.source],
                'merge_constraints':{'speakers_by_cue':{'1':'lecturer','2':'lecturer'},'protected_ranges_ms':[]}})
            self.inputs[code]={'team':d.record(team),'review':d.record(review)}
        self.plan=self.write('dispatch.json',{'binding':self.binding,'languages':self.inputs})

    def write(self,name,data):
        path=self.root/name;path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(data,ensure_ascii=False));return path

    def init(self,languages=None):
        return d.merge_jobs_init(self.course,self.run,self.plan,self.jobs,languages)

    def claim(self,group,worker,languages=None):
        return d.merge_jobs_claim(self.course,self.run,group,worker,self.jobs,languages)

    def receipt(self,code,*,groups=None,pending=False):
        team=d.load(Path(self.inputs[code]['team']['path']))
        target=d.parse(Path(team['srt']['path']).read_bytes()).cues
        review_path=Path(self.inputs[code]['review']['path']);review=d.load(review_path)
        grouping=groups or review['groups'];speech=language_policy(code)
        if pending:
            by_id={c.id:c for c in target};source={c.id:c for c in self.source}
            proposed=[]
            for g in grouping:
                selected=[by_id[cid] for cid in g['cue_ids']]
                lines=[line for c in selected for line in c.lines]
                units=d.count_units(lines,speech['counter'])
                proposed.append(dict(g,start_ms=source[g['cue_ids'][0]].start,
                    end_ms=source[g['cue_ids'][-1]].end,units=units,
                    required_ms=expected_duration(units,speech['rate']),target_lines=lines))
            receipt={'status':'needs-shared-padding','validated_grouping':True,'groups':proposed,
                     'source':d.record(self.chinese)}
        else:
            bilingual,layout=translate(self.raw,{'source_sha256':sha(self.raw),'source_language':'zh',
                'target_language':code,'translations':{c.id:list(t.lines) for c,t in zip(self.source,target)}})
            data,report=merge(bilingual['bilingual'],{'source_sha256':sha(bilingual['bilingual']),
                'target_language':code,'language_policy':speech,**speech,'layout':layout['layout'],
                'groups':grouping,'anchors_ms':{},'fixed_anchor_points_ms':[0],
                'merge_constraints':review['merge_constraints'],'frame_rate':'25','mode':'rate','end_limit_ms':60000})
            srt=self.root/(code+'-merged.srt');srt.write_bytes(data)
            receipt={'srt':d.record(srt),'groups':report['groups'],
                     'target_line_counts':report['layout']['target_line_counts'],
                     'fixed_anchor_points_ms':[0],
                     'anchor_bindings':[{'cue_id':'1','frame':0,'event_id':'axis02:0'}]}
        receipt.update(binding=self.binding,language=code,language_code=code,team_version='v1',
                       speech_policy=speech,group_review=d.record(review_path),team_manifest=self.inputs[code]['team'])
        return self.write(code+('-measurement.json' if pending else '-merge.json'),receipt)

    def record(self,claim,code,*,status='ready',receipt=None,reason=None,difference=None):
        result={'language_code':code,'status':status,'claim_id':claim['claim_id']}
        if reason:result['reason']=reason
        if difference:result['grouping_difference_reason']=difference
        result_path=self.write(code+'-result-'+claim['claim_id']+'.json',result)
        return d.merge_jobs_record(self.course,self.run,claim['group'],claim['worker'],code,
                                   result_path,receipt,self.jobs,claim['claim_id'])

    def pilot(self,pending=False):
        self.init();claim=self.claim('pilot-mn','real-mn-agent')
        return self.record(claim,'mn',status='needs-shared-padding' if pending else 'ready',
                           receipt=self.receipt('mn',pending=pending))

    def measure_all(self):
        self.pilot()
        for index in (1,2,3):
            claim=self.claim(f'group-{index}',f'real-agent-{index}')
            for code in claim['languages']:self.record(claim,code,receipt=self.receipt(code))

    def shared_plan(self,variant=False):
        from shared_padding import build_plan
        points=[] if not variant else [{'id':'end-1','frame':250,'kind':'lecture_sentence_end','role':'lecturer',
                'confirmed':True,'evidence_ref':'synthetic reviewed sentence','source_cue_ids':['1'],'binding':self.binding}]
        plan=build_plan(self.binding,'25',1500,[],anchors=[0],safe_points=points,
                        cue_ranges={'1':[0,250],'2':[750,1000]})
        path=self.write('shared-padding/plan-'+plan['plan_sha256']+'.json',plan)
        state=d.load(self.jobs)
        self.write('shared-padding/coverage-'+plan['plan_sha256']+'.json',{'binding':self.binding,
                   'languages':self.codes,'plan':d.record(path),
                   'measurements':[state['languages'][c]['proof']['merge'] for c in self.codes]})
        return path

    def padded_receipt(self,code,plan_path):
        old=d.load(self.jobs)['languages'][code]['prior_measurement']['proof']['merge']
        receipt=d.load(Path(old['path']));plan=d.load(plan_path)
        receipt.update(padding_plan=d.record(plan_path),comparison_source=d.record(self.chinese),
                       translation_version='v1',team_version='v1-base-'+plan['plan_sha256'][:12],
                       original_anchor_bindings=[{'cue_id':'1','frame':0}])
        return self.write(code+'-base-merge.json',receipt)

    def test_single_default_policy_has_mongolian_and_three_complete_groups(self):
        summary=self.init()
        self.assertEqual(summary['requested_languages'],['mn','fr','it','de','uk','he','tr','id','mg','my','ta'])
        self.assertEqual([summary['groups'][f'group-{i}']['languages'] for i in (1,2,3)],
                         [['fr','it','de'],['uk','he','tr'],['id','mg','my','ta']])
        self.assertFalse(summary['all_complete']);self.assertTrue(summary['agent_dispatch_required'])

    def test_cannot_dispatch_other_language_before_actual_mongolian_reference(self):
        self.init();claim=self.claim('group-1','real-agent-1')
        self.assertFalse(claim['claimed']);self.assertEqual(claim['reason'],'mongolian-reference-required')

    def test_mongolian_padding_measurement_releases_all_three_groups_but_is_not_complete(self):
        measured=self.pilot(pending=True)
        self.assertTrue(measured['pilot_reference_ready']);self.assertFalse(measured['all_complete'])
        self.assertFalse(measured['pilot_reference']['final_timing_passed'])
        with ThreadPoolExecutor(max_workers=3) as pool:
            claims=list(pool.map(lambda i:self.claim(f'group-{i}',f'real-agent-{i}'),(1,2,3)))
        self.assertTrue(all(x['claimed'] for x in claims))
        self.assertEqual(sum(len(x['languages']) for x in claims),10)
        self.assertEqual(len({x['claim_id'] for x in claims}),3)

    def test_group_claim_is_locked_against_another_worker_and_same_worker_resumes(self):
        self.pilot();first=self.claim('group-1','real-agent-1')
        denied=self.claim('group-1','different-agent');resumed=self.claim('group-1','real-agent-1')
        self.assertFalse(denied['claimed']);self.assertEqual(first['claim_id'],resumed['claim_id'])
        state=d.load(self.jobs);self.assertTrue(all(state['languages'][c]['attempts']==1 for c in ('fr','it','de')))

    def test_self_reported_done_without_merge_and_srt_is_not_a_pass(self):
        self.init();claim=self.claim('pilot-mn','real-mn-agent')
        with self.assertRaisesRegex(ValueError,'实际merge'):
            self.record(claim,'mn',receipt=None)
        self.assertEqual(d.load(self.jobs)['languages']['mn']['status'],'running')

    def test_actual_cue_mapping_text_and_parameters_are_returned_in_proof(self):
        summary=self.pilot();proof=summary['results']['mn']['proof']
        self.assertEqual(proof['source_cue_ids'],['1','2'])
        self.assertEqual(proof['speech_policy']['rate'],750)
        self.assertTrue(all(proof['checks'].values()));self.assertEqual(len(proof['merge']['sha256']),64)
        self.assertFalse(summary['all_complete'])

    def test_corrupt_target_text_cannot_be_hidden_behind_passed_label(self):
        self.init();claim=self.claim('pilot-mn','real-mn-agent');path=self.receipt('mn')
        receipt=d.load(path);srt=Path(receipt['srt']['path']);srt.write_bytes(srt.read_bytes().replace(b'mn',b'xx'))
        receipt['srt']=d.record(srt);path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError,'正文'):
            self.record(claim,'mn',receipt=path)

    def test_missing_source_cue_cannot_be_recorded_as_complete(self):
        self.init();claim=self.claim('pilot-mn','real-mn-agent');path=self.receipt('mn')
        receipt=d.load(path);receipt['groups']=receipt['groups'][:1];path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError,'完整覆盖'):
            self.record(claim,'mn',receipt=path)

    def test_wrong_language_rate_is_rejected_before_recording(self):
        self.init();claim=self.claim('pilot-mn','real-mn-agent');path=self.receipt('mn')
        receipt=d.load(path);receipt['speech_policy']['rate']=800;path.write_text(json.dumps(receipt))
        with self.assertRaises(ValueError):self.record(claim,'mn',receipt=path)

    def test_failed_language_only_is_retried_without_reclaiming_completed_siblings(self):
        self.pilot();claim=self.claim('group-1','real-agent-1')
        self.record(claim,'fr',status='needs-review',reason='specific sentence boundary lacks evidence')
        self.record(claim,'it',receipt=self.receipt('it'));self.record(claim,'de',receipt=self.receipt('de'))
        retry=self.claim('group-1','repair-agent',['fr'])
        self.assertEqual(set(retry['languages']),{'fr'})
        state=d.load(self.jobs);self.assertEqual(state['languages']['fr']['attempts'],2)
        self.assertEqual([state['languages'][c]['attempts'] for c in ('it','de')],[1,1])

    def test_requested_language_set_cannot_silently_shrink(self):
        self.init();plan=d.load(self.plan);del plan['languages']['ta'];self.plan.write_text(json.dumps(plan))
        with self.assertRaises(ValueError):d.merge_jobs_status(self.course,self.run,self.jobs)

    def test_no_subset_result_can_report_all_complete_for_eleven_requested_languages(self):
        self.pilot();claim=self.claim('group-1','real-agent-1')
        summary=self.record(claim,'fr',receipt=self.receipt('fr'))
        self.assertEqual(len(summary['languages']),11);self.assertFalse(summary['all_complete'])

    def test_changed_completed_artifact_invalidates_readback_and_reference(self):
        self.pilot();state=d.load(self.jobs);Path(state['languages']['mn']['proof']['srt']['path']).write_text('changed')
        summary=d.merge_jobs_status(self.course,self.run,self.jobs)
        self.assertEqual(summary['languages']['mn'],'needs-review')
        self.assertFalse(summary['pilot_reference_ready']);self.assertFalse(summary['all_complete'])

    def test_other_language_partition_difference_requires_specific_reason(self):
        self.pilot();claim=self.claim('group-1','real-agent-1')
        path=self.receipt('fr',groups=[{'cue_ids':['1','2'],'sentence_reviewed':True,'role':'lecturer'}])
        with self.assertRaisesRegex(ValueError,'不同须说明'):
            self.record(claim,'fr',receipt=path)
        summary=self.record(claim,'fr',receipt=path,difference='French complete sentence includes both source cues')
        self.assertEqual(summary['languages']['fr'],'complete')

    def test_reinitialized_same_inputs_preserve_claims_and_progress(self):
        self.init();claim=self.claim('pilot-mn','real-mn-agent');self.init()
        state=d.load(self.jobs);self.assertEqual(state['groups']['pilot-mn']['claim']['claim_id'],claim['claim_id'])
        self.assertEqual(state['languages']['mn']['attempts'],1)

    def test_wrong_claim_token_cannot_record_another_workers_task(self):
        self.init();claim=self.claim('pilot-mn','real-mn-agent')
        result=self.write('spoof.json',{'language_code':'mn','status':'ready'})
        with self.assertRaisesRegex(ValueError,'领取锁'):
            d.merge_jobs_record(self.course,self.run,'pilot-mn','other-agent','mn',result,
                                self.receipt('mn'),self.jobs,claim['claim_id'])

    def test_supervisor_with_two_workers_gets_two_balanced_actual_groups(self):
        plan=d.load(self.plan);plan['parallel_workers']=2;self.plan.write_text(json.dumps(plan))
        summary=self.init()
        self.assertEqual(summary['parallel_workers'],2)
        self.assertEqual(summary['groups']['group-1']['languages'],['fr','it','de','uk','he'])
        self.assertEqual(summary['groups']['group-2']['languages'],['tr','id','mg','my','ta'])
        self.assertNotIn('group-3',summary['groups'])

    def test_single_worker_assignment_keeps_every_requested_language(self):
        plan=d.load(self.plan);plan['parallel_workers']=1;self.plan.write_text(json.dumps(plan))
        summary=self.init()
        self.assertEqual(summary['groups']['group-1']['languages'],self.codes[1:])
        self.assertEqual(len(summary['languages']),11);self.assertEqual(summary['parallel_workers'],1)

    def test_cannot_bind_common_base_before_all_requested_measurements(self):
        self.pilot()
        from shared_padding import build_plan
        plan=build_plan(self.binding,'25',1500,[],anchors=[0],cue_ranges={'1':[0,250],'2':[750,1000]})
        path=self.write('early-plan.json',plan)
        with self.assertRaisesRegex(ValueError,'收齐本批全部'):
            d.merge_jobs_base(self.course,self.run,path,self.jobs)







if __name__=='__main__':unittest.main()
