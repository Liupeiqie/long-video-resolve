"""Translation coordination, including a 207-frame edit under two caption tracks."""
import copy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from course_plan import make_edit
from resolve_revision import caption_check, content_check, predicted
from speech_junctions import EXCHANGE
from subtitles import Cue
from test_speech_junctions import scenario, mock_artifact
from test_edit_finish import evidence, write
from course_plan import sha
from interpretation_review import (GAP_EXCEPTIONS, GAP_POLICY, GAP_PURPOSE, caption_gaps, dispositions,
                                   gap_retention, read_residual)


class CoordinationTests(TestCase):
    def setUp(self):
        self.manifest, self.shots, self.plan, _ = scenario('tail')
        before, exchange, _, after = self.plan['turns']
        before['end'] = 236
        exchange.update(start=236, end=443, speaker='multiple', purpose=EXCHANGE,
                        actual_speakers=['lecturer', 'interpreter'], interaction=True, overlap=True)
        after['start'] = 443
        self.plan['turns'] = [before, exchange, after]
        self.plan['speech_junctions'][0].update(delete_range=[236, 443], actual_substantive_end_frame=236)
        self.cues = [Cue('1', 0, 8860, ('上一句',)), Cue('2', 9020, 11000, ('下一句',))]
        self.review = dict(exchange_range=[236, 443], translation_only=True,
                           independent_lecturer_content=False, meaningful_event_lost=False,
                           context_summary='The interpreter checks the preceding term and the lecturer confirms its rendering.')
        def review(bundle, ref, kind):
            data = mock_artifact(bundle, ref, kind)
            return {**data, **self.review} if kind == 'semantic_review' else data
        adapter = patch('speech_junctions.artifact', side_effect=review)
        adapter.start()
        self.addCleanup(adapter.stop)

    def compile(self):
        return make_edit(self.manifest, self.shots, self.plan, self.cues)

    def test_delete_whole_exchange_and_preserve_text(self):
        edit, cues = self.compile()
        self.assertEqual(edit['deleted'], [[236, 443]])
        self.assertEqual([(c.start, c.end, c.lines) for c in cues],
                         [(0, 4720, ('上一句',)), (4880, 6860, ('下一句',))])

    def test_unsubtitled_substantive_correction_or_uncertainty_protected(self):
        self.cues = []
        for field, value in [('independent_lecturer_content', True), ('meaningful_event_lost', True),
                             ('context_summary', ''), ('exchange_range', [240, 443])]:
            with self.subTest(field=field), patch.dict(self.review, {field: value}), self.assertRaises(ValueError):
                self.compile()
        for field in ('protected', 'conflict', 'meaningful'):
            with self.subTest(field=field), patch.dict(self.plan['turns'][1], {field: True}), self.assertRaises(ValueError):
                self.compile()

    def test_entire_caption_requires_resolution(self):
        self.cues = [Cue('1', 5000, 6000, ('保留文字',))]
        with self.assertRaises(ValueError):
            self.compile()

    def test_revision_preflight_handles_both_tracks_and_preserves_offset(self):
        captions = [dict(start=0, end=443, name='上一句', track=1),
                    dict(start=0, end=600, name='Français\n上一句 下一句', track=2),
                    dict(start=451, end=550, name='下一句', track=1)]
        base = dict(start=0, end=1000, timeline_id='base', markers={}, settings={'timelineFrameRate': 50},
                    tracks=dict(video=[], audio=[], subtitle=captions))
        self.plan['deleted_ranges'] = [[236, 443]]
        after = predicted(base, self.plan)
        with patch('resolve_revision.evidence_ref', return_value=True):
            content_check(base, after, self.plan, self.plan['deleted_ranges'])
        caption_check(base, after, self.plan, self.plan['deleted_ranges'])
        self.assertEqual([(c['start'], c['end'], c['track']) for c in after['tracks']['subtitle']],
                         [(0, 236, 1), (0, 393, 2), (244, 343, 1)])


class SubtitleGapTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest, self.shots, old, _ = scenario('tail')
        before, gap, _, after = copy.deepcopy(old['turns'])
        before['end'] = 300
        gap.update(start=300, end=600, speaker='other', actual_speakers=['other'],
                   purpose=GAP_PURPOSE, gap_review_ref='gap', meaningful=False)
        self.bundle = {**old, 'baseline_fingerprint':'synthetic', 'turns':[before,gap,after]}
        self.cues = [Cue('1',0,6000,('上句',)), Cue('2',12000,20000,('下句',))]
        for ref, kind in (('audio','raw_audio_analysis'), ('picture','continuous_picture_review'),
                          ('semantic','semantic_review')):
            evidence(self.bundle,self.root,ref,kind,dict(confirmed=True,evidence_ref='offline-fixture',
                reviewed_range=[290,610],repeat_interpretation=False))
        self.proof = dict(confirmed=True, evidence_ref='offline-fixture', decision='delete',
            source_frames=[300,600],reviewed_range=[290,610],subtitle_audio_matched=True,
            boundaries_verified=True,method='joint_machine_review',audio_ref='audio',
            picture_ref='picture',semantic_ref='semantic',exception_checks=dict.fromkeys(GAP_EXCEPTIONS,False))
        self.set_proof()
        gap['evidence'] = dict(audio='audio',picture='picture',semantic='semantic')
        self.index = dict(policy='residual-interpretation-v1',gap_policy=GAP_POLICY,course_sha256='fixture',
            source_index_sha256='source-index',timeline_id='02',candidate_fingerprint='current',deleted=[[0,100]],
            subtitle_gaps=[[200,500]],reused=[],candidates=[
                {'id':'02:300:600','source_frames':[300,600],'timeline_frames':[200,500],'reasons':['subtitle_gap']}])
        self.bundle['findings'] = [{'id':'02:300:600','parts':[dict(source_frames=[300,600],
            outcome='gap_cleanup',reason='已核清所有保留例外',audio_ref='audio',gap_review_ref='gap')]}]

    def set_proof(self):
        evidence(self.bundle,self.root,'gap','subtitle_gap_review',self.proof)

    def test_compile_gap_delete_without_identifying_interpreter_and_preserve_text(self):
        edit, captions = make_edit(self.manifest,self.shots,self.bundle,self.cues)
        self.assertEqual(edit['deleted'],[[300,600]])
        self.assertEqual(edit['frames'],700)
        self.assertEqual([c.lines for c in captions],[c.lines for c in self.cues])
        base = dict(start=0,end=1000,tracks={'video':[],'subtitle':[
            dict(start=0,end=300,name='上句',track=1),dict(start=600,end=1000,name='下句',track=1)]},
            settings={'timelineFrameRate':'50'})
        with patch('resolve_revision.evidence_ref',return_value=True):
            content_check(base,base,self.bundle,edit['deleted'])

    def test_incomplete_exception_check_or_caption_overlap_cannot_delete(self):
        for field in GAP_EXCEPTIONS:
            with self.subTest(field=field):
                self.proof['exception_checks'][field] = True
                self.set_proof()
                with self.assertRaisesRegex(ValueError,'保留例外'):
                    make_edit(self.manifest,self.shots,self.bundle,self.cues)
                self.proof['exception_checks'][field] = False
        self.set_proof()
        with self.assertRaisesRegex(ValueError,'侵入字幕'):
            make_edit(self.manifest,self.shots,self.bundle,[Cue('1',0,7000,('上句',)),self.cues[1]])

    def test_blanket_keep_or_review_requires_specific_gap_evidence(self):
        index = {'subtitle_gaps':[[300,600]]}
        self.bundle['turns'][1].update(action='keep')
        with self.assertRaises(ValueError):
            gap_retention(index,self.bundle)
        self.bundle['turns'][1].update(action='review')
        with self.assertRaises(ValueError):
            gap_retention(index,self.bundle)
        self.proof.update(decision='review',conflict='字头或互动声在此接头重叠',
                          missing_evidence='当前接头的连续原声',next_action='核对原帧 290–610 的原音和口型')
        self.set_proof()
        self.assertEqual(gap_retention(index,self.bundle)['retained'][0]['decision'],'review')

    def test_retained_gap_requires_actual_event_and_local_evidence(self):
        self.bundle['turns'][1].update(action='keep',purpose='interaction',gap_exception_ref='gap')
        self.proof.update(decision='keep',exception_type='interaction',retained_content='观众独立提问和堪布回应')
        self.set_proof()
        audit = gap_retention({'subtitle_gaps':[[300,600]]},self.bundle)
        self.assertEqual(audit['retained'][0]['source_frames'],[300,600])
        self.proof['retained_content']=''
        self.set_proof()
        with self.assertRaisesRegex(ValueError,'实际内容'):
            gap_retention({'subtitle_gaps':[[300,600]]},self.bundle)

    def test_residual_clears_gap_instead_of_requiring_speaker_identity(self):
        result = dispositions(self.index,self.bundle,residual=True)
        self.assertEqual(result[0]['outcome'],'gap_cleanup')
        index_path = write(self.root/'index.json',self.index)
        self.bundle.update(index_sha256=sha(index_path),candidate_fingerprint='current')
        report = read_residual(index_path,write(self.root/'review.json',self.bundle),
                               {'fingerprint':'synthetic'})
        self.assertEqual(report['gap_cleanup'][0]['timeline_frames'],[200,500])
        self.assertEqual(report['gap_retained'],[])

    def test_residual_silence_cannot_be_retained_without_exception(self):
        self.bundle['findings'][0]['parts'][0]['outcome']='no_speech'
        self.proof['decision']='keep'
        self.set_proof()
        evidence(self.bundle,self.root,'audio','raw_audio_analysis',
                 dict(confirmed=True,evidence_ref='fixture',reviewed_range=[290,610],audible_speech=False))
        with self.assertRaises(ValueError):
            dispositions(self.index,self.bundle,residual=True)
        self.bundle['findings'][0]['parts'][0]['gap_exception_ref']='gap'
        self.proof.update(exception_type='meaningful_visual',retained_content='无发声的颁奖动作和递交证书')
        self.set_proof()
        self.assertEqual(dispositions(self.index,self.bundle,residual=True)[0]['gap_exception_type'],'meaningful_visual')

    def test_caption_gaps_cover_unvoiced_opening_closing_and_middle(self):
        self.assertEqual(caption_gaps([(100,200),(250,300)],350), [[0,100],[200,250],[300,350]])
