"""Frame-verified pictures and nearby context for RC17 cut reviews."""
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
import html
import os
import subprocess

from PIL import Image, ImageChops, ImageStat

from fine_runtime import bound_file, load, obs, require
from fine_timeline import rate_of
from resolve_revision import fingerprint, source_identity
from scene_detection import SHOW, check_pts, ffmpeg, identity, probe

FLASH_FRAME_MAX_SECONDS = Fraction(3, 10)
FLASH_FRAME_MIN_EDGE_MAE = 25.0


def max_flash_frames(rate):
    return max(1, round(FLASH_FRAME_MAX_SECONDS * Fraction(rate)))


def grayscale_mae(path_a, path_b):
    resampling = getattr(Image, 'Resampling', Image).BILINEAR
    with Image.open(path_a) as ia, Image.open(path_b) as ib:
        ga = ia.convert('L')
        gb = ib.convert('L')
        if ga.size != gb.size:
            gb = gb.resize(ga.size, resampling)
        diff = ImageChops.difference(ga, gb)
        return round(float(ImageStat.Stat(diff).mean[0]), 2)


def _green_spans(snapshot):
    return [
        {'frames': [int(start), int(start) + max(1, int(mark.get('duration') or 1))],
         'reason': mark.get('note')}
        for start, mark in (snapshot.get('markers') or {}).items()
        if mark.get('color') == 'Green'
    ]


def evaluate_short_shot_flash(candidate, folder, rate, *, protected_spans=()):
    """Compute duration and boundary-frame MAE for a short-shot candidate and flag ultra-short cross-camera flash frames."""
    a, b = candidate['range']
    duration_frames = int(b - a)
    rate_f = Fraction(rate)
    duration_seconds = round(float(Fraction(duration_frames, 1) / rate_f), 3)
    by_frame = {
        p['timeline_frame']: folder / p['image']
        for p in candidate.get('pictures', [])
        if 'timeline_frame' in p and p.get('image')
    }
    in_mae = None
    if (a - 1) in by_frame and a in by_frame and by_frame[a - 1].is_file() and by_frame[a].is_file():
        in_mae = grayscale_mae(by_frame[a - 1], by_frame[a])
    out_mae = None
    if (b - 1) in by_frame and b in by_frame and by_frame[b - 1].is_file() and by_frame[b].is_file():
        out_mae = grayscale_mae(by_frame[b - 1], by_frame[b])
    overlaps_green = any(a < p['frames'][1] and p['frames'][0] < b for p in protected_spans)
    threshold_frames = max_flash_frames(rate_f)
    alert = (
        duration_frames <= threshold_frames
        and not overlaps_green
        and in_mae is not None
        and out_mae is not None
        and in_mae >= FLASH_FRAME_MIN_EDGE_MAE
        and out_mae >= FLASH_FRAME_MIN_EDGE_MAE
    )
    result = {
        'duration_frames': duration_frames,
        'duration_seconds': duration_seconds,
        'in_mae': in_mae,
        'out_mae': out_mae,
        'overlaps_green_marker': overlaps_green,
        'flash_frame_alert': alert,
    }
    if alert:
        result['flash_frame_reason'] = (
            f'超短跨机位闪帧（[{a}, {b})，{duration_frames} 帧 / {duration_seconds:.3f}s '
            f'<= {threshold_frames} 帧，入切 MAE={in_mae:.2f}、出切 MAE={out_mae:.2f} '
            f'>= {FLASH_FRAME_MIN_EDGE_MAE:.1f}，无绿标保护），严禁 keep，必须标 pink。'
        )
    return result


