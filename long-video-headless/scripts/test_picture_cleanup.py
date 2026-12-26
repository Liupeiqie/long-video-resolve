"""Regression cases for the no-borrow rough verifier; never opens Resolve."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import picture_cleanup as pc
from resolve_revision import fingerprint
from short_shots import verify_short_shots
from test_edit_finish import evidence, write


class PictureRetentionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        base = [{'start':0,'end':200,'src':0,'track':1},
                {'start':200,'end':211,'src':489,'track':2},
                {'start':211,'end':460,'src':511,'track':1}]
        picture = [{**row,'path':'source.mov','name':'source.mov','audio_links':[[row['start'],row['end']]]}
                   for row in base]
        self.before = dict(project_id='p',timeline_id='t',name='02',start=0,end=460,
                           settings={'timelineFrameRate':'50'},sources={'source.mov':{'id':'fixture'}},
                           tracks={'video':picture,'audio':[{**x,'track':1} for x in base],
                                   'subtitle':[{'start':201,'end':210,'name':'必须保留'}]},
                           markers={'203':{'duration':1,'name':'互动'}})
        self.before['fingerprint']=fingerprint(self.before)
        self.scenes = {'shots':[{'start':0,'end':240,'class':'lecturer'},
                                {'start':240,'end':500,'class':'audience'},
                                {'start':500,'end':760,'class':'lecturer'}]}
        self.role = {'start':489,'end':500,'action':'review','conflict':True,'overlap':True}
        self.review = {'baseline_fingerprint':self.before['fingerprint']}
        self.plan = self.create()
        self.pbase = write(self.root/'before.json',self.before)
        self.pplan = self.root/'plan.json'
        self.journal = self.root/'journal.json'
        self.out = self.root/'actual.json'

    def create(self, *, review=None, scope=None):
        return pc.make_plan(self.before,self.review if review is None else review,scenes=self.scenes,
                            scope={'turns':[self.role]} if scope is None else scope)

    def test_retains_unchanged_short_with_exact_source_output_and_explanation(self):
        self.assertEqual(self.plan['repairs'],[])
        with self.assertRaisesRegex(ValueError,'仍缺'):verify_short_shots(self.before,self.scenes,self.plan)
        record, = verify_short_shots(self.before,self.scenes,self.plan,require_closed=False)
        self.assertEqual(record['status'],'needs_local_review')
        self.assertEqual(record['evidence_status'],'unresolved_role_or_overlap')
        self.assertEqual(record['source_ranges'],[[489,500]])
        self.assertEqual(record['source_elapsed'],[['00:00:09.780','00:00:10.000']])
        self.assertEqual(record['output_elapsed'],['00:00:04.000','00:00:04.220'])
        self.assertIn('字幕',record['reason'])
        self.assertIn('锚点',record['reason'])
        self.assertIn('待核',record['reason'])

    def test_eligible_neighbor_remains_unused_and_old_review_both_modes_fail(self):
        silence = {'start':489,'end':520,'action':'keep','actual_speakers':['none'],
                   'role_confirmed':True,'purpose':'empty_picture'}
        self.assertEqual(self.create(scope={'turns':[silence]})['repairs'],[])
        for key in ('neighbor_replacements','repairs'):
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'禁止'):
                self.create(review={**self.review,key:[{'output_range':[200,211],'donor_start':500}]})

    def test_verified_native_short_keeps_actual_speech_with_exact_shot(self):
        self.scenes = {'shots':[{'start':0,'end':480,'class':'lecturer'},
                               {'start':480,'end':489,'class':'other'},
                               {'start':489,'end':500,'class':'lecturer'},
                               {'start':500,'end':760,'class':'lecturer'}]}
        role = {'start':480,'end':500,'action':'keep','role_confirmed':True,'purpose':'speech',
                'actual_speakers':['lecturer'],'lip_sync_subjects':['lecturer'],'reason':'讲法词尾'}
        record, = self.create(scope={'turns':[role]})['retained_short_shots']
        self.assertEqual(record['status'],'native_verified')
        self.assertEqual(record['reason'],'讲法词尾')

    def test_exact_native_manual_proof_can_still_be_used(self):
        self.scenes['shots']=[self.scenes['shots'][0],{'start':489,'end':500,'class':'audience'},self.scenes['shots'][2]]
        review={**self.review,'short_picture_keeps':[{'output_range':[200,211],'evidence_ref':'native'}]}
        evidence(review,self.root,'native','short_picture_keep_review',
                 {'confirmed':True,'evidence_ref':'heard-and-seen','output_range':[200,211],
                  'source_ranges':[[489,500]],'required_picture_reason':'原观众有意义回应'})
        record, = self.create(review=review)['retained_short_shots']
        self.assertEqual(record['status'],'native_verified')

    def test_old_donor_hold_and_empty_legacy_plan_rejected_before_sdk(self):
        old_motion = {'donor_start':500,'output_range':[200,211],'after':{'src':500}}
        old_hold = {'held_original_frame':199,'output_range':[200,211],'after':{'src':0}}
        old_schema = {**self.plan,'schema':1,'operation':'picture-only-short-holds'}
        with patch('resolve_revision.read_live') as live:
            for plan in ({**self.plan,'repairs':[old_motion]}, {**self.plan,'repairs':[old_hold]}, old_schema):
                with self.subTest(plan=plan),self.assertRaisesRegex(ValueError,'禁止'):
                    pc.apply_plan(self.pbase,write(self.pplan,plan),self.journal,self.out,lock_held=True)
            live.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_readback_once_without_writing_resolve_and_reconciles_unchanged(self):
        write(self.pplan,self.plan)
        with patch('resolve_revision.read_live',return_value=self.before) as live, \
                patch('resolve_course.sdk') as direct:
            result = pc.apply_plan(self.pbase,self.pplan,self.journal,self.out,lock_held=True)
            self.assertEqual(result['repairs'],0)
            live.assert_called_once_with('p','t')
            direct.assert_not_called()
            with patch.dict(os.environ,{'LV_STAGE_FINGERPRINT':'fixture'}):
                result=pc.reconcile_plan(self.pbase,self.pplan,self.journal,self.out,lock_held=True)
                self.assertTrue(result['complete'])
                self.assertFalse(result['safe_to_apply'])
        self.assertFalse(self.journal.exists())

    def test_reject_actual_source_change_even_same_media_and_any_failed_invariants(self):
        for key in ('video','audio','subtitle','markers','sources','settings'):
            with self.subTest(field=key):
                current=copy.deepcopy(self.before)
                if key in {'video','audio'}: current['tracks'][key][1]['src'] += 1
                elif key=='subtitle': current['tracks'][key][0]['name'] = '恶化'
                else: current[key]['changed'] = True
                current['fingerprint']=fingerprint(current)
                with self.assertRaisesRegex(ValueError,'已变化'):
                    pc.verify_snapshot(self.before,current,self.plan)
        forged = copy.deepcopy(self.plan)
        forged['retained_short_shots'][0]['source_ranges'] = [[500,511]]
        with self.assertRaisesRegex(ValueError,'时码或原镜头'):
            verify_short_shots(self.before,self.scenes,forged)

    def test_interrupted_old_journal_is_not_replayed_or_rolled_back(self):
        write(self.pplan,self.plan)
        write(self.journal,{'plan_sha256':pc.sha(self.pplan),'pending':[[200,211]],'completed':[]})
        with patch('resolve_revision.read_live') as live, self.assertRaisesRegex(ValueError,'历史补画'):
            pc.apply_plan(self.pbase,self.pplan,self.journal,self.out,lock_held=True)
        live.assert_not_called()

if __name__=='__main__':unittest.main()
