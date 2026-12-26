"""Import native clip volume via FCPXML and transfer it onto the bound A1 edit."""
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from struct import pack, unpack
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from fine_media import SAMPLE_RATE, sample
from fine_resolve_subtitle_regions import archive_sequence, data, effect_array, effect_payload, fields, scalar
from fine_runtime import require
from fine_timeline import rate_of


class A1CurveError(ValueError):
    """Raised when native A1 volume curve transfer, merge, or readback fails."""


def clip_curves(snapshot):
    return sorted((r for r in snapshot['tracks']['audio'] if r['track'] == 1 and r.get('gain_keyframes')),
                  key=lambda r: r['start'])


def xml_time(frames, rate):
    return f'{Fraction(str(frames)) / rate}s'


def native_a1_items(sequence):
    tracks = sequence.findall('AudioTrackVec/Element/Sm2TiTrack')
    require(tracks, 'Resolve archive has no A1 track')
    return {int(row.findtext('Start') or 0): row for row in tracks[0].findall('Items/Element/Sm2TiAudioClip')}


def prepare_carrier(path, rate, rows, *, resolve_rounding=False):
    """Create a single silent reference source. The final timeline retains the original media."""
    target = path.with_suffix('.wav')
    source_frames = max(row['src'] + row['end'] - row['start'] for row in rows)
    frames = max(round(rate), source_frames + 2)
    size = sample(frames, rate) * 2
    require(0 < size < 2**32 - 36, 'A1 keyframe reference exceeds WAV extent')
    with target.open('wb') as pcm:
        pcm.write(pack('<4sI4s4sIHHIIHH4sI', b'RIFF', size + 36, b'WAVE', b'fmt ', 16, 1, 1,
                       SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, b'data', size))
        pcm.seek(size - 1, 1)
        pcm.write(b'\0')
    root = ET.Element('fcpxml', version='1.9')
    resources = ET.SubElement(root, 'resources')
    ET.SubElement(resources, 'format', id='r1', frameDuration=xml_time(1, rate), width='1920', height='1080')
    asset = ET.SubElement(resources, 'asset', id='r2', name=target.stem, start='0s',
                          duration=xml_time(frames, rate), hasAudio='1', audioSources='1',
                          audioChannels='1', audioRate=str(SAMPLE_RATE))
    ET.SubElement(asset, 'media-rep', kind='original-media', src=target.as_uri())
    project = ET.SubElement(ET.SubElement(ET.SubElement(root, 'library'), 'event', name='A1'), 'project',
                            name=path.stem)
    duration = sum(row['end'] - row['start'] for row in rows)
    seq = ET.SubElement(project, 'sequence', format='r1', duration=xml_time(duration, rate), tcStart='0s',
                        tcFormat='NDF', audioLayout='stereo', audioRate='48k')
    spine = ET.SubElement(seq, 'spine')
    offset = 0
    offsets = {}
    for row in rows:
        length = row['end'] - row['start']
        clip = ET.SubElement(spine, 'asset-clip', ref='r2', name=target.stem, offset=xml_time(offset, rate),
                             start=xml_time(row['src'], rate), duration=xml_time(length, rate))
        volume = ET.SubElement(clip, 'adjust-volume', amount='0dB')
        param = ET.SubElement(volume, 'param', name='amount')
        animation = ET.SubElement(param, 'keyframeAnimation')
        for frame, gain in row['gain_keyframes']:
            timestamp = Fraction(str(row['src'])) + frame
            if resolve_rounding:
                timestamp += Fraction(1,1000)
            ET.SubElement(animation, 'keyframe', time=xml_time(timestamp, rate), value=f'{gain}dB')
        offsets[offset] = row
        offset += length
    with path.open('wb') as f:
        f.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n')
        f.write(ET.tostring(root, encoding='utf-8'))
    return target, offsets


def native_curve_effects(resolve, project, pool, timeline, snapshot, work):
    rows = clip_curves(snapshot)
    if not rows:
        return {}
    path = work / f'A1-volume-{uuid4().hex[:10]}.fcpxml'
    wav, offsets = prepare_carrier(path, rate_of(snapshot), rows, resolve_rounding=True)
    temporary = None
    folder = pool.GetCurrentFolder()
    try:
        temporary = pool.ImportTimelineFromFile(str(path), {'importSourceClips': True})
        require(temporary, 'Resolve could not import the A1 keyframe reference')
        archive = path.with_suffix('.drt')
        require(temporary.Export(str(archive), resolve.EXPORT_DRT), 'Resolve could not export A1 keyframes')
        with ZipFile(archive) as z:
            items = native_a1_items(archive_sequence(z)[1])
        require(items.keys() == offsets.keys(), 'Resolve changed the keyframe reference clip positions')
        effects = {}
        for start, row in offsets.items():
            item = items[start]
            require(archive_frame(item.findtext('In')) == Fraction(str(row['src']))
                    and archive_frame(item.findtext('Duration')) == row['end'] - row['start'],
                    'Resolve changed the keyframe reference source trim')
            payload = gain_effect(item)
            verify_points(payload, row)
            effects[row['start']] = effect_array(data(1,payload)).hex()
        return effects
    finally:
        project.SetCurrentTimeline(timeline)
        if temporary:
            require(pool.DeleteTimelines([temporary]), 'Resolve could not close the temporary keyframe reference')
        carriers = [item for item in folder.GetClipList() or []
                    if Path(item.GetClipProperty('File Path') or '.').resolve() == wav]
        if carriers:
            require(pool.DeleteClips(carriers), 'Resolve could not clear the temporary keyframe reference media')


