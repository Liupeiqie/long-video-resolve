import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from course_plan import sha
from translation_library import select


class TranslationLibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.binding = dict(project='课程',content='演讲',timeline_id='02',fingerprint='fp',
                            project_id='proj',source_srt_sha256='original')
        self.srt = self.root/'final.srt'
        self.srt.write_text('1\n00:00:00,000 --> 00:00:01,000\nSample.\n')
        self.data = dict(binding=self.binding,language='英语',language_code='en',version='r1',
                         status='approved-final',srt=dict(path=self.srt.name,sha256=sha(self.srt)))
        self.manifest = self.root/'one.translation.json'
        self.write()

    def write(self):
        self.manifest.write_text(json.dumps(self.data))

    def test_approved_bound_file(self):
        adopt = select(self.root,self.binding,'en')
        self.assertEqual(adopt['srt']['path'],str(self.srt.resolve()))
        self.assertEqual(adopt['library_manifest']['sha256'],sha(self.manifest))

    def test_missing_wrong_course_or_draft(self):
        for binding,language in [({**self.binding,'timeline_id':'old'},'en'),(self.binding,'it')]:
            with self.assertRaisesRegex(ValueError,'无同版审定稿'):
                select(self.root,binding,language)
        self.data['status']='draft'
        self.write()
        with self.assertRaisesRegex(ValueError,'无同版审定稿'):
            select(self.root,self.binding,'en')

    def test_ambiguity_and_explicit_version(self):
        (self.root/'two.translation.json').write_text(json.dumps({**self.data,'version':'r2'}))
        with self.assertRaisesRegex(ValueError,'多份'):
            select(self.root,self.binding,'en')
        self.assertEqual(select(self.root,self.binding,'en','r2')['version'],'r2')

    def test_corrupted_file_and_escape(self):
        self.srt.write_text('changed')
        with self.assertRaisesRegex(ValueError,'版本不符'):
            select(self.root,self.binding,'en')
        self.data['srt']['path']='../other.srt'
        self.write()
        with self.assertRaisesRegex(ValueError,'相对路径'):
            select(self.root,self.binding,'en')
