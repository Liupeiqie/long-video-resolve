"""Offline checks for authorized local ZIP and directory handling."""
import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from font_resources import base_kit, font_folder


class Kits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root/'带空格 字体.zip'
        self.old = self.root/'old'
        self.old.mkdir()
        self.digest = hashlib.sha256(b'original').hexdigest()
        self.package = {'files': {'assets/fonts/payload/a.ttf': self.digest}}

    def kit(self, source):
        return base_kit(self.package, source, self.old, self.root/'scratch')

    def test_nested_without_checksum(self):
        with zipfile.ZipFile(self.source, 'w') as archive:
            archive.writestr('package/fonts-by-sha/'+self.digest, b'original')
            archive.writestr('ignore.py', b'ignore')
        self.assertEqual((self.kit(self.source)/'fonts-by-sha'/self.digest).read_bytes(), b'original')

    def test_wrong_bytes_even_with_correct_filename_and_valid_old_copy(self):
        (self.old/'old.ttf').write_bytes(b'original')
        with zipfile.ZipFile(self.source, 'w') as archive:
            archive.writestr('fonts-by-sha/'+self.digest, b'changed')
        with self.assertRaisesRegex(ValueError, '0/1'):
            self.kit(self.source)

    def test_upgrade(self):
        (self.old/'old.ttf').write_bytes(b'original')
        self.assertTrue((self.kit(None)/'fonts-by-sha'/self.digest).is_file())

    def test_legacy_directory(self):
        (self.old/'fonts-by-sha').mkdir()
        (self.old/'fonts-by-sha'/self.digest).write_bytes(b'original')
        self.assertTrue((self.kit(self.old)/'fonts-by-sha'/self.digest).is_file())

    def test_optional_fonts_only(self):
        with zipfile.ZipFile(self.source,'w') as archive:
            for entry in ('a/a.TTF','a/b.OTF','c.ttc','run.sh','._tmp.ttf','__MACOSX/temp.otf','notes.txt'):
                archive.writestr(entry,b'test')
        result = font_folder(self.source,self.root/'out')
        self.assertEqual(sorted(p.suffix for p in result.iterdir()),['.otf','.ttc','.ttf'])

    def test_traversal(self):
        with zipfile.ZipFile(self.source,'w') as archive:
            archive.writestr('../escape.ttf', b'test')
        with self.assertRaisesRegex(ValueError, '异常路径'):
            self.kit(self.source)
        self.assertFalse((self.root/'scratch/escape.ttf').exists())

    def test_invalid_zip(self):
        self.source.write_bytes(b'broken')
        with self.assertRaisesRegex(ValueError, '无法读取'):
            self.kit(self.source)

    def test_budget(self):
        with zipfile.ZipFile(self.source,'w') as archive:
            archive.writestr('x.ttf',b'test')
        with patch('font_resources.MAX_TOTAL', 3), self.assertRaisesRegex(ValueError, '过大'):
            self.kit(self.source)


if __name__ == '__main__':
    unittest.main()
