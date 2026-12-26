import hashlib
from pathlib import Path
import tempfile
import unittest
import zipfile

from subtitle_archive import select


SOURCE = '5\n00:00:05,000 --> 00:00:06,000\n课程， 开始。\n\n9\n00:00:06,000 --> 00:00:07,000\n你好\n\n'
TEAM = '1\n00:00:02,000 --> 00:00:03,100\nBegins\n课程，开始。\n\n2\n00:00:03,000 --> 00:00:04,000\nHello\n你好\n\n'


class ZipSelection(unittest.TestCase):
    def test_explicit_member_and_selected_edition(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'test.zip'
            member='root/课程演讲/课程演讲_法语.srt'
            original=SOURCE.encode()
            binding={'source_srt_sha256':hashlib.sha256(original).hexdigest()}
            def apply(version=None):
                return select(path,'课程演讲','fr',original,binding,version)
            def write(main,extra=None):
                with zipfile.ZipFile(path,'w') as z:
                    z.writestr(member,main)
                    z.writestr('root/飞标.xlsx','not a subtitle')
                    if extra:
                        z.writestr(extra,main)
            write(TEAM)
            match=apply()
            self.assertEqual([(c.id,c.start,c.lines) for c in match['target']],
                             [('5',5000,('Begins',)),('9',6000,('Hello',))])
            write(TEAM,'next/其他课程/其他课程_法语.srt')
            updated=apply(match['version'])
            self.assertNotEqual(updated['archive_selection']['archive_sha256'],match['archive_selection']['archive_sha256'])
            write(TEAM.replace('Hello','Hi'))
            with self.assertRaisesRegex(ValueError,'不是指定|并非指定'):
                apply(match['version'])
            write(TEAM.replace('，','。'))
            with self.assertRaisesRegex(ValueError,'第 1 条.*中文'):
                apply()
            write(TEAM.replace('Begins\n课程，开始。','课程，开始。\nBegins'))
            with self.assertRaisesRegex(ValueError,'第 1 条.*布局'):
                apply()
            write(TEAM,'other/课程演讲/课程演讲_法语.srt')
            with self.assertRaisesRegex(ValueError,'找到 2'):
                apply()
