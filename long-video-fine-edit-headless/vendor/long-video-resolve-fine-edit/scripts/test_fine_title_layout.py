from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import struct
import zlib
import unittest
from unittest.mock import Mock

import fine_title_pack as packs
import fine_flying_titles as f
import fine_title_layout as layout
from delivery_plan import record
from resolve_revision import digest


class LeftLayoutTests(unittest.TestCase):
    def test_layout_project_cannot_accumulate_in_root_and_reuses_archive_project(self):
        manager=Mock();manager.GetCurrentFolder.return_value=''
        with self.assertRaisesRegex(ValueError,'不在顶层'):layout.layout_test_project(manager)
        manager.LoadProject.assert_not_called();manager.CreateProject.assert_not_called()
        manager.GetCurrentFolder.return_value=layout.TEST_FOLDER
        existing=object();manager.LoadProject.return_value=existing
        self.assertIs(layout.layout_test_project(manager),existing)
        manager.CreateProject.assert_not_called()
        manager.LoadProject.return_value=None;manager.CreateProject.return_value=existing
        self.assertIs(layout.layout_test_project(manager),existing)
        manager.CreateProject.assert_called_once_with(layout.TEST_PROJECT)

    def fixture(self):
        text={'target_course':{'topic':'Тест','venue':'Тест','date':'2026.11.27'},
              'speaker':{'target_name':'Нэр багш','chinese_name':'测试讲者'},
              'chinese_course':{'topic':'测试课程','venue':'测试大学','date':'2026/11/27'}}
        return packs.load_profile('mn',require_verified=False),text

    def test_placeholder_and_old_course_fit_never_authorize_new_text(self):
        profile,text=self.fixture()
        with self.assertRaisesRegex(ValueError,'先用'):layout.validate_fit(profile,text)
        bypass=deepcopy(profile);bypass['layout']['left_block_required']=False
        with self.assertRaisesRegex(ValueError,'先用'):layout.validate_fit(bypass,text)
        with TemporaryDirectory() as tmp:
            p=Path(tmp);comp=p/'native.comp';comp.write_text('synthetic evidence');png=p/'preview.png';png.write_bytes(b'synthetic evidence')
            profile['layout']['left_bar']={};profile['layout']['field_wraps']={}
            proof={'policy':layout.POLICY,'text_sha256':digest(layout.normalized_text(text)),
                   'locale_pack':profile['locale_pack'],'styles':profile['styles'],'bars':{},'field_wraps':{},
                   'rows':{'target_course':{'native_comp':record(comp),'preview':record(png)}}}
            path=p/'fit.json';path.write_text(json.dumps(proof));profile['layout']['native_left_fit']=record(path)
            layout.validate_fit(profile,text)
            changed=deepcopy(text);changed['target_course']['topic']='Өөр хичээл'
            with self.assertRaisesRegex(ValueError,'本课文字'):layout.validate_fit(profile,changed)
            changed=deepcopy(profile);changed['styles']['speaker']['target_name']['size']*=.9
            with self.assertRaisesRegex(ValueError,'本课文字'):layout.validate_fit(changed,text)
            png.write_bytes(b'changed after verification')
            with self.assertRaises(ValueError):layout.validate_fit(profile,text)

    def test_speaker_wrap_keeps_name_and_badge_verbatim(self):
        profile,text=self.fixture();original=f.templates_for({'language':'蒙语','language_code':'mn'},profile)
        # Exercise the existing two-foreign-line policy for other languages.
        profile['layout'].pop('speaker_target_lines',None)
        profile['layout']['field_wraps']={'speaker':{'target_name':'Нэр\nбагш'}}
        output=f.editable_compositions(profile,text,original)
        block=f.kind_blocks(output['speaker']);self.assertEqual(f.read_inputs(block[1][2])['text'],'Нэр\nбагш')
        for i in (3,4,5):self.assertEqual(f.read_inputs(block[i][2]),f.read_inputs(f.kind_blocks(original['speaker'])[i][2]))
        profile['layout']['field_wraps']['speaker']['target_name']='Нэр\nөөр'
        with self.assertRaisesRegex(ValueError,'不得改名'):f.editable_compositions(profile,text,original)

    def test_mn_my_speaker_stays_one_foreign_line_without_renaming(self):
        for code in ('mn','my'):
            profile=packs.load_profile(code,require_verified=False)
            self.assertEqual(profile['layout']['speaker_target_lines'],1)
            _,text=self.fixture()
            originals=f.templates_for({'language':profile['language'],'language_code':code},profile)
            profile['layout']['field_wraps']={'speaker':{'target_name':'Нэр багш'}}
            output=f.editable_compositions(profile,text,originals)
            self.assertEqual(f.read_inputs(f.kind_blocks(output['speaker'])[1][2])['text'],'Нэр багш')
            for i in (3,4,5):
                self.assertEqual(f.read_inputs(f.kind_blocks(output['speaker'])[i][2]),
                                 f.read_inputs(f.kind_blocks(originals['speaker'])[i][2]))
            profile['layout']['field_wraps']['speaker']['target_name']='Нэр\nбагш'
            with self.assertRaisesRegex(ValueError,'不得改名'):f.editable_compositions(profile,text,originals)

    def test_new_layout_policies_only_apply_to_requested_languages(self):
        self.assertLess(packs.load_profile('my',require_verified=False)['layout']['metadata_date_to_venue_size_ratio'],.7)
        for code in ('de','tr','uk','it','ta','id','mg','fr','he'):
            profile=packs.load_profile(code,require_verified=False)
            self.assertNotIn('speaker_target_lines',profile.get('layout',{}))
            self.assertNotIn('metadata_date_to_venue_size_ratio',profile.get('layout',{}))

    def test_rebuilt_composition_retains_native_justification_and_white_bar(self):
        profile,text=self.fixture();original=f.templates_for({'language':'蒙语','language_code':'mn'},profile)
        profile['layout']['left_bar']={'speaker':{'center_x':.0166666667,'center_y':.3,'height':.1}}
        output=f.editable_compositions(profile,text,original)
        self.assertEqual(f.read_inputs(f.kind_blocks(output['target_course'])[1][2])['h_justify'],1)
        self.assertIn('{ 0.0166666667, 0.3 }',output['speaker'])

    def test_short_gapless_line_cannot_hide_inside_overall_native_bounds(self):
        def png(path,first_width):
            w,h=1920,1080;data=bytearray(w*h*3)
            for left,top,width in [(50,700,first_width),(50,740,350),(50,800,350)]:
                for y in range(top,top+20):data[(y*w+left)*3:(y*w+left+width)*3]=b'\xff'*(width*3)
            def chunk(kind,body):return struct.pack('>I',len(body))+kind+body+struct.pack('>I',zlib.crc32(kind+body)&0xffffffff)
            raw=b''.join(b'\0'+data[y*w*3:(y+1)*w*3] for y in range(h))
            path.write_bytes(b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',w,h,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(raw))+chunk(b'IEND',b''))
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'native-shaped.png';boxes=[[50,700,400,760],[50,800,400,820]]
            png(path,350)
            self.assertEqual(layout.visible_edges(path,boxes,[2,1],[1920,1080])['right_difference_px'],0)
            png(path,200)
            with self.assertRaisesRegex(ValueError,'突出边缘'):layout.visible_edges(path,boxes,[2,1],[1920,1080])

if __name__=='__main__':unittest.main()
