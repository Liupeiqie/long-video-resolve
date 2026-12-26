from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fine_field_audio import field_audio_review, final_a1_readback, marker_requests, match_marker_events
from fine_runtime import obs, record
from resolve_revision import fingerprint


class FieldAudioTest(TestCase):
    def test_review_axis_addition_and_exact_readback(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            primary = {'project_id': 'p', 'timeline_id': 'rough', 'name': 'Original',
                       'start': 0, 'end': 200, 'settings': {'timelineFrameRate': '50'},
                       'markers': {}, 'tracks': {'video': []}}
            audit = dict(primary, timeline_id='audit', name='Subtitle review', markers={
                '100': {'duration': 84, 'name': '原声笑声', 'note': '保留原声',
                        'customData': 'long-video-resolve:no-subtitle:diamond-laugh'}})
            refs = []
            for axis in (primary, audit):
                axis['fingerprint'] = fingerprint(axis)
                path = root / f"{axis['timeline_id']}.json"
                obs.atomic(path, axis)
                refs.append(record(path))
            shared = root/'shared.json'
            obs.atomic(shared, {'frames': 200, 'rate': '50'})
            handoff = {'binding': {'project_id': 'p'}, 'shared_plan': record(shared)}
            marker, = marker_requests(handoff, refs)
            self.assertEqual(marker['rough_frames'], [100, 184])
            matched, missing = match_marker_events([marker], {'restoration_required': []})
            self.assertFalse(matched)
            self.assertEqual(missing[0]['first_unverified_rough_frame'], 100)

            event = {'event_id': 'laugh', 'rough_frames': [100, 184],
                     'source_frames': [25, 109], 'audio_source_frames': [25, 109],
                     'restore_components': ['audio']}
            matched, missing = match_marker_events([marker], {'restoration_required': [event]})
            self.assertFalse(missing)
            source = root/'source.wav'
            source.write_bytes(b'fixture original')
            original = {'track': 1, 'path': str(source), 'start': 40, 'end': 123, 'src': 25}
            last_frame = dict(original, start=123, end=124, src=108)
            restoration = {'entries': [{'event_id': 'laugh', 'components': ['audio'],
                                         'media': record(source), 'asset_frames': [25, 109]}],
                           'component_readback': {'laugh': {'frames': [40, 124]}}}
            snapshot = {'tracks': {'audio': [original, last_frame]}}
            self.assertEqual(final_a1_readback(snapshot, restoration, matched)['a1']['laugh']
                             ['frames'], [40, 124])
            for corrupt in (dict(last_frame, src=109), dict(last_frame, muted=True),
                            dict(last_frame, path=str(root/'dub.wav'))):
                with self.assertRaises(ValueError):
                    final_a1_readback({'tracks': {'audio': [original, corrupt]}}, restoration, matched)
            with self.assertRaises(ValueError):
                final_a1_readback({'tracks': {'audio': [original]}}, restoration, matched)

    def test_unresolved_independent_candidate_cannot_pass(self):
        items = [{'id': f'1:{side}', 'ordinal': 1, 'side': side, 'frames': [0, 100],
                  'media': {'path': side}} for side in ('original', 'return')]
        ref = {'events': []}
        scans = {item['id']: {'media': item['media'], 'frames': item['frames'],
                              'method': 'full_audio_event_scan', 'includes_overlapping_speech': True,
                              'evidence': 'Fixture only', 'candidates': []} for item in items}
        field_audio_review(items, ref, {'scans': scans})
        unresolved = deepcopy(scans)
        unresolved['1:original']['candidates'] = [
            {'frames': [20, 40], 'decision': 'event', 'event_id': 'no-marker-laugh',
             'audition_evidence': 'Fixture event absent from the marker list'}]
        with self.assertRaises(ValueError):
            field_audio_review(items, ref, {'scans': unresolved})
        ref['events'].append({'event_id': 'no-marker-laugh', 'kind': 'laughter', 'ordinal': 1,
                              'rough_frames': [18, 43], 'source_frames': [18, 43],
                              'return_frames': [18, 43], 'return_preserved': False})
        field_audio_review(items, ref, {'scans': unresolved})
