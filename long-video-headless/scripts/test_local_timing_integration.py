"""Local subtitle recovery through actual merge/XLSX entries; synthetic media facts."""
import copy
from contextlib import ExitStack
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import delivery_plan as delivery
from merge_policy import language_policy, verify_rate_floor
from regroup import regroup_failed
from subtitles import Cue, merge, parse, serialize, sha
from xlsx_io import read_xlsx


def long_rows():
    return [Cue('1',0,80000,('a'*1062,)),Cue('2',90000,169000,('b'*1062,)),
            Cue('3',170000,179000,('c'*125,))]


def common(cues):
    return {'source_sha256':sha(serialize(cues)),'target_language':'id','language_policy':language_policy('id'),
            'layout':{'mode':'mono'},'groups':[{'cue_ids':[c.id],'sentence_reviewed':True,
                'voice_track':'lecturer','lip_sync_subject':'face'} for c in cues],
            'anchors_ms':{},'fixed_anchor_points_ms':[],
            'merge_constraints':{'speakers_by_cue':{c.id:'lecturer' for c in cues},'protected_ranges_ms':[]}}


class LocalSolverTests(unittest.TestCase):
    def repair(self,cues,plan=None,guard=lambda *args:None,end=180000,**kwargs):
        plan=common(cues) if plan is None else plan
        groups,audit=regroup_failed(serialize(cues),plan,language_policy('id'),{},end,safety_check=guard,**kwargs)
        return plan,groups,audit

    def test_safe_ordinary_borrow_without_changing_normal_groups(self):
        cues=long_rows();plan,groups,audit=self.repair(cues)
        self.assertFalse(audit['unresolved'])
        self.assertEqual(groups[0],plan['groups'][0]);self.assertEqual(groups[2],plan['groups'][2])
        self.assertEqual(groups[1]['cue_ids'],['2']);self.assertEqual(groups[1]['start_ms'],85040)
        output,report=merge(serialize(cues),{**plan,**plan['language_policy'],'groups':groups,'mode':'rate','end_limit_ms':180000,'frame_rate':'25'})
        self.assertTrue(verify_rate_floor(parse(output).cues,plan['language_policy'],report['layout']['target_line_counts'],25))
        self.assertEqual(''.join(c.lines[0] for c in parse(output).cues),''.join(c.lines[0] for c in cues))

    def test_slack_beyond_immediate_neighbour_is_found_without_media(self):
        cues=[Cue('1',0,500,('a'*100,)),Cue('2',1000,1500,('b',)),Cue('3',2000,2500,('c',)),Cue('4',20000,21000,('d',))]
        with patch('subprocess.run',side_effect=AssertionError('no media/SDK')):
            plan,groups,audit=self.repair(cues,guard=None,end=22000)
        self.assertFalse(audit['unresolved']);self.assertEqual([g['cue_ids'] for g in groups],[['1','2','3'],['4']])
        self.assertEqual(groups[-1],plan['groups'][-1]);self.assertFalse(audit['media_decoded']);self.assertEqual(audit['sdk_calls'],0)

    def test_one_sided_window_fits_budget_even_when_both_sides_together_do_not(self):
        cues=[Cue(str(i),a,b,('x'*n,)) for i,a,b,n in
              [(1,0,500,1),(2,1000,1500,1),(3,4000,4200,10),(4,4500,4700,10),(5,5000,5200,1),(6,6000,6200,1)]]
        plan=common(cues);plan['groups']=[{'cue_ids':ids,'sentence_reviewed':True,'voice_track':'lecturer','lip_sync_subject':'face'}
                                        for ids in (['1','2'],['3','4'],['5','6'])]
        _,groups,audit=self.repair(cues,plan,guard=None,end=7000,max_window_cues=4)
        self.assertFalse(audit['unresolved']);self.assertEqual([g['cue_ids'] for g in groups],[['1','2','3','4'],['5','6']])
        self.assertEqual(groups[-1],plan['groups'][-1])
        _,groups,audit=self.repair(cues,plan,guard=None,end=7000,max_window_cues=6)
        self.assertEqual(len(groups),2);self.assertTrue(plan['groups'][0] in groups or plan['groups'][-1] in groups)

    def test_normal_windows_never_call_guard_or_change_partition(self):
        cues=[Cue('1',0,1000,('a'*10,)),Cue('2',2000,3000,('b'*10,))]
        plan,groups,audit=self.repair(cues,guard=lambda *a: self.fail('no repair needed'),end=4000)
        self.assertEqual(groups,plan['groups']);self.assertFalse(audit['changed']);self.assertFalse(audit['failed_groups'])

    def test_original_anchor_cannot_be_borrowed_or_merged_away(self):
        cues=long_rows();plan=common(cues);plan.update(anchors_ms={'2':90000},fixed_anchor_points_ms=[90000])
        _,groups,audit=self.repair(cues,plan)
        self.assertTrue(audit['unresolved']);self.assertTrue(all(g.get('start_ms',90000)==90000 for g in groups if g['cue_ids'][0]=='2'))

    def test_actual_audio_picture_failure_is_not_promoted_to_safe(self):
        _,_,audit=self.repair(long_rows(),guard=lambda *a:'synthetic protected original voice')
        self.assertTrue(audit['unresolved'])
        self.assertTrue(any(r['code']=='regroup_evidence_required' for r in audit['unresolved']))
        self.assertFalse(audit['borrow_applied'])

    def test_bounded_search_is_not_claimed_as_text_shortening(self):
        _,_,audit=self.repair(long_rows(),guard=None,max_window_cues=1)
        self.assertEqual(audit['unresolved'][0]['code'],'regroup_window_bound')
        self.assertNotIn('deficit_ms',audit['unresolved'][0])

    def test_same_speaker_cannot_cross_joke_or_insert_hard_point(self):
        cues=long_rows();plan=common(cues);plan['fixed_anchor_points_ms']=[88000]
        _,groups,audit=self.repair(cues,plan)
        self.assertTrue(audit['unresolved']);self.assertFalse(audit['borrow_applied'])

    def test_missing_reviewed_sentence_end_is_not_invented(self):
        cues=[Cue('1',0,60000,('a'*700,)),Cue('2',61000,125000,('b'*700,))]
        plan=common(cues);plan['groups']=[{'cue_ids':['1','2'],'sentence_reviewed':True}]
        _,_,audit=self.repair(cues,plan,end=130000)
        self.assertTrue(audit['unresolved'])

    def test_capacity_deficit_names_fixed_reference_rate_not_physical_impossibility(self):
        cues=[Cue('1',0,3000,('a'*100,))]
        _,_,audit=self.repair(cues,end=4000)
        row=audit['unresolved'][0];self.assertEqual(row['code'],'fixed_rate_interval_capacity')
        self.assertEqual(row['deficit_ms'],4000);self.assertEqual(row['reference_rate'],750)


