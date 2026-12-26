import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from merge_policy import picture_errors, interaction_segment_errors
from proofread_snapshot import file_sha, file_lock, observe
from proofread_revision import bound_baseline, check_observation, verify_data, verify_ui
from subtitles import Cue,serialize,sha,merge
from check_merge_constraints import check


def table(path, rows):
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    q=lambda s:'{'+ns+'}'+s
    root=ET.Element(q('worksheet'));data=ET.SubElement(root,q('sheetData'))
    headers=['speaker','start_time','end_time','original_subtitles','translated_subtitles','notes']
    for number,values in enumerate([headers]+rows,1):
        row=ET.SubElement(data,q('row'),{'r':str(number)})
        for col,value in zip('ABCDEF',values):
            cell=ET.SubElement(row,q('c'),{'r':col+str(number),'t':'inlineStr'})
            text=ET.SubElement(ET.SubElement(cell,q('is')),q('t'));text.text=value
    with zipfile.ZipFile(path,'w') as archive:
        archive.writestr('xl/workbook.xml',f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" sheetId="1" r:id="r1"/></sheets></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels','<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>')
        archive.writestr('xl/worksheets/sheet1.xml',ET.tostring(root,encoding='utf-8'))


class ProofreadRevisionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.directory=Path(self.temp.name);self.before=self.directory/'before.xlsx';self.after=self.directory/'after.xlsx'
        self.a=[['host','00:00:00.000','00:00:01.000','开场','Host',''],
                ['voice1','00:00:02.000','00:00:04.000','甲乙','аа бб',''],
                ['voice1','00:00:05.000','00:00:06.000','其他','Other','']]
        self.b=[self.a[0].copy(),['voice1','00:00:02.000','00:00:02.160','甲','аа',''],
                ['voice1','00:00:03.000','00:00:03.160','乙','бб',''],self.a[2].copy()]
        table(self.before,self.a);table(self.after,self.b)
        self.constraints={'interaction':True,'picture_windows_by_role':{'teacher':{
            'mode':'on_screen','allowed_ranges_ms':[[2000,2500],[3000,4000]],
            'forbidden_ranges_ms':[[2500,3000]],'evidence_ref':'review.json'}},
            'role_bindings':{'teacher':{'voice_track':'voice1','lip_sync_subject':'Speaker 2','evidence_ref':'ui.json'}}}
        self.plan={'project_url':'https://app.heygen.com/video-translation/proofread/example',
            'baseline_version':93,'baseline_sha256':file_sha(self.before),'target_language':'mn','duration_ms':10000,
            'allowed_source_rows':[3],'interaction_constraints':copy.deepcopy(self.constraints),
            'replacements':[{'source_rows':[3],'output_rows':[3,4],'original_joiners':[''],
                'translated_joiners':[' '],'fixed_starts_ms':[2000,3000],'segments':[
                    {'output_row':3,'role':'teacher','voice_track':'voice1','lip_sync_subject':'Speaker 2','start_ms':2000,'end_ms':2160},
                    {'output_row':4,'role':'teacher','voice_track':'voice1','lip_sync_subject':'Speaker 2','start_ms':3000,'end_ms':3160}]}]}
        self.receipt={'provenance':'ego-browser-download','project_url':self.plan['project_url'],'version':93,
                      'before_version':93,'after_version':93,'excel_sha256':file_sha(self.before),'captured_at':'2026-11-18T00:00:00Z'}

    def test_split_preserves_other_rows_and_reconstructs_both_languages(self):
        result=verify_data(self.before,self.after,self.plan)
        self.assertEqual(result['unmodified_rows_exact'],2)
        self.assertEqual(result['unchanged_row_mapping'],[[2,2],[4,5]])
        self.assertTrue(result['text_restoration_exact'])

    def test_unrelated_host_text_time_voice_and_notes_changes_rejected(self):
        for column in range(6):
            rows=copy.deepcopy(self.b);rows[0][column]+='changed';table(self.after,rows)
            with self.subTest(column=column),self.assertRaisesRegex(ValueError,'unmodified_row_changed'):
                verify_data(self.before,self.after,self.plan)

    def test_source_and_target_deletion_addition_and_whitespace_changes_rejected(self):
        for column in (3,4):
            for value in ('','extra','аа '):
                rows=copy.deepcopy(self.b);rows[1][column]=value;table(self.after,rows)
                with self.subTest(column=column,value=value),self.assertRaises(ValueError):
                    verify_data(self.before,self.after,self.plan)

    def test_extra_or_unmapped_output_rows_rejected(self):
        table(self.after,self.b+[self.a[2]])
        with self.assertRaisesRegex(ValueError,'extra_unmapped_output_rows'):
            verify_data(self.before,self.after,self.plan)

    def test_scope_expansion_and_duplicate_mapping_rejected(self):
        for kind in ('scope','duplicate'):
            plan=copy.deepcopy(self.plan)
            if kind=='scope':plan['allowed_source_rows']=[2]
            else:plan['replacements'].append(copy.deepcopy(plan['replacements'][0]))
            with self.subTest(kind=kind),self.assertRaises(ValueError):verify_data(self.before,self.after,plan)

    def test_rate_change_cannot_hide_in_a_valid_picture_window(self):
        rows=copy.deepcopy(self.b);rows[1][2]='00:00:02.200';table(self.after,rows)
        plan=copy.deepcopy(self.plan);plan['replacements'][0]['segments'][0]['end_ms']=2200
        with self.assertRaisesRegex(ValueError,'language_rate'):verify_data(self.before,self.after,plan)

    def test_picture_gap_crossing_rejected_even_at_exact_750(self):
        rows=copy.deepcopy(self.b);rows[1][1:3]=['00:00:02.400','00:00:02.560'];table(self.after,rows)
        plan=copy.deepcopy(self.plan);plan['replacements'][0]['segments'][0].update(start_ms=2400,end_ms=2560)
        with self.assertRaisesRegex(ValueError,'interaction_constraint_failure'):verify_data(self.before,self.after,plan)

    def test_fixed_resume_start_cannot_move(self):
        rows=copy.deepcopy(self.b);rows[2][1:3]=['00:00:03.100','00:00:03.260'];table(self.after,rows)
        plan=copy.deepcopy(self.plan);plan['replacements'][0]['segments'][1].update(start_ms=3100,end_ms=3260)
        with self.assertRaisesRegex(ValueError,'fixed_interaction_start'):verify_data(self.before,self.after,plan)

    def test_explicit_reorder_requires_evidence_and_is_lossless(self):
        rows=copy.deepcopy(self.b)
        for column in (3,4):rows[1][column],rows[2][column]=rows[2][column],rows[1][column]
        table(self.after,rows)
        with self.assertRaises(ValueError):verify_data(self.before,self.after,self.plan)
        plan=copy.deepcopy(self.plan);plan['replacements'][0]['restore_order']=[4,3]
        with self.assertRaisesRegex(ValueError,'reorder_requires'):verify_data(self.before,self.after,plan)
        plan['replacements'][0]['reorder_evidence_ref']='actual_turns.json'
        self.assertEqual(verify_data(self.before,self.after,plan)['status'],'pass')

    def test_latest_project_version_and_hash_bindings(self):
        self.assertEqual(bound_baseline(self.before,self.receipt,self.plan),file_sha(self.before))
        observed={'provenance':'ego-browser-observation','project_url':self.plan['project_url'],'version':93}
        self.assertTrue(check_observation(self.receipt,observed))
        for update in ({'version':94},{'project_url':'another-project'},{'dirty':True},{'locked':True}):
            with self.subTest(update=update),self.assertRaises(ValueError):check_observation(self.receipt,{**observed,**update})
        plan=copy.deepcopy(self.plan);plan['baseline_sha256']='old'
        with self.assertRaisesRegex(ValueError,'baseline_hash'):bound_baseline(self.before,self.receipt,plan)
        receipt={**self.receipt,'after_version':94}
        with self.assertRaisesRegex(ValueError,'changed_during_capture'):bound_baseline(self.before,receipt,self.plan)

    def test_voice_and_face_are_independent_checks(self):
        for voice,face in [('wrong','Speaker 2'),('voice1','wrong')]:
            self.assertTrue(interaction_segment_errors('teacher',2000,2160,voice,face,self.constraints))
        result=verify_data(self.before,self.after,self.plan)
        ui={'project_url':self.plan['project_url'],'version':94,'observed_at':'now','evidence_ref':'screenshot.png',
            'segments':[{'output_row':x['output_row'],'voice_track':x['voice_track'],'lip_sync_subject':x['lip_sync_subject']} for x in result['segments']]}
        self.assertTrue(verify_ui(ui,self.plan,94,result['segments']))
        ui['segments'][0]['lip_sync_subject']='wrong'
        with self.assertRaises(ValueError):verify_ui(ui,self.plan,94,result['segments'])

    def test_touching_same_role_shots_can_merge_but_picture_gaps_cannot(self):
        windows={'teacher':{'mode':'on_screen','allowed_ranges_ms':[[0,1000],[1000,2000]],'forbidden_ranges_ms':[],'evidence_ref':'shots.json'}}
        self.assertEqual(picture_errors('teacher',500,1800,windows),[])
        windows['teacher']['allowed_ranges_ms'][1][0]=1100
        self.assertIn('dub_not_fully_inside_allowed_picture',picture_errors('teacher',500,1800,windows))

    def test_offscreen_requires_no_lip_sync_face(self):
        constraints=copy.deepcopy(self.constraints)
        constraints['picture_windows_by_role']['teacher']['mode']='off_screen'
        self.assertIn('off_screen_requires_no_face',interaction_segment_errors('teacher',2000,2160,'voice1','Speaker 2',constraints))
        constraints['role_bindings']['teacher']['lip_sync_subject']='Off-screen'
        self.assertEqual(interaction_segment_errors('teacher',2000,2160,'voice1','Off-screen',constraints),[])

    def test_actual_merge_entry_enforces_declared_picture_constraint(self):
        raw=serialize([Cue('1',2000,2200,('аа',))])
        group={'cue_ids':['1'],'sentence_reviewed':True,'role':'teacher','voice_track':'voice1','lip_sync_subject':'Speaker 2'}
        plan={'source_sha256':sha(raw),'target_language':'mn','layout':{'mode':'mono'},'mode':'rate','rate':750,
              'counter':'unicode_letters_digits','rate_unit':'effective_characters_per_minute','end_limit_ms':5000,
              'anchors_ms':{'1':2000},'groups':[group],'merge_constraints':{**copy.deepcopy(self.constraints),
              'speakers_by_cue':{'1':'teacher'},'protected_ranges_ms':[]}}
        output,_=merge(raw,plan)
        manifest={'source_sha256':sha(raw),'target_sha256':sha(output),'target_language':'mn','duration_ms':5000,
                  'anchors_ms':[2000],'groups':[group],'speakers_by_cue':{'1':'teacher'},'protected_ranges_ms':[],**self.constraints}
        self.assertTrue(check(raw,output,manifest)['picture_constraints_checked'])
        plan['merge_constraints']['picture_windows_by_role']['teacher']['forbidden_ranges_ms']=[[2100,2200]]
        with self.assertRaisesRegex(ValueError,'forbidden_picture'):merge(raw,plan)

    def test_historical_cli_cannot_authorize_live_edits(self):
        plan=self.directory/'plan.json';receipt=self.directory/'receipt.json';report=self.directory/'report.json'
        plan.write_text(json.dumps(self.plan));receipt.write_text(json.dumps({**self.receipt,'provenance':'historical-fixture'}))
        command=[sys.executable,str(Path(__file__).with_name('proofread_revision.py')),'verify','--historical',
                 '--baseline',str(self.before),'--candidate',str(self.after),'--plan',str(plan),'--receipt',str(receipt),'--report',str(report)]
        result=subprocess.run(command,capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        data=json.loads(report.read_text());self.assertFalse(data['ready_for_live_edit']);self.assertFalse(data['saved_revision_verified'])
        again=subprocess.run(command,capture_output=True,text=True,timeout=10)
        self.assertNotEqual(again.returncode,0)

    def test_file_lock_prevents_double_run(self):
        with file_lock(self.directory):
            with self.assertRaises(FileExistsError):
                with file_lock(self.directory):pass
        self.assertFalse((self.directory/'.proofread-revision.lock').exists())

    def test_browser_console_marker_is_accepted_from_stderr(self):
        payload={'project_url':self.plan['project_url'],'version':93,'before_version':93,'after_version':93}
        result=SimpleNamespace(returncode=0,stdout='',stderr='PROOFREAD_SNAPSHOT_JSON '+json.dumps(payload)+'\n')
        with patch('proofread_snapshot.subprocess.run',return_value=result):
            receipt=observe(19,'p1',self.plan['project_url'],self.before)
        self.assertEqual(receipt['excel_sha256'],file_sha(self.before))
        self.assertEqual(receipt['provenance'],'ego-browser-download')

    def test_missing_duplicate_or_failed_browser_receipt_is_rejected(self):
        marker='PROOFREAD_SNAPSHOT_JSON '+json.dumps({'version':93})+'\n'
        for result in [SimpleNamespace(returncode=0,stdout='',stderr=''),
                       SimpleNamespace(returncode=0,stdout=marker,stderr=marker),
                       SimpleNamespace(returncode=1,stdout='',stderr=marker)]:
            with self.subTest(result=result),patch('proofread_snapshot.subprocess.run',return_value=result),self.assertRaises(ValueError):
                observe(19,'p1',self.plan['project_url'])


if __name__=='__main__':unittest.main()
