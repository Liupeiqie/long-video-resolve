import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile
import fine_title_import as importer
import fine_title_pack as packs
import fine_flying_titles as f

def sample_archive(case,code):
    """Generate inert project placeholders. No workstation timelines required."""
    tmp=tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    path=Path(tmp.name)/'sample.zip'
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('sample.drt',b'timeline fixture')
        z.writestr('sample.drp',b'project fixture')
        fields={}
        for kind,(num,*_) in f.KINDS.items():
            raw=(f.ASSETS/code/f'{num}-{kind}.setting').read_bytes()
            z.writestr(f'{num}_{kind}.setting',raw)
            nodes=f.kind_blocks(raw.decode('utf8'))
            fields[kind]={'text':[f.read_inputs(nodes[i][2])['text'] for i in sorted(nodes)],
                          'sha256':hashlib.sha256(raw).hexdigest()}
        z.writestr('模板说明.json',json.dumps({'templates':fields}))
        if code=='he':
            z.writestr('fixture/assets/he/pack.json', json.dumps(dict(
                schema='he-flying-title-pack-v1',locale='he',direction='rtl',
                raster=[1920,1080],fps=50,roles=fields)))
    return path


class MalagasyImportTests(unittest.TestCase):
    def test_explicit_malagasy_names_match_only_their_language(self):
        for name in ('mg','马达加斯加语','马尔加什语','Malagasy'):
            self.assertEqual(packs.match_pack(name)['locale'],'mg')
        for name in ('马来语','马语'):
            with self.assertRaises(ValueError):packs.match_pack(name)
        with self.assertRaisesRegex(ValueError,'不符'):packs.match_pack('马达加斯加语',locale='id')

    def test_uploaded_underscore_members_and_pngs_adopt_without_executing_project(self):
        original=sample_archive(self,'mg')
        with tempfile.TemporaryDirectory() as tmp:
            folder=importer.adopt_zip(original,'mg','马达加斯加语',assets=Path(tmp))
            d=json.loads((folder/'pack.json').read_text())
            self.assertEqual((folder/'source/source.zip').read_bytes(),original.read_bytes())
            self.assertTrue((folder/'source/original.drp').is_file())
            self.assertEqual(d['status'],'offline-adapted-pending-resolve')
            self.assertTrue(d['layout']['fixed_chinese'])
            with zipfile.ZipFile(original) as z:
                metadata=json.loads(z.read(next(n for n in z.namelist() if n.endswith('模板说明.json'))))
            for kind,entry in d['templates'].items():
                source=(folder/entry['path']).read_text();nodes=f.kind_blocks(source);n=len(f.KINDS[kind][2])
                for i in range(1,n+1):self.assertIn('{{',f.read_inputs(nodes[i][2])['text'])
                badge=[f.read_inputs(nodes[i][2])['text'] for i in range(n+1,len(nodes)+1)]
                self.assertEqual(badge,metadata['templates'][kind]['text'][n:])
                self.assertEqual(hashlib.sha256((folder/entry['path']).read_bytes()).hexdigest(),entry['sha256'])
            self.assertEqual(f.read_inputs(f.kind_blocks((folder/d['templates']['chinese_course']['path']).read_text())[1][2])['font'],'Microsoft YaHei')

    def test_zip_traversal_is_rejected_without_creating_a_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);zpath=p/'bad.zip'
            with zipfile.ZipFile(zpath,'w') as z:z.writestr('../01_bad.setting','x')
            with self.assertRaisesRegex(ValueError,'越界'):importer.adopt_zip(zpath,'xx','bad',assets=p/'assets')
            self.assertFalse((p/'assets/xx').exists())


    def test_malagasy_alias_binds_profile_and_translation_review(self):
        profile=packs.load_profile('mg',require_verified=False)
        f.validate_profile(profile,'马尔加什语',[1920,1080])
        f.templates_for({'language':'马尔加什语','language_code':'mg'},profile)
        text={'topic':'Fiainana sambatra','venue':'Oniversite Waseda','date':'13 Nov. 2015'}
        row={'status':'approved-title-row','language':'马尔加什语','sheet':'fixture','row':2,'source_sha256':'a'*64,'workbook_sha256':'b'*64,
             'course':{'session':'fixture','chinese_title':'原题','content':'演讲'},'fields':{'title':text['topic'],'subtitle':'','venue':text['venue'],'date':text['date'],'speaker':'Fampianaran’i Khenpo Sodargye'}}
        review={'translation_source':row,'text':{'target_course':text,'speaker':{'target_name':row['fields']['speaker']}}}
        f.validate_translation_source({'language':'马达加斯加语','binding':{'content':'演讲'}},{'course':'日期 地点【原题】','content':'演讲'},review)
        row['language']='马来语'
        with self.assertRaisesRegex(ValueError,'目标语'):f.validate_translation_source({'language':'马达加斯加语','binding':{'content':'演讲'}},{'course':'日期 地点【原题】','content':'演讲'},review)


