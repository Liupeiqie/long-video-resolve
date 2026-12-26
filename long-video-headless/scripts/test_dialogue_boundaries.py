from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from anchor_review import dialogue_transitions
from delivery_plan import subtitle_boundaries, adopt
from merge_policy import boundary_errors, language_policy
from resolve_course import anchor_marker
from subtitles import Cue, merge, parse, serialize, sha


class DialogueBoundaries(unittest.TestCase):
    def test_actual_context_and_both_directions(self):
        markers={'50':{'customData':'user same-frame anchor'},'150':{'customData':'manual other bound'}}
        snap={'start':0,'end':200,'markers':markers}
        row={'frame':50,'mode_before':'lecture','mode_after':'joke','evidence_ref':'as-1',
             'speech_evidence':'开始讲一个笑话','visual_evidence':'回看与听众同一语境的接话'}
        back={**row,'frame':150,'mode_before':'joke','mode_after':'lecture','evidence_ref':'as-2'}
        self.assertEqual(len(dialogue_transitions(snap,{'dialogue_transitions':[row,back]})),2)
        self.assertEqual(dialogue_transitions(snap,{'dialogue_transitions':[]}),[])
        for key,value in (('visual_evidence',''),('speech_evidence',''),('mode_after','lecture'),('frame',60)):
            with self.assertRaises(ValueError):
                dialogue_transitions(snap,{'dialogue_transitions':[{**row,key:value}]})
        self.assertEqual(anchor_marker({'frame':50,'kind':'dialogue_mode_boundary',
                         'event_id':'dialogue-50','name':'玩笑切换','evidence':'确认原音与画面'},200)['duration'],1)

    def test_round_trip_review_frames_gate_groups_but_not_ordinary_shots(self):
        with TemporaryDirectory() as d:
            run=Path(d)
            adopt(run/'scope.json',{'turns':[]})
            adopt(run/'anchor-report.json',{'dialogue_boundary_frames':[50],'dialogue_mode_coverage_verified':True})
            marks={'50':{'customData':'same-existing-marker'},'25':{'customData':'ordinary-cut'}}
            points,_=subtitle_boundaries(run,{'deleted':[]},{'markers':marks},[])
            self.assertEqual(points,[50])
            rows={'1':Cue('1',0,1800,('x',)), '2':Cue('2',2200,4000,('y',))}
            same_speaker={'1':'same','2':'same'}
            fixed=[p*40 for p in points]
            self.assertIn('crosses_fixed_boundary:2000',boundary_errors(['1','2'],0,4000,rows,same_speaker,fixed,[]))
            self.assertFalse(boundary_errors(['1'],0,1800,rows,same_speaker,fixed,[]))
            self.assertFalse(boundary_errors(['2'],2200,4000,rows,same_speaker,fixed,[]))
            self.assertIn('start_moved_across_fixed_boundary',boundary_errors(['2'],1900,4000,rows,same_speaker,fixed,[]))

    def test_actual_merge_rejects_crossing_even_same_speaker(self):
        draft=serialize([Cue('1',0,1800,('text','讲法')),Cue('2',2200,4000,('joke','玩笑'))])
        plan={'source_sha256':sha(draft),'mode':'inherit','target_language':'mn',
              'layout':{'mode':'bilingual','target_line_count':1},'language_policy':language_policy('mn'),
              'fixed_anchor_points_ms':[2000],'merge_constraints':
              {'speakers_by_cue':{'1':'lecturer','2':'lecturer'},'protected_ranges_ms':[]}}
        group=lambda *ids:{'cue_ids':list(ids),'sentence_reviewed':True}
        with self.assertRaisesRegex(ValueError,'crosses_fixed_boundary:2000'):
            merge(draft,{**plan,'groups':[group('1','2')]})
        result,_=merge(draft,{**plan,'groups':[group('1'),group('2')]})
        self.assertEqual(len(parse(result).cues),2)
        with self.assertRaisesRegex(ValueError,'crosses_fixed_boundary:1000'):
            merge(draft,{**plan,'fixed_anchor_points_ms':[1000],'groups':[group('1'),group('2')]})

    def test_protected_ordinary_speech_does_not_create_caption_boundaries(self):
        with TemporaryDirectory() as d:
            run=Path(d)
            adopt(run/'scope.json',{'turns':[
                {'start':0,'end':25,'action':'keep','purpose':'speech','protected':True},
                {'start':25,'end':50,'action':'keep','purpose':'speech','protected':True},
                {'start':50,'end':75,'action':'keep','purpose':'no_dub_gap','protected':True}]})
            adopt(run/'anchor-report.json',{'dialogue_boundary_frames':[]})
            points,protected=subtitle_boundaries(run,{'deleted':[]},{'markers':{}},[])
            self.assertEqual(points,[50,75]);self.assertEqual(protected,[(50,75)])

    def test_verified_onset_before_original_caption_is_the_only_group_start(self):
        data=serialize([Cue('1',0,1000,('host','主持')),Cue('2',1600,2800,('lecture','讲法'))])
        proof_sha='a'*64
        plan={'source_sha256':sha(data),'mode':'inherit','target_language':'mn',
              'layout':{'mode':'bilingual','target_line_count':1},'language_policy':language_policy('mn'),
              'anchors_ms':{'2':1400},'fixed_anchor_points_ms':[1000,1400],
              'acoustic_anchor_bindings':[{'event_id':'adopted-axis:onset:2','cue_id':'2',
                                           'source_frame':35,'axis02_frame':35,'onset_ms':1400,
                                           'relation':'early_onset','evidence_ref':'anchor-35',
                                           'evidence_sha256':proof_sha}],
              'merge_constraints':{'speakers_by_cue':{'1':'host','2':'lecturer'},'protected_ranges_ms':[[1000,1400]]},
              'groups':[{'cue_ids':['1'],'sentence_reviewed':True},{'cue_ids':['2'],'sentence_reviewed':True}]}
        result,_=merge(data,plan)
        self.assertEqual([c.start for c in parse(result).cues],[0,1400])
