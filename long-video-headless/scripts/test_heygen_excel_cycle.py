"""Offline official-shaped Excel workflow; no live browser or course mutation."""
import copy
import io
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile
from xml.sax.saxutils import escape

import heygen_xlsx as x
from heygen_upload import (REQUIRED_HEYGEN_PROOFREAD_SETTINGS, proofread_contract,
                           verify_readback, submit_existing)
from proofread_snapshot import capture_reference, page_exchange
from delivery_plan import adopt, record, sha
from xlsx_io import read_xlsx
import test_heygen_xlsx as fixtures


class ExcelCycle(unittest.TestCase):
    def setUp(self):
        fixtures.UploadWorkbookTests.setUp(self)
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name).resolve()
        self.binding={'account':'fixture@example.invalid','workspace':'fixture-space',
          'proofread_project_id':'hg','ordinal':1,'language':'fr','video_identity':'asset-fixture'}
        self.settings=[{'speaker':'堪布','track':'tr1','voice':'v1'}]
        self.meta={'binding':self.binding,'version':8,'before_version':8,'after_version':8,
          'provenance':'ego-browser-download','settings':self.settings,**proofread_contract()}
        for key in ('reference','target'):
            mp=Path(self.plan[key]['segments']['path']);m=json.loads(mp.read_text());m['team_version']='v1';mp.write_text(json.dumps(m));self.plan[key]['segments']=record(mp)
        self.output,self.report=x.transfer_speakers(self.reference,self.target,self.plan)

    def six(self,raw):
        with zipfile.ZipFile(io.BytesIO(raw)) as src:
            xml=__import__('xml.etree.ElementTree',fromlist=['ElementTree']).fromstring(src.read('xl/worksheets/sheet1.xml'))
            for row in xml.find(x.q('sheetData')):
                for cell in list(row):
                    if cell.get('r')[0] in 'BC':row.remove(cell)
            out=io.BytesIO()
            with zipfile.ZipFile(out,'w') as dst:
                for n in src.namelist():dst.writestr(n,__import__('xml.etree.ElementTree',fromlist=['ElementTree']).tostring(xml) if n=='xl/worksheets/sheet1.xml' else src.read(n))
            return out.getvalue()

    def six_plan(self):
        plan=copy.deepcopy(self.plan);ref=self.six(self.reference);tar=self.six(self.target)
        for key,raw in [('reference',ref),('target',tar)]:
            plan[key]['xlsx_sha256']=__import__('hashlib').sha256(raw).hexdigest()
            for kind in ['columns','expected_headers']:
                for role in ['track','voice']:plan[key][kind].pop(role,None)
        snapshot=self.root/'ref.json';adopt(snapshot,{**self.meta,'roles_reviewed':True,'excel_sha256':plan['reference']['xlsx_sha256']})
        plan['reference_snapshot']=record(snapshot)
        return plan,ref,tar

    def test_real_six_columns_use_page_settings_without_inventing_columns(self):
        plan,ref,tar=self.six_plan();out,report=x.transfer_speakers(ref,tar,plan)
        self.assertEqual(report['expected_settings'],self.settings)
        book=read_xlsx(io.BytesIO(out),'Export')
        self.assertNotIn('B1',book['cells']);self.assertNotIn('C1',book['cells'])
        verify_readback(out,out,plan['target'],report['expected_settings'],self.meta)

    def test_missing_reference_ui_or_changed_hash_rejects_six_column_transfer(self):
        plan,ref,tar=self.six_plan()
        p=Path(plan['reference_snapshot']['path']);value=json.loads(p.read_text());value['binding']['proofread_project_id']='other';p.write_text(json.dumps(value))
        plan['reference_snapshot']=record(p)
        with self.assertRaisesRegex(ValueError,'参考声音设置'):x.transfer_speakers(ref,tar,plan)

    def test_readback_rejects_each_changed_field_and_group_count(self):
        from test_heygen_xlsx import workbook
        for col in range(8):
            rows=[['堪布','tr1','v1','0.1','2.1','中文甲 中文乙','Un et deux.','']]
            rows[0][col]+='x'
            with self.subTest(col=col),self.assertRaises((ValueError,ArithmeticError)):
                verify_readback(self.output,workbook(rows),self.plan['target'],self.settings,self.meta)
        with self.assertRaises(ValueError):
            verify_readback(self.output,self.reference,self.plan['target'],self.settings,self.meta)

    def test_ui_voice_change_is_not_hidden_by_equal_excel(self):
        bad={**self.meta,'settings':[{'speaker':'堪布','track':'tr1','voice':'changed'}]}
        with self.assertRaisesRegex(ValueError,'Voice / Track'):
            verify_readback(self.output,self.output,self.plan['target'],self.settings,bad)

    def packet(self):
        files={}
        for k,val in [('reference',self.reference),('template',self.target),('output',self.output),('plan',self.plan),('report',self.report)]:
            p=self.root/(k+('.xlsx' if isinstance(val,bytes) else '.json'));adopt(p,val);files[k]=record(p)
        bundle=self.root/'bundle.json';adopt(bundle,files)
        packet={'action':'add-language-in-same-proofread','upload_format':'xlsx','upload_video':False,
          'allow_create_project':False,**proofread_contract(),'account':self.binding['account'],'workspace':self.binding['workspace'],
          'proofread_project_id':'hg','ordinal':1,'language':'fr','asset_id':'asset-fixture','upload_xlsx':files['output'],'workbook_evidence':record(bundle)}
        manifest=json.loads(Path(self.plan['target']['segments']['path']).read_text())
        segment=manifest['segments'][0]
        packet.update(binding=manifest['binding'],shared_plan=manifest['shared_plan'],team_version=manifest.get('team_version','v1'),
                      final_srt=segment['srt'],source_ids_by_cue=segment['source_ids_by_cue'])
        profile={'binding':self.binding}
        auth={'purpose':'heygen-excel-existing','approved':True,'evidence':'offline fixture','binding':self.binding,
          'upload_sha256':packet['upload_xlsx']['sha256'],'saved_version':8}
        return packet,profile,auth

    def test_submit_and_repeat_reconciles_before_mutation(self):
        packet,profile,auth=self.packet();calls=[]
        def read(p,output=None):
            Path(output).write_bytes(self.target if not calls else self.output);return self.meta
        def submit(p,output=None,**kw):
            calls.append('one import');Path(output).write_bytes(self.output);return {**self.meta,'version':9}
        with patch('proofread_snapshot.read_exchange',side_effect=read),patch('proofread_snapshot.page_exchange',side_effect=submit):
            first=submit_existing(packet,profile,auth,state_directory=self.root/'state')
            again=submit_existing(packet,profile,auth,state_directory=self.root/'state')
        self.assertEqual(len(calls),1);self.assertFalse(first['already_saved']);self.assertTrue(again['already_saved'])

    def test_unknown_timeout_never_replays_submission(self):
        packet,profile,auth=self.packet()
        def read(p,output=None):Path(output).write_bytes(self.target);return self.meta
        with patch('proofread_snapshot.read_exchange',side_effect=read),patch('proofread_snapshot.page_exchange',side_effect=TimeoutError('unknown')) as mutate:
            with self.assertRaises(TimeoutError):submit_existing(packet,profile,auth,state_directory=self.root/'state')
            with self.assertRaisesRegex(ValueError,'禁止盲重传'):submit_existing(packet,profile,auth,state_directory=self.root/'state')
            self.assertEqual(mutate.call_count,1)

    def test_wrong_workspace_language_version_or_auth_blocks_before_mutation(self):
        packet,profile,auth=self.packet()
        with patch('proofread_snapshot.page_exchange') as live:
            for key in ['account','workspace','proofread_project_id','ordinal','language','video_identity']:
                bad=copy.deepcopy(profile);bad['binding'][key]='other'
                with self.subTest(key=key),self.assertRaises(ValueError):submit_existing(packet,bad,auth,state_directory=self.root/'state')
            live.assert_not_called()

    def test_each_unsafe_or_missing_page_setting_blocks_before_import(self):
        packet,profile,auth=self.packet()
        for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
            for state in ('unsafe','missing'):
                meta=copy.deepcopy(self.meta)
                if state=='unsafe':meta[field]='speed' if field=='mode' else not want
                else:meta.pop(field);meta['proofread_settings'].pop(field)
                def read(p,output=None):Path(output).write_bytes(self.target);return meta
                with self.subTest(field=field,state=state),patch('proofread_snapshot.read_exchange',side_effect=read),patch('proofread_snapshot.page_exchange') as mutate:
                    with self.assertRaisesRegex(ValueError,field):
                        submit_existing(packet,profile,auth,state_directory=self.root/'state')
                    mutate.assert_not_called()

    def test_each_explicit_unsafe_readback_is_rejected_even_when_excel_matches(self):
        for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
            bad={**self.meta,field:'speed' if field=='mode' else not want}
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,field):
                verify_readback(self.output,self.output,self.plan['target'],self.settings,bad)

    def test_saved_speed_readback_is_never_reported_as_success(self):
        packet,profile,auth=self.packet()
        def read(p,output=None):Path(output).write_bytes(self.target);return self.meta
        def submit(p,output=None,**kw):
            Path(output).write_bytes(self.output)
            return {**self.meta,'version':9,'mode':'speed'}
        with patch('proofread_snapshot.read_exchange',side_effect=read),patch('proofread_snapshot.page_exchange',side_effect=submit):
            with self.assertRaisesRegex(ValueError,'mode'):
                submit_existing(packet,profile,auth,state_directory=self.root/'state')

    @unittest.skipUnless(shutil.which('node'), 'Node required to execute the offline page adapter')
    def test_page_adapter_observes_all_controls_and_blocks_before_any_mutation(self):
        profile={'binding':self.binding,'route':'official-proofread-page','observed_profile_evidence':'offline DOM fixture',
                 'space':'offline','page':'offline','project_url':'https://app.heygen.com/video-translation/proofread/hg',
                 'identity':{k:{'selector':'#'+k} for k in self.binding},'version':{'selector':'#version'},
                 'settings':{'row':'.speaker-row',**{k:{'selector':'.'+k} for k in ('speaker','track','voice')}},
                 'proofread_controls':{}}
        values={'#'+k:str(v) for k,v in self.binding.items()}
        values.update({'#version':'8','.speaker':'堪布','.track':'tr1','.voice':'v1'})
        for key,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
            if key=='generation_allowed':continue
            spec={'selector':'#'+key}
            spec.update({'values':{'Precision':'precision','Speed':'speed'}} if key=='mode'
                        else {'false_value':'false','true_value':'true'})
            profile['proofread_controls'][key]=spec
            values['#'+key]='Precision' if key=='mode' else json.dumps(want)
        run=subprocess.run
        def adapter(current_values):
            def execute(command,*,input,**kw):
                self.assertEqual(command,['ego-browser','nodejs'])
                harness='const fixture='+json.dumps(current_values)+';\n'+r'''
function element(selector) {
  if(!(selector in fixture))return [];
  return [{value:fixture[selector],getClientRects:()=>[1]}];
}
const row={getClientRects:()=>[1],querySelectorAll:element};
globalThis.document={body:{innerText:'Saved'},querySelectorAll:(s)=>s==='.speaker-row'?[row]:element(s)};
const fixturePage={url:async()=> 'https://app.heygen.com/video-translation/proofread/hg',
  evaluate:async(fn,arg)=>fn(arg),click:async()=>{throw Error('MUTATION_REACHED');}};
async function taskSpace(){return {page:()=>fixturePage};}
'''
                return run([shutil.which('node'),'--input-type=module'],input=harness+input,
                           text=True,capture_output=True,timeout=10)
            return execute
        with patch('proofread_snapshot.subprocess.run',side_effect=adapter(values)):
            meta=page_exchange(profile)
        self.assertEqual(meta['proofread_settings'],REQUIRED_HEYGEN_PROOFREAD_SETTINGS)
        for key,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
            if key=='generation_allowed':continue
            wrong={**values,'#'+key:'Speed' if key=='mode' else json.dumps(not want)}
            with self.subTest(key=key),patch('proofread_snapshot.subprocess.run',side_effect=adapter(wrong)):
                with self.assertRaisesRegex(ValueError,'unsafe_proofread_setting:'+key):
                    page_exchange(profile,upload=self.root/'offline.xlsx')
        missing=copy.deepcopy(profile);missing['proofread_controls'].pop('mode')
        with patch('proofread_snapshot.subprocess.run',side_effect=adapter(values)):
            with self.assertRaisesRegex(ValueError,'missing_proofread_setting:mode'):
                page_exchange(missing,upload=self.root/'offline.xlsx')

    def test_reference_download_cached_until_saved_version_changes(self):
        profile={'binding':self.binding};course={'root':str(self.root),'content':'演讲'};downloads=[]
        def read(p,output=None):
            if output:Path(output).write_bytes(self.output);downloads.append(output)
            return {**self.meta,'excel_sha256':__import__('hashlib').sha256(self.output).hexdigest()}
        with patch('proofread_snapshot.read_exchange',side_effect=read):
            first=capture_reference(course,profile,reviewed=True,evidence='offline')
            same=capture_reference(course,profile,reviewed=True,evidence='offline')
            self.meta['version']=9
            changed=capture_reference(course,profile,reviewed=True,evidence='offline')
        self.assertFalse(first['cache_hit']);self.assertTrue(same['cache_hit']);self.assertEqual(len(downloads),2)
        self.assertTrue((self.root/'临时/合并字幕/演讲/fr/01/历史/v8/已校对.xlsx').exists())

    def test_page_profile_must_be_observed(self):
        with self.assertRaisesRegex(ValueError,'missing_observed'):
            page_exchange({'binding':self.binding})


