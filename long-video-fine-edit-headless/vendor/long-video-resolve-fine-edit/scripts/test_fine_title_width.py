from pathlib import Path
import struct
import tempfile
import unittest
import zlib

import fine_flying_titles as f
from fine_progress import evaluate
from fine_title_width import MATTE_SOURCE, check_receipt, evaluate_width, pixel_width


def matte(path, span, corner=False, draw=True, second=None, x=100):
    width,height=1920,1080
    rows=[bytes(4*width+1)]*height
    if draw:
        rows[200]=b'\0'+bytes(4*x)+b'\0\0\0\7'*span+bytes(4*(width-span-x))
    if second is not None:
        rows[300]=b'\0'+bytes(4*200)+b'\0\0\0\7'*second+bytes(4*(width-second-200))
    if corner:
        rows[900]=b'\0'+bytes(4*1750)+b'\xff\xff\xff\xff'*20+bytes(4*150)
    def chunk(k,v):
        return struct.pack('>I',len(v))+k+v+struct.pack('>I',zlib.crc32(k+v))
    path.write_bytes(b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',width,height,8,6,0,0,0))+
                     chunk(b'IDAT',zlib.compress(b''.join(rows)))+chunk(b'IEND',b''))


class Width(unittest.TestCase):
    def test_threshold_evidence_and_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp)
            p=home/'plan.json'; j=home/'journal.json'; r=home/'review.json'
            binding={'project_id':'p','timeline_id':'t','handoff_id':'h','language':'蒙语'}
            title=home/'title-plan-review.json'; f.write(title,{'text':{'target_course':{'topic':'main line'}}})
            plan={'inputs':{'review':f.record(title)},'binding':binding,'dimensions':[1920,1080],'comp_hashes':{'target_course':'current'},
                  'clips':[{'kind':'target_course','frames':[0,100]},{'kind':'speaker','frames':[100,150]},
                           {'kind':'target_course','frames':[150,250]}]}
            f.write(p,plan); key=f.sha(p)
            f.write(j,{'status':'saved','plan_sha256':key,'fingerprint':'revision','items':{'0':'a','100':'b','150':'c'}})
            png=home/'alpha.png'; matte(png,640)
            review={'binding':{**binding,'dimensions':[1920,1080],'timeline_revision':'revision'},'plan_sha256':key,
                    'samples':{'target_course':{'source':MATTE_SOURCE,'comp_sha256':'current','frame':20,
                    'main_line_only':True,'settled_static_layout':True,'evidence':'isolated title; full layout unchanged',
                    'matte':f.record(png)}}}
            f.write(r,review)
            passed=evaluate_width(p,j,r)
            self.assertEqual(passed['measured']['target_course']['width_px'],640)
            check_receipt(passed,{'timeline_revision':'revision','timeline_id':'t'})
            with self.assertRaisesRegex(ValueError,'不是当前交付修订'):
                check_receipt(passed,{'timeline_revision':'later'})
            with self.assertRaisesRegex(ValueError,'实际主标题宽度回执'):
                proof=home/'stage.json'; f.write(proof,{'language':'蒙语','stage':'flying_titles','status':'passed',
                      'handoff_id':'h','timeline_id':'t','timeline_revision':'revision','observed':{}})
                evaluate({'language':'蒙语','status':'ready','handoff_id':'h'},{'language':'蒙语','handoff_id':'h',
                     'timeline_id':'t','timeline_revision':'revision','stages':{'flying_titles':{
                     'status':'passed','reason':'readback alone','evidence':f.record(proof)}}})
            matte(png,641)
            with self.assertRaises(ValueError):  # Existing receipt cannot silently approve changed pixels.
                check_receipt(passed,{'timeline_revision':'revision'})
            review['samples']['target_course']['matte']=f.record(png); f.write(r,review)
            too_wide=evaluate_width(p,j,r)
            self.assertEqual(too_wide['status'],'blocked')
            self.assertIn('第 1 行实际可见宽度 641 px，限 640 px，超 1 px',too_wide['reasons'][0])
            # Two explicit title lines: separately gate widths even with different X offsets.
            f.write(title,{'text':{'target_course':{'topic':'first\nsecond'}}})
            plan['inputs']['review']=f.record(title); f.write(p,plan)
            updated=f.load(j); updated['plan_sha256']=f.sha(p); f.write(j,updated)
            review['plan_sha256']=f.sha(p)
            matte(png,632,second=641)
            row=review['samples']['target_course']; row.update(matte=f.record(png),line_split_y=250); f.write(r,review)
            two=evaluate_width(p,j,r)
            self.assertEqual([line['width_px'] for line in two['measured']['target_course']['lines']],[632,641])
            self.assertIn('第 2 行实际可见宽度 641 px，限 640 px，超 1 px',two['reasons'][0])
            row['line_split_y']=300; f.write(r,review)
            with self.assertRaisesRegex(ValueError,'不可切开字形'):
                evaluate_width(p,j,r)
            review['samples']={}; f.write(r,review)
            with self.assertRaisesRegex(ValueError,'实际可见像素证据'):
                evaluate_width(p,j,r)

    def test_isolated_badge_does_not_contribute_and_composite_is_not_title_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            png=Path(tmp)/'alpha.png'
            matte(png,640)
            self.assertEqual(pixel_width(png,[1920,1080]),(640,[100,740]))
            matte(png,640,corner=True)
            self.assertGreater(pixel_width(png,[1920,1080])[0],640)
            with self.assertRaises(ValueError):
                pixel_width(png,[640,360])
            matte(png,640,x=0)
            with self.assertRaisesRegex(ValueError,'可能已裁切'):
                pixel_width(png,[1920,1080])
            matte(png,640,draw=False)
            with self.assertRaisesRegex(ValueError,'没有可测'):
                pixel_width(png,[1920,1080])
