#!/usr/bin/env python3
"""Local CPU acoustic & speaker-embedding engine for long-video-headless (zero external repo deps).

Produces frame-exact local acoustic evidence directly from the course's own media:
  1. 16kHz mono float32 PCM (`evidence/acoustics/source-mix.npy`) + per-video-frame RMS/dBFS (`source-frame-rms.npy`)
  2. Silence valleys (`evidence/acoustics/silence-valleys.json`, exact frame intervals <= -40 dBFS)
  3. 20ms-resolution Omni CTC phonetic boundary tokens (`evidence/acoustics/boundary-ctc.json`) via
     EmreAkgul/omniASR-CTC-300M-v2-ONNX (onnxruntime CPU, zero sentencepiece dependency)
  4. High-separation same-course speaker embeddings (`evidence/decisions/same-course-voice-scores.json`) via
     sherpa-onnx + 3dspeaker CAM++ zh-en advanced ONNX (strictly non-self-referential)
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import wave
import numpy as np

from ffmpeg_env import (
    atomic_temp_path,
    atomic_write_json,
    record_hw_fallback,
    run_ffmpeg,
)
from setup_env import locate_campplus, locate_omni, models_root


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _parse_fps(rate) -> float:
    if isinstance(rate, (int, float)):
        return float(rate)
    if isinstance(rate, dict) and 'num' in rate and 'den' in rate:
        return float(rate['num']) / float(rate['den'])
    return float(Fraction(str(rate)))


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def _atomic_json(path: Path, data) -> None:
    atomic_write_json(path, data)


def _wav_is_complete_16k(wav_p: Path, expected_samples: int | None = None) -> bool:
    """Validate WAV header, sample rate, bit depth, and frame count to prevent truncated-cache poisoning."""
    if not wav_p.is_file():
        return False
    try:
        st_size = wav_p.stat().st_size
        if st_size < 44:
            return False
        with wave.open(str(wav_p), 'rb') as wf:
            sr = wf.getframerate()
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            nframes = wf.getnframes()
        if sr != 16000 or sw != 2 or ch < 1 or nframes <= 0:
            return False
        if st_size < 44 + nframes * ch * sw:
            return False
        if expected_samples is not None and expected_samples > 0:
            # Allow modest container audio/video length slack (up to 10% or 1s), reject truncated partials.
            min_ok = max(1, min(expected_samples - 16000, int(expected_samples * 0.90)))
            if expected_samples >= 32000 and nframes < min_ok:
                return False
            if expected_samples < 32000 and nframes < max(1, int(expected_samples * 0.50)):
                return False
        return True
    except (wave.Error, EOFError, OSError):
        return False


def ensure_16k_wav(course: dict, run_dir: Path) -> Path:
    wav_p = run_dir / 'evidence-audio' / 'source-original.wav'
    expected_samples = None
    src_meta = course.get('source') or {}
    if src_meta.get('frames') and src_meta.get('rate'):
        try:
            expected_samples = int(round(int(src_meta['frames']) * 16000.0 / _parse_fps(src_meta['rate'])))
        except (ValueError, ZeroDivisionError, TypeError):
            expected_samples = None
    if _wav_is_complete_16k(wav_p, expected_samples=expected_samples):
        return wav_p
    wav_p.parent.mkdir(parents=True, exist_ok=True)
    src = course['source']['path']
    with atomic_temp_path(wav_p, suffix='.wav') as tmp_wav:
        run_ffmpeg(
            ['-i', str(src), '-map', '0:a:0', '-ac', '1', '-ar', '16000', '-y', str(tmp_wav)],
            timeout=300,
        )
        if not _wav_is_complete_16k(tmp_wav, expected_samples=None):
            raise ValueError(f'Decoded 16kHz WAV is empty or invalid: {tmp_wav}')
        os.replace(tmp_wav, wav_p)
    return wav_p


def extract_pcm_and_rms(course: dict, run_dir: Path) -> tuple[np.ndarray, np.ndarray, float, int]:
    """Decode 16kHz mono float32 PCM and exact per-video-frame RMS array."""
    ac_dir = run_dir / 'evidence' / 'acoustics'
    ac_dir.mkdir(parents=True, exist_ok=True)
    fps = _parse_fps(course['source']['rate'])
    total_frames = int(course['source']['frames'])
    wav_p = ensure_16k_wav(course, run_dir)

    pcm_p = ac_dir / 'source-mix.npy'
    rms_p = ac_dir / 'source-frame-rms.npy'
    meta_p = ac_dir / 'pcm-meta.json'
    wav_sha = _sha256(wav_p)
    if pcm_p.is_file() and rms_p.is_file() and meta_p.is_file():
        meta = _load_json(meta_p)
        if meta.get('wav_sha256') == wav_sha and meta.get('total_frames') == total_frames:
            return np.load(pcm_p), np.load(rms_p), fps, total_frames

    with wave.open(str(wav_p), 'rb') as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2 or sr != 16000:
        raise ValueError(f'Expected 16kHz 16-bit PCM WAV at {wav_p}, got sr={sr}, sw={sw}')
    pcm = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)

    spf = sr / fps
    rms = np.zeros(total_frames, dtype=np.float32)
    n_pcm = len(pcm)
    if abs(spf - round(spf)) < 1e-6:
        ispf = int(round(spf))
        usable = min(total_frames, n_pcm // ispf)
        if usable > 0:
            rms[:usable] = np.sqrt(np.mean(pcm[:usable * ispf].reshape(usable, ispf) ** 2, axis=1))
    elif total_frames > 0 and n_pcm > 0:
        # Vectorized O(N) prefix-sum RMS for rational/non-integer frame rates (e.g. 29.97/59.94fps)
        idx = np.arange(total_frames, dtype=np.int64)
        s0 = np.rint(idx * spf).astype(np.int64)
        s1 = np.minimum(n_pcm, np.maximum(s0 + 1, np.rint((idx + 1) * spf).astype(np.int64)))
        valid = s0 < n_pcm
        if np.any(valid):
            v0 = s0[valid]
            v1 = s1[valid]
            csum = np.empty(n_pcm + 1, dtype=np.float64)
            csum[0] = 0.0
            np.cumsum(pcm.astype(np.float64) ** 2, out=csum[1:])
            rms[valid] = np.sqrt((csum[v1] - csum[v0]) / (v1 - v0).astype(np.float64)).astype(np.float32)

    with atomic_temp_path(pcm_p, suffix='.npy') as tmp_pcm:
        with tmp_pcm.open('wb') as fh:
            np.save(fh, pcm)
        os.replace(tmp_pcm, pcm_p)
    with atomic_temp_path(rms_p, suffix='.npy') as tmp_rms:
        with tmp_rms.open('wb') as fh:
            np.save(fh, rms)
        os.replace(tmp_rms, rms_p)
    _atomic_json(meta_p, {
        'wav_path': str(wav_p.resolve()),
        'wav_sha256': wav_sha,
        'sample_rate': sr,
        'fps': fps,
        'total_frames': total_frames,
        'pcm_samples': int(len(pcm)),
    })
    return pcm, rms, fps, total_frames


def compute_silence_valleys(rms: np.ndarray, fps: float, *, threshold_db: float = -40.0, min_ms: float = 100.0) -> list[list[int]]:
    """Return all contiguous silence valleys [start_frame, end_frame) with dBFS <= threshold_db."""
    if len(rms) == 0:
        return []
    db = 20.0 * np.log10(np.maximum(rms.astype(np.float64), 1e-7))
    quiet = db <= threshold_db
    min_frames = max(2, int(round((min_ms / 1000.0) * fps)))
    padded = np.empty(quiet.size + 2, dtype=np.int8)
    padded[0] = 0
    padded[-1] = 0
    padded[1:-1] = quiet
    diff = np.diff(padded)
    starts = np.flatnonzero(diff == 1)
    ends = np.flatnonzero(diff == -1)
    keep = (ends - starts) >= min_frames
    return [[int(s), int(e)] for s, e in zip(starts[keep], ends[keep])]


def _parse_sentencepiece_pieces(tokenizer_path: Path) -> list[str]:
    """Pure-Python SentencePiece protobuf parser (extracts vocabulary strings without sentencepiece C++ dep)."""
    blob = tokenizer_path.read_bytes()

    def _varint(b, i):
        v = 0
        s = 0
        while True:
            x = b[i]
            i += 1
            v |= (x & 127) << s
            if x < 128:
                return v, i
            s += 7

    def _fields(b):
        i = 0
        n_b = len(b)
        while i < n_b:
            t, i = _varint(b, i)
            num, wt = t >> 3, t & 7
            if wt == 2:
                ln, i = _varint(b, i)
                v = b[i:i + ln]
                i += ln
            elif wt == 0:
                v, i = _varint(b, i)
            elif wt == 5:
                v = b[i:i + 4]
                i += 4
            elif wt == 1:
                v = b[i:i + 8]
                i += 8
            else:
                raise ValueError(f'Unexpected wire type {wt}')
            yield num, wt, v

    pieces = []
    for num, wt, val in _fields(blob):
        if num == 1 and wt == 2:
            for snum, swt, sval in _fields(val):
                if snum == 1 and swt == 2:
                    pieces.append(sval.decode('utf-8', errors='replace'))
                    break
    return pieces


def _create_ort_session(ort, model_onnx: str, opt):
    """Prefer CoreMLExecutionProvider on macOS when available, with safe CPU fallback."""
    avail = list(ort.get_available_providers()) if hasattr(ort, 'get_available_providers') else ['CPUExecutionProvider']
    use_coreml = (
        sys.platform == 'darwin'
        and os.environ.get('LV_DISABLE_COREML') != '1'
        and 'CoreMLExecutionProvider' in avail
    )
    if use_coreml:
        try:
            return ort.InferenceSession(
                model_onnx,
                sess_options=opt,
                providers=['CoreMLExecutionProvider', 'CPUExecutionProvider'],
            )
        except Exception as exc:
            record_hw_fallback('ort_coreml', f'{type(exc).__name__}: {exc}')
    return ort.InferenceSession(model_onnx, sess_options=opt, providers=['CPUExecutionProvider'])


def run_omni_ctc_boundaries(
    pcm: np.ndarray,
    rms: np.ndarray,
    fps: float,
    total_frames: int,
    boundary_points: list[tuple[str, int]],
    mroot: Path,
    out_path: Path,
    *,
    pad_seconds: float = 2.0,
) -> dict:
    """Run EmreAkgul/omniASR-CTC-300M-v2-ONNX around each candidate boundary for 20ms phonetic timestamps."""
    import onnxruntime as ort

    omni = locate_omni(mroot)
    if not omni:
        raise FileNotFoundError(f'omniASR-CTC-300M-v2-ONNX not found under {mroot}. Run: setup_env.py install')

    pieces = _parse_sentencepiece_pieces(Path(omni['tokenizer_model']))
    opt = ort.SessionOptions()
    opt.intra_op_num_threads = max(2, min(6, (os.cpu_count() or 4) // 2))
    opt.inter_op_num_threads = 1
    sess = _create_ort_session(ort, omni['model_onnx'], opt)
    in_name = sess.get_inputs()[0].name

    spf = 16000.0 / fps
    pad_f = int(round(pad_seconds * fps))
    # Deduplicate/merge boundary points within <= 1.8s so one forward pass serves close release+onset pairs!
    merge_dist = int(round(1.8 * fps))
    dedup_pts: list[tuple[list[str], int]] = []
    for label, center_f in sorted(boundary_points, key=lambda x: x[1]):
        if dedup_pts and center_f - dedup_pts[-1][1] <= merge_dist:
            dedup_pts[-1][0].append(label)
            dedup_pts[-1] = (dedup_pts[-1][0], (dedup_pts[-1][1] + int(center_f)) // 2)
        else:
            dedup_pts.append(([label], int(center_f)))

    results = {}
    t0 = time.time()

    def _infer_one(item):
        labels, center_f = item
        lo = max(0, int(center_f) - pad_f)
        hi = min(total_frames, int(center_f) + pad_f)
        if hi - lo < max(10, int(0.4 * fps)):
            return []
        s0 = int(round(lo * spf))
        s1 = min(len(pcm), int(round(hi * spf)))
        x = pcm[s0:s1].astype(np.float32, copy=True)
        if len(x) < 1600:
            return []
        x = (x - float(x.mean())) / math.sqrt(float(x.var()) + 1e-5)
        logits = sess.run(None, {in_name: x[None, :]})[0][0]
        ids = logits.argmax(axis=-1)
        tokens = []
        for i, v in enumerate(ids):
            iv = int(v)
            if iv != 0 and (i == 0 or iv != int(ids[i - 1])):
                f_pos = lo + int(round(i * (fps / 50.0)))
                tok_txt = pieces[iv] if iv < len(pieces) else f'<{iv}>'
                margin = float(logits[i, iv] - logits[i, 0])
                tokens.append({'frame': f_pos, 'text': tok_txt, 'margin': round(margin, 2)})
        burst_gap = max(8, int(round(0.30 * fps)))
        bursts = []
        for tk in tokens:
            if bursts and tk['frame'] - bursts[-1]['end'] <= burst_gap:
                bursts[-1]['end'] = tk['frame'] + max(1, int(round(fps / 50.0)))
                bursts[-1]['text'] += tk['text']
                bursts[-1]['count'] += 1
            else:
                bursts.append({
                    'start': tk['frame'],
                    'end': tk['frame'] + max(1, int(round(fps / 50.0))),
                    'text': tk['text'],
                    'count': 1,
                })
        for b in bursts:
            b['text'] = b['text'].replace('▁', ' ').strip()
        rec = {
            'boundary_hint': int(center_f),
            'source_frames': [lo, hi],
            'tokens': tokens,
            'bursts': bursts,
            'text': ''.join(t['text'] for t in tokens).replace('▁', ' ').strip(),
        }
        return [(lbl, rec) for lbl in labels]

    with ThreadPoolExecutor(max_workers=2) as pool:
        for pairs in pool.map(_infer_one, dedup_pts):
            for lbl, rec in pairs:
                results[lbl] = rec

    payload = {
        'schema': 'boundary-ctc-v1',
        'model': omni['model_onnx'],
        'fps': fps,
        'elapsed_seconds': round(time.time() - t0, 3),
        'boundaries': results,
    }
    _atomic_json(out_path, payload)
    return payload


def _extract_cues_from_sdk(sdk: dict, fps: float, total_frames: int) -> list[tuple[int, int, str, str]]:
    """Extract sorted [(start, end, cue_id, text), ...] from 01.sdk.json."""
    sub_items = (sdk.get('tracks') or {}).get('subtitle') or []
    rows = []
    for idx, item in enumerate(sub_items):
        a, b = int(item.get('start', 0)), int(item.get('end', 0))
        if 0 <= a < b <= total_frames:
            cid = str(item.get('id') or (idx + 1))
            txt = ' '.join(str(item.get('name') or item.get('text') or '').split())
            rows.append((a, b, cid, txt))
    rows.sort()
    return rows


def compute_campplus_voice_scores(
    course_path: Path,
    course: dict,
    run_dir: Path,
    pcm: np.ndarray,
    rms: np.ndarray,
    fps: float,
    total_frames: int,
    mroot: Path,
    *,
    explicit_references: dict | None = None,
) -> dict:
    """Compute high-separation same-course speaker similarity via sherpa-onnx CAM++ ONNX."""
    import sherpa_onnx as so

    camp_p = locate_campplus(mroot)
    if not camp_p:
        raise FileNotFoundError(f'CAM++ ONNX model not found under {mroot}. Run: setup_env.py install')

    sdk = _load_json(run_dir / '01.sdk.json')
    baseline_fp = sdk['fingerprint']
    course_hash = _sha256(course_path)
    cues = _extract_cues_from_sdk(sdk, fps, total_frames)
    ic_p = run_dir / 'interpretation-candidates.json'
    ic = _load_json(ic_p) if ic_p.is_file() else {'candidates': []}

    cfg = so.SpeakerEmbeddingExtractorConfig(model=str(camp_p), num_threads=2, debug=False)
    extractor = so.SpeakerEmbeddingExtractor(cfg)
    spf = 16000.0 / fps
    embed_cache: dict[tuple[int, int], np.ndarray | None] = {}
    embed_lock = threading.Lock()

    def embed_span(a: int, b: int) -> np.ndarray | None:
        key = (int(a), int(b))
        with embed_lock:
            if key in embed_cache:
                return embed_cache[key]
        s0 = max(0, int(round(a * spf)))
        s1 = min(len(pcm), int(round(b * spf)))
        seg = pcm[s0:s1]
        if len(seg) < 6400:  # >= 0.4s needed for reliable speaker embedding
            res = None
        else:
            st = extractor.create_stream()
            st.accept_waveform(16000, seg)
            st.input_finished()
            if not extractor.is_ready(st):
                res = None
            else:
                v = np.asarray(extractor.compute(st), dtype=np.float32)
                nrm = float(np.linalg.norm(v))
                res = (v / nrm) if nrm > 1e-8 else None
        with embed_lock:
            embed_cache[key] = res
        return res

    def pick_active_subspan(a: int, b: int, max_len_f: int) -> list[int]:
        """Trim outer silence and cap reference span to max_len_f (e.g. 5s) for clean non-self-overlapping refs."""
        db = 20.0 * np.log10(np.maximum(rms[a:b].astype(np.float64), 1e-7))
        active = np.where(db > -36.0)[0]
        if len(active) >= int(2.0 * fps):
            lo = a + int(active[0])
            hi = a + int(active[-1]) + 1
        else:
            lo, hi = a, b
        if hi - lo > max_len_f:
            mid = (lo + hi) // 2
            lo = max(a, mid - max_len_f // 2)
            hi = min(b, lo + max_len_f)
        return [int(lo), int(hi)]

    # 1. Select reference spans (strictly from this course; blind selection if explicit_references omitted)
    ref_len = int(round(5.0 * fps))  # 5s clean reference windows
    min_sep = int(round(6.0 * fps))
    if explicit_references and explicit_references.get('lecturer') and len(explicit_references) >= 2:
        refs = {k: [[int(x), int(y)] for x, y in v] for k, v in explicit_references.items() if v}
    else:
        # Blind lecturer refs: contiguous captioned speech blocks >= 6s
        cap_blocks = []
        for a, b, _, _ in cues:
            if cap_blocks and a - cap_blocks[-1][1] <= int(1.5 * fps):
                cap_blocks[-1][1] = max(cap_blocks[-1][1], b)
            else:
                cap_blocks.append([a, b])
        long_caps = [blk for blk in cap_blocks if blk[1] - blk[0] >= int(6.0 * fps)]
        if not long_caps:
            long_caps = sorted(cap_blocks, key=lambda x: -(x[1] - x[0]))[:3]
        lec_refs = []
        if long_caps:
            # Prefer interior captioned blocks when >= 4 exist so opening host intros / closing thanks aren't picked as lecturer.
            if len(long_caps) >= 4:
                idxs = sorted({1, len(long_caps) // 2, len(long_caps) - 2})
            else:
                idxs = sorted({0, len(long_caps) // 2, len(long_caps) - 1})
            for idx in idxs:
                cand = pick_active_subspan(long_caps[idx][0] + int(0.5 * fps), max(long_caps[idx][0] + int(1.0 * fps), long_caps[idx][1] - int(0.5 * fps)), ref_len)
                if all(abs(cand[0] - x[0]) > min_sep for x in lec_refs) and embed_span(*cand) is not None:
                    lec_refs.append(cand)

        # Blind interpreter refs: long uncaptioned subtitle_gap >= 7s AFTER first subtitle cue
        # (never pick opening packaging music/title-cards before first_cue_start as interpreter voice!)
        first_cue_start = cues[0][0] if cues else 0
        gaps = [
            c['source_frames'] for c in ic.get('candidates', [])
            if 'subtitle_gap' in (c.get('reasons') or [])
            and (c['source_frames'][1] - c['source_frames'][0]) >= int(7.0 * fps)
            and c['source_frames'][0] >= first_cue_start
        ]
        # Score candidate gaps against lecturer refs and pick the 2-3 most distinct from lecturer!
        lec_vecs = [embed_span(a, b) for a, b in lec_refs]
        lec_vecs = [v for v in lec_vecs if v is not None]
        lec_mean = (np.mean(lec_vecs, axis=0) / np.linalg.norm(np.mean(lec_vecs, axis=0))) if lec_vecs else None

        scored_gaps = []
        for ga, gb in gaps:
            sub = pick_active_subspan(ga + int(0.6 * fps), max(ga + int(1.2 * fps), gb - int(0.6 * fps)), ref_len)
            v = embed_span(*sub)
            if v is None:
                continue
            sim_lec = float(np.dot(v, lec_mean)) if lec_mean is not None else 0.5
            # Prefer gaps with strong speech activity and low lecturer similarity
            mean_db = float(20.0 * np.log10(max(float(np.mean(rms[sub[0]:sub[1]])), 1e-7)))
            if mean_db > -34.0:
                scored_gaps.append((sim_lec, sub, v))
        scored_gaps.sort(key=lambda x: x[0])

        int_refs = []
        if scored_gaps:
            # Pick up to 3 mutually consistent interpreter refs (high sim to anchor gap, low sim to lecturer)
            anchor_sim, anchor_sub, anchor_v = scored_gaps[0]
            int_refs.append(anchor_sub)
            for sim_lec, sub, v in scored_gaps[1:]:
                if len(int_refs) >= 3:
                    break
                if all(abs(sub[0] - x[0]) > min_sep for x in int_refs) and float(np.dot(v, anchor_v)) >= 0.45:
                    int_refs.append(sub)
        refs = {'lecturer': lec_refs}
        if int_refs:
            refs['interpreter'] = int_refs

    # Compute embeddings for each reference
    ref_mats = {}
    for role, spans in refs.items():
        vecs = []
        valid_spans = []
        for a, b in spans:
            v = embed_span(a, b)
            if v is not None:
                vecs.append(v)
                valid_spans.append([a, b])
        if vecs:
            refs[role] = valid_spans
            ref_mats[role] = np.stack(vecs)

    # Cross-similarity diagnostic between role references
    cross_sim = {}
    for r1, m1 in ref_mats.items():
        cross_sim[r1] = {}
        for r2, m2 in ref_mats.items():
            cross_sim[r1][r2] = np.round(m1 @ m2.T, 4).tolist()

    # Build dense ~1.5s–2.0s windows aligned to candidate boundaries + explicit tail coverage
    pts = {0, total_frames}
    for c in ic.get('candidates', []):
        pts.add(int(c['source_frames'][0]))
        pts.add(int(c['source_frames'][1]))
    for a, b, _, _ in cues:
        pts.add(a)
        pts.add(b)
    pts_sorted = sorted(p for p in pts if 0 <= p <= total_frames)
    max_win = int(round(2.0 * fps))
    min_win = int(round(0.7 * fps))

    windows = []
    for a, b in zip(pts_sorted, pts_sorted[1:]):
        if b - a <= 0:
            continue
        if b - a <= max_win:
            if b - a >= min_win:
                windows.append((a, b))
            else:
                # Merge tiny tail/short gap into a valid 0.8s centered window so tail/boundaries always get scored!
                center = (a + b) // 2
                wa = max(0, center - min_win // 2)
                wb = min(total_frames, wa + min_win)
                wa = max(0, wb - min_win)
                if wb - wa >= min_win:
                    windows.append((wa, wb))
        else:
            n = max(2, int(round((b - a) / float(max_win))))
            step = (b - a) / float(n)
            for k in range(n):
                wa, wb = int(round(a + k * step)), int(round(a + (k + 1) * step))
                if wb - wa >= min_win:
                    windows.append((wa, wb))
    # Deduplicate and always include explicit tail window [total_frames - 1.2s, total_frames]
    tail_a = max(0, total_frames - int(round(1.2 * fps)))
    if total_frames - tail_a >= min_win:
        windows.append((tail_a, total_frames))
    windows = sorted(set(windows))

    def score_win(win):
        a, b = win
        # Skip pure dead silence windows (<= -46 dBFS average)
        if float(np.mean(rms[a:b])) < 0.005:
            return None
        v = embed_span(a, b)
        if v is None:
            return None
        scores = []
        compared = {}
        for role, mat in ref_mats.items():
            # Strictly exclude any self-overlapping reference span (matches frozen interpretation_review.py!)
            eligible = [i for i, (ra, rb) in enumerate(refs[role]) if rb <= a or b <= ra]
            if eligible:
                sc = float(np.max(v @ mat[eligible].T))
                scores.append([role, round(sc, 4)])
                compared[role] = [refs[role][i] for i in eligible]
        if not scores:
            return None
        scores.sort(key=lambda x: -x[1])
        margin = round(scores[0][1] - scores[1][1], 4) if len(scores) >= 2 else round(scores[0][1], 4)
        return {
            'start': a, 'end': b,
            'scores': scores,
            'best_margin': margin,
            'compared_reference_source_frames': compared,
            'self_overlap_excluded': True,
        }

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=4) as pool:
        matches = [r for r in pool.map(score_win, windows) if r is not None]

    out_p = run_dir / 'evidence' / 'decisions' / 'same-course-voice-scores.json'
    payload = {
        'course_sha256': course_hash,
        'baseline_fingerprint': baseline_fp,
        'model': f'sherpa-onnx-campplus-zh-en-advanced ({camp_p.name})',
        'model_path': str(camp_p),
        'model_sha256': _sha256(camp_p),
        'computed_at': datetime.now(timezone.utc).isoformat(),
        'elapsed_seconds': round(time.time() - t0, 3),
        'references': refs,
        'reference_cross_similarity': cross_sim,
        'voice_matches': matches,
        'result': 'advisory-not-semantic-decision',
    }
    _atomic_json(out_p, payload)
    return {
        'path': str(out_p.resolve()),
        'windows_scored': len(matches),
        'roles': list(refs.keys()),
        'references': refs,
        'reference_cross_similarity': cross_sim,
        'elapsed_seconds': payload['elapsed_seconds'],
    }


def analyze_run(course_path: Path, run_dir: Path, *, models_dir=None, skip_voice: bool = False, skip_ctc: bool = False, explicit_references=None) -> dict:
    t_start = time.time()
    course = _load_json(course_path)
    mroot = models_root(models_dir)
    ac_dir = run_dir / 'evidence' / 'acoustics'
    ac_dir.mkdir(parents=True, exist_ok=True)

    pcm, rms, fps, total_frames = extract_pcm_and_rms(course, run_dir)
    valleys = compute_silence_valleys(rms, fps, threshold_db=-40.0, min_ms=100.0)
    _atomic_json(ac_dir / 'silence-valleys.json', {
        'fps': fps, 'total_frames': total_frames, 'threshold_db': -40.0, 'valleys': valleys,
    })

    # Collect subtitle gap boundaries for 20ms Omni CTC (works directly from course SRT even before 01.sdk.json!)
    ctc_summary = None
    if not skip_ctc:
        sdk_p = run_dir / '01.sdk.json'
        boundary_pts = []
        cues = []
        if sdk_p.is_file():
            cues = _extract_cues_from_sdk(_load_json(sdk_p), fps, total_frames)
        elif course.get('srt') and Path(course['srt']).is_file():
            from course_plan import check_source, frame_cues
            raw_cues = frame_cues(check_source(course), Fraction(str(course['source']['rate'])), total_frames)
            cues = [(int(a), int(b), str(c.id), ' '.join(c.lines)) for a, b, c in raw_cues]
        if cues:
            # Every subtitle gap >= 1.5s gets release (gap start) and onset (gap end) CTC alignment
            cursor = 0
            gid = 0
            min_gap_f = int(round(1.5 * fps))
            for ca, cb, _, _ in cues:
                if ca - cursor >= min_gap_f:
                    if cursor > 0:
                        boundary_pts.append((f'gap_{gid:03d}_release', cursor))
                    boundary_pts.append((f'gap_{gid:03d}_onset', ca))
                    gid += 1
                cursor = max(cursor, cb)
            if total_frames - cursor >= int(round(0.8 * fps)):
                boundary_pts.append((f'gap_{gid:03d}_release', cursor))
        if boundary_pts:
            ctc_res = run_omni_ctc_boundaries(
                pcm, rms, fps, total_frames, boundary_pts, mroot, ac_dir / 'boundary-ctc.json',
            )
            ctc_summary = {
                'path': str((ac_dir / 'boundary-ctc.json').resolve()),
                'boundaries_count': len(ctc_res['boundaries']),
                'elapsed_seconds': ctc_res['elapsed_seconds'],
            }

    voice_summary = None
    if not skip_voice and (run_dir / '01.sdk.json').is_file():
        voice_summary = compute_campplus_voice_scores(
            course_path, course, run_dir, pcm, rms, fps, total_frames, mroot,
            explicit_references=explicit_references,
        )

    return {
        'schema': 'local-acoustics-v1',
        'course': str(course_path.resolve()),
        'run': str(run_dir.resolve()),
        'fps': fps,
        'total_frames': total_frames,
        'silence_valleys_count': len(valleys),
        'ctc': ctc_summary,
        'voice': voice_summary,
        'total_elapsed_seconds': round(time.time() - t_start, 3),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--models-dir', default=None)
    p.add_argument('--skip-voice', action='store_true')
    p.add_argument('--skip-ctc', action='store_true')
    p.add_argument('--references-json', type=Path, default=None, help='Optional JSON with explicit {role: [[a,b],...]} refs')
    args = p.parse_args()
    refs = _load_json(args.references_json) if args.references_json else None
    res = analyze_run(
        args.course.resolve(), args.run.resolve(),
        models_dir=args.models_dir, skip_voice=args.skip_voice, skip_ctc=args.skip_ctc,
        explicit_references=refs,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'local_acoustics.py')
