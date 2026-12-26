"""Installed sibling paths and direct CLI startup; no Resolve or course calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPTS=Path(__file__).resolve().parent

class FineInstallationTests(unittest.TestCase):
    def test_direct_cli_help_works_from_unrelated_directory(self):
        with TemporaryDirectory() as tmp:
            for name in ('fine_edit','fine_title_pack','team_ctc_adapter'):
                with self.subTest(entry=name):
                    result=subprocess.run([sys.executable,str(SCRIPTS/(name+'.py')),'--help'],cwd=tmp,
                        capture_output=True,text=True,timeout=30,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
                    self.assertEqual(result.returncode,0,result.stderr)
                    self.assertIn('usage:',result.stdout)

    def test_import_uses_sibling_current_helpers(self):
        code="import sys,json;sys.path.insert(0,sys.argv[1]);import fine_edit,course_runner,fine_naming,fine_delivery;print(json.dumps([str(fine_edit._shared),course_runner.__file__,fine_naming.__file__,fine_delivery.__file__]))"
        result=subprocess.run([sys.executable,'-c',code,str(SCRIPTS)],capture_output=True,text=True,timeout=30,
                              env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
        self.assertEqual(result.returncode,0,result.stderr)
        paths=json.loads(result.stdout);expected=SCRIPTS.parents[1]/'long-video-resolve'
        self.assertEqual(Path(paths[0]).resolve(),expected.resolve())
        self.assertTrue(all(Path(p).resolve().parent==expected.resolve()/'scripts' for p in paths[1:3]))
        self.assertEqual(Path(paths[3]).resolve().parent,SCRIPTS)

if __name__=='__main__':unittest.main()