class TemplateSanitization(unittest.TestCase):
    def test_official_shaped_sample_removes_all_private_payloads(self):
        from test_proofread_revision import table
        with TemporaryDirectory() as td:
            p=Path(td)/'sample.xlsx';table(p,[['private-speaker','00:00:00.000','00:00:01.000','PRIVATE COURSE','PRIVATE TEXT','PRIVATE NOTES']])
            raw=p.read_bytes();receipt={'provenance':'ego-browser-download','excel_sha256':__import__('hashlib').sha256(raw).hexdigest(),'version':2,'before_version':2,'after_version':2}
            result=x.sanitized_template(raw,receipt)
            with zipfile.ZipFile(io.BytesIO(result)) as z:
                data=b''.join(z.read(n) for n in z.namelist())
            self.assertNotIn(b'PRIVATE',data);self.assertNotIn(b'private-speaker',data)
            book=read_xlsx(io.BytesIO(result));self.assertEqual(book['cells']['A1'],'speaker')
            self.assertFalse(any(v for a,v in book['cells'].items() if not a.endswith('1')))

    def test_offline_proof_cannot_promote_a_reusable_template(self):
        with TemporaryDirectory() as td:
            root=Path(td);sample=root/'official-sanitized.xlsx';sample.write_bytes(b'fixture')
            adopt(root/'template.json',{'template_sha256':sha(sample),'reusable':False})
            proof=root/'fake.json';adopt(proof,{'status':'saved-readback-verified','network_executed':False})
            with self.assertRaisesRegex(ValueError,'不能用离线'):
                x.template_cli(['template-verify','--directory',str(root),'--roundtrip',str(proof)])
            self.assertFalse(json.loads((root/'template.json').read_text())['reusable'])

    def test_unverified_sample_falls_back_to_same_page_export(self):
        with TemporaryDirectory() as td:
            root=Path(td);sample=root/'official-sanitized.xlsx';sample.write_bytes(b'fixture')
            adopt(root/'template.json',{'template_sha256':sha(sample),'reusable':False})
            binding={k:'fixture' for k in ('account','workspace','proofread_project_id','ordinal','language','video_identity')}
            receipt=root/'snapshot.json';adopt(receipt,{'provenance':'ego-browser-download','excel_sha256':sha(sample),'binding':binding})
            self.assertEqual(x.resolve_template(root,sample,receipt,binding),sample)
            with self.assertRaisesRegex(ValueError,'identity_mismatch'):x.resolve_template(root,sample,receipt,{**binding,'language':'other'})

if __name__=='__main__':unittest.main()
