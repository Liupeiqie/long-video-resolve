import unittest
from unittest.mock import patch
from course_plan import make_edit, verified_caption_padding
from test_speech_junctions import scenario, mock_artifact


class CaptionPostrollTests(unittest.TestCase):
    def setup_case(self):
        m,s,d,c=scenario('pause')
        keep=dict(d['turns'][0],start=0,end=295)
        pad=dict(keep,start=295,end=300,purpose='subtitle_silent_tail',action='delete',meaningful=False)
        interp=dict(d['turns'][3],start=300)
        d['turns']=[keep,pad,interp,d['turns'][-1]]
        d['speech_junctions'][0].update(delete_range=[295,600],actual_substantive_end_frame=290,
            retained_postroll_range=[290,295],retained_postroll_ref='raw')
        return m,s,d,c

    def raw(self,bundle,ref,kind):
        row=mock_artifact(bundle,ref,kind)
        row.update(caption_tail_trim=[295,300],measured_audio_end_frame=290,
                   retained_postroll_range=[290,295],preserve_source_subtitle_text=True)
        return row

    def test_verified_silent_tail_changes_timing_and_preserves_all_text(self):
        m,s,d,c=self.setup_case()
        with patch('speech_junctions.artifact',side_effect=self.raw):e,caps=make_edit(m,s,d,c)
        self.assertEqual(e['deleted'],[[295,600]])
        self.assertEqual([x.lines for x in caps],[x.lines for x in c])
        self.assertEqual(caps[1].end,5900)
        self.assertEqual(e['archived_deleted_cues'],[])

    def test_padding_cannot_cut_before_observed_word_release(self):
        m,s,d,c=self.setup_case()
        def wrong(*args):
            row=self.raw(*args);row['measured_audio_end_frame']=296;return row
        with patch('speech_junctions.artifact',side_effect=wrong),self.assertRaises(ValueError):make_edit(m,s,d,c)

    def test_padding_cannot_remove_a_whole_cue(self):
        m,s,d,c=self.setup_case()
        d['turns'][0]['end']=200;d['turns'][1]['start']=200
        with patch('speech_junctions.artifact',side_effect=self.raw),self.assertRaises(ValueError):make_edit(m,s,d,c)
