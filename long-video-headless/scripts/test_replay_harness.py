#!/usr/bin/env python3
"""Unit tests for Phase 0 replay harness, environment lock, and Golden diff normalization."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

import replay_harness as rh


class ReplayHarnessTests(unittest.TestCase):
    def test_locked_environment_preflight_passes(self):
        manifest = rh.load_manifest()
        info = rh.check_locked_environment(manifest)
        for mod in rh.REQUIRED_PYTHON_MODULES:
            self.assertIn(mod, info['modules'])
        self.assertEqual(info['campplus']['sha256'], manifest['campplus_model']['sha256'])

    def test_canonical_deep_hash_detects_mutations_without_mutating_inputs(self):
        arr = np.array([1.0, 2.5, -3.0], dtype=np.float32)
        obj = {'a': [1, 2], 'b': {'x': 'hello'}, 'arr': arr}
        h1 = rh.canonical_deep_hash(obj)
        h2 = rh.canonical_deep_hash(obj)
        self.assertEqual(h1, h2)
        obj['a'].append(3)
        self.assertNotEqual(h1, rh.canonical_deep_hash(obj))
        obj['a'].pop()
        self.assertEqual(h1, rh.canonical_deep_hash(obj))
        arr[0] = 99.0
        self.assertNotEqual(h1, rh.canonical_deep_hash(obj))

    def test_golden_normalizer_verifies_proof_sha_and_normalizes_paths_only(self):
        with TemporaryDirectory() as tmp1, TemporaryDirectory() as tmp2:
            r1 = Path(tmp1) / 'rough-cut'
            r2 = Path(tmp2) / 'rough-cut'
            for r, ts in ((r1, '2026-11-29T01:00:00Z'), (r2, '2026-11-29T02:30:00Z')):
                p = r / 'reviews' / 'proofs' / 'p1.json'
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps({
                    'observed_at': ts,
                    'source_path': str((r / 'evidence' / 'w00.wav').resolve()),
                    'interval': [10, 20],
                }, sort_keys=True), encoding='utf-8')
            doc1 = {
                'observed_at': '2026-11-29T01:00:00Z',
                'cuts': [{'source_frames': [10, 20], 'purpose': 'repeat_interpretation'}],
                'proof': {
                    'path': str((r1 / 'reviews' / 'proofs' / 'p1.json').resolve()),
                    'sha256': rh.sha256_file(r1 / 'reviews' / 'proofs' / 'p1.json'),
                },
            }
            doc2 = {
                'observed_at': '2026-11-29T02:30:00Z',
                'cuts': [{'source_frames': [10, 20], 'purpose': 'repeat_interpretation'}],
                'proof': {
                    'path': str((r2 / 'reviews' / 'proofs' / 'p1.json').resolve()),
                    'sha256': rh.sha256_file(r2 / 'reviews' / 'proofs' / 'p1.json'),
                },
            }
            n1 = rh.normalize_for_golden_diff(doc1, run_root=r1)
            n2 = rh.normalize_for_golden_diff(doc2, run_root=r2)
            self.assertEqual(rh.diff_normalized(n1, n2), [])

            # Tampering a proof's semantic content MUST produce a diff even after normalization!
            p2 = r2 / 'reviews' / 'proofs' / 'p1.json'
            p2.write_text(json.dumps({
                'observed_at': '2026-11-29T02:30:00Z',
                'source_path': str((r2 / 'evidence' / 'w00.wav').resolve()),
                'interval': [10, 21],
            }, sort_keys=True), encoding='utf-8')
            doc2['proof']['sha256'] = rh.sha256_file(p2)
            n2_changed = rh.normalize_for_golden_diff(doc2, run_root=r2)
            self.assertTrue(len(rh.diff_normalized(n1, n2_changed)) > 0)

            # Tampering disk file without updating descriptor sha256 MUST fail live verification!
            doc2['proof']['sha256'] = '0' * 64
            with self.assertRaises(AssertionError):
                rh.normalize_for_golden_diff(doc2, run_root=r2, verify_proof_files=True)


if __name__ == '__main__':
    unittest.main()