def entry(stack,root,cues,*,code='id',language='印尼语',fixed=(),end=180000):
    def dump(path,value):
        target=root/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_text(json.dumps(value));return target
    run=root/'run';run.mkdir();chinese=root/'source.srt'
    source=serialize([Cue(c.id,c.start,c.end,('原文'+c.id,)) for c in cues]);chinese.write_bytes(source)
    target=root/'target.srt';target.write_bytes(serialize(cues))
    binding={'source_srt_sha256':sha(source)}
    manifest={'root':str(root),'content':'演讲','source':{'rate':'25'}}
    course=dump(Path('course.json'),manifest)
    team=dump(Path('team.json'),{'binding':binding,'status':'approved-final','version':'v1','language':language,
                  'language_code':code,'srt':{'path':str(target),'sha256':sha(target.read_bytes())}})
    review=dump(Path('review.json'),{'team_manifest_sha256':delivery.sha(team),'groups':common(cues)['groups'],
                'merge_constraints':common(cues)['merge_constraints']})
    dump(Path('run/anchor-report.json'),{'dialogue_mode_coverage_verified':True})
    snapshot={'markers':{str(f):{'name':'synthetic fixed event'} for f in fixed}}
    stack.enter_context(patch('delivery_plan.context',return_value=(manifest,{}, {'frames':end//40},snapshot,chinese,binding)))
    stack.enter_context(patch('delivery_plan.subtitle_boundaries',return_value=(list(fixed),[])))
    stack.enter_context(patch('delivery_plan._grouping_speech',return_value=([],[])))
    guard=stack.enter_context(patch('delivery_plan._borrow_guard',return_value=lambda *args:None))
    stack.enter_context(patch('resolve_course.sdk',side_effect=AssertionError('no SDK')))
    return (course,run,team,review),guard,snapshot


class DefaultEntryTests(unittest.TestCase):
    def test_actual_default_entry_joint_repair_srt_excel_and_anchor_receipt(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args,guard,_=entry(stack,Path(tmp),long_rows(),fixed=(0,4250))
            receipt=delivery.load(delivery.team_merge(*args));out=parse(delivery.bound_file(receipt['srt']).read_bytes()).cues
            self.assertEqual([c.start for c in out],[0,85040,170000]);self.assertTrue(receipt['borrow_applied']);self.assertTrue(guard.called)
            self.assertEqual(receipt['anchor_bindings'],[{'cue_id':'1','frame':0,'event_id':'axis02:0'},
                                                      {'cue_id':'3','frame':4250,'event_id':'axis02:4250'}])
            cells=read_xlsx(io.BytesIO(delivery.bound_file(receipt['xlsx']).read_bytes()),'Export')['cells']
            for i,cue in enumerate(out,2):
                self.assertEqual(cells['D'+str(i)],f'{cue.start/1000:.3f}');self.assertEqual(cells['E'+str(i)],f'{cue.end/1000:.3f}')
                self.assertEqual(cells['G'+str(i)],'\n'.join(cue.lines[:receipt['target_line_counts'][cue.id]]))
            from check_merge_constraints import check
            source=args[0].parent/'source.srt';raw=delivery.bound_file(receipt['srt']).read_bytes()
            check_plan={'source_sha256':sha(source.read_bytes()),'target_sha256':sha(raw),'target_language':'id',
                        'language_policy':receipt['speech_policy'],'groups':receipt['groups'],
                        'speakers_by_cue':{c.id:'lecturer' for c in long_rows()},'anchors_ms':{},
                        'fixed_anchor_points_ms':receipt['fixed_anchor_points_ms'],'anchor_bindings':receipt['anchor_bindings'],
                        'protected_ranges_ms':[],'duration_ms':180000,'frame_rate':'25',
                        'target_line_counts':receipt['target_line_counts']}
            checked=check(source.read_bytes(),raw,check_plan)
            self.assertEqual(checked['status'],'pass',checked['errors'])
            from dataclasses import replace
            changed=serialize([*out[:2],replace(out[2],start=170040)])
            check_plan['target_sha256']=sha(changed)
            self.assertTrue(any('anchor_frame_moved' in e for e in check(source.read_bytes(),changed,check_plan)['errors']))

    def test_ambiguous_same_frame_anchor_returns_specific_local_request(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args,_,_=entry(stack,Path(tmp),[Cue('1',0,1,('a',)),Cue('2',2,3,('b',))],fixed=(0,),end=1000)
            result=delivery.team_merge(*args);row=result['warnings'][0]
            self.assertEqual(row['code'],'ambiguous_anchor_cue');self.assertEqual(row['anchor_frame'],0)
            self.assertEqual(row['source_cue_ids'],['1','2']);self.assertFalse(list(args[1].rglob('merged.xlsx')))

    def test_inherited_preview_failure_does_not_preempt_valid_target_timing(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args,_,_=entry(stack,Path(tmp),long_rows())
            original=delivery.merge
            def preview_fails(data,plan):
                if plan['mode']=='inherit':raise ValueError('synthetic inherited-window failure')
                return original(data,plan)
            with patch('delivery_plan.merge',side_effect=preview_fails):receipt=delivery.load(delivery.team_merge(*args))
            self.assertTrue(receipt['rate_floor_verified']);self.assertTrue(delivery.bound_file(receipt['xlsx']).is_file())

    def test_identical_result_reuses_joint_cache_and_same_output(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args,_,_=entry(stack,Path(tmp),long_rows())
            result=delivery.team_merge(*args);before=result.read_bytes()
            with patch('regroup.regroup_failed',side_effect=AssertionError('must reuse')):
                self.assertEqual(delivery.team_merge(*args),result)
            self.assertEqual(result.read_bytes(),before)

    def test_changed_borrow_implementation_invalidates_old_search_cache(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args,_,_=entry(stack,Path(tmp),long_rows());delivery.team_merge(*args)
            original=delivery.sha
            def changed(path):return 'new-borrow-implementation' if Path(path).name=='borrow_timing.py' else original(path)
            with patch('delivery_plan.sha',side_effect=changed),patch('regroup.regroup_failed',wraps=regroup_failed) as solve:
                delivery.team_merge(*args);self.assertTrue(solve.called)
            self.assertEqual(len(list(args[1].rglob('auto-regroup-*.json'))),2)

    def test_changed_evidence_or_axis_invalidates_only_this_local_cache(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            args,_,snapshot=entry(stack,Path(tmp),long_rows());delivery.team_merge(*args)
            (args[1]/'speech.json').write_text('{"synthetic":"changed-source-evidence"}')
            with patch('regroup.regroup_failed',wraps=regroup_failed) as solve:
                delivery.team_merge(*args);self.assertTrue(solve.called)
            snapshot['synthetic-readback-version']=2
            with patch('regroup.regroup_failed',wraps=regroup_failed) as solve:
                delivery.team_merge(*args);self.assertTrue(solve.called)

    def test_local_failure_does_not_prevent_another_language_from_passing(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);a=root/'a';b=root/'b';a.mkdir();b.mkdir()
            with ExitStack() as first:
                args,_,_=entry(first,a,long_rows(),fixed=(2250,))
                result=delivery.team_merge(*args);self.assertEqual(result['status'],'needs-review')
                self.assertFalse(list(args[1].rglob('merged.xlsx')))
            with ExitStack() as second:
                args,_,_=entry(second,b,[Cue('1',0,1000,('valid',))],code='it',language='意大利语',end=3000)
                receipt=delivery.load(delivery.team_merge(*args));self.assertTrue(receipt['rate_floor_verified'])


if __name__=='__main__':unittest.main()
