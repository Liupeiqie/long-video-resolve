"""Regression tests for the 5-root-cause anchor accuracy overhaul (Waseda Q&A 20-anchor & Toronto lecture patterns)."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import numpy as np

import boundary_adjudicator as ba
from course_plan import sha
from course_workflow import write
import deterministic_compiler as dc
from stage4_visual_coverage import ALLOWED_VISUAL_EVENT_KINDS


class _FakeStream:
    def __init__(self):
        self.mean = 0.0

    def accept_waveform(self, _sr, wav):
        self.mean = float(np.max(np.abs(wav))) if len(wav) else 0.0

    def input_finished(self):
        pass


class _FakeExtractor:
    def __init__(self, _cfg):
        pass

    def create_stream(self):
        return _FakeStream()

    def is_ready(self, _st):
        return True

    def compute(self, st):
        if st.mean < 0.3:
            return np.array([1.0, 0.0, 0.0], dtype=np.float32)
        if st.mean < 0.7:
            return np.array([0.0, 1.0, 0.0], dtype=np.float32)
        return np.array([0.0, 0.0, 1.0], dtype=np.float32)


def _synth_pcm(total: int, fps: float, segments: list[tuple[int, int, float]]) -> tuple[np.ndarray, np.ndarray]:
    sr = 16000
    db = np.full(total, -55.0, dtype=np.float32)
    pcm = np.zeros(int(round(total / fps * sr)), dtype=np.float32)
    for a, b, val in segments:
        db[a:b] = -18.0
        pcm[int(round(a / fps * sr)):int(round(b / fps * sr))] = val
    return db, pcm


class TestAnchorAccuracyOverhaul(unittest.TestCase):
    def test_01_single_lecturer_toronto_pattern_emits_opening_and_retained_laughter(self):
        """Root causes #1 & #2: single-lecturer talk emits opening anchor + >=1.5s retained laughter/applause."""
        fps = 50.0
        total = 2000
        db, pcm = _synth_pcm(total, fps, [
            (100, 900, 0.9),    # opening lecturer speech
            (900, 1050, 0.5),   # 3.0s audience laughter
            (1080, 1900, 0.9),  # lecturer resumes after laughter
        ])
        raw_segments = [
            {'start': 100, 'end': 900, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'opening talk'},
            {'start': 890, 'end': 1050, 'speaker': 'audience', 'language': 'none', 'content_type': 'laughter', 'repeat_interpretation': False, 'summary': 'audience laugh'},
            {'start': 1080, 'end': 1900, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'resumes after laugh'},
        ]
        cues = [
            {'id': '1', 'start': 100, 'end': 905, 'text': '讲了一个笑话'},
            {'id': '2', 'start': 1080, 'end': 1850, 'text': '继续讲法'},
        ]
        with mock.patch('sherpa_onnx.SpeakerEmbeddingExtractor', _FakeExtractor):
            anchors = ba._build_speaker_anchors(
                raw_segments=raw_segments, cut_spans=[], opening_end=50,
                db=db, pcm=pcm, fps=fps, total_frames=total, cues=cues, ctc_tokens=[],
            )
        # 1) Opening lecturer anchor near 100
        # 2) Laughter entry clamped cleanly after cue 1 end (905) -> 905..1050
        # 3) Same-role lecturer resume after >=1.5s laughter -> 1080
        self.assertEqual(len(anchors), 3)
        self.assertEqual((anchors[0]['from_speaker'], anchors[0]['to_speaker'], anchors[0]['source_frame']), ('opening', 'lecturer', 100))
        self.assertEqual((anchors[1]['kind'], anchors[1]['source_frame'], anchors[1]['source_end_frame']), ('no_subtitle_interaction', 905, 1050))
        self.assertEqual((anchors[2]['from_speaker'], anchors[2]['to_speaker'], anchors[2]['source_frame']), ('lecturer', 'lecturer', 1080))

    def test_02_same_speaker_internal_pause_stays_merged_while_cut_splits(self):
        """Root cause #3 + ZZ SS cancelled rule: ordinary internal pause is NOT split, deleted cut IS split."""
        fps = 50.0
        total = 2200
        db, pcm = _synth_pcm(total, fps, [
            (50, 400, 0.9),
            (460, 800, 0.9),    # internal 1.2s pause (same lecturer, no cut/applause) -> MUST merge!
            (1300, 2100, 0.9),  # after deleted cut [800, 1280) -> MUST split and emit resume anchor!
        ])
        raw_segments = [
            {'start': 50, 'end': 400, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'part 1'},
            {'start': 460, 'end': 800, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'part 2 after brief pause'},
            {'start': 800, 'end': 1280, 'speaker': 'interpreter', 'language': 'ja', 'content_type': 'repeat_interpretation', 'repeat_interpretation': True, 'summary': 'interp cut'},
            {'start': 1300, 'end': 2100, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'part 3 after cut'},
        ]
        with mock.patch('sherpa_onnx.SpeakerEmbeddingExtractor', _FakeExtractor):
            anchors = ba._build_speaker_anchors(
                raw_segments=raw_segments, cut_spans=[[800, 1280]], opening_end=0,
                db=db, pcm=pcm, fps=fps, total_frames=total, cues=[], ctc_tokens=[],
            )
        frames = [a['source_frame'] for a in anchors]
        self.assertEqual(len(anchors), 2)
        self.assertEqual(frames[0], 50)
        self.assertEqual(frames[1], 1300)
        self.assertFalse(any(400 <= f <= 500 for f in frames))

    def test_03_throat_clearing_prep_and_ctc_onset_snap_to_formal_answer(self):
        """Root cause #4 (Waseda #17 -252f fix): skip throat-clearing prep and lock 20ms CTC onset."""
        fps = 50.0
        total = 2000
        db, pcm = _synth_pcm(total, fps, [
            (50, 500, 0.5),     # audience question
            (600, 680, 0.9),    # lecturer clears throat (uncaptioned, 5s before formal answer!)
            (900, 1800, 0.9),   # lecturer formal answer starts at 900
        ])
        raw_segments = [
            {'start': 50, 'end': 500, 'speaker': 'audience', 'language': 'ja', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'audience q4'},
            {'start': 580, 'end': 890, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'Lecturer clears throat and prepares to answer'},
            {'start': 890, 'end': 1800, 'speaker': 'lecturer', 'language': 'zh', 'content_type': 'speech', 'repeat_interpretation': False, 'summary': 'Lecturer begins response'},
        ]
        cues = [
            {'id': '1', 'start': 50, 'end': 490, 'text': '观众问题'},
            {'id': '2', 'start': 902, 'end': 1200, 'text': '实际上现在'},
        ]
        ctc_tokens = [{'frame': 904, 'text': '实'}, {'frame': 912, 'text': '际'}]
        with mock.patch('sherpa_onnx.SpeakerEmbeddingExtractor', _FakeExtractor):
            anchors = ba._build_speaker_anchors(
                raw_segments=raw_segments, cut_spans=[], opening_end=0,
                db=db, pcm=pcm, fps=fps, total_frames=total, cues=cues, ctc_tokens=ctc_tokens,
            )
        lec = next(a for a in anchors if a['to_speaker'] == 'lecturer')
        self.assertEqual(lec['method'], 'ctc_rms_onset')
        self.assertLessEqual(abs(lec['source_frame'] - 900), 6)

    def test_04_compile_anchors_filters_polite_weak_gestures_and_emits_nonspeech_regions(self):
        """Root cause #5 + Stage 4 compliance: filter polite gestures, keep real display, emit subtitle-free regions."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            run = root / 'run'
            (run / 'evidence' / 'anchors').mkdir(parents=True)
            (run / 'evidence' / 'perception').mkdir(parents=True)
            course = root / 'course.json'
            write(course, {'project': 'p', 'content': '问答', 'source': {'rate': '50', 'frames': 1000}})
            obs_w0 = run / 'evidence' / 'perception' / 'obs-w00.json'
            write(obs_w0, {'media_files': [], 'result': {'audio_observed': True}})
            sheet = run / 'evidence' / 'anchors' / 'sheet-00.png'
            sheet.write_bytes(b'\x89PNG\r\n\x1a\nfake')
            vis_obs = run / 'evidence' / 'anchors' / 'obs-anchors-visual.json'
            write(vis_obs, {
                'media_files': [{'path': str(sheet), 'sha256': sha(sheet), 'output_frames': [0, 1000]}],
                'result': {
                    'visual_observed': True,
                    'covered_output_ranges': [[0, 1000]],
                    'event_anchors': [
                        {'frame': 200, 'kind': 'specific_gesture', 'name': '举手致意', 'reason': '主讲人微笑举手致意'},
                        {'frame': 300, 'kind': 'specific_gesture', 'name': '双手合十致谢', 'reason': '双手合十致谢'},
                        {'frame': 400, 'kind': 'display', 'name': '展示经典书籍', 'reason': '主讲人高举经书向观众展示'},
                    ],
                },
            })
            write(run / '02.sdk.json', {
                'fingerprint': 'fp-02', 'start': 0, 'end': 1000, 'rate': '50/1',
                'markers': {},
                'tracks': {'subtitle': [{'start': 0, 'end': 500}, {'start': 700, 'end': 950}]},
            })
            write(run / 'edit.json', {
                'deleted': [], 'frames': 1000, 'no_dub_gaps': [],
                'retained': [[0, 1000, 0, 1]], 'confirmed_interpretation_ranges': [],
            })
            write(run / 'scenes.json', {'shots': [{'start': 0, 'end': 1000, 'class': 'lecturer'}]})
            write(run / 'scope.json', {'turns': []})
            write(run / 'evidence' / 'approved-boundaries.json', {
                'speaker_anchors': [
                    {
                        'source_frame': 510, 'source_end_frame': 680, 'est_source_frame': 510,
                        'from_speaker': 'speech', 'to_speaker': 'audience',
                        'kind': 'no_subtitle_interaction', 'name': '原声掌声段',
                        'method': 'stage2_nonspeech_entry', 'needs_agent_refinement': False,
                        'reason': 'Stage 2 retained applause', 'obs_path': str(obs_w0),
                    },
                ],
                'dialogue_transitions': [],
            })

            res = dc.compile_anchors(course, run)
            bundle = json.loads((run / 'reviews' / 'anchors.json').read_text(encoding='utf-8'))
            names = [a['name'] for a in bundle['anchors']]
            self.assertNotIn('举手致意', names)
            self.assertNotIn('双手合十致谢', names)
            self.assertIn('展示经典书籍', names)
            ns = next(a for a in bundle['anchors'] if a['kind'] == 'no_subtitle_interaction')
            self.assertEqual((ns['frame'], ns['duration']), (510, 170))
            self.assertEqual(res['anchors'], 2)


if __name__ == '__main__':
    unittest.main()
