"""Run with Python 3.12 and requirements.txt. No downloaded fonts or real media."""
import json
import tempfile
import unittest
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

from template_schema import ROOT, validate, validate_data
from title_fonts import MissingFonts, PRIVATE, register, stage


def sample_font(path, revision):
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder(['.notdef','a'])
    fb.setupCharacterMap({97:'a'})
    fb.setupGlyf({key:TTGlyphPen(None).glyph() for key in ['.notdef','a']})
    fb.setupHorizontalMetrics({key:(500,0) for key in ['.notdef','a']})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable(dict(familyName='TestFace',styleName='Bold',psName='TestFace-Bold'))
    fb.setupOS2()
    fb.setupPost()
    fb.font['head'].fontRevision = revision
    fb.save(path)


class TitleFonts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root/'sv/template.json'
        self.path.parent.mkdir()
        self.fonts = self.root/'original'
        self.fonts.mkdir()
        self.face = self.fonts/'local-name.ttf'
        sample_font(self.face, 1)
        self.skill = self.root/'skill'
        data = json.loads((ROOT/'tools/example.json').read_bytes())
        data.update(locale='sv', language='Swedish')
        data['topic']['font'] = 'TestFace'
        self.path.write_text(json.dumps(data))
        register(self.path, [self.fonts])
        self.data = validate(self.path)
        self.dep = self.data['font_dependencies'][0]

    def test_local_only_and_reuse(self):
        self.assertNotIn('local-name',self.path.read_text())
        self.assertNotIn(str(self.root),self.path.read_text())
        stage(self.data,self.skill,[self.fonts])
        other = self.root/'new'
        stage(self.data,other,[],self.skill)
        self.assertEqual((other/PRIVATE/'sv'/(self.dep['sha256']+'.ttf')).read_bytes(),self.face.read_bytes())
        self.assertFalse((other/'vendor').exists())
        self.data['locale']='da'
        with self.assertRaises(MissingFonts):
            stage(self.data,self.root/'next',[],other)

    def test_missing_or_wrong_version(self):
        with self.assertRaises(MissingFonts):
            stage(self.data,self.skill,[])
        sample_font(self.face, 2)
        with self.assertRaises(MissingFonts):
            stage(self.data,self.skill,[self.fonts])
        self.assertFalse(self.skill.exists())

    def test_ambiguous(self):
        sample_font(self.fonts/'other.ttf', 2)
        with self.assertRaisesRegex(ValueError,'多个版本'):
            register(self.path,[self.fonts])

    def test_mismatched_metadata(self):
        self.dep['version']='2.000000'
        with self.assertRaisesRegex(ValueError,'与文件不符'):
            stage(self.data,self.skill,[self.fonts])

    def test_public_schema(self):
        for bad in [dict(path='private'),dict(sha256='0'),dict(version='url'),
                    dict(family='Arial'),dict(style='Unused'),dict(postscript='../x'),
                    dict(face_index=-1),dict(variation_values={'wght':500})]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_data(dict(self.data,font_dependencies=[dict(self.dep,**bad)]),'sv')
        with self.assertRaises(ValueError):
            validate_data(dict(self.data,font_dependencies=[self.dep,self.dep]),'sv')
        self.data.pop('font_dependencies')
        with self.assertRaises(ValueError):
            validate_data(self.data,'sv')
        self.data['topic']['font']='Arial'
        validate_data(self.data,'sv')


if __name__=='__main__':
    unittest.main()
