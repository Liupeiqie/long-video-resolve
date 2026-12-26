import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from deterministic_compiler import _load_residual_observations
from evidence_integrity import ObservationIntegrityError


class ResidualObservationGuardTests(unittest.TestCase):
    def load(self, **changes):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            folder = run / 'evidence' / 'residual'
            folder.mkdir(parents=True)
            media = run / 'fixture.wav'
            media.write_bytes(b'unit-test-media-fixture')
            result = {'candidate_id': 'candidate', 'baseline_fingerprint': 'baseline',
                      'source_frames': [10, 20], 'timeline_frames': [0, 10],
                      'audio_observed': True, 'boundary_clear': True,
                      'residual_interpretation': False, 'decision': 'keep', 'issues': [], **changes}
            doc = {'result': result, 'media_files': [{'path': str(media),
                    'sha256': hashlib.sha256(media.read_bytes()).hexdigest()}]}
            (folder / 'obs-res-fixture.json').write_text(json.dumps(doc))
            return _load_residual_observations(run, 'baseline', {'candidates': [{'id': 'candidate'}]})

    def test_clean_independent_observation_is_accepted(self):
        self.assertIn('candidate', self.load())

    def test_unresolved_observations_are_rejected(self):
        for changes in [{'residual_interpretation': True}, {'issues': ['clipped_release']}, {'decision': 'review'}]:
            with self.subTest(changes=changes), self.assertRaises(ObservationIntegrityError):
                self.load(**changes)


if __name__ == '__main__':
    unittest.main()
