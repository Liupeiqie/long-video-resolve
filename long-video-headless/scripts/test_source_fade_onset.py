import unittest
from unittest.mock import patch
from boundary_review import onset_requests


class SourceFadeOnsetTests(unittest.TestCase):
    def bundle(self, purpose='source_fade'):
        return {'turns': [
            {'start': 10, 'end': 20, 'action': 'delete', 'purpose': purpose, 'source_fade_ref': 'fade'},
            {'start': 20, 'end': 40, 'action': 'keep', 'actual_speakers': ['lecturer'], 'evidence': {'audio': 'raw'}},
        ]}

    def proof(self):
        return {'confirmed': True, 'frame_accurate': True, 'stable_picture_verified': True,
                'first_stable_bright_frame': 20, 'source_fade_range': [10, 20], 'reviewed_range': [5, 30]}

    def pending(self, proof, purpose='source_fade'):
        with patch('boundary_review.artifact', side_effect=lambda b, ref, kind: proof if ref == 'fade' else {}):
            return onset_requests(self.bundle(purpose), 50)

    def test_verified_source_fade_does_not_claim_new_word_onset(self):
        self.assertEqual(self.pending(self.proof()), [])

    def test_ordinary_cut_still_requires_real_onset(self):
        self.assertEqual(len(self.pending(self.proof(), 'repeat_interpretation')), 1)

    def test_incomplete_or_misaligned_fade_cannot_exempt_onset(self):
        for key, bad in [('confirmed', False), ('frame_accurate', False),
                         ('stable_picture_verified', False), ('first_stable_bright_frame', 21),
                         ('source_fade_range', [11, 20]), ('reviewed_range', [10, 20])]:
            with self.subTest(key=key):
                proof = {**self.proof(), key: bad}
                self.assertEqual(len(self.pending(proof)), 1)


if __name__ == '__main__':
    unittest.main()
