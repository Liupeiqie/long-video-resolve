import json
from copy import deepcopy
from pathlib import Path
import unittest
import fine_title_pack as p
import fine_flying_titles as f


class BuiltinTitles(unittest.TestCase):
    def test_eleven_locales_match_exactly_and_missing_locales_never_fallback(self):
        for code in ('mn','my','de','ta','tr','uk','it','id','mg','fr','he'):
            manifest=json.loads((f.ASSETS/code/'pack.json').read_text())
            result=p.match_pack(manifest['language'])
            self.assertEqual(result['locale'],code)
            for other in ('mn','my','de','ta','tr','uk','it','id','mg','fr','he'):
                if other!=code:
                    with self.assertRaisesRegex(ValueError,'不符'):p.match_pack(manifest['language'],locale=other)
        for code in ('ko','es'):
            with self.assertRaisesRegex(ValueError,'未登记'):p.match_pack(code)

    def test_each_fixed_badge_is_from_its_own_source_and_fields_stay_replaceable(self):
        for code in ('de','ta','tr','uk','it','id'):
            profile=p.load_profile(code,require_verified=False)
            data=json.loads((f.ASSETS/code/'pack.json').read_text())
            texts={'target_course':{'topic':'Test title','venue':'Test venue','date':'2026/11/26'},
                   'speaker':{'target_name':'Test speaker','chinese_name':'测试讲者'},
                   'chinese_course':{'topic':'测试课程','venue':'测试场地','date':'2026/11/26'}}
            originals=f.templates_for({'language':data['language'],'language_code':code},profile)
            output=f.editable_compositions(profile,texts,originals)
            for kind,comp in output.items():
                n=len(f.KINDS[kind][2]);nodes=f.kind_blocks(comp)
                badge=[f.read_inputs(nodes[i][2])['text'] for i in sorted(nodes) if i>n]
                self.assertEqual(badge,data['provenance'][kind]['badge'])
                if kind!='speaker':
                    combined=profile['layout']['combined_metadata'].get(kind)
                    self.assertEqual(f.read_inputs(nodes[3][2])['text'],'' if combined else texts[kind]['date'])
                    self.assertIn(texts[kind]['venue'],f.read_inputs(nodes[2][2])['text'])
            if data['status']=='resolve-tested':self.assertEqual(p.load_profile(code)['language'],data['language'])
            else:
                with self.assertRaisesRegex(ValueError,'尚未通过'):p.load_profile(code)

    def test_mongolian_user_revision_and_myanmar_v5_keep_portable_evidence(self):
        for code in ('mn','my'):
            manifest=json.loads((f.ASSETS/code/'pack.json').read_text())
            badge=json.loads((f.ASSETS/code/'corner-badge.json').read_text())
            self.assertEqual(badge['version'],{'mn':'mn-corner-no-period-20261128-v1','my':'short-authentic-three-line-v5'}[code])
            self.assertTrue((f.ASSETS/code/manifest['evidence']).is_file())
            self.assertTrue((f.ASSETS/code/manifest['legacy_drt']['path']).is_file())

    def test_hebrew_title_size_is_not_misreported_as_subtitle_track_size(self):
        spec=p.style_reference('希伯来语')
        self.assertEqual(spec['roles']['target_course']['Text1']['Font'],'Heebo')
        self.assertEqual(spec['roles']['target_course']['Text1']['Size'],0.0435)
        self.assertIsNone(spec['subtitle_track']['size'])
        with self.assertRaisesRegex(ValueError,'缺独立'):p.style_reference('德语')

    def test_chinese_date_is_normalized_without_changing_target_date(self):
        profile=p.load_profile('de');originals=f.templates_for({'language':'德语','language_code':'de'},profile)
        text={'target_course':{'topic':'Test','venue':'Test','date':'19. Nov. 2017'},
              'speaker':{'target_name':'Test','chinese_name':'测试'},
              'chinese_course':{'topic':'测试','venue':'测试','date':'2017.11.19'}}
        comp=f.editable_compositions(profile,text,originals)
        self.assertIn('2017/11/19',f.read_inputs(f.kind_blocks(comp['chinese_course'])[3][2])['text'])
        self.assertIn('19. Nov. 2017',f.read_inputs(f.kind_blocks(comp['target_course'])[2][2])['text'])
        self.assertEqual(text['chinese_course']['date'],'2017.11.19')
        text['chinese_course']['date']='2017/02/30'
        with self.assertRaisesRegex(ValueError,'有效日历'):f.editable_compositions(profile,text,originals)


