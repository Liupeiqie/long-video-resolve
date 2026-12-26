# coding: utf-8
"""Synthetic source truth and mocked review interface, never real listening claims."""
import copy
import unittest
from unittest.mock import patch
from course_plan import make_edit
from subtitles import Cue
from speech_junctions import POLICY, TAIL, check


def scenario(name):
    def turn(a,b,who,purpose,action='keep',**extra):
        return dict(start=a,end=b,speaker=who,actual_speakers=[who],purpose=purpose,action=action,
            reason='synthetic-source-truth',picture_subjects=['lecturer'],voice_tracks=[who],lip_sync_subjects=['Off-screen'],
            role_confirmed=True,overlap=False,conflict=False,protected=False,interaction=False,
            evidence=dict.fromkeys(('subtitle','audio','role_match','picture','repeats','semantic'),'mock-review'),
            interpreter_cue_ids=[],**extra)
    if name=='pause':
        turns=[turn(0,150,'lecturer','speech'),turn(150,200,'none','intra_sentence_pause'),
               turn(200,350,'lecturer','speech'),turn(350,600,'interpreter','repeat_interpretation','delete'),
               turn(600,1000,'lecturer','speech')];start=350
    elif name=='tail':
        turns=[turn(0,350,'lecturer','speech'),turn(350,400,'lecturer',TAIL,'delete',
                meaningful=False,substantive_lecture_complete=True,tail_event='filler',actual_transcript='嗯'),
               turn(400,600,'interpreter','repeat_interpretation','delete'),turn(600,1000,'lecturer','speech')];start=350
    elif name=='response':
        turns=[turn(0,350,'lecturer','speech'),turn(350,400,'lecturer','response',meaningful=True),
               turn(400,600,'interpreter','repeat_interpretation','delete'),turn(600,1000,'lecturer','speech')];start=400
        turns[1].update(interaction=True,protected=True)
    else:raise ValueError(name)
    decision={'speech_boundary_policy':POLICY,'turns':turns,'speech_junctions':[{
        'delete_range':[start,600],'actual_substantive_end_frame':start,
        'alignment_ref':'mock-alignment','listening_ref':'mock-audition','role_match_ref':'mock-role',
        'picture_ref':'mock-picture','semantic_ref':'mock-semantics'}]}
    cues=[Cue('1',0,4000,('测试原文甲',)),Cue('2',4000,6000,('测试原文乙',)),Cue('3',12000,18000,('测试原文丙',))]
    return {'source':{'frames':1000,'rate':'50'}},[{'start':0,'end':1000,'class':'lecturer'}],decision,cues


def mock_artifact(bundle,ref,kind):
    # Mocked review adapter: this is NOT an acquired human listening log.
    start=bundle['speech_junctions'][0]['actual_substantive_end_frame']
    return {'subtitle_audio_matched':True,'evidence_ref':'synthetic-mock-only','method':'human_listening',
            'reviewer':'offline-mock','observed_at':'mock','boundary_certain':True,
            'last_word_and_release_preserved':True,'actual_substantive_end_frame':start,
            'reviewed_range':[0,1000],'tail_nonsemantic_confirmed':True,'confirmed':True}


