"""Tests for sync_upstream_check.py baseline verification and drift classification."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

import sync_upstream_check as checker


class SyncUpstreamCheckTests(unittest.TestCase):
    def test_clean_and_whitelisted_patched_files_pass(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            (root / 'scripts/clean.py').write_bytes(b'print("clean")\n')
            (root / 'scripts/patched.py').write_bytes(b'print("headless")\n')
            baseline = {
                'version': '1.0.0-rc.18',
                'commit': '0' * 40,
                'files': {
                    'scripts/clean.py': checker.normalized_sha256(b'print("clean")\r\n', 'scripts/clean.py'),
                    'scripts/patched.py': checker.normalized_sha256(b'print("upstream")\n', 'scripts/patched.py'),
                },
                'patches': {
                    'scripts/patched.py': {
                        'local_sha256': checker.normalized_sha256(b'print("headless")\n', 'scripts/patched.py'),
                        'reason': 'headless adaptation',
                    },
                },
            }
            report = checker.check_local(root, baseline)
            self.assertTrue(report['ok'])
            self.assertEqual(report['clean_count'], 1)
            self.assertEqual(report['patched_count'], 1)

    def test_unwhitelisted_drift_and_patch_drift_are_detected(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            (root / 'scripts/clean.py').write_bytes(b'print("tampered")\n')
            (root / 'scripts/patched.py').write_bytes(b'print("drifted")\n')
            baseline = {
                'version': '1.0.0-rc.18',
                'commit': '0' * 40,
                'files': {
                    'scripts/clean.py': checker.normalized_sha256(b'print("clean")\n', 'scripts/clean.py'),
                    'scripts/patched.py': checker.normalized_sha256(b'print("upstream")\n', 'scripts/patched.py'),
                    'scripts/missing.py': 'a' * 64,
                },
                'patches': {
                    'scripts/patched.py': {
                        'local_sha256': checker.normalized_sha256(b'print("headless")\n', 'scripts/patched.py'),
                        'reason': 'headless adaptation',
                    },
                },
            }
            report = checker.check_local(root, baseline)
            self.assertFalse(report['ok'])
            self.assertEqual(report['missing'], ['scripts/missing.py'])
            self.assertEqual([r['path'] for r in report['unwhitelisted_drift']], ['scripts/clean.py'])
            self.assertEqual([r['path'] for r in report['patch_drift']], ['scripts/patched.py'])

    def test_real_skill_baseline_passes_local_check(self):
        skill_root = Path(__file__).resolve().parent.parent
        baseline = json.loads((skill_root / 'BASELINE.json').read_text(encoding='utf-8'))
        report = checker.check_local(skill_root, baseline)
        self.assertTrue(report['ok'], json.dumps(report, ensure_ascii=False, indent=2))
        self.assertEqual(report['version'], '1.0.0-rc.19')


if __name__ == '__main__':
    unittest.main()