def _render_evidence_pictures(folder, snapshot, rate, pictures):
    sources = {}
    for path in dict.fromkeys(p['path'] for p in pictures):
        try:
            if path in snapshot['sources']:
                require(source_identity(path) == snapshot['sources'][path], 'Evidence source changed')
            source = probe(Path(path))
            require(Fraction(source['rate']) == rate, 'Evidence source frame rate differs')
            sources[path] = source
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            sources[path] = type(exc).__name__

    def render(key):
        path, frame = key
        source = sources[path]
        if isinstance(source, str):
            return {'picture_error': source}
        name = obs.digest([path, source['identity'], frame])[:24] + '.jpg'
        target = folder / name
        try:
            require(identity(Path(path)) == source['identity'], 'Evidence source changed')
            if not target.is_file():
                result = ffmpeg(source, frame, frame+1, 'showinfo,scale=320:-2', 2,
                                ['-c:v', 'mjpeg', '-threads', '1', '-f', 'image2pipe', '-'])
                check_pts(source, frame, frame+1, SHOW.findall(result.stderr))
                with Image.open(BytesIO(result.stdout)) as im:
                    im.verify()
                require(identity(Path(path)) == source['identity'], 'Evidence source changed')
                with NamedTemporaryFile(dir=folder, delete=False) as fp:
                    fp.write(result.stdout)
                    temp = Path(fp.name)
                try:
                    os.replace(temp, target)
                finally:
                    temp.unlink(missing_ok=True)
            return {'image': target.name}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {'picture_error': type(exc).__name__}

    keys = list(dict.fromkeys((p['path'], p['source_frame']) for p in pictures))
    workers = min(8, max(2, os.cpu_count() or 4), max(1, len(keys)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        images = dict(zip(keys, pool.map(render, keys), strict=True))
    for picture in pictures:
        picture.update(images[picture['path'], picture['source_frame']])


def detect_flash_frame_alerts(runtime, snapshot, handoff, items):
    """Return {item_id: alert_meta} for ultra-short cross-camera flash frames requiring mandatory Pink markers."""
    require(snapshot['fingerprint'] == fingerprint(snapshot), 'Evidence timeline changed')
    rate = rate_of(snapshot)
    threshold_frames = max_flash_frames(rate)
    protected = _green_spans(snapshot)
    short_candidates = []
    for item in items:
        if item.get('kind') != 'short-shot' or not item.get('range'):
            continue
        a, b = item['range']
        if (b - a) > threshold_frames:
            continue
        if any(a < p['frames'][1] and p['frames'][0] < b for p in protected):
            continue
        short_candidates.append(item)
    if not short_candidates:
        return {}

    folder = runtime.run / 'cut-evidence' / snapshot['fingerprint']
    index = folder / 'evidence.json'
    if index.is_file():
        try:
            cached = load(index)
        except (OSError, ValueError):
            cached = None
        if cached and cached.get('candidate_fingerprint') == snapshot['fingerprint']:
            cached_by_id = {row['id']: row for row in cached.get('items', [])}
            if all(
                item['id'] in cached_by_id and isinstance(cached_by_id[item['id']].get('flash_frame_alert'), bool)
                for item in short_candidates
            ):
                return {
                    item['id']: cached_by_id[item['id']]
                    for item in short_candidates
                    if cached_by_id[item['id']].get('flash_frame_alert')
                }

    folder.mkdir(parents=True, exist_ok=True)
    video = sorted((row for row in snapshot['tracks']['video'] if row['track'] == 1),
                   key=lambda row: row['start'])
    starts = [row['start'] for row in video]

    def sample(frame):
        row = video[bisect_right(starts, frame) - 1]
        return {'timeline_frame': frame, 'source_frame': row['src'] + frame - row['start'],
                'path': row['path']}

    candidates = []
    for item in short_candidates:
        a, b = item['range']
        frames = sorted(f for f in {a - 1, a, b - 1, b} if 0 <= f < snapshot['main_frames'])
        candidates.append({**item, 'pictures': [sample(f) for f in frames]})

    pictures = [p for row in candidates for p in row['pictures']]
    _render_evidence_pictures(folder, snapshot, rate, pictures)

    alerts = {}
    for cand in candidates:
        info = evaluate_short_shot_flash(cand, folder, rate, protected_spans=protected)
        if info['flash_frame_alert']:
            alerts[cand['id']] = {**cand, **info}
    return alerts


def build_cut_evidence(runtime, snapshot, handoff, items):
    require(snapshot['fingerprint'] == fingerprint(snapshot), 'Evidence timeline changed')
    folder = runtime.run / 'cut-evidence' / snapshot['fingerprint']
    folder.mkdir(parents=True, exist_ok=True)
    rate = rate_of(snapshot)
    video = sorted((row for row in snapshot['tracks']['video'] if row['track'] == 1),
                   key=lambda row: row['start'])
    starts = [row['start'] for row in video]

    def sample(frame):
        row = video[bisect_right(starts, frame) - 1]
        return {'timeline_frame': frame, 'source_frame': row['src'] + frame - row['start'],
                'path': row['path']}

    protected = _green_spans(snapshot)
    captions = snapshot['tracks']['subtitle']
    window = max(1, round(rate))
    candidates = []
    for item in items:
        if item['kind'] == 'join':
            a = b = item['frame']
        else:
            a, b = item['range']
        frames = sorted(f for f in {a-1, a, b-1, b} if 0 <= f < snapshot['main_frames'])
        left, right = max(0, a-window), min(snapshot['main_frames'], b+window)
        candidates.append({**item, 'pictures': [sample(f) for f in frames],
                           'protected_audio': [p for p in protected if left < p['frames'][1] and p['frames'][0] < right],
                           'nearby_captions': [{'frames': [c['start'], c['end']], 'text': c['name']}
                                               for c in captions if left < c['end'] and c['start'] < right]})

    reserve = []
    for row in handoff['audience']:
        path = str(bound_file(row['media']))
        a, b = row['source_frames']
        first, last = row.get('asset_frames', [0, b-a])
        reserve.append({'course_frames': [a, b], 'asset_frames': [first, last], 'path': path,
                        'source_frame': (first + last - 1) // 2})

    pictures = [p for row in candidates for p in row['pictures']] + reserve
    _render_evidence_pictures(folder, snapshot, rate, pictures)

    for candidate in candidates:
        if candidate.get('kind') == 'short-shot':
            candidate.update(evaluate_short_shot_flash(candidate, folder, rate, protected_spans=protected))

    index = folder / 'evidence.json'
    report = folder / 'index.html'
    obs.atomic(index, {'candidate_fingerprint': snapshot['fingerprint'], 'timeline_rate': str(rate),
                       'items': candidates, 'audience_reserve': reserve})
    def figure(p):
        label = f"Timeline {p['timeline_frame']} / source {p['source_frame']}" if 'timeline_frame' in p else (
            f"Course {p['course_frames']} / source {p['source_frame']}")
        media = f'<img loading="lazy" src="{p["image"]}" width="320">' if 'image' in p else (
            f'<p>Frame unavailable ({html.escape(p["picture_error"])}). Verify against source.</p>')
        return f'<figure>{media}<figcaption>{html.escape(label)} · {html.escape(Path(p["path"]).name)}</figcaption></figure>'
    content = ['<!doctype html><html lang="en"><meta charset="utf-8"><title>Cut review</title>',
               '<style>body{font:16px system-ui;margin:2rem}section{border-top:1px solid #bbb;margin:1rem 0}'
               'figure{display:inline-block;margin:0 1rem 1rem 0;width:320px}li{margin:.25rem 0}'
               '.flash-alert{color:#b00020;font-weight:700}</style>',
               '<h1>Cut review</h1><a href="#reserve">Audience reserve</a>']
    for item in candidates:
        content.append(f'<section id="{item["id"]}"><h2>{item["id"]}</h2>')
        if item.get('kind') == 'short-shot':
            meta = (f"Duration: {item['duration_frames']}f ({item['duration_seconds']:.3f}s) · "
                    f"in_mae={item['in_mae']} · out_mae={item['out_mae']}")
            content.append(f'<p>{html.escape(meta)}</p>')
            if item.get('flash_frame_alert'):
                content.append(f'<p class="flash-alert">{html.escape(item["flash_frame_reason"])}</p>')
        content.extend(figure(p) for p in item['pictures'])
        content.append('<h3>Protected audio within one second</h3><ul>')
        content.extend(f'<li>{p["frames"]} · {html.escape(str(p["reason"]))}</li>' for p in item['protected_audio'])
        if not item['protected_audio']:
            content.append('<li>No protected marker in range</li>')
        content.append('</ul><h3>Nearby captions</h3><ul>')
        content.extend(f'<li>{p["frames"]} · {html.escape(p["text"])}</li>' for p in item['nearby_captions'])
        content.append('</ul></section>')
    content.append('<section id="reserve"><h2>Audience reserve</h2>')
    content.extend(figure(row) for row in reserve)
    content.append('</section></html>')
    report.write_text('\n'.join(content), encoding='utf-8')
    by_id = {cand['id']: cand for cand in candidates}
    enriched = []
    for item in items:
        row = {**item, 'evidence_index': str(index), 'evidence_page': str(report) + '#' + item['id']}
        cand = by_id.get(item['id'])
        if cand and cand.get('kind') == 'short-shot':
            for key in ('duration_frames', 'duration_seconds', 'in_mae', 'out_mae',
                        'overlaps_green_marker', 'flash_frame_alert', 'flash_frame_reason'):
                if key in cand:
                    row[key] = cand[key]
        enriched.append(row)
    return enriched
