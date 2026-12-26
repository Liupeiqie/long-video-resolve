from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from xml.sax.saxutils import escape
import zipfile

from heygen_xlsx import NS, course_workbooks, transfer_speakers, verify_upload
from subtitles import sha
from xlsx_io import read_xlsx


HEADERS = ['Speaker','Track','Voice','Start','End','Original','Translated','Notes']
COLS = dict(zip((h.lower() for h in HEADERS),'ABCDEFGH'))


def workbook(rows):
    result = io.BytesIO()
    with zipfile.ZipFile(result,'w') as archive:
        archive.writestr('xl/workbook.xml',
          f'<workbook xmlns="{NS}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Export" r:id="r1"/></sheets></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels',
          '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>')
        cells = lambda i, fields: ''.join(f'<c t="inlineStr" r="{c}{i}"><is><t>{escape(v)}</t></is></c>' for c,v in zip('ABCDEFGH',fields))
        body = ''.join(f'<row r="{i}">{cells(i,fields)}</row>' for i,fields in enumerate([HEADERS,*rows],1))
        archive.writestr('xl/worksheets/sheet1.xml',f'<worksheet xmlns="{NS}"><sheetData>{body}</sheetData></worksheet>')
    return result.getvalue()


class UploadWorkbookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ref_rows = [
            ['堪布','tr1','v1','0','1','中文甲','One.',''],
            ['堪布','tr1','v1','1','2','中文乙','Two.',''],
        ]
        self.target_rows = [['旧','bad','bad','0.1','2.1','中文甲 中文乙','Un et deux.','']]
        ref_items = [(0,1000,'One.','中文甲',['1']),(1000,2000,'Two.','中文乙',['2'])]
        tar_items = [(100,2100,'Un et deux.','中文甲 中文乙',['1','2'])]
        self.reference = workbook(self.ref_rows)
        self.target = workbook(self.target_rows)
        def spec(raw, language, items):
            srt = ''.join(f'{i}\n00:00:{a//1000:02},{a%1000:03} --> 00:00:{b//1000:02},{b%1000:03}\n{target}\n{zh}\n\n' for i,(a,b,target,zh,_) in enumerate(items,1)).encode()
            out = root/f'{language}.srt'; out.write_bytes(srt)
            manifest = {'binding':{'project':'课程','content':'演讲'}, 'shared_plan':{'path':'shared','sha256':'id'},'language':language,'language_code':'x-test','frame_rate':'25',
               'speech_policy':{'rate':200,'counter':'unicode_letters_digits','rate_unit':'effective_characters_per_minute','check_duration_ms':90000},
               'segments':[{'ordinal':1,'srt':{'path':str(out),'sha256':sha(srt)},
               'target_line_counts':{str(i):1 for i in range(1,len(items)+1)},
               'source_ids_by_cue':{str(i):r[4] for i,r in enumerate(items,1)}}]}
            p = root/f'{language}.json'; p.write_text(json.dumps(manifest))
            return {'segments':{'path':str(p),'sha256':sha(p.read_bytes())},'xlsx_sha256':sha(raw),
                    'sheet':'Export','time_format':'seconds','columns':COLS,
                    'expected_headers':{h.lower():h for h in HEADERS}}
        self.plan = {'reference_reviewed':True,'evidence':'approved','proofread_project_id':'hg','ordinal':1,
                     'reference':spec(self.reference,'en',ref_items),'target':spec(self.target,'fr',tar_items)}

    def test_different_grouping_reuses_roles_without_touching_times_or_words(self):
        result, report = transfer_speakers(self.reference,self.target,self.plan)
        self.assertEqual(report['changed_columns'],['Speaker','Track','Voice'])
        cells = read_xlsx(io.BytesIO(result),'Export')['cells']
        self.assertEqual([cells[k+'2'] for k in 'ABCDEFG'],['堪布','tr1','v1','0.1','2.1','中文甲 中文乙','Un et deux.'])

    def test_catches_misspelling_or_extra_lines(self):
        for bad in [[[*self.target_rows[0][:6],'Un et dex.','']], self.target_rows+[self.target_rows[0]]]:
            with self.subTest(bad=bad):
                data=workbook(bad)
                plan=deepcopy(self.plan); plan['target']['xlsx_sha256']=sha(data)
                with self.assertRaises(ValueError):
                    transfer_speakers(self.reference,data,plan)

    def test_incompatible_reference_voice_rejected(self):
        bad=deepcopy(self.ref_rows); bad[1][2]='v2'; raw=workbook(bad)
        plan=deepcopy(self.plan); plan['reference']['xlsx_sha256']=sha(raw)
        with self.assertRaisesRegex(ValueError,'Voice 不一致'):
            transfer_speakers(raw,self.target,plan)

    def test_saved_upload_is_verified_and_stale_file_rejected(self):
        result, report = transfer_speakers(self.reference,self.target,self.plan)
        self.assertEqual(verify_upload(result,self.reference,self.target,self.plan,report)['rows'],1)
        with self.assertRaises(ValueError):
            verify_upload(self.target,self.reference,self.target,self.plan,report)

    def test_canonical_workbook_names_and_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            course = {'root':str(root),'content':'问答'}
            paths = course_workbooks(course,'英语',2)
            self.assertEqual(paths['reference'],root/'临时/合并字幕/问答/英语/02/已校对.xlsx')
            paths['output'].parent.mkdir(parents=True)
            try:
                paths['output'].symlink_to(root/'outside.xlsx')
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314: raise
                self.skipTest("Windows account cannot create symbolic links")
            with self.assertRaises(ValueError):
                course_workbooks(course,'英语',2)
