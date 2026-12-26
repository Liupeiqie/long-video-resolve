import unittest
from unittest.mock import patch
from course_plan import make_edit
from test_speech_junctions import scenario, mock_artifact


class RetainedPostrollTests(unittest.TestCase):
    def fixture(self):
        m, s, d, c = scenario('pause')
        r = d['speech_junctions'][0]
        r.update(actual_substantive_end_frame=340, retained_postroll_range=[340, 350],
                 retained_postroll_ref='measured-retention')
        return m, s, d, c

    def evidence(self, bundle, ref, kind):
        r = mock_artifact(bundle, ref, kind)
        if ref == 'measured-retention':
            r.update(measured_audio_end_frame=340, retained_postroll_range=[340, 350],
                     preserve_source_subtitle_timing=True)
        return r

    def test_verified_postroll_is_kept_and_both_boundaries_are_reported(self):
        m, s, d, c = self.fixture()
        with patch('speech_junctions.artifact', side_effect=self.evidence):
            edit, _ = make_edit(m, s, d, c)
        self.assertEqual(edit['deleted'], [[350, 600]])
        self.assertEqual(edit['speech_junctions_verified'][0]['audio_end_frame'], 340)
        self.assertEqual(edit['speech_junctions_verified'][0]['cut_start_frame'], 350)

    def test_earlier_cut_still_rejected(self):
        m, s, d, c = self.fixture()
        d['speech_junctions'][0]['actual_substantive_end_frame'] = 351
        with patch('speech_junctions.artifact', side_effect=self.evidence), self.assertRaises(ValueError):
            make_edit(m, s, d, c)

    def test_unbound_retention_evidence_is_rejected(self):
        m, s, d, c = self.fixture()
        with patch('speech_junctions.artifact', side_effect=mock_artifact), self.assertRaises(ValueError):
            make_edit(m, s, d, c)
