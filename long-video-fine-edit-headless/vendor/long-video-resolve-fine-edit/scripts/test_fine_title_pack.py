"""Offline checks of portable language binding and protected corner variants."""
import json
from pathlib import Path
import tempfile
import unittest

import fine_flying_titles as f
import fine_title_pack as p


class TitlePackTests(unittest.TestCase):
    def test_mn_has_neutral_fields_exact_corner_variants_and_relative_paths(self):
        profile=p.load_profile('mn',require_verified=False)
        for kind,(_,_,keys,_,_) in f.KINDS.items():
            path=Path(profile['templates'][kind]['path'])
            raw=path.read_text(encoding='utf-8')
            self.assertNotIn('Йел',raw)
            self.assertNotIn('Еврейн',raw)
            self.assertNotIn('2017.12.18',raw)
            nodes=f.kind_blocks(raw)
            for idx in range(1,len(keys)+1):
                self.assertIn('{{',f.read_inputs(nodes[idx][2])['text'])
            badge=[f.read_inputs(nodes[i][2])['text'] for i in sorted(nodes) if i>len(keys)]
            self.assertEqual(badge,['翻译与口型由AI生成','内容及场景均为真实'] if kind=='chinese_course'
                             else ['AI-аар үүсгэсэн','Орчуулга, уруулын хөдөлгөөн','Агуулга, дүрс бичлэг бүгд жинхэнэ'])
        manifest=json.loads((f.ASSETS/'mn/pack.json').read_text(encoding='utf-8'))
        self.assertTrue(all(not Path(x['path']).is_absolute() for x in manifest['templates'].values()))

    def test_approved_corner_copy_survives_layout_and_is_shared_across_roles(self):
        import hashlib
        approved={
            'mn':'AI-аар үүсгэсэн\nОрчуулга, уруулын хөдөлгөөн\nАгуулга, дүрс бичлэг бүгд жинхэнэ',
            'mg':'Novokarin’ny AI\nDikanteny sy fihetsiky ny molotra\nTena izy avokoa ny votoaty sy ny sary',
            'my':'AI ဖြင့် ဖန်တီးထားသည်\nဘာသာပြန်၊ နှုတ်ခမ်းလှုပ်ရှားမှု။\nအကြောင်းအရာ၊ ရုပ်ပုံအားလုံး မှတ်တမ်းအစစ်ပါ။'}
        for locale,text in approved.items():
            folder=f.ASSETS/locale;manifest=json.loads((folder/'pack.json').read_text())
            ref=manifest['corner_badges']['target'];spec=json.loads((folder/ref['spec']).read_text())
            self.assertEqual(spec['approved_copy']['approved_sha256'],hashlib.sha256(text.encode()).hexdigest())
            for kind in ('target_course','speaker'):
                nodes=f.kind_blocks((folder/manifest['templates'][kind]['path']).read_text())
                n=len(f.KINDS[kind][2]);rows=[f.read_inputs(nodes[i][2]) for i in range(n+1,n+4)]
                self.assertEqual(' '.join(' '.join(row['text'] for row in rows).split()),' '.join(text.split()))
                self.assertEqual([row['text'] for row in rows],text.splitlines())
                self.assertGreater(rows[0]['size'],max(row['size'] for row in rows[1:]))
                self.assertEqual([{k:v for k,v in row.items() if k!='h_justify'} for row in rows],spec['rows'])
                self.assertTrue(all(row['h_justify']==0 for row in rows))

    def test_bad_locale_missing_pack_and_edited_template_are_rejected(self):
        for locale in ('../mn','mn/../id','MN','unknown'):
            with self.assertRaises(ValueError):p.load_profile(locale)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);folder=root/'mn';folder.mkdir()
            data=json.loads((f.ASSETS/'mn/pack.json').read_text(encoding='utf-8'))
            data['templates']['target_course']['path']='../foreign.setting'
            (folder/'pack.json').write_text(json.dumps(data),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'包内相对路径'):
                p.load_profile('mn',require_verified=False,assets=root)

    def test_locale_bar_geometry_allowed_but_new_graph_or_expression_rejected(self):
        source=f.native_templates()['target_course']
        changed=source.replace('Value = 0.09','Value = 0.112')
        self.assertEqual(f.template_shape(source),f.template_shape(changed))
        for tamper in ('RectangleMaskX','RectangleMask { Expression = "os.execute()",'):
            changed=source.replace('RectangleMask',tamper)
            self.assertNotEqual(f.template_shape(source),f.template_shape(changed))

    def test_new_course_requires_native_fit_instead_of_old_character_cache(self):
        from fine_title_layout import validate_fit
        profile=p.load_profile('mn',require_verified=False)
        self.assertNotIn('metadata_alignment',profile['layout'])
        originals=f.templates_for({'language':'蒙语','language_code':'mn'},profile)
        text={'target_course':{'topic':'ӨНӨӨГИЙН НИЙГЭМ ДЭХ АНХААРАЛ ТӨВЛӨРӨЛ\nБА БЯСАЛГАЛЫН ҮНЭ ЦЭН, УЧИР ШАЛТГААН',
                               'venue':'Туршилтын их сургууль','date':'2026.11.21'},
              'speaker':{'target_name':'ӨҮөү · Туршилт','chinese_name':'测试讲者'},
              'chinese_course':{'topic':'中文第一行\n中文第二行','venue':'测试大学','date':'2026/11/21'}}
        comps=f.editable_compositions(profile,text,originals)
        mon=f.kind_blocks(comps['target_course'])
        self.assertEqual(f.read_inputs(mon[1][2])['text'],text['target_course']['topic'])
        with self.assertRaisesRegex(ValueError,'先用'):validate_fit(profile,text)


if __name__=='__main__':unittest.main()
