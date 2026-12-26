"""Tests for C.2 runtime-only distribution package builder and isolated dist verification."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPTS_DIR.parent


class BuildDistTests(unittest.TestCase):
    def test_build_dist_excludes_tests_and_passes_isolated_checks(self):
        import build_dist as bd
        with tempfile.TemporaryDirectory(prefix='lv_dist_test_') as tmp:
            dist_dir = Path(tmp) / 'long-video-headless-dist'
            zip_path = Path(tmp) / 'dist.zip'
            summary = bd.build_dist(SKILL_ROOT, dist_dir, zip_path=zip_path, overwrite=True)

            self.assertEqual(summary['test_files_included'], 0)
            actual_dist_count = sum(1 for p in dist_dir.rglob('*') if p.is_file())
            self.assertEqual(summary['dist_file_count'], actual_dist_count,
                             'dist_file_count must include PACKAGE.json and SHA256SUMS.txt (F-009)')
            self.assertGreaterEqual(summary['file_reduction_ratio'], 0.40,
                                    f'Expected >=40% file reduction, got {summary}')
            self.assertTrue(zip_path.is_file() and zip_path.stat().st_size > 0)
            self.assertFalse(list((dist_dir / 'scripts').glob('test_*.py')))
            self.assertFalse((dist_dir / 'scripts' / 'build_dist.py').exists())
            source_package = json.loads((SKILL_ROOT / 'PACKAGE.json').read_text())
            dist_package = json.loads((dist_dir / 'PACKAGE.json').read_text())
            self.assertEqual(dist_package['revision'], source_package['revision'])

            # Clean environment: strip PYTHONPATH so subprocess cannot accidentally import from source repo
            clean_env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
            clean_env['PYTHONDONTWRITEBYTECODE'] = '1'

            # 1. Verify PACKAGE.json integrity AND setup_env.py check inside isolated dist dir
            p_pkg = subprocess.run(
                [sys.executable, '-c',
                 'import json, setup_env; r = setup_env.check_package_integrity(); print(json.dumps(r)); raise SystemExit(0 if r["ok"] else 1)'],
                cwd=str(dist_dir / 'scripts'), env=clean_env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(p_pkg.returncode, 0, p_pkg.stdout + p_pkg.stderr)
            p_chk = subprocess.run(
                [sys.executable, str(dist_dir / 'scripts' / 'setup_env.py'), 'check'],
                cwd=str(dist_dir), env=clean_env, capture_output=True, text=True, timeout=60,
            )
            chk_rep = json.loads(p_chk.stdout)
            self.assertTrue(chk_rep['package_integrity']['ok'], p_chk.stdout)
            self.assertTrue(all(v.get('ok') for v in chk_rep['modules'].values()), p_chk.stdout)

            # 2. Verify sync_upstream_check --mode dist passes inside isolated dist dir
            p_sync = subprocess.run(
                [sys.executable, str(dist_dir / 'scripts' / 'sync_upstream_check.py'), '--mode', 'dist'],
                cwd=str(dist_dir), env=clean_env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(p_sync.returncode, 0, p_sync.stdout + p_sync.stderr)
            sync_rep = json.loads(p_sync.stdout)
            self.assertTrue(sync_rep['local']['ok'])
            self.assertEqual(sync_rep['local']['mode'], 'dist')
            self.assertGreater(sync_rep['local']['dist_skipped_tests_count'], 0)

            # 3. Verify core CLI entrypoints run cleanly from isolated dist dir
            for script in ('intake_probe.py', 'scene_packager.py', 'stage_router.py', 'review_packager.py', 'setup_env.py'):
                p_cli = subprocess.run(
                    [sys.executable, str(dist_dir / 'scripts' / script), '--help'],
                    cwd=str(dist_dir), env=clean_env, capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(p_cli.returncode, 0, f'{script} --help failed: {p_cli.stderr}')

            # 4. Verify tampering a shipped runtime script is caught by BOTH PACKAGE.json and sync_upstream_check --mode dist
            tampered = dist_dir / 'scripts' / 'subtitles.py'
            orig = tampered.read_bytes()
            tampered.write_bytes(orig + b'\n# tampered\n')
            p_bad_sync = subprocess.run(
                [sys.executable, str(dist_dir / 'scripts' / 'sync_upstream_check.py'), '--mode', 'dist'],
                cwd=str(dist_dir), env=clean_env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(p_bad_sync.returncode, 0)
            p_bad_pkg = subprocess.run(
                [sys.executable, '-c',
                 'import setup_env; r = setup_env.check_package_integrity(); raise SystemExit(0 if r["ok"] else 1)'],
                cwd=str(dist_dir / 'scripts'), env=clean_env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(p_bad_pkg.returncode, 0)

            # 5. Verify deleting a shipped runtime script is caught
            tampered.unlink()
            p_miss = subprocess.run(
                [sys.executable, str(dist_dir / 'scripts' / 'sync_upstream_check.py'), '--mode', 'dist'],
                cwd=str(dist_dir), env=clean_env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(p_miss.returncode, 0)

    def test_build_dist_refuses_source_self_ancestor_or_descendant_overwrite(self):
        """F-006 regression: --overwrite must NEVER delete skill_root, its ancestor, or a subdir inside skill_root."""
        import build_dist as bd
        with tempfile.TemporaryDirectory(prefix='lv_dist_guard_') as tmp:
            parent = Path(tmp)
            fake_src = parent / 'skill-src'
            fake_src.mkdir()
            sentinel = fake_src / 'SENTINEL.txt'
            sentinel.write_text('keep-me', encoding='utf-8')
            for bad_out in (fake_src, parent, fake_src / 'nested-out'):
                with self.assertRaises(ValueError):
                    bd.build_dist(fake_src, bad_out, overwrite=True)
            self.assertTrue(sentinel.is_file(), 'Sentinel must remain untouched after rejected overwrite')


if __name__ == '__main__':
    unittest.main()
