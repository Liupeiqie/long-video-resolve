"""Tests for C.1 v1 archival, lightweight extracted modules, shims, and zero dangling v1 refs."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPTS_DIR.parent
REPO_ROOT = SKILL_ROOT.parent


class V1ArchiveAndShimTests(unittest.TestCase):
    def test_legacy_v1_files_archived_and_shim_is_compact(self):
        legacy = REPO_ROOT / 'legacy' / 'v1-adapter'
        for name in (
            'review_compiler.py',
            'review_compiler_stages.py',
            'worker_coordinator.py',
            'review_packager_v1.py',
            'test_review_adapter.py',
            'test_worker_coordinator.py',
            'README.md',
        ):
            self.assertTrue((legacy / name).is_file(), f'Missing archived v1 file: {name}')
        for removed in ('review_compiler.py', 'review_compiler_stages.py', 'worker_coordinator.py'):
            self.assertFalse((SCRIPTS_DIR / removed).exists(), f'Retired v1 file still in scripts/: {removed}')
        shim = SCRIPTS_DIR / 'review_packager.py'
        self.assertTrue(shim.is_file())
        self.assertLess(shim.stat().st_size, 4096)

    def test_retired_v1_subcommands_rejected_with_nonzero_exit(self):
        for cmd in ('decisions', 'residual', 'anchors', 'picture', 'finish', 'languages', 'register-clip'):
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / 'review_packager.py'), cmd],
                capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0, f'Retired v1 command {cmd} should fail')
            self.assertIn('legacy/v1-adapter', proc.stderr)

    def test_stage_router_and_shim_route_to_v2_entrypoints(self):
        import review_packager as rp
        import stage_router as sr
        self.assertIs(rp.route_request, sr.route_request)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c = root / 'course.json'
            r = root / 'run'
            c.write_text('{}\n', encoding='utf-8')
            r.mkdir()
            routed = sr.route_request('scenes', course=c, run=r, python_executable=sys.executable)
            self.assertEqual(routed['v2_stage'], 'stage1')
            self.assertIn('scene_packager.py', ' '.join(routed['packager_argv']))
            self.assertIn('deterministic_compiler.py', ' '.join(routed['compiler_argv']))
            self.assertNotIn('review_compiler.py', json.dumps(routed))

            # F-004 regression: no_interpretation=True must NOT append unsupported --no-interpretation flag
            routed_ni = sr.route_request('decisions', course=c, run=r, python_executable=sys.executable, no_interpretation=True)
            self.assertNotIn('--no-interpretation', routed_ni['compiler_argv'])
            p_help = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / 'deterministic_compiler.py'), '--help'],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(p_help.returncode, 0)
            self.assertNotIn('--no-interpretation', p_help.stdout)

    def test_active_docs_and_prompts_have_no_dangling_review_compiler_refs(self):
        targets = [SKILL_ROOT / 'SKILL.md']
        targets += sorted((SKILL_ROOT / 'references').rglob('*.md'))
        targets += sorted((SKILL_ROOT / 'prompts').rglob('*'))
        for p in targets:
            if not p.is_file():
                continue
            text = p.read_text(encoding='utf-8')
            if p.name == 'troubleshooting.md':
                # troubleshooting mentions archived review_compiler.py only in archive note
                self.assertIn('legacy/v1-adapter', text)
                continue
            self.assertNotIn('review_compiler.py', text, f'Dangling review_compiler.py ref in {p}')

    def test_references_total_size_under_80kb(self):
        total = sum(p.stat().st_size for p in (SKILL_ROOT / 'references').rglob('*') if p.is_file())
        self.assertLess(total, 80 * 1024, f'references/ size {total} bytes exceeds 80KB budget')


if __name__ == '__main__':
    unittest.main()
