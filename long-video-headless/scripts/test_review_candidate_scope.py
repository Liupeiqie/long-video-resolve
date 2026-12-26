"""Cheap whole-source leads must not become expensive whole-source reviews."""
from pathlib import Path
import unittest
from unittest.mock import patch

from interpretation_review import CANDIDATE_SCOPE_POLICY, candidate_index
from course_plan import merge_ranges
from subtitles import Cue


class CandidateScopeTests(unittest.TestCase):
    def index(self, captions, *, frames=2000, speech=None, shots=None, hints=(), voices=(), channels=None):
        course=Path('/synthetic/course.json');run=Path('/synthetic/run')
        manifest={'source':{'frames':frames,'rate':'25','identity':{'synthetic':True}}}
        spans=[[0,frames]] if speech is None else speech
        speech_data={'course_sha256':'course-hash','source_frames':frames,'sample_rate':25,
                     'channels':{k:{'samples':frames,'interval_samples':(channels or {}).get(k,spans)}
                                 for k in ('mix','left','right')},'voice_matches':list(voices)}
        scene_data={'course_sha256':'course-hash','shots':shots or [{'start':0,'end':frames}],
                    'interpretation_hints':list(hints)}
        def load(path):
            return manifest if Path(path)==course else speech_data if Path(path).name=='speech.json' else scene_data
        cues=[Cue(str(i+1),a*40,b*40,(f'字幕{i+1}',)) for i,(a,b) in enumerate(captions)]
        with patch('interpretation_review.load',side_effect=load), \
             patch('interpretation_review.sha',side_effect=lambda p:'course-hash' if Path(p)==course else Path(p).name), \
             patch('interpretation_review.check_source',return_value=cues):
            return candidate_index(course,run)

    def union(self, rows):
        return merge_ranges([row['source_frames'] for row in rows])

    def test_normal_continuous_captions_and_camera_changes_are_only_screening_leads(self):
        result=self.index([[0,500],[500,1000],[1000,1500],[1500,2000]],
                          shots=[{'start':0,'end':1000},{'start':1000,'end':2000}])
        self.assertEqual(result['candidate_scope_policy'],CANDIDATE_SCOPE_POLICY)
        self.assertEqual(result['candidates'],[])
        reasons={r for row in result['screening_leads'] for r in row['reasons']}
        self.assertIn('speech_under_caption',reasons)
        self.assertIn('shot_change',reasons)
        self.assertEqual(result['scanned_source_frames'],[0,2000])

    def test_no_normal_cue_boundary_is_upgraded_when_voice_straddles_many_cues(self):
        result=self.index([[i,i+100] for i in range(0,2000,100)])
        self.assertEqual(result['candidates'],[])
        self.assertTrue(result['screening_leads'])

    def test_real_caption_gap_and_its_voiced_edges_remain_local(self):
        result=self.index([[0,500],[1000,1500]],frames=1500)
        self.assertEqual(result['subtitle_gaps'],[[500,1000]])
        self.assertEqual(self.union(result['candidates']),[[475,1025]])
        gap_rows=[r for r in result['candidates'] if 'subtitle_gap' in r['reasons']]
        self.assertEqual(self.union(gap_rows),[[500,1000]])
        edges=[r for r in result['candidates'] if 'subtitle_gap_boundary' in r['reasons']]
        self.assertEqual(self.union(edges),[[475,525],[975,1025]])

    def test_silent_gap_is_still_reviewed_without_extending_normal_speech(self):
        result=self.index([[0,500],[1000,1500]],frames=1500,speech=[[0,450],[1050,1500]])
        self.assertEqual(self.union(result['candidates']),[[500,1000]])
        self.assertFalse(any('subtitle_gap_boundary' in r['reasons'] for r in result['candidates']))

    def test_channel_crossing_at_actual_gap_keeps_its_boundary_risk(self):
        result=self.index([[0,500],[1000,1500]],frames=1500,speech=[],
                          channels={'left':[[480,520]],'right':[],'mix':[]})
        self.assertEqual(self.union(result['candidates']),[[475,1000]])

    def test_long_continuous_lecture_does_not_revert_to_whole_source_review(self):
        captions=[[i,i+100] for i in range(0,100000,100) if not 50000<=i<50500]
        result=self.index(captions,frames=100000)
        windows=self.union(result['candidates'])
        self.assertEqual(windows,[[49975,50525]])
        self.assertLess(sum(b-a for a,b in windows),100000*.01)

    def test_explicit_voice_and_picture_role_doubts_upgrade_under_continuous_captions(self):
        result=self.index([[0,1000],[1000,2000]],
            voices=[{'start':600,'end':800,'scores':[['interpreter',.8],['lecturer',.2]]}],
            hints=[{'source_frames':[1200,1250],'kind':'speaker_change','reason':'observed speaker change'}])
        self.assertEqual(self.union(result['candidates']),[[600,800],[1200,1250]])
        self.assertTrue(any('voice_role_hint' in r['reasons'] for r in result['candidates']))
        self.assertTrue(any('picture_speaker_change' in r['reasons'] for r in result['candidates']))

    def test_opening_and_ending_gaps_are_preserved_as_original_full_gap_targets(self):
        result=self.index([[100,1900]],speech=[])
        self.assertEqual(result['subtitle_gaps'],[[0,100],[1900,2000]])
        self.assertEqual(self.union(result['candidates']),[[0,100],[1900,2000]])


if __name__=='__main__':unittest.main()
