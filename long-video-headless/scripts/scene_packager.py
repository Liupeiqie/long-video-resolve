#!/usr/bin/env python3
"""Lightweight Stage 1 scene contact-sheet packager extracted from legacy review_packager."""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

from course_plan import load, require, sha
from course_workflow import write


def _load_pil():
    try:
        from PIL import Image, ImageDraw, ImageFont
        return Image, ImageDraw, ImageFont
    except ImportError:
        return None


def _draw_contact_sheet_pil(cells, cols, dest, *, cell_w=320, cell_h=180, header_h=24):
    Image, ImageDraw, ImageFont = _load_pil()
    rows = max(1, math.ceil(len(cells) / cols))
    canvas = Image.new('RGB', (cols * cell_w, rows * (cell_h + header_h)), (24, 24, 24))
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    for idx, (img_path, label) in enumerate(cells):
        r, c = divmod(idx, cols)
        x0, y0 = c * cell_w, r * (cell_h + header_h)
        draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + header_h - 1], fill=(32, 36, 44))
        draw.text((x0 + 6, y0 + 5), label[:52], fill=(245, 245, 245), font=font)
        with Image.open(img_path) as im:
            im = im.convert('RGB')
            im.thumbnail((cell_w - 2, cell_h - 2))
            ox = x0 + (cell_w - im.width) // 2
            oy = y0 + header_h + (cell_h - im.height) // 2
            canvas.paste(im, (ox, oy))
        draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + header_h + cell_h - 1], outline=(70, 76, 86))
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix='.png', delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        canvas.save(tmp_path, format='PNG', optimize=True)
        tmp_path.replace(dest)
    finally:
        tmp_path.unlink(missing_ok=True)


def _draw_contact_sheet_ffmpeg(cells, cols, dest, *, cell_w=320, cell_h=180):
    inputs = []
    filters = []
    for i, (img_path, _) in enumerate(cells):
        inputs += ['-i', str(img_path)]
        filters.append(f'[{i}:v]scale={cell_w}:{cell_h}:force_original_aspect_ratio=decrease,'
                       f'pad={cell_w}:{cell_h}:(ow-iw)/2:(oh-ih)/2:color=0x181818[p{i}]')
    if len(cells) == 1:
        filters.append('[p0]copy[out]')
    else:
        layout = '|'.join(f'{(i % cols) * cell_w}_{(i // cols) * cell_h}' for i in range(len(cells)))
        filters.append(''.join(f'[p{i}]' for i in range(len(cells))) +
                       f'xstack=inputs={len(cells)}:layout={layout}:fill=0x181818[out]')
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix='.png', delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        from ffmpeg_env import ffmpeg_bin, ffmpeg_subprocess_env
        ff = ffmpeg_bin()
        subprocess.run([ff, '-nostdin', '-v', 'error', '-y', *inputs,
                        '-filter_complex', ';'.join(filters), '-map', '[out]', '-frames:v', '1', str(tmp_path)],
                       check=True, timeout=120, env=ffmpeg_subprocess_env(bin_path=ff))
        tmp_path.replace(dest)
    finally:
        tmp_path.unlink(missing_ok=True)


def render_contact_sheet(cells, cols, dest, *, content_addressed=True):
    require(cells, 'Contact sheet requires at least one image cell')
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix='.sheet-', suffix=dest.suffix or '.png', delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        if _load_pil() is not None:
            _draw_contact_sheet_pil(cells, cols, tmp_path)
        else:
            _draw_contact_sheet_ffmpeg(cells, cols, tmp_path)
        checksum = sha(tmp_path)
        final_dest = dest.with_name(f'{dest.stem}_{checksum[:12]}{dest.suffix}') if content_addressed else dest
        if final_dest.is_file() and sha(final_dest) == checksum:
            tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, final_dest)
    finally:
        tmp_path.unlink(missing_ok=True)
    return {'path': str(final_dest.resolve()), 'sha256': checksum, 'bytes': final_dest.stat().st_size, 'cell_count': len(cells)}