class JunctionTests(unittest.TestCase):
    def test_continuous_subtitle_pause_survives_compilation(self):
        m,s,d,c=scenario('pause')
        with patch('speech_junctions.artifact',side_effect=mock_artifact):edit,caps=make_edit(m,s,d,c)
        self.assertEqual(edit['deleted'],[[350,600]]);self.assertTrue(any(a<=150 and 200<=b for a,b,_,_ in edit['retained']))
        self.assertEqual([x.lines for x in caps],[x.lines for x in c])
    def test_nonsemantic_tail_joins_interpretation_no_fragment(self):
        m,s,d,c=scenario('tail')
        with patch('speech_junctions.artifact',side_effect=mock_artifact):edit,_=make_edit(m,s,d,c)
        self.assertEqual(edit['deleted'],[[350,600]]);self.assertEqual(edit['frames'],750)
        self.assertFalse(any(a<400 and 350<b for a,b,_,_ in edit['retained']))
    def test_unsubtitled_meaningful_short_response_survives(self):
        m,s,d,c=scenario('response')
        with patch('speech_junctions.artifact',side_effect=mock_artifact):edit,_=make_edit(m,s,d,c)
        self.assertEqual(edit['deleted'],[[400,600]]);self.assertTrue(any(a<=350 and 400<=b for a,b,_,_ in edit['retained']))
        self.assertEqual(edit['frames'],800)
    def test_gap_without_real_audio_review_cannot_authorize_deletion(self):
        m,s,d,c=scenario('tail')
        with self.assertRaisesRegex(ValueError,'evidence_missing'):make_edit(m,s,d,c)
    def test_pause_cannot_be_deleted_even_if_listed_in_plan(self):
        _,_,d,_=scenario('pause')
        with self.assertRaisesRegex(ValueError,'pause_must_be_retained'):check([(0,200),(200,300)],d['turns'],[[150,200]],d)
    def test_tail_without_following_deletable_interpretation_rejected(self):
        _,_,d,_=scenario('tail')
        with self.assertRaisesRegex(ValueError,'requires_following'):check([],d['turns'],[[350,400]],d)
    def test_subtitle_end_is_not_the_audio_cut_start(self):
        m,s,d,c=scenario('tail');d['speech_junctions'][0]['actual_substantive_end_frame']=300
        with patch('speech_junctions.artifact',side_effect=mock_artifact),self.assertRaisesRegex(ValueError,'actual_substantive_audio_end'):make_edit(m,s,d,c)
    def test_tail_caption_overlap_rejected(self):
        _,_,d,_=scenario('tail')
        with patch('speech_junctions.artifact',side_effect=mock_artifact),self.assertRaisesRegex(ValueError,'tail_not_proven'):
            check([(350,400)],d['turns'],[[350,600]],d)
    def test_short_real_response_cannot_be_deleted_by_no_subtitle_rule(self):
        _,_,d,_=scenario('response')
        with self.assertRaisesRegex(ValueError,'short_response_must_be_retained'):check([],d['turns'],[[350,600]],d)
    def test_uncertain_boundary_and_truncated_release_are_rejected(self):
        m,s,d,c=scenario('tail')
        for field in ('boundary_certain','last_word_and_release_preserved'):
            def evidence(*a):x=mock_artifact(*a);x[field]=False;return x
            with self.subTest(field=field),patch('speech_junctions.artifact',side_effect=evidence),self.assertRaisesRegex(ValueError,'actual_listening'):
                make_edit(m,s,d,c)
    def test_overlap_and_conflict_are_rejected(self):
        for field in ('overlap','conflict'):
            m,s,d,c=scenario('tail');d['turns'][2][field]=True
            with self.subTest(field=field),patch('speech_junctions.artifact',side_effect=mock_artifact),self.assertRaises(ValueError):make_edit(m,s,d,c)
    def test_uncertain_review_ranges_are_kept_not_automatically_cut(self):
        m,s,d,c=scenario('tail')
        for t in d['turns'][1:3]:t['action']='review';t['conflict']=True
        edit,_=make_edit(m,s,d,c)
        self.assertEqual(edit['deleted'],[]);self.assertEqual(edit['pending'],[[350,400],[400,600]])
        self.assertEqual(edit['frames'],1000)
    def test_long_or_meaningful_tail_is_not_a_one_or_two_character_exception(self):
        m,s,d,c=scenario('tail');d['turns'][1].update(tail_event='nonsemantic_words',actual_transcript='不能删的真话')
        with patch('speech_junctions.artifact',side_effect=mock_artifact),self.assertRaisesRegex(ValueError,'tail_words_need_review'):make_edit(m,s,d,c)

    def test_asr_is_not_listening(self):
        m,s,d,c=scenario('tail')
        def evidence(*a):x=mock_artifact(*a);x['method']='asr';return x
        with patch('speech_junctions.artifact',side_effect=evidence),self.assertRaisesRegex(ValueError,'actual_listening'):make_edit(m,s,d,c)


if __name__=='__main__':unittest.main()
