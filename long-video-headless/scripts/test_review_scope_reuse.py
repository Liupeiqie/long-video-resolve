"""Source proof reuse across partitions, with local invalidation and old gates."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from course_plan import merge_ranges,sha
from course_workflow import write
from interpretation_review import CANDIDATE_SCOPE_POLICY,reusable_findings,residual_index
from resolve_revision import fingerprint,remaining
from speech_evidence import language_context
from test_edit_finish import evidence


class ScopeReuseTests(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.course=self.root/'course.json'
        write(self.course,{'source':{'path':str(self.root/'synthetic.mp4'),'frames':1000,'rate':'25',
                                    'identity':{'fixture':True}},
                           'source_languages':{'lecturer':'bo','interpreter':'en','subtitle':'zh'}})
        self.context=language_context(self.course)
        self.index={'course_sha256':sha(self.course),'source_frames':1000,
                    'candidate_scope_policy':CANDIDATE_SCOPE_POLICY,'voiced_source_ranges':[[0,1000]],
                    'candidates':[{'id':'current-a','source_frames':[100,150],'reasons':['subtitle_gap_boundary']},
                                  {'id':'current-b','source_frames':[200,250],'reasons':['subtitle_gap_boundary']}]}
        self.bundle={'baseline_fingerprint':'01-fixture','index_sha256':'old-partition-hash',
                     'turns':[{'start':0,'end':1000,'action':'keep','speaker':'lecturer','role_confirmed':True}],
                     'findings':[{'id':'old-wide-candidate','parts':[{'source_frames':[0,1000],
                         'outcome':'non_repeat','reason':'synthetic native source review',
                         'audio_ref':'raw','semantic_ref':'semantic'}]}]}
        self.raw={'confirmed':True,'evidence_ref':'synthetic native audio + source picture',
                  'reviewed_range':[0,1000],'method':'joint_machine_review','actual_speaker':'lecturer',
                  'spoken_language':'bo'}
        self.semantic={'confirmed':True,'evidence_ref':'synthetic verified independent content',
                       'reviewed_range':[0,1000],'repeat_interpretation':False,'independent_content':True}
        evidence(self.bundle,self.root,'raw','raw_audio_analysis',self.raw)
        evidence(self.bundle,self.root,'semantic','semantic_review',self.semantic)

    def reuse(self, **kwargs):
        return reusable_findings(self.index,self.bundle,'01-fixture',self.context,**kwargs)

    def covered(self,rows):
        return merge_ranges([r['source_frames'] for r in rows])

    def full_index(self):
        self.index['candidates']=[{'id':'current-wide','source_frames':[0,1000],
                                   'reasons':['subtitle_gap_boundary']}]

    def snapshot(self, deleted=()):
        position=0;retained=[];audio=[]
        for a,b in remaining(0,1000,deleted):
            retained.append([a,b,position,1]);audio.append({'src':a,'start':position,'end':position+b-a})
            position+=b-a
        snap={'timeline_id':'02','start':0,'end':position,'settings':{'timelineFrameRate':'25'},
              'tracks':{'audio':audio,'subtitle':[{'start':0,'end':position}]}}
        snap['fingerprint']=fingerprint(snap)
        return snap,{'frames':position,'deleted':[list(x) for x in deleted],'retained':retained}

    def test_changed_ids_reproject_source_intersections_without_relabelling_old_proof(self):
        original=Path(self.bundle['evidence_files']['raw']['path']).read_bytes()
        rows=self.reuse()
        self.assertEqual(self.covered(rows),[[100,150],[200,250]])
        self.assertEqual([r['candidate_id'] for r in rows],['current-a','current-b'])
        self.assertEqual(Path(self.bundle['evidence_files']['raw']['path']).read_bytes(),original)

    def test_only_intersection_is_reused_when_old_part_does_not_cover_current_candidate(self):
        self.bundle['findings'][0]['parts'][0]['source_frames']=[100,220]
        self.assertEqual(self.covered(self.reuse()),[[100,150],[200,220]])

    def test_candidate_does_not_bridge_an_unreviewed_source_hole(self):
        part=self.bundle['findings'][0]['parts'][0]
        self.bundle['findings'][0]['parts']=[{**part,'source_frames':[0,120]},
                                            {**part,'source_frames':[140,1000]}]
        self.assertEqual(self.covered(self.reuse()),[[100,120],[140,150],[200,250]])

    def test_current_role_conflict_rejects_only_the_conflicting_intersection(self):
        self.index['candidates']=[{'id':'current','source_frames':[100,300],
                                  'reasons':['subtitle_gap_boundary']}]
        self.bundle['turns']=[{'start':0,'end':200,'action':'keep','speaker':'lecturer','role_confirmed':True},
                              {'start':200,'end':250,'action':'keep','speaker':'interpreter','role_confirmed':True},
                              {'start':250,'end':1000,'action':'keep','speaker':'lecturer','role_confirmed':True}]
        rejected=[]
        self.assertEqual(self.covered(self.reuse(rejected=rejected)),[[100,200],[250,300]])
        self.assertEqual([r['source_frames'] for r in rejected],[[200,250]])

    def test_baseline_language_semantics_and_actual_audio_methods_remain_required(self):
        self.assertEqual(reusable_findings(self.index,self.bundle,'changed-baseline',self.context),[])
        for change in ({'method':'vad'},{'spoken_language':'zh'},{'confirmed':False}):
            with self.subTest(change=change):
                evidence(self.bundle,self.root,'raw','raw_audio_analysis',{**self.raw,**change})
                self.assertEqual(self.reuse(),[])
        evidence(self.bundle,self.root,'raw','raw_audio_analysis',self.raw)
        evidence(self.bundle,self.root,'semantic','semantic_review',{**self.semantic,'repeat_interpretation':True})
        self.assertEqual(self.reuse(),[])

    def test_one_changed_underlying_file_invalidates_only_its_own_part(self):
        part=self.bundle['findings'][0]['parts'][0]
        evidence(self.bundle,self.root,'raw-b','raw_audio_analysis',self.raw)
        self.bundle['findings']=[{'id':'old-a','parts':[{**part,'source_frames':[100,150]}]},
                                 {'id':'old-b','parts':[{**part,'source_frames':[200,250],'audio_ref':'raw-b'}]}]
        Path(self.bundle['evidence_files']['raw']['path']).write_text('{}')
        self.assertEqual(self.covered(self.reuse()),[[200,250]])

    def test_new_material_picture_or_role_risk_is_not_cleared_by_old_partition_proof(self):
        self.index['candidates']=[{'id':'left','source_frames':[100,150],'reasons':['subtitle_gap_boundary']},
            {'id':'new-picture','source_frames':[200,250],'reasons':['picture_speaker_change']},
            {'id':'new-role','source_frames':[300,350],'reasons':['voice_role_hint']},
            {'id':'right','source_frames':[400,450],'reasons':['subtitle_gap_boundary']}]
        rejected=[]
        rows=self.reuse(rejected=rejected,current_index_sha256='new-index')
        self.assertEqual(self.covered(rows),[[100,150],[400,450]])
        self.assertEqual([r['source_frames'] for r in rejected],[[200,250],[300,350]])
        self.bundle['index_sha256']='new-index'
        self.assertEqual(self.covered(self.reuse(current_index_sha256='new-index')),
                         [[100,150],[200,250],[300,350],[400,450]])

    def test_same_source_policy_metadata_does_not_discard_other_valid_source_proof(self):
        self.bundle['candidate_scope_policy']='older-policy'
        self.assertEqual(self.covered(self.reuse()),[[100,150],[200,250]])

    def test_new_residual_join_requires_both_current_02_and_residual_index_binding(self):
        self.index.update(policy='residual-interpretation-v1',candidate_fingerprint='new-02')
        self.index['candidates']=[
            {'id':'left','source_frames':[100,150],'reasons':['subtitle_gap_boundary']},
            {'id':'join','source_frames':[200,250],'reasons':['edit_join']},
            {'id':'right','source_frames':[300,350],'reasons':['subtitle_gap_boundary']}]
        for old_hash,old_02 in [('old-index','old-02'),('current-index','old-02'),
                                ('old-index','new-02'),('current-index',None)]:
            with self.subTest(index_hash=old_hash,old_02=old_02):
                self.bundle.update(index_sha256=old_hash,candidate_fingerprint=old_02)
                rejected=[]
                rows=self.reuse(current_index_sha256='current-index',rejected=rejected)
                self.assertEqual(self.covered(rows),[[100,150],[300,350]])
                self.assertEqual([r['source_frames'] for r in rejected],[[200,250]])
        self.bundle.update(index_sha256='current-index',candidate_fingerprint='new-02')
        self.assertEqual(self.covered(self.reuse(current_index_sha256='current-index')),
                         [[100,150],[200,250],[300,350]])

    def test_real_residual_contract_without_turns_uses_original_residual_role_gates(self):
        self.index['policy']='residual-interpretation-v1'
        self.index['candidates'][0]['timeline_frames']=[80,130]
        self.index['candidates'][1]['timeline_frames']=[180,230]
        self.bundle.pop('turns')
        voice={'course_sha256':sha(self.course),'model':'synthetic-voice-model',
               'references':{'lecturer':[[900,950]],'interpreter':[[950,1000]]},
               'voice_matches':[{'start':0,'end':500,'scores':[['lecturer',.9],['interpreter',.1]]}]}
        evidence(self.bundle,self.root,'voice','same_course_voice_scores',voice)
        evidence(self.bundle,self.root,'role','role_match_review',
                 {'confirmed':True,'evidence_ref':'synthetic original role match','reviewed_range':[0,1000],
                  'actual_speaker':'lecturer','voice_evidence_ref':'voice'})
        self.bundle['findings'][0]['parts'][0]['role_ref']='role'
        rows=self.reuse()
        self.assertEqual(self.covered(rows),[[100,150],[200,250]])
        Path(self.bundle['evidence_files']['voice']['path']).write_text('{}')
        self.assertEqual(self.reuse(),[])
        self.assertNotIn('turns',self.bundle)

    def test_residual_without_turns_does_not_invent_a_spoken_role(self):
        self.index['policy']='residual-interpretation-v1';self.bundle.pop('turns')
        self.assertEqual(self.reuse(),[])

    def test_explicit_no_speech_none_role_can_reuse_without_turns(self):
        self.index['policy']='residual-interpretation-v1';self.bundle.pop('turns')
        self.bundle['findings'][0]['parts'][0].update(outcome='no_speech')
        raw={**self.raw,'actual_speaker':'none','audible_speech':False};raw.pop('spoken_language')
        evidence(self.bundle,self.root,'raw','raw_audio_analysis',raw)
        self.assertEqual(self.covered(self.reuse()),[[100,150],[200,250]])

    def test_first_write_rechecks_only_new_join_neighborhood_inside_one_long_proof(self):
        self.full_index();seed=self.reuse();snap,edit=self.snapshot([[400,500]])
        report=residual_index(self.index,snap,edit,initial_findings=seed)
        self.assertEqual(self.covered(report['candidates']),[[375,400],[500,525]])
        self.assertEqual(self.covered(report['reused']),[[0,375],[525,1000]])
        self.assertEqual(report['candidate_scope_policy'],CANDIDATE_SCOPE_POLICY)

    def test_later_affected_scope_only_invalidates_its_local_part(self):
        self.full_index();seed=self.reuse();snap,edit=self.snapshot()
        prior={'course_sha256':sha(self.course),'deleted':[],'findings':seed}
        report=residual_index(self.index,snap,edit,prior,affected_ranges=[[200,250]])
        self.assertEqual(self.covered(report['candidates']),[[175,275]])
        self.assertEqual(self.covered(report['reused']),[[0,175],[275,1000]])

    def test_old_joins_already_verified_in_prior_report_are_not_reheard(self):
        self.full_index();seed=self.reuse();snap,edit=self.snapshot([[400,500]])
        old=[{**seed[0],'source_frames':[0,400]},{**seed[0],'source_frames':[500,1000]}]
        prior={'course_sha256':sha(self.course),'deleted':[[400,500]],'findings':old}
        report=residual_index(self.index,snap,edit,prior)
        self.assertEqual(report['candidates'],[])
        self.assertEqual(self.covered(report['reused']),[[0,400],[500,1000]])

    def test_changed_proof_never_becomes_valid_just_because_the_scope_is_clipped(self):
        self.full_index();seed=self.reuse();snap,edit=self.snapshot([[400,500]])
        Path(self.bundle['evidence_files']['raw']['path']).write_text('{}')
        report=residual_index(self.index,snap,edit,initial_findings=seed)
        self.assertEqual(report['reused'],[])
        self.assertEqual(self.covered(report['candidates']),[[0,400],[500,1000]])

    def test_targeted_residual_does_not_recreate_continuous_caption_candidates(self):
        self.index['candidates']=[];snap,edit=self.snapshot()
        report=residual_index(self.index,snap,edit)
        self.assertEqual(report['candidates'],[])


if __name__=='__main__':unittest.main()
