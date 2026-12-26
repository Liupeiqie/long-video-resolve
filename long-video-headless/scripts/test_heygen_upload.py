"""Offline upload preparation contract; no remote service or Resolve is used."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import subprocess
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve/scripts'))
import delivery_plan as d
from heygen_upload import (REQUIRED_HEYGEN_PROOFREAD_SETTINGS, ledger, media_key,
                           proofread_contract, register_proofread,
                           validate_remote)
from subtitles import Cue, parse, serialize


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.run = self.root/'run'; self.run.mkdir()
        self.manifest = {'root':str(self.root),'course':'测试课程','content':'演讲','project':'course',
                         'timelines':{'02':'测试课程演讲二号'},'source':{'rate':'25'}}
        self.course = self.root/'course.json'; d.adopt(self.course,self.manifest)
        self.source = self.root/'source.srt'
        self.raw = [Cue(str(i),i*1000,i*1000+800,(text,))
                    for i,text in enumerate(['甲。','乙。','丙。','丁。'],1)]
        self.source.write_bytes(serialize(self.raw))
        snapshot={'timeline_id':'t','project_id':'p','markers':{},'settings':{'timelineFrameRate':'25'}}
        snapshot['fingerprint']=d.fingerprint(snapshot)
        anchor_path=self.run/'anchors.sdk.json';d.adopt(anchor_path,snapshot)
        self.binding = {'project':'course','content':'演讲','timeline_id':'t','project_id':'p',
                        'fingerprint':snapshot['fingerprint'],'source_srt_sha256':d.sha(self.source)}
        d.adopt(self.run/'edit.json',{'frames':250,'course_sha256':d.sha(self.course),
                                    'srt_sha256':d.sha(self.source)})
        d.adopt(self.run/'rough-delivery.json',{'project':'course','timeline':'测试课程演讲二号','timeline_id':'t',
            'chinese_srt':str(self.source),'chinese_srt_sha256':d.sha(self.source),
            'candidate_fingerprint':snapshot['fingerprint'],'anchor_snapshot':str(anchor_path)})
        d.adopt(self.run/'finish-report.json',{'timeline_id':'t','candidate_fingerprint':snapshot['fingerprint'],
            'finish_pass':True,'live_readback_verified':True,'edit_sha256':d.sha(self.run/'edit.json')})
        d.adopt(self.run/'anchor-report.json',{'timeline_id':'t','candidate_fingerprint':snapshot['fingerprint'],
            'anchors_verified':True})
        d.adopt(self.run/'scope.json',{'turns':[]})
        self.review = self.root/'source-review.json'
        self.source_review = {'binding':self.binding,'timing_reviewed':True,'evidence':'test-only reviewed source windows',
            'max_duration_ms':90000,'speakers_by_cue':{c.id:'lecturer' for c in self.raw},
            'groups':[{'cue_ids':['1','2'],'sentence_reviewed':True},
                      {'cue_ids':['3','4'],'sentence_reviewed':True}]}
        d.adopt(self.review,self.source_review)
        self.source_merge = d.prepare_source_merge(self.course,self.run,self.review)
        self.languages = []
        for name,code,groups in [('蒙语','mn',[['1','2','3','4']]),
                                 ('意大利语','it',[['1'],['2','3'],['4']])]:
            cues=[];counts={}
            for i,ids in enumerate(groups,1):
                original=[self.raw[int(cid)-1] for cid in ids]
                cues.append(Cue(str(i),original[0].start,original[-1].end,
                                (f'{code} approved target language sentence number {i}'*3,*(line for c in original for line in c.lines))))
                counts[str(i)] = 1
            path=d.merged_caption_path(self.manifest,name,'v1'); d.adopt(path,serialize(cues))
            receipt=self.run/'languages'/name/'v1/merge.json'
            d.adopt(receipt,{'binding':self.binding,'language':name,'language_code':code,'team_version':'v1',
                'srt':d.record(path),'groups':[{'cue_ids':ids} for ids in groups],'target_line_counts':counts})
            self.languages.append(receipt)
        self.segments_review=self.root/'segments-review.json'
        d.adopt(self.segments_review,{'binding':self.binding,'languages':['蒙语','意大利语'],'natural_breaks':[]})
        self.plan=d.prepare_segments(self.course,self.run,self.segments_review,self.languages,self.source_merge)
        segment=d.load(self.plan)['segments'][0]
        video=Path(segment['video']);video.parent.mkdir(parents=True,exist_ok=True); video.write_bytes(b'local contract fixture, not a video')
        self.video=video
        d.adopt(self.run/'verified-exports/01.json',{'status':'file-checks-passed','binding':self.binding,
            'frames':segment['frames'],'plan_sha256':d.sha(self.plan),'video':d.record(video),
            'picture_without_subtitles':True,'bytes':video.stat().st_size,
            'media':{'mime_type':'video/quicktime','video':{'codec':'hevc','profile':'Main 10'}}})
        self.approval=self.root/'approval.json'
        d.adopt(self.approval,{'binding':self.binding,'purpose':'heygen-upload','plan_sha256':d.sha(self.plan),
            'approved':True,'human_reviewed':True,'evidence':'synthetic approval for local contract test',
            'segments':[1],'account':'test@example.invalid','workspace':'test-workspace','route':'heygen-oauth-proofread'})

    def workbook_bundle(self, language):
        import io, zipfile
        import xml.etree.ElementTree as ET
        from heygen_xlsx import NS, transfer_speakers
        from merged_workbook import HEADERS
        directory=self.root/'excel-fixture'/language
        bundle=directory/'bundle.json'
        if bundle.exists():return bundle
        manifest_path=self.run/'languages'/language/'v1/segments.json'
        manifest=d.load(manifest_path)
        template=d.bound_file(manifest['segments'][0]['xlsx'])
        raw=template.read_bytes()
        ref_manifest=self.run/'languages/中文/source-segments.json'
        reference_raw=d.bound_file(d.load(ref_manifest)['segments'][0]['xlsx']).read_bytes()
        out=io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(reference_raw)) as src, zipfile.ZipFile(out,'w') as dst:
            for name in src.namelist():
                data=src.read(name)
                if name=='xl/worksheets/sheet1.xml':
                    xml=ET.fromstring(data)
                    for row in xml.findall('{'+NS+'}sheetData/{'+NS+'}row')[1:]:
                        for cell,value in zip(list(row)[:3],['speaker-fixture','track-fixture','voice-fixture']):
                            cell.find('.//{'+NS+'}t').text=value
                    data=ET.tostring(xml)
                dst.writestr(name,data)
        reference=directory/'reference.xlsx';d.adopt(reference,out.getvalue())
        def spec(path, segments):
            return {'xlsx_sha256':d.sha(path),'segments':d.record(segments),
                    'sheet':'Export','time_format':'seconds',
                    'columns':dict(zip((h.lower() for h in HEADERS),'ABCDEFGH')),
                    'expected_headers':{h.lower():h for h in HEADERS}}
        plan={'reference_reviewed':True,'evidence':'synthetic reviewed roles',
              'proofread_project_id':'fixture-proofread','ordinal':1,
              'reference':spec(reference,ref_manifest),'target':spec(template,manifest_path)}
        output,report=transfer_speakers(reference.read_bytes(),raw,plan)
        paths={'plan':directory/'plan.json','output':directory/'upload.xlsx',
               'report':directory/'report.json'}
        for key,value in [('plan',plan),('output',output),('report',report)]:d.adopt(paths[key],value)
        d.adopt(bundle,{**{k:d.record(v) for k,v in paths.items()},
                        'reference':d.record(reference),'template':d.record(template)})
        return bundle

    def packet(self,language='蒙语'):
        return d.upload_packet(self.course,self.run,self.approval,language,'v1',1,self.workbook_bundle(language))

    def remote(self,key,**changes):
        value={'media_key':key,'account':'test@example.invalid','workspace':'test-workspace',
            'video_sha256':d.sha(self.video),'asset_id':'fixture-asset','proofread_project_id':'fixture-proofread',
            'remote_verified':True,**proofread_contract(),'evidence':'synthetic remote readback; not a real upload'}
        value.update(changes)
        path=self.root/('remote-'+str(len(list(self.root.glob('remote-*.json'))))+'.json')
        d.adopt(path,value)
        return path

    def test_legacy_project_background_readback_upgrades_without_reupload_or_id_change(self):
        initial=self.packet();key=initial['media_key'];folder=ledger(self.manifest,key)
        current_path=self.remote(key);current=d.load(current_path);old=dict(current)
        old.pop('proofread_settings');old.pop('keep_background_sound')
        d.adopt(folder/'proofread.json',old)
        with self.assertRaisesRegex(ValueError,'背景声'):self.packet()
        register_proofread(self.manifest,current_path)
        result=self.packet()
        self.assertEqual(result['action'],'add-language-in-same-proofread')
        self.assertFalse(result['upload_video'])
        self.assertEqual(result['proofread_project_id'],old['proofread_project_id'])
        self.assertEqual(len(list((folder/'proofread-receipts').glob('*.json'))),2)

    def test_one_video_three_different_cue_counts_one_project(self):
        initial=self.packet()
        self.assertEqual(initial['action'],'upload-video-and-create-proofread')
        self.assertEqual(initial['status'],'prepared-not-uploaded')
        self.assert_required_settings(initial)
        self.assert_required_settings(d.load(initial['intent']['path']))
        chinese=parse(d.bound_file(initial['source_srt']).read_bytes()).cues
        self.assertEqual(len(chinese),2)
        self.assertEqual([c.lines for c in chinese],[('甲。','乙。'),('丙。','丁。')])
        self.assertEqual([(c.start,c.end) for c in chinese],[(1000,2800),(3000,4800)])
        self.assertNotIn('upload_srt',initial)
        waiting=self.packet('意大利语')
        self.assertEqual(waiting['action'],'await-existing-proofread')
        self.assertNotIn('video',waiting)
        register_proofread(self.manifest,self.remote(initial['media_key']))
        for language,count in [('蒙语',1),('意大利语',3)]:
            packet=self.packet(language)
            self.assertEqual(packet['action'],'add-language-in-same-proofread')
            self.assertEqual(packet['proofread_project_id'],'fixture-proofread')
            self.assertEqual(packet['asset_id'],'fixture-asset')
            self.assertFalse(packet['upload_video']); self.assertFalse(packet['allow_create_project'])
            self.assertFalse(packet['network_executed']);self.assertFalse(packet['generation_allowed'])
            self.assert_required_settings(packet)
            self.assert_required_settings(d.load(packet['packet']['path']))
            self.assertNotIn('video',packet);self.assertNotIn('source_srt',packet)
            target=parse(d.bound_file(packet['companion_srt']).read_bytes()).cues
            self.assertEqual(packet['upload_format'],'xlsx')
            self.assertNotIn('upload_srt',packet)
            self.assertTrue(d.bound_file(packet['upload_xlsx']).is_file())
            bilingual=parse(d.bound_file(packet['final_srt']).read_bytes()).cues
            self.assertEqual(len(target),count)
            self.assertEqual([(c.id,c.start,c.end) for c in target],[(c.id,c.start,c.end) for c in bilingual])
            self.assertTrue(all(len(c.lines)==1 for c in target))
            self.assertEqual(self.packet(language),packet)
        self.assertEqual(len(list((self.root/'临时/heygen-upload').glob('*/intent.json'))),1)
        self.assertEqual(self.source.read_bytes(),serialize(self.raw))

    def assert_required_settings(self, value):
        expected={'mode':'precision','enable_video_stretching':False,'disable_music_track':True,
                  'enable_speech_enhancement':False,'keep_the_same_format':True,
                  'keep_background_sound':False,'proofread_before_translate':True,'generation_allowed':False}
        self.assertEqual(REQUIRED_HEYGEN_PROOFREAD_SETTINGS, expected)
        self.assertEqual(value['proofread_settings'], expected)
        for key,want in expected.items():
            self.assertIs(type(value[key]),type(want))
            self.assertEqual(value[key],want)

    def test_registration_rejects_each_wrong_missing_or_conflicting_setting(self):
        first=self.packet();key=first['media_key'];folder=ledger(self.manifest,key)
        for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
            bad='speed' if field=='mode' else not want
            for location in ('flat','nested','missing','wrong-type'):
                value=d.load(self.remote(key))
                if location=='flat':value[field]=bad
                elif location=='nested':value['proofread_settings'][field]=bad
                elif location=='wrong-type':value[field]='precision ' if field=='mode' else int(want)
                else:
                    value.pop(field);value['proofread_settings'].pop(field)
                path=self.root/'bad-remote.json';path.write_text(json.dumps(value))
                with self.subTest(field=field,location=location),self.assertRaisesRegex(ValueError,field):
                    register_proofread(self.manifest,path)
                self.assertFalse((folder/'proofread.json').exists())

    def test_legacy_ledger_read_only_compatibility_never_hides_explicit_violations(self):
        first=self.packet();folder=ledger(self.manifest,first['media_key'])
        intent_path=folder/'intent.json';intent=d.load(intent_path)
        remote=d.load(self.remote(first['media_key']))
        for value in (intent,remote):
            value.pop('proofread_settings')
            for field in REQUIRED_HEYGEN_PROOFREAD_SETTINGS:
                if field not in ('keep_background_sound','generation_allowed'):value.pop(field)
        intent_path.write_text(json.dumps(intent));d.adopt(folder/'proofread.json',remote)
        before=(intent_path.read_bytes(),(folder/'proofread.json').read_bytes())
        packet=self.packet('意大利语')
        self.assertEqual(packet['action'],'add-language-in-same-proofread')
        self.assert_required_settings(packet)
        self.assertEqual(before,(intent_path.read_bytes(),(folder/'proofread.json').read_bytes()))
        path=self.root/'legacy-remote.json';path.write_text(json.dumps(remote))
        with self.assertRaisesRegex(ValueError,'mode'):register_proofread(self.manifest,path)
        for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,field):
                validate_remote(intent,{**remote,field:'speed' if field=='mode' else not want})

    def test_repeated_or_interrupted_prepare_never_reuploads(self):
        initial=self.packet()
        for _ in range(3):
            repeat=self.packet()
            self.assertEqual(repeat['action'],'await-existing-proofread')
            self.assertNotIn('video',repeat)
        self.assertFalse((ledger(self.manifest,initial['media_key'])/'proofread.json').exists())

    def test_remote_receipt_mismatch_unverified_and_conflicting_project_rejected(self):
        initial=self.packet();key=initial['media_key']
        for changes in [{'video_sha256':'0'*64},{'account':'other'},{'workspace':'other'},
                        {'remote_verified':False},{'evidence':''},{'asset_id':''},{'proofread_project_id':''}]:
            with self.subTest(changes=changes),self.assertRaisesRegex(ValueError,'实际远端回读依据'):
                register_proofread(self.manifest,self.remote(key,**changes))
        good=self.remote(key);register_proofread(self.manifest,good);register_proofread(self.manifest,good)
        with self.assertRaisesRegex(ValueError,'版本不同'):
            register_proofread(self.manifest,self.remote(key,proofread_project_id='duplicate-project'))

    def test_initial_source_cannot_silently_change(self):
        initial=self.packet();intent=ledger(self.manifest,initial['media_key'])/'intent.json'
        value=d.load(intent);value['source_srt']['sha256']='0'*64
        intent.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'不重复上传'):
            self.packet('意大利语')

    def test_missing_source_merge_and_cross_speaker_are_rejected(self):
        with self.assertRaisesRegex(ValueError,'不回退逐条稿'):
            d.prepare_segments(self.course,self.run,self.segments_review,self.languages)
        for changes in [{'timing_reviewed':False},{'binding':{}},
                        {'speakers_by_cue':{'1':'lecturer','2':'audience','3':'lecturer','4':'lecturer'}}]:
            review=self.root/'bad-review.json';review.write_text(json.dumps({**self.source_review,**changes}))
            with self.assertRaises(ValueError):d.prepare_source_merge(self.course,self.run,review)

    def test_old_raw_source_receipt_cannot_be_used(self):
        source=self.run/'languages/中文/source-segments.json'
        value=d.load(source);value['timing']='unmerged';source.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'未合并中文稿'):
            d.upload_packet(self.course,self.run,self.approval,'蒙语','v1',1)

    def test_tampered_subtitle_and_video_are_rejected(self):
        target=d.merged_caption_path(self.manifest,'蒙语','v1',1)
        target.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'版本不符'):self.packet()
        self.video.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'版本不符'):self.packet('意大利语')

    def test_missing_excel_waits_and_tampered_excel_rejected(self):
        first=self.packet();register_proofread(self.manifest,self.remote(first['media_key']))
        result=d.upload_packet(self.course,self.run,self.approval,'蒙语','v1',1)
        self.assertEqual(result['action'],'await-verified-excel')
        bundle=self.workbook_bundle('蒙语')
        d.bound_file(d.load(bundle)['output']).write_bytes(b'corrupt')
        with self.assertRaises(ValueError):self.packet()

    def test_excel_project_and_roles_cannot_be_swapped(self):
        first=self.packet();register_proofread(self.manifest,self.remote(first['media_key']))
        bundle_path=self.workbook_bundle('蒙语');bundle=d.load(bundle_path)
        plan_path=d.bound_file(bundle['plan']);plan=d.load(plan_path)
        plan['proofread_project_id']='another-project'
        plan_path.write_text(json.dumps(plan))
        bundle['plan']=d.record(plan_path);bundle_path.write_text(json.dumps(bundle))
        with self.assertRaisesRegex(ValueError,'校对项目'):self.packet()

    def test_companion_xlsx_matches_srt_and_is_deterministic(self):
        import io
        from xlsx_io import read_xlsx
        from merged_workbook import workbook
        for language in ['中文','蒙语','意大利语']:
            path=(self.run/'languages/中文/source-segments.json' if language=='中文'
                  else self.run/'languages'/language/'v1/segments.json')
            row=d.load(path)['segments'][0]
            raw=d.bound_file(row['srt']).read_bytes()
            layout={'mode':'bilingual','target_line_counts':row['target_line_counts']} if language!='中文' else None
            excel=d.bound_file(row['xlsx']).read_bytes()
            self.assertEqual(excel,workbook(raw,layout))
            cells=read_xlsx(io.BytesIO(excel),'Export')['cells']
            for i,cue in enumerate(parse(raw).cues,2):
                self.assertEqual(cells['D'+str(i)],f'{cue.start/1000:.3f}')
                self.assertEqual(cells['E'+str(i)],f'{cue.end/1000:.3f}')
                if language!='中文':self.assertEqual(cells['G'+str(i)],cue.lines[0])

    def test_new_segment_is_a_separate_video_identity(self):
        self.assertNotEqual(media_key('a','w','1'*64),media_key('a','w','2'*64))
        self.assertNotEqual(media_key('a','w','1'*64),media_key('a','other','1'*64))

    def test_cli_prepare_register_and_add_language_without_network(self):
        def cli(stage,*args):
            command=[sys.executable,str(Path(d.__file__).resolve()),stage,'--course',str(self.course),
                     '--run',str(self.run),*map(str,args)]
            result=subprocess.run(command,capture_output=True,text=True,check=True,timeout=30)
            return json.loads(result.stdout)
        shared=['--approval',self.approval,'--version','v1','--segment','1','--language']
        first=cli('upload-packet',*shared,'蒙语')
        self.assertEqual(first['action'],'upload-video-and-create-proofread')
        self.assertEqual(cli('upload-packet',*shared,'意大利语')['action'],'await-existing-proofread')
        cli('register-proofread','--remote-receipt',self.remote(first['media_key']))
        added=cli('upload-packet',*shared,'意大利语','--workbook-bundle',self.workbook_bundle('意大利语'))
        self.assertEqual(added['proofread_project_id'],'fixture-proofread')
        self.assertFalse(added['upload_video']);self.assertFalse(added['network_executed'])

    def test_concurrent_languages_emit_only_one_video_intent(self):
        def cli(language):
            command=[sys.executable,str(Path(d.__file__).resolve()),'upload-packet','--course',str(self.course),
                     '--run',str(self.run),'--approval',str(self.approval),'--version','v1','--segment','1',
                     '--language',language]
            result=subprocess.run(command,capture_output=True,text=True,check=True,timeout=30)
            return json.loads(result.stdout)
        with ThreadPoolExecutor(max_workers=2) as pool:
            packets=list(pool.map(cli,['蒙语','意大利语']))
        self.assertEqual(sorted(p['action'] for p in packets),
                         ['await-existing-proofread','upload-video-and-create-proofread'])
        self.assertEqual(sum('video' in p for p in packets),1)


if __name__=='__main__':unittest.main()