class FixedChineseStyles(unittest.TestCase):
    def test_eleven_packs_and_editable_fields_use_the_same_pr_chinese_styles(self):
        from fine_chinese_style import fixed_roles, validate_fixed
        text={'target_course':{'topic':'Title','venue':'Venue','date':'2026.11.27'},
              'speaker':{'target_name':'Speaker','chinese_name':'索达吉堪布宣讲'},
              'chinese_course':{'topic':'幸福人生','venue':'法国多芬尼综合大学','date':'2015/10/02'}}
        for code in ('mn','my','de','ta','tr','uk','it','id','mg','fr','he'):
            profile=p.load_profile(code,require_verified=False);validate_fixed(profile)
            original=f.templates_for({'language':profile['language'],'language_code':code},profile)
            edited=f.editable_compositions(profile,text,original)
            for kind in ('speaker','chinese_course'):
                for key,fixed in fixed_roles(kind).items():
                    slot=f.KINDS[kind][2].index(key)+1
                    actual=f.read_inputs(f.kind_blocks(edited[kind])[slot][2])
                    for name,value in fixed.items():
                        if name=='word_spacing':self.assertEqual(f.word_spacing(f.kind_blocks(edited[kind])[slot][2]),value)
                        else:self.assertEqual(actual[name],value,(code,kind,key,name))

    def test_chinese_font_and_size_cannot_be_changed_or_bypassed_by_profile_flag(self):
        profile=p.load_profile('mn',require_verified=False)
        for kind,key,name,value in [('speaker','chinese_name','size',.04),
                                    ('speaker','chinese_name','tracking',1.5),
                                    ('chinese_course','topic','font','Adobe Heiti Std'),
                                    ('chinese_course','venue','size',.03),
                                    ('chinese_course','date','size',.02)]:
            changed=deepcopy(profile);changed['styles'][kind][key][name]=value
            changed['layout']['fixed_chinese']=False
            with self.assertRaisesRegex(ValueError,'中文'):f.validate_profile(changed,changed['language'],changed['raster'])

    def test_only_course_title_tracking_may_widen_while_its_size_stays_fixed(self):
        from fine_chinese_style import validate_fixed
        profile=p.load_profile('de');size=profile['styles']['chinese_course']['topic']['size']
        profile['styles']['chinese_course']['topic']['tracking']=1.8;validate_fixed(profile)
        self.assertEqual(profile['styles']['chinese_course']['topic']['size'],size)
        profile['styles']['chinese_course']['topic']['tracking']=3.1
        with self.assertRaisesRegex(ValueError,'固定字号'):validate_fixed(profile)


class UserChinesePointStandard(unittest.TestCase):
    def test_requested_points_and_chinese_notice_match_all_eleven_packs(self):
        from fine_chinese_style import fixed_spec
        spec=fixed_spec()
        self.assertEqual({k:spec['source']['standard_points'][k] for k in ('topic','venue','date','ai_notice')},
                         {'topic':35,'venue':20,'date':15,'ai_notice':19})
        for role,points in spec['source']['standard_points'].items():
            self.assertEqual(spec['styles'][role]['size'],points*spec['source']['fusion_size_per_standard_point'])
        self.assertEqual(spec['styles']['topic']['font'],'Microsoft YaHei')
        self.assertEqual(spec['styles']['topic']['style'],'Regular')
        for code in ('mn','my','de','ta','tr','uk','it','id','mg','fr','he'):
            profile=p.load_profile(code,require_verified=False)
            source=Path(profile['templates']['chinese_course']['path']).read_text()
            for slot in (4,5):
                actual=f.read_inputs(f.kind_blocks(source)[slot][2])
                for key in ('font','style','size'):
                    self.assertEqual(actual[key],spec['styles']['ai_notice'][key],(code,slot,key))
            standalone=(f.ASSETS/code/'05-chinese-corner-badge.setting').read_text()
            for slot in (1,2):
                actual=f.read_inputs(f.kind_blocks(standalone)[slot][2])
                for key in ('font','style','size'):self.assertEqual(actual[key],spec['styles']['ai_notice'][key])