def _write_compact_json(path: Path, data):
    """Write readable JSON keeping short leaf arrays/dicts inline."""
    def fmt(obj, level=0):
        pad = '  ' * level
        nxt = '  ' * (level + 1)
        if isinstance(obj, list):
            if not obj:
                return '[]'
            inline = json.dumps(obj, ensure_ascii=False)
            if len(inline) <= 120 and all(not isinstance(x, (dict, list)) or len(json.dumps(x, ensure_ascii=False)) <= 60 for x in obj):
                return inline
            items = [f'{nxt}{fmt(x, level + 1)}' for x in obj]
            return '[\n' + ',\n'.join(items) + f'\n{pad}]'
        if isinstance(obj, dict):
            if not obj:
                return '{}'
            inline = json.dumps(obj, ensure_ascii=False)
            if len(inline) <= 120 and all(not isinstance(v, (dict, list)) or len(json.dumps(v, ensure_ascii=False)) <= 40 for v in obj.values()):
                return inline
            items = [f'{nxt}{json.dumps(k, ensure_ascii=False)}: {fmt(v, level + 1)}' for k, v in obj.items()]
            return '{\n' + ',\n'.join(items) + f'\n{pad}}}'
        return json.dumps(obj, ensure_ascii=False)

    path.parent.mkdir(parents=True, exist_ok=True)
    text = fmt(data, 0) + '\n'
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.json', delete=False, mode='w', encoding='utf-8') as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _update_registry(run, entries, *, course=None, course_hash=None):
    reg_path = Path(run).resolve() / 'packets' / 'media-registry.json'
    reg = load(reg_path) if reg_path.is_file() else {'schema': 2, 'media': {}}
    if not isinstance(reg, dict) or not isinstance(reg.get('media'), dict):
        reg = {'schema': 2, 'media': {}}
    chash = course_hash or (sha(Path(course).resolve(strict=True)) if course is not None else None)
    if chash:
        existing_ch = reg.get('course_sha256')
        if existing_ch and existing_ch != chash:
            reg['media'] = {}
        reg['course_sha256'] = chash
    reg['schema'] = 2
    stamped = {}
    for mid, meta in entries.items():
        row = dict(meta)
        if chash and 'course_sha256' not in row:
            row['course_sha256'] = chash
        stamped[mid] = row
    reg['media'].update(stamped)
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    write(reg_path, reg)
    return reg_path