class FrenchHebrewImportTests(unittest.TestCase):
    def test_french_and_hebrew_are_registered_separately_with_adopted_profile(self):
        for code,language in [('fr','法语'),('he','希伯来语')]:
            self.assertEqual(packs.match_pack(language)['locale'],code)
            profile=packs.load_profile(code,require_verified=False)
            self.assertFalse(profile['layout']['fixed_chinese'])
            self.assertEqual(packs.load_profile(code)['locale_pack']['locale'],code)
        profile=packs.load_profile('he',require_verified=False)
        self.assertEqual(profile['text_direction'],'rtl')
        self.assertTrue(profile['rtl_verified'])
        with self.assertRaisesRegex(ValueError,'不符'):packs.match_pack('Hebrew',locale='fr')

    def test_french_chinese_metadata_is_separate_and_hebrew_logical_text_is_unchanged(self):
        from fine_title_effects import read
        profile=packs.load_profile('fr',require_verified=False)
        self.assertNotIn('chinese_course',profile['layout']['combined_metadata'])
        raw=Path(profile['templates']['chinese_course']['path']).read_text()
        for slot in (2,3):self.assertIn('{{chinese_course.',f.read_inputs(f.kind_blocks(raw)[slot][2])['text'])
        profile=packs.load_profile('he',require_verified=False)
        a=f.kind_blocks(Path(profile['templates']['target_course']['path']).read_text())
        b=f.kind_blocks(Path(profile['templates']['speaker']['path']).read_text())
        expected=['נוצר  ב־AI','תרגום וסנכרון שפתיים','התוכן והסצנות אמיתיים']
        self.assertEqual([f.read_inputs(a[i][2])['text'] for i in (4,5,6)],expected)
        self.assertEqual([f.read_inputs(b[i][2])['text'] for i in (3,4,5)],expected)
        self.assertEqual(read(a[4][2])['Opacity3'],.35)
        self.assertEqual(read(a[4][2])['Offset3'],[.08,-.1])
        text={'target_course':{'topic':'בודהיזם טיבטי: לימוד ותרגול','venue':'אוניברסיטת אוסלו','date':'30 בנובמבר 2017'},'speaker':{'target_name':'שיעור מפי קנפו סודרגייה','chinese_name':'索达吉堪布宣讲'},'chinese_course':{'topic':'藏传佛教的学习与修行','venue':'奥斯陆大学','date':'2017/11/30'}}
        original=f.templates_for({'language':'希伯来语','language_code':'he'},profile)
        comp=f.editable_compositions(profile,text,original)
        for slot,key in enumerate(('topic','venue','date'),1):self.assertEqual(f.read_inputs(f.kind_blocks(comp['target_course'])[slot][2])['text'],text['target_course'][key])

    def test_hebrew_source_schema_and_template_hashes_are_checked(self):
        source=sample_archive(self,'he')
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);bad=p/'bad.zip'
            with zipfile.ZipFile(source) as old,zipfile.ZipFile(bad,'w') as new:
                for item in old.infolist():
                    data=old.read(item)
                    if item.filename.endswith('/assets/he/pack.json'):
                        value=json.loads(data);value['roles']['target_course']['sha256']='0'*64;data=json.dumps(value).encode()
                    new.writestr(item,data)
            with self.assertRaisesRegex(ValueError,'校验值'):importer.adopt_zip(bad,'he','希伯来语',assets=p/'out',text_direction='rtl')

    def test_literal_effects_are_verified_even_when_the_graph_is_compatible(self):
        from fine_title_effects import read,verify
        profile=packs.load_profile('he',require_verified=False)
        source=Path(profile['templates']['target_course']['path']).read_text();block=f.kind_blocks(source)[4][2]
        changed=block.replace('Value = 0.35','Value = 0.5')
        self.assertEqual(read(block)['Opacity3'],.35)
        text={'target_course':{'topic':'בדיקה','venue':'אוסלו','date':'2017/11/30'},'speaker':{'target_name':'בדיקה','chinese_name':'测试讲者'},'chinese_course':{'topic':'测试课程','venue':'测试大学','date':'2017/11/30'}}
        originals=f.templates_for({'language':'希伯来语','language_code':'he'},profile)
        filled=f.editable_compositions(profile,text,originals)['target_course']
        with self.assertRaisesRegex(ValueError,'阴影'):f.verify_composition('target_course',filled.replace('Value = 0.35','Value = 0.5'),filled,originals['target_course'])
        with self.assertRaisesRegex(ValueError,'回读不符'):verify(changed,block)
        with self.assertRaisesRegex(ValueError,'明确数值'):read('Opacity3 = Input { Expression = "unexpected" },')
