"""Tests for D.1 bootstrap.py (setup_env.run_check/run_install integration, ffmpeg-full detection, offline models)."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import bootstrap as bs
import setup_env as se


class BootstrapTests(unittest.TestCase):
    def test_check_invokes_setup_env_run_check_and_reports_ffmpeg_bin(self):
        fake_check = {'ready': True, 'missing': [], 'engines': {'ok': True}, 'package': {'ok': True}}
        with patch.object(bs, 'detect_preferred_ffmpeg_bin', return_value={'dir': '/opt/homebrew/opt/ffmpeg-full/bin', 'has_libass': True, 'has_libx264': True}), \
             patch.object(se, 'run_check', return_value=dict(fake_check)) as mock_rc:
            res = bs.run_bootstrap_check(workdir=Path.cwd())
        self.assertTrue(res['ready'])
        self.assertEqual(res['recommended_ffmpeg_bin'], '/opt/homebrew/opt/ffmpeg-full/bin')
        mock_rc.assert_called_once()
        _, kwargs = mock_rc.call_args
        self.assertTrue(kwargs['smoke_ffmpeg'])
        self.assertTrue(kwargs['verify_sha'])

    def test_check_rejects_missing_libass_even_if_setup_env_ready(self):
        """F-008 regression: missing libass must force ready=False and record ffmpeg:libass in missing."""
        fake_check = {'ready': True, 'missing': [], 'engines': {'ok': True}, 'package': {'ok': True}}
        with patch.object(bs, 'detect_preferred_ffmpeg_bin', return_value={'dir': '/usr/bin', 'has_libass': False, 'has_libx264': True}), \
             patch.object(se, 'run_check', return_value=dict(fake_check)):
            res = bs.run_bootstrap_check(workdir=Path.cwd())
        self.assertFalse(res['ready'])
        self.assertIn('ffmpeg:libass', res['missing'])
        self.assertFalse(res['doctor']['ready'])

    def test_init_online_calls_setup_env_run_install_and_propagates_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            mroot = Path(tmp) / 'models'
            with patch.object(se, 'run_install', return_value={'installed': True}) as mock_ins, \
                 patch.object(bs, 'run_bootstrap_check', return_value={'ready': True, 'doctor': {'ready': True}}):
                res = bs.run_bootstrap_init(target_models_root=mroot, skip_pip=True)
            self.assertTrue(res['ready'])
            mock_ins.assert_called_once_with(mroot.resolve())

            with patch.object(se, 'run_install', side_effect=RuntimeError('network blocked')):
                with self.assertRaisesRegex(RuntimeError, 'network blocked'):
                    bs.run_bootstrap_init(target_models_root=mroot, skip_pip=True)

    def test_init_with_venv_runs_final_check_in_target_venv_interpreter_even_when_symlinked(self):
        """F-007 regression: init --venv must execute final check via target venv python even if symlinked to same base binary."""
        import json as _json
        import os as _os
        import sys as _sys
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            venv_dir = root / 'new-venv'
            (venv_dir / 'bin').mkdir(parents=True)
            (venv_dir / 'pyvenv.cfg').write_text('home = /usr/bin\n', encoding='utf-8')
            target_py = venv_dir / 'bin' / 'python'
            # Symlink target_py directly to current sys.executable (exact real-world venv layout!)
            _os.symlink(_sys.executable, target_py)
            mroot = root / 'models'
            fake_proc = type('P', (), {'returncode': 0, 'stdout': _json.dumps({'ready': True, 'python': str(target_py), 'sys_prefix': str(venv_dir), 'missing': []}), 'stderr': ''})()
            with patch.object(se, 'run_install', return_value={'installed': True}), \
                 patch.object(bs.subprocess, 'run', return_value=fake_proc) as mock_run:
                res = bs.run_bootstrap_init(venv_dir=venv_dir, target_models_root=mroot, skip_pip=True)
            self.assertTrue(res['ready'])
            mock_run.assert_called_once()
            invoked_cmd = mock_run.call_args[0][0]
            self.assertEqual(invoked_cmd[0], str(venv_dir.resolve() / 'bin' / 'python'))
            self.assertEqual(invoked_cmd[2], 'check')
            self.assertEqual(res['check']['sys_prefix'], str(venv_dir))

    def test_offline_model_install_verifies_sha256_and_matches_setup_env_campplus_dir(self):
        """F-005 regression: offline CAM++ installs to <target>/campplus/ and is recognized by setup_env.check_models."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            offline = root / 'offline'
            target = root / 'target'
            (offline / 'omni-ctc').mkdir(parents=True)
            (offline / 'campplus').mkdir(parents=True)

            b_model = b'fake-omni-model'
            b_tok = b'fake-tokenizer'
            b_cam = b'fake-campplus'
            (offline / 'omni-ctc' / 'model.onnx').write_bytes(b_model)
            (offline / 'omni-ctc' / 'tokenizer.model').write_bytes(b_tok)
            cam_name = se.CAMPPLUS_SPEC['filename']
            (offline / 'campplus' / cam_name).write_bytes(b_cam)

            fake_omni = {
                'name': 'omni-ctc',
                'revision': 'test-rev',
                'files': {
                    'model.onnx': hashlib.sha256(b_model).hexdigest(),
                    'tokenizer.model': hashlib.sha256(b_tok).hexdigest(),
                },
            }
            fake_cam = {'filename': cam_name, 'sha256': hashlib.sha256(b_cam).hexdigest(), 'expected_bytes': len(b_cam)}

            with patch.object(se, 'OMNI_SPEC', fake_omni), patch.object(se, 'CAMPPLUS_SPEC', fake_cam):
                rep = bs.install_models_from_offline_dir(offline, target)
                self.assertTrue(rep['omni_ctc_verified'])
                self.assertTrue(rep['campplus_verified'])
                self.assertTrue((target / 'omni-ctc' / 'model.onnx').is_file())
                self.assertTrue((target / 'campplus' / cam_name).is_file())
                # Verify real setup_env model locators & run_check recognize BOTH installed models
                self.assertEqual(se.locate_campplus(target).resolve(), (target / 'campplus' / cam_name).resolve())
                chk = se.run_check(target, verify_sha=True, check_package=False, smoke_ffmpeg=False)
                self.assertEqual(chk['models']['omni_ctc']['status'], 'ready', chk['models'])
                self.assertEqual(chk['models']['campplus']['status'], 'ready', chk['models'])

                # Corrupt 1 byte -> fail closed
                (offline / 'campplus' / cam_name).write_bytes(b_cam + b'X')
                with self.assertRaisesRegex(ValueError, 'SHA256 mismatch'):
                    bs.install_models_from_offline_dir(offline, target)

    def test_t05_bootstrap_heals_ffmpeg_dylib_and_environment_check(self):
        """T05: bootstrap detects/heals dylib-broken ffmpeg-full, injects env into se.run_check, and environment_check exits 0 with healed binary."""
        import json as _json
        import os
        import subprocess
        import sys
        import ffmpeg_env
        if sys.platform != 'darwin':
            self.skipTest('Darwin dyld Cellar fallback test')
        with tempfile.TemporaryDirectory(prefix='t05_dylib_') as tmp:
            root = Path(tmp)
            # Symlink interpreter into tmp (space-free path, non-SIP so macOS preserves DYLD_* env vars).
            py_shim = root / 'py_shim'
            os.symlink(sys.executable, py_shim)
            ff_dir = root / 'opt' / 'ffmpeg-full' / 'bin'
            cellar_lib = root / 'Cellar' / 'x265' / '4.3' / 'lib'
            bad_cellar_lib = root / 'Cellar' / 'x265' / '4.4' / 'lib'
            ff_dir.mkdir(parents=True)
            cellar_lib.mkdir(parents=True)
            bad_cellar_lib.mkdir(parents=True)
            (cellar_lib / 'libx265.217.dylib').write_bytes(b'fake-dylib-217')
            (bad_cellar_lib / 'libx265.224.dylib').write_bytes(b'fake-dylib-224')
            ff_bin = ff_dir / 'ffmpeg'
            fp_bin = ff_dir / 'ffprobe'
            ff_script = (
                f'#!{py_shim}\n'
                'import os, sys\n'
                'dyld = os.environ.get("DYLD_FALLBACK_LIBRARY_PATH", "") + ":" + os.environ.get("DYLD_LIBRARY_PATH", "")\n'
                'dyld_parts = {p for p in dyld.split(":") if p}\n'
                f'good = "{cellar_lib}" in dyld_parts or "{cellar_lib.resolve()}" in dyld_parts\n'
                'if good:\n'
                '    args = sys.argv[1:]\n'
                '    if args[:1] == ["-version"]:\n'
                '        print("ffmpeg version 9.1 Copyright")\n'
                '        sys.exit(0)\n'
                '    if "-encoders" in args:\n'
                '        print(" V....D libx264 H.264")\n'
                '        print(" V....D libx265 H.265")\n'
                '        print(" V....D prores_ks ProRes")\n'
                '        print(" A....D aac AAC")\n'
                '        print(" V....D ffv1 FFV1")\n'
                '        sys.exit(0)\n'
                '    if "-filters" in args:\n'
                '        print(" .. ass V->V Render ASS")\n'
                '        print(" .. subtitles V->V Render")\n'
                '        sys.exit(0)\n'
                '    sys.exit(0)\n'
                'sys.stderr.write("dyld: Library not loaded: /opt/homebrew/opt/x265/lib/libx265.217.dylib\\n")\n'
                'sys.exit(134)\n'
            )
            ff_bin.write_text(ff_script, encoding='utf-8')
            fp_bin.write_text(f'#!{py_shim}\nprint("ffprobe version 9.1")\n', encoding='utf-8')
            ff_bin.chmod(0o755)
            fp_bin.chmod(0o755)

            seen_envs = []

            def fake_run_check(*_a, **_kw):
                seen_envs.append((os.environ.get('PATH', ''), os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', ''), os.environ.get('DYLD_LIBRARY_PATH', '')))
                return {'ready': True, 'missing': [], 'engines': {'ok': True}, 'package_integrity': {'ok': True}}

            clean_env = {k: v for k, v in os.environ.items() if k not in ('DYLD_FALLBACK_LIBRARY_PATH', 'DYLD_LIBRARY_PATH', 'LV_FFMPEG_BIN', 'LV_FFPROBE_BIN')}
            test_env = {**clean_env, 'LV_FFMPEG_BIN': str(ff_bin), 'LV_FFPROBE_BIN': str(fp_bin)}
            with patch.dict(os.environ, test_env, clear=True):
                ffmpeg_env.clear_cache()
                with patch.object(se, 'run_check', side_effect=fake_run_check):
                    res = bs.run_bootstrap_check(ffmpeg_bin=ff_dir, workdir=root, report_path=root / 'boot.json')
            self.assertTrue(res['ready'])
            resolved_boot_dirs = [str(Path(d).resolve()) for d in res['dylib_fallback_dirs']]
            self.assertIn(str(cellar_lib.resolve()), resolved_boot_dirs)
            self.assertNotIn(str(bad_cellar_lib.resolve()), resolved_boot_dirs)
            self.assertIn('DYLD_FALLBACK_LIBRARY_PATH', res['recommended_ffmpeg_env'])
            self.assertTrue(seen_envs and (str(cellar_lib) in seen_envs[0][1] or str(cellar_lib.resolve()) in seen_envs[0][1]))

            # Subprocess check of environment_check.py under clean env selecting healed fake ffmpeg-full
            env_script = Path(__file__).resolve().parent / 'environment_check.py'
            p_env = subprocess.run([sys.executable, '-B', str(env_script)], env=test_env, capture_output=True, text=True, timeout=30)
            self.assertEqual(p_env.returncode, 0, p_env.stdout + p_env.stderr)
            rep = _json.loads(p_env.stdout)
            self.assertTrue(rep['ready'], rep)
            self.assertTrue(rep['healed_by_dylib_fallback'], rep)
            self.assertEqual(Path(rep['tools']['ffmpeg']['path']).resolve(), ff_bin.resolve())
            resolved_env_dirs = [str(Path(d).resolve()) for d in rep['dylib_fallback_dirs']]
            self.assertIn(str(cellar_lib.resolve()), resolved_env_dirs)
            self.assertNotIn(str(bad_cellar_lib.resolve()), resolved_env_dirs)

    def test_t12_bootstrap_compact_stdout_isolated_home_and_init_full(self):
        """T12: bootstrap check defaults to <600B compact JSON, writes full report to --report-path or temp HOME, init --venv passes --full."""
        import json as _json
        import os as _os
        import subprocess
        import sys as _sys
        with tempfile.TemporaryDirectory(prefix='t12_boot_') as tmp:
            root = Path(tmp)
            fake_home = root / 'home'
            fake_home.mkdir()
            rep_path = root / 'explicit-boot.json'
            script = Path(__file__).resolve().parent / 'bootstrap.py'
            env = {**_os.environ, 'HOME': str(fake_home)}

            # 1. Explicit --report-path compact mode (< 600 bytes)
            p1 = subprocess.run(
                [_sys.executable, '-B', str(script), 'check', '--no-verify-sha', '--report-path', str(rep_path)],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertIn(p1.returncode, (0, 1), p1.stderr)
            self.assertLess(len(p1.stdout.strip().encode('utf-8')), 600, p1.stdout)
            c1 = _json.loads(p1.stdout)
            self.assertEqual(c1['report_path'], str(rep_path.resolve()))
            self.assertTrue(rep_path.is_file())
            full_disk = _json.loads(rep_path.read_text(encoding='utf-8'))
            self.assertIn('doctor', full_disk)

            # 2. Isolated HOME default path (~/.long-video-headless/last-bootstrap-check.json)
            p2 = subprocess.run(
                [_sys.executable, '-B', str(script), 'check', '--no-verify-sha'],
                env=env, capture_output=True, text=True, timeout=60,
            )
            c2 = _json.loads(p2.stdout)
            expected_default = (fake_home / '.long-video-headless' / 'last-bootstrap-check.json').resolve()
            self.assertEqual(c2['report_path'], str(expected_default))
            self.assertTrue(expected_default.is_file())

            # 3. --full restores full doctor payload on stdout
            p3 = subprocess.run(
                [_sys.executable, '-B', str(script), 'check', '--no-verify-sha', '--full', '--report-path', str(rep_path)],
                env=env, capture_output=True, text=True, timeout=60,
            )
            full_out = _json.loads(p3.stdout)
            self.assertIn('doctor', full_out)
            self.assertGreater(len(p3.stdout.encode('utf-8')), 1500)

            # 4. init --venv passes --full internally
            venv_dir = root / 'v'
            (venv_dir / 'bin').mkdir(parents=True)
            (venv_dir / 'pyvenv.cfg').write_text('home = /usr/bin\n', encoding='utf-8')
            _os.symlink(_sys.executable, venv_dir / 'bin' / 'python')
            fake_proc = type('P', (), {'returncode': 0, 'stdout': _json.dumps({'ready': True, 'sys_prefix': str(venv_dir), 'missing': []}), 'stderr': ''})()
            with patch.object(se, 'run_install', return_value={'installed': True}), \
                 patch.object(bs.subprocess, 'run', return_value=fake_proc) as mock_run:
                res = bs.run_bootstrap_init(venv_dir=venv_dir, target_models_root=root / 'm', skip_pip=True, report_path=rep_path)
            self.assertTrue(res['ready'])
            cmd = mock_run.call_args[0][0]
            self.assertIn('--full', cmd)
            self.assertEqual(cmd[2], 'check')


if __name__ == '__main__':
    unittest.main()