def package_scenes(course, run, *, shots_per_sheet=16, cuts_per_sheet=4):
    """Build cut_sheets and shot_sheets contact sheets for Stage 1 scene review."""
    course = Path(course).resolve(strict=True)
    run = Path(run).resolve(strict=True)
    scan_path = run / 'scan.json'
    ev_path = run / 'scene-evidence.json'
    require(scan_path.is_file() and ev_path.is_file(), 'scan.json and scene-evidence.json are required')
    scan = load(scan_path)
    ev = load(ev_path)
    scan_hash = sha(scan_path)
    require(ev.get('scan_sha256') == scan_hash or ev.get('course_sha256') == sha(course),
            'scene-evidence.json does not match current scan/course')

    source = scan['source']
    total_frames = int(source['frames'])
    fps = Fraction(source['rate'])
    candidates = scan['candidates']
    confirmed_cuts = [c['frame'] for c in candidates if c.get('status') == 'confirmed']
    pending_cuts = [c for c in candidates if c.get('status') != 'confirmed']

    frame_pics = {}
    for w in ev.get('windows', []):
        for pic in w.get('picture', []):
            p = Path(pic['path'])
            if p.is_file():
                frame_pics[int(pic['frame'])] = str(p.resolve())

    packets_dir = run / 'packets'
    sheets_dir = packets_dir / 'scenes'
    sheets_dir.mkdir(parents=True, exist_ok=True)
    registry_entries = {}

    cut_sheets = []
    pending_items = []
    for batch_idx in range(0, len(pending_cuts), cuts_per_sheet):
        group = pending_cuts[batch_idx:batch_idx + cuts_per_sheet]
        sheet_id = f'cut_sheet_{batch_idx // cuts_per_sheet + 1:02d}'
        cells = []
        covered_cuts = []
        frame_bounds = []
        for c in group:
            f = int(c['frame'])
            covered_cuts.append(f)
            triplet = [max(0, f - 1), f, min(total_frames - 1, f + 1)]
            frame_bounds.extend(triplet)
            for tag, tf in zip(('f-1', 'CUT', 'f+1'), triplet):
                pic = frame_pics.get(tf) or frame_pics.get(f)
                require(pic, f'Missing scene-evidence picture for pending cut frame {f} (needed {tf})')
                cells.append((pic, f'CUT {f} ({tag}={tf})'))
            pending_items.append({
                'frame': f, 'time_s': round(float(Fraction(f, fps)), 2),
                'status': c.get('status', 'pending'), 'sheet_id': sheet_id,
                'score': c.get('score'), 'reason': c.get('reason'),
            })
        dest = sheets_dir / f'{sheet_id}.png'
        meta = render_contact_sheet(cells, cols=3, dest=dest)
        entry = {
            'media_id': sheet_id, 'kind': 'cut_contact_sheet', 'stage': 'scenes',
            'sampling_only': True,
            **meta, 'covers_cuts': covered_cuts,
            'sampled_frames': sorted(set(frame_bounds)),
            'source_frames': [min(frame_bounds), max(frame_bounds) + 1],
        }
        registry_entries[sheet_id] = entry
        cut_sheets.append(entry)

    points = [0, *[int(c['frame']) for c in candidates], total_frames]
    cand_shots = []
    for idx, (a, b) in enumerate(zip(points, points[1:])):
        mid = (a + b) // 2
        pic = frame_pics.get(mid)
        if not pic:
            inside = [f for f in frame_pics if a <= f < b]
            require(inside, f'Missing prepared midpoint picture for candidate shot {idx} [{a},{b})')
            mid = min(inside, key=lambda f: abs(f - (a + b) // 2))
            pic = frame_pics[mid]
        cand_shots.append({
            'shot': idx, 'start': a, 'end': b,
            'duration_s': round(float(Fraction(b - a, fps)), 2),
            'midpoint_frame': mid, 'pic_path': pic,
        })

    shot_sheets = []
    shots_index = []
    cols = 4 if shots_per_sheet >= 4 else shots_per_sheet
    for batch_idx in range(0, len(cand_shots), shots_per_sheet):
        group = cand_shots[batch_idx:batch_idx + shots_per_sheet]
        sheet_id = f'shot_sheet_{batch_idx // shots_per_sheet + 1:02d}'
        cells = []
        covered_shots = []
        shot_source_ranges = []
        sampled_frames = []
        for s in group:
            covered_shots.append(s['shot'])
            shot_source_ranges.append([s['start'], s['end']])
            sampled_frames.append(s['midpoint_frame'])
            label = f"#{s['shot']:03d} [{s['start']}-{s['end']}] {s['duration_s']}s"
            cells.append((s['pic_path'], label))
            shots_index.append({
                'shot': s['shot'], 'start': s['start'], 'end': s['end'],
                'duration_s': s['duration_s'], 'midpoint_frame': s['midpoint_frame'],
                'sheet_id': sheet_id,
            })
        dest = sheets_dir / f'{sheet_id}.png'
        meta = render_contact_sheet(cells, cols=cols, dest=dest)
        entry = {
            'media_id': sheet_id, 'kind': 'shot_contact_sheet', 'stage': 'scenes',
            'sampling_only': True,
            **meta,
            'covers_shots': covered_shots,
            'shot_source_ranges': shot_source_ranges,
            'sampled_frames': sampled_frames,
            'shot_range': [covered_shots[0], covered_shots[-1]],
            'source_frames': [group[0]['start'], group[-1]['end']],
        }
        registry_entries[sheet_id] = entry
        shot_sheets.append(entry)

    reg_path = _update_registry(run, registry_entries, course=course)
    packet = {
        'schema': 'scenes-packet-v1',
        'stage': 'scenes',
        'course_sha256': sha(course),
        'scan_sha256': scan_hash,
        'source_frames': total_frames,
        'fps': str(fps),
        'media_registry': str(reg_path),
        'summary': {
            'total_candidate_cuts': len(candidates),
            'confirmed_cuts_count': len(confirmed_cuts),
            'pending_cuts_count': len(pending_cuts),
            'candidate_shots_count': len(cand_shots),
            'cut_sheet_count': len(cut_sheets),
            'shot_sheet_count': len(shot_sheets),
            'source_jpg_count_in_evidence': len(frame_pics),
        },
        'confirmed_cuts': confirmed_cuts,
        'pending_cuts': pending_items,
        'cut_sheets': [{k: s[k] for k in ('media_id', 'path', 'covers_cuts', 'source_frames')} for s in cut_sheets],
        'shot_sheets': [{k: s[k] for k in ('media_id', 'path', 'shot_range', 'covers_shots', 'shot_source_ranges', 'source_frames')} for s in shot_sheets],
        'shots_index': shots_index,
    }
    packet_path = packets_dir / 'scenes-packet.json'
    write(packet_path, packet)
    return {'packet': str(packet_path), 'packet_sha256': sha(packet_path), 'media_registry': str(reg_path), 'summary': packet['summary']}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--run', type=Path, required=True)
    p.add_argument('--shots-per-sheet', type=int, default=16)
    p.add_argument('--cuts-per-sheet', type=int, default=4)
    a = p.parse_args(argv)
    res = package_scenes(a.course, a.run, shots_per_sheet=a.shots_per_sheet, cuts_per_sheet=a.cuts_per_sheet)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'scene_packager.py')