def volume_controls(effect):
    """Read the controls in a standalone clip-volume effect."""
    entries = fields(effect_payload(bytes.fromhex(effect)))
    require(len(entries) == 1, 'A1 clip contains effects that require a separate review')
    tag, payload = entries[0]
    spec = fields(payload)
    require(tag == 1 and dict(spec).get(1) == 124 and all(k in (1, 7, 9) for k, _ in spec),
            'A1 clip contains effects that require a separate review')
    return spec


def merge_volume_fades(original, replacement):
    old, new = volume_controls(original), volume_controls(replacement)
    controls = [raw for field, raw in old if field == 9 and raw]
    require(all(dict(fields(raw)).get(1) in (95, 97, 98) for raw in controls),
            'A1 clip contains volume controls that require a separate review')
    fades = [raw for raw in controls if dict(fields(raw))[1] in (97, 98)]
    # Keep the fade controls byte-for-byte while adopting the new volume automation.
    merged = b''.join(data(k, v) if k == 9 else scalar(k, v) for k, v in new)
    return effect_array(data(1, merged + b''.join(data(9, raw) for raw in fades))).hex()


def insert_curve_effects(sequence, effects):
    if effects:
        try:
            items = native_a1_items(sequence)
            for frame, effect in effects.items():
                require(frame in items and items[frame].find('EffectFiltersBA') is not None,
                        f'Resolve archive is missing A1 clip at {frame}')
                current = items[frame].find('EffectFiltersBA')
                current.text = merge_volume_fades(current.text, effect) if current.text else effect
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            raise A1CurveError(str(exc)) from exc


def archive_frame(value):
    integer, sep, tail = (value or '0').partition('|')
    residual = unpack('<d',bytes.fromhex(tail))[0] if sep else 0.
    require(abs(residual-round(residual)) < 1e-7, 'Unexpected fractional frame in A1 carrier')
    return Fraction(integer)+round(residual)


def gain_effect(item):
    raw = item.findtext('EffectFiltersBA')
    require(raw, 'Resolve dropped a volume envelope')
    volume = [payload for tag,payload in fields(effect_payload(bytes.fromhex(raw)))
              if tag==1 and dict(fields(payload))[1]==124]
    require(len(volume)==1, 'Resolve did not retain one native volume envelope')
    return volume[0]


def verify_points(payload, row):
    controls = [dict(fields(val)) for key,val in fields(payload) if key==9 and val]
    gains = [control for control in controls if control.get(1) == 95]
    require(len(gains)==1 and 10 in gains[0] and all(c.get(1) in (95,97,98) for c in controls),
            'Resolve did not retain volume keyframes')
    points = gains[0][10]
    require(len(points)>=4 and (len(points)-4)%16==0
            and int.from_bytes(points[:4],'big',signed=True)==4-len(points), 'Unexpected native volume keyframe data')
    seen = [unpack('<IId',points[i:i+16]) for i in range(4,len(points),16)]
    expected = [(row['src']+f,v) for f,v in row['gain_keyframes']]
    require(len(seen)==len(expected) and all(f==x and abs(v-y)<.005
            for (f,_,v),(x,y) in zip(seen,expected)), 'Resolve saved different A1 keyframe positions or gains')


def verify_curve_archive(path, snapshot):
    rows = clip_curves(snapshot)
    if rows:
        with ZipFile(path) as archive:
            items = native_a1_items(archive_sequence(archive)[1])
        for row in rows:
            require(row['start'] in items, 'Resolve dropped an A1 clip with keyframes')
            verify_points(gain_effect(items[row['start']]),row)
    return len(rows)


def use_baked_a1(snapshot, wav):
    """Conform the measured lossless A1 while retaining every original edit boundary and link."""
    result = deepcopy(snapshot)
    for clip in result['tracks']['audio']:
        if clip['track'] == 1 and clip.get('gain_keyframes'):
            clip.update(path=str(wav), name=wav.name, src=clip['start'], gain_db=0)
            for key in ('source_end', 'gain_keyframes', 'fade_in_frames', 'fade_out_frames'):
                clip.pop(key, None)
    return result
