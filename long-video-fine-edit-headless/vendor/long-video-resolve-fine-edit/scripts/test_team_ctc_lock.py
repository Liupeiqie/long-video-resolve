"""Verify the platform lock rejects concurrent work and clears after exit."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from team_ctc_lock import exclusive_lock


class TeamCtcLockTests(unittest.TestCase):
    def test_exclusive_across_processes_and_released_on_error(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'ctc.lock'
            program = (
                "import sys; sys.path.insert(0,sys.argv[1]); "
                "from team_ctc_lock import exclusive_lock\n"
                "with exclusive_lock(sys.argv[2]): print('locked')\n"
            )
            def child():
                return subprocess.run(
                    [sys.executable, '-B', '-c', program, str(Path(__file__).parent), str(path)],
                    capture_output=True, text=True, timeout=15,
                )
            with self.assertRaisesRegex(RuntimeError, 'release check'):
                with exclusive_lock(path):
                    self.assertNotEqual(child().returncode, 0)
                    raise RuntimeError('release check')
            result = child()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('locked', result.stdout)

    def test_all_ctc_entry_points_start(self):
        for name in ('team_ctc_adapter', 'team_ctc_models', 'team_ctc_setup'):
            with self.subTest(entry=name):
                result = subprocess.run(
                    [sys.executable, '-B', str(Path(__file__).with_name(name + '.py')), '--help'],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)


if __name__ == '__main__':
    unittest.main()
