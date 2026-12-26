#!/usr/bin/env python3
"""Regression tests for Track 1: course-only opening dark-fade pre-detection (T01..T03)."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import boundary_adjudicator as ba
from course_plan import verified_source_fade
import deterministic_compiler as dc
import editorial_qc as eqc


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _luma_ramp(start_f: int, end_f: int, threshold_f: int) -> list[dict]:
    """Generate a smooth linear fade ramp crossing luma 12.0 at exact frame `threshold_f`."""
    rows = []
    for f in range(start_f, end_f + 1):
        # 12.50 at threshold_f, ~11.80 at threshold_f - 1, ~0.0 at 358
        if f < threshold_f:
            luma = max(0.0, round(12.0 - 0.72 * (threshold_f - f), 2))
        else:
            luma = round(min(50.3, 12.5 + 0.75 * (f - threshold_f)), 2)
        rows.append({'frame': f, 'mean_luma': luma})
    return rows


class CourseOpeningBlackFadePredetectTests(unittest.TestCase):
    def _build_ctx(
        self,
        td: str,
        *,
        course: dict | None,
        fps: Fraction = Fraction(60000, 1001),
        total_frames: int = 5000,
        last_pkg: int = 357,
        first_ret: int = 358,
        first_req_aud: int = 372,
        fade_start: int = 358,
        bright_f: int = 424,
        source_fade_observed: bool = True,
        cues: list[dict] | None = None,
        db: np.ndarray | None = None,
        ctc_tokens: list[dict] | None = None,
        luma_samples: list[dict] | None = None,
    ):
        run_dir = Path(td) / 'rough-cut'
        perc_dir = run_dir / 'evidence' / 'perception'
        media_dir = perc_dir / 'media'
        media_dir.mkdir(parents=True, exist_ok=True)
        wav_p = media_dir / 'intro_0_646.wav'
        png_p = media_dir / 'intro_0_646.png'
        wav_p.write_bytes(b'RIFFdemo')
        png_p.write_bytes(b'\x89PNGdemo')
        wav_sha = _sha_bytes(wav_p.read_bytes())
        png_sha = _sha_bytes(png_p.read_bytes())

        obs_intro = {
            'task_id': 'intro',
            'schema_version': '2.1',
            'media_files': [
                {'path': str(wav_p), 'sha256': wav_sha},
                {'path': str(png_p), 'sha256': png_sha},
            ],
            'result': {
                'audio_observed': True,
                'packaging_observed': True,
                'last_packaging_frame': last_pkg,
                'first_retained_frame': first_ret,
                'first_required_audio_frame': first_req_aud,
                'host_or_gift_in_intro': False,
                'frame_accurate_observed': True,
                'retained_opening_role': 'lecturer',
                'source_fade_observed': source_fade_observed,
                'fade_start_frame': fade_start if source_fade_observed else None,
                'first_stable_bright_frame': bright_f if source_fade_observed else None,
                'stable_picture_verified': source_fade_observed,
                'summary': 'Title card fanfare ends; dark fade-in begins at 358.',
                'picture_summary': 'Dark fade-in 358..424.',
            },
        }
        (perc_dir / 'obs-intro.json').write_text(json.dumps(obs_intro, ensure_ascii=False), encoding='utf-8')
        fade_cands = [{'fade_start_frame': fade_start, 'suggested_bright_frame': bright_f, 'luma_samples': luma_samples or []}]
        return SimpleNamespace(
            course_path=Path(td) / 'course.json',
            run_dir=run_dir,
            perc_dir=perc_dir,
            course=course,
            sdk={'fingerprint': 'fp-l5'},
            plan={
                'intro_task': {
                    'source_frames': [0, 646],
                    'wav_path': str(wav_p),
                    'wav_sha256': wav_sha,
                    'strip_path': str(png_p),
                    'strip_sha256': png_sha,
                    'fade_candidates': fade_cands,
                },
                'packaging_tasks': [],
            },
            shots=[],
            shot_cuts=[],
            cues=cues if cues is not None else [{'id': '1', 'start': 406, 'end': 674, 'text': '今天继续讲'}],
            fps=fps,
            total_frames=total_frames,
            pcm=np.zeros(1600, dtype=np.float32),
            rms=np.full(total_frames, 0.002, dtype=np.float32),
            db=db if db is not None else np.full(total_frames, -50.0, dtype=np.float32),
            valleys=[],
            ctc_tokens=ctc_tokens if ctc_tokens is not None else [{'frame': 390, 'text': '哈', 'margin': 0.69}],
            voice_matches=[],
        )

    def test_t01_lesson5_repro_course_trims_silent_dark_tail_and_passes_qc(self):
        with TemporaryDirectory() as td:
            db = np.full(5000, -50.0, dtype=np.float32)
            db[382:384] = -30.0
            db[395:435] = -26.5
            ramp = _luma_ramp(358, 434, threshold_f=378)

            # Verify _detect_fade_candidates records first_non_dark_frame=378 and contiguous dark-ramp lumas
            course_p = Path(td) / 'course.json'
            course_p.write_text('{}', encoding='utf-8')
            run_dir = Path(td) / 'rough-cut'
            run_dir.mkdir(parents=True, exist_ok=True)
            with patch.object(ba, '_scan_luma_range', return_value=ramp):
                cands = ba._detect_fade_candidates(
                    {'source': {'rate': '60000/1001', 'frames': 5000, 'path': str(Path(td) / 'missing.mp4')}},
                    run_dir,
                    shots=[{'start': 0, 'end': 618, 'class': 'other'}],
                    first_cue_start=406,
                )
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]['first_non_dark_frame'], 378)
            cand_frames = {r['frame'] for r in cands[0]['luma_samples']}
            for f in range(358, 381):
                self.assertIn(f, cand_frames)

            ctx = self._build_ctx(
                td,
                course={'video_category': 'course', 'video_subprofile': 'course.standard'},
                db=db,
                luma_samples=cands[0]['luma_samples'],
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 378)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [358, 378])
            self.assertEqual(fade_cut['clipped_audio_frames'], 0)
            self.assertFalse(fade_cut['crosses_first_required_audio'])
            self.assertEqual(fade_cut['first_required_audio_frame'], 378)
            self.assertEqual(fade_cut['raw_first_required_audio_frame'], 372)
            self.assertTrue(fade_cut['silent_dark_tail_trimmed'])
            self.assertEqual(fade_cut['verified_dark_exit_frame'], 378)
            self.assertLessEqual(fade_cut['max_trimmed_audio_db'], -49.0)
            self.assertFalse(fade_cut.get('opening_dark_speech_overlap', False))

            # Compiler + verified_source_fade pass cleanly
            (ctx.run_dir / 'scenes.json').write_text('{}', encoding='utf-8')
            pdir = ctx.run_dir / 'proofs'
            reg = {}
            proof = dc._make_proofer(pdir, reg, 'fp-l5')
            cctx = SimpleNamespace(
                approved={'cuts': [fade_cut]}, run_dir=ctx.run_dir,
                scenes=[], cues=[], ver_bind={'baseline_fingerprint': 'fp-l5'},
            )
            turns, _ = dc._compile_cut_turns(cctx, proof, [], None)
            self.assertTrue(verified_source_fade(turns[0], {'evidence_files': reg, 'baseline_fingerprint': 'fp-l5'}))

            # Editorial QC passes when cut at 378 and fails opening_black_fade_leak when cut at 372
            fake_vid = Path(td) / 'v.mp4'
            fake_vid.write_bytes(b'video')
            ramp_map = {r['frame']: r['mean_luma'] for r in ramp}

            def _mock_decode(vp, ed, lo, hi, fps):
                out = np.zeros((hi - lo, 72, 128), dtype=np.float32)
                for idx in range(hi - lo):
                    src_f = eqc._output_to_source(ed, lo + idx)
                    out[idx, :, :] = ramp_map.get(src_f, 50.0)
                return out

            with patch.object(eqc, '_decode_output_gray_range', side_effect=_mock_decode):
                qc_good = eqc.analyze_editorial_qc(
                    edit={'frames': 4622, 'rate': '60000/1001', 'deleted': [[0, 378]], 'retained': [[378, 5000, 0, 1]], 'joins': []},
                    snap={'settings': {'timelineFrameRate': '60000/1001'}, 'tracks': {'subtitle': [
                        {'start': 406 - 378, 'end': 674 - 378, 'name': '今天继续讲'},
                        {'start': 4500, 'end': 4622, 'name': '结束'},
                    ]}},
                    video_path=fake_vid, fps=float(Fraction(60000, 1001)), pixel_check=True,
                )
                self.assertTrue(qc_good['p0_pass'], qc_good['p0_defects'])

                qc_bad = eqc.analyze_editorial_qc(
                    edit={'frames': 4628, 'rate': '60000/1001', 'deleted': [[0, 372]], 'retained': [[372, 5000, 0, 1]], 'joins': []},
                    snap={'settings': {'timelineFrameRate': '60000/1001'}, 'tracks': {'subtitle': [
                        {'start': 406 - 372, 'end': 674 - 372, 'name': '今天继续讲'},
                        {'start': 4500, 'end': 4628, 'name': '结束'},
                    ]}},
                    video_path=fake_vid, fps=float(Fraction(60000, 1001)), pixel_check=True,
                )
                self.assertFalse(qc_bad['p0_pass'])
                self.assertEqual([d['code'] for d in qc_bad['p0_defects']], ['opening_black_fade_leak'])

    def test_t02_speech_active_during_dark_fade_never_clips_and_supports_safe_partial_trim(self):
        # 2a. Voiced speech right at 372..377 -> blocks advance, sets opening_dark_speech_overlap=True
        with TemporaryDirectory() as td:
            db = np.full(5000, -50.0, dtype=np.float32)
            db[372:400] = -24.0
            ctx = self._build_ctx(
                td,
                course={'video_category': 'course'},
                db=db,
                ctc_tokens=[{'frame': 374, 'text': '啊', 'margin': 2.0}],
                luma_samples=_luma_ramp(358, 430, threshold_f=378),
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 372)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [358, 372])
            self.assertEqual(fade_cut['clipped_audio_frames'], 0)
            self.assertTrue(fade_cut['opening_dark_speech_overlap'])
            self.assertFalse(fade_cut.get('silent_dark_tail_trimmed', False))

        # 2b. Partial trim when prefix [372, 374) is silent and remaining dark [374, 378) = 4f < min_black_n (5f @ 50fps)
        with TemporaryDirectory() as td:
            db = np.full(5000, -50.0, dtype=np.float32)
            db[374:410] = -24.0
            ctx = self._build_ctx(
                td,
                course={'video_category': 'course'},
                fps=Fraction(50),
                db=db,
                ctc_tokens=[{'frame': 376, 'text': '今', 'margin': 2.0}],
                luma_samples=_luma_ramp(358, 430, threshold_f=378),
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 374)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [358, 374])
            self.assertEqual(fade_cut['clipped_audio_frames'], 0)
            self.assertTrue(fade_cut['silent_dark_tail_trimmed'])
            self.assertTrue(fade_cut['partial_silent_dark_trim'])
            self.assertFalse(fade_cut.get('opening_dark_speech_overlap', False))

        # 2c. Partial trim refused when remaining dark [374, 382) = 8f >= min_black_n (5f @ 50fps)
        with TemporaryDirectory() as td:
            db = np.full(5000, -50.0, dtype=np.float32)
            db[374:410] = -24.0
            ctx = self._build_ctx(
                td,
                course={'video_category': 'course'},
                fps=Fraction(50),
                db=db,
                ctc_tokens=[],
                luma_samples=_luma_ramp(358, 430, threshold_f=382),
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 372)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [358, 372])
            self.assertEqual(fade_cut['clipped_audio_frames'], 0)
            self.assertTrue(fade_cut['opening_dark_speech_overlap'])

    def test_t03_isolation_subtitle_clamp_subthreshold_fa_eq_fb_and_no_fade(self):
        ramp_378 = _luma_ramp(358, 430, threshold_f=378)

        # 3a. Non-course isolation: speech, qa, and None MUST NOT advance fb=372
        for cat_course in ({'video_category': 'speech'}, {'video_category': 'qa'}, None):
            with self.subTest(course=cat_course), TemporaryDirectory() as td:
                ctx = self._build_ctx(td, course=cat_course, luma_samples=ramp_378)
                res = ba._phase2_adjudicate_packaging(ctx)
                self.assertEqual(res['opening_end'], 372)
                fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
                self.assertEqual(fade_cut['source_frames'], [358, 372])
                self.assertFalse(fade_cut.get('silent_dark_tail_trimmed', False))

        # 3b. Subtitle boundary clamp: first_cue=376 < first_non_dark=378 -> clamp strictly <= 376
        with TemporaryDirectory() as td:
            ctx = self._build_ctx(
                td,
                course={'video_category': 'course'},
                first_req_aud=370,
                cues=[{'id': '1', 'start': 376, 'end': 500, 'text': '开场'}],
                luma_samples=ramp_378,
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 376)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [358, 376])
            self.assertFalse(fade_cut['crosses_first_subtitle'])

        # 3c. Sub-threshold dark run: only 3 dark frames (375..377 < min_black_n=6 @ 59.94fps) -> no shift
        with TemporaryDirectory() as td:
            ctx = self._build_ctx(
                td,
                course={'video_category': 'course'},
                first_req_aud=375,
                luma_samples=ramp_378,
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 375)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [358, 375])
            self.assertFalse(fade_cut.get('silent_dark_tail_trimmed', False))

        # 3d. fa == fb: first_required_audio_frame == fade_start_frame (358) in silent dark fade -> emits [358, 378)
        with TemporaryDirectory() as td:
            ctx = self._build_ctx(
                td,
                course={'video_category': 'course'},
                first_req_aud=358,
                luma_samples=ramp_378,
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 378)
            fade_cut = next(c for c in res['opening_cuts'] if c['id'] == 'opening-source-fade')
            self.assertEqual(fade_cut['source_frames'], [358, 378])
            self.assertTrue(fade_cut['silent_dark_tail_trimmed'])

        # 3e. source_fade_observed=False -> no synthetic source_fade cut and no shift
        with TemporaryDirectory() as td:
            ctx = self._build_ctx(
                td,
                course={'video_category': 'course'},
                first_req_aud=372,
                source_fade_observed=False,
                luma_samples=ramp_378,
            )
            res = ba._phase2_adjudicate_packaging(ctx)
            self.assertEqual(res['opening_end'], 358)
            self.assertEqual([c['id'] for c in res['opening_cuts']], ['opening-packaged-intro'])


if __name__ == '__main__':
    unittest.main()
