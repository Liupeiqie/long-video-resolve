"""Unit tests for native cross-language silence preferences and Resolve trimmed/restore readback."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from fine_runtime import obs, record
from fine_silence_comparison import (
    APPROVAL_POLICY,
    CLIP_COLOR,
    GATE_POLICY,
    RESTORE_CLIP_COLOR,
    read_approved_cuts_from_timeline,
    validate_human_silence_approval,
)
from fine_silence_preferences import (
    PREFERENCES_POLICY,
    annotate_cut_slots,
    apply_preferences_to_cuts,
    build_preferences_from_approval,
    course_preference_binding,
    default_preferences_path,
    load_course_preferences,
    save_preferences,
    validate_preferences,
)


def _mock_clip(start, end, color):
    item = Mock()
    item.GetStart.return_value = start
    item.GetEnd.return_value = end
    item.GetClipColor.return_value = color
    return item


class SilencePreferencesTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.course_binding = {
            'project': '测试课程',
            'content': '课程',
            'project_id': 'proj-123',
            'timeline_id': 'tl-02',
            'fingerprint': 'fp-02',
            'shared_plan_sha256': 'sha-shared-plan-abc',
        }
        self.handoff_id_path = self.root / 'fine-edit' / '印尼语' / 'handoff.json'
        self.handoff_fr_path = self.root / 'fine-edit' / '法语' / 'handoff.json'
        self.handoff_id_path.parent.mkdir(parents=True, exist_ok=True)
        self.handoff_fr_path.parent.mkdir(parents=True, exist_ok=True)
        self.handoff_id = {
            'handoff_id': 'handoff-id-1',
            'language': '印尼语',
            'language_code': 'id',
            'binding': {k: v for k, v in self.course_binding.items() if k != 'shared_plan_sha256'},
            'shared_plan': {'path': str(self.root / 'shared.json'), 'sha256': 'sha-shared-plan-abc'},
            'segments': [
                {'ordinal': 1, 'video': {'path': str(self.root / 'seg01_id.mp4')}},
            ],
        }
        self.handoff_fr = {
            **self.handoff_id,
            'handoff_id': 'handoff-fr-1',
            'language': '法语',
            'language_code': 'fr',
            'segments': [
                {'ordinal': 1, 'video': {'path': str(self.root / 'seg01_fr.mp4')}},
            ],
        }
        (self.root / 'seg01_id.mp4').write_bytes(b'id')
        (self.root / 'seg01_fr.mp4').write_bytes(b'fr')
        self.source_ref_id = {
            'original': {'segments': {'1': {'path': str(self.root / 'orig01.mov'), 'rough_frames': [0, 5000]}}},
        }
        self.snap_id = {
            'tracks': {
                'video': [{'track': 1, 'start': 0, 'end': 5000, 'src': 0, 'path': str(self.root / 'seg01_id.mp4')}],
            },
        }

    def test_trimmed_keep_and_green_restore_readback_and_cross_language_apply(self):
        id_groups = [
            {'cue_id': 's1-c1', 'frames': [100, 500]},
            {'cue_id': 's1-c2', 'frames': [1000, 1400]},
            {'cue_id': 's1-c3', 'frames': [2200, 2600]},
            {'cue_id': 's1-c4', 'frames': [3500, 3900]},
        ]
        id_cuts = [[500, 1000], [1400, 2200], [2600, 3500]]
        annotated_id = annotate_cut_slots(
            id_cuts, rough_groups=id_groups, snapshot=self.snap_id,
            handoff=self.handoff_id, source_reference=self.source_ref_id,
        )
        self.assertEqual([c['slot'] for c in annotated_id], ['s1-c1 -> s1-c2', 's1-c2 -> s1-c3', 's1-c3 -> s1-c4'])
        self.assertEqual(annotated_id[2]['rough_frames'], [2600, 3500])

        packet = {
            'policy': GATE_POLICY,
            'handoff_id': 'handoff-id-1',
            'language': '印尼语',
            'language_code': 'id',
            'course_binding': self.course_binding,
            'marked_fingerprint': 'fp-marked-id',
            'proposed_cuts': id_cuts,
            'cut_items': annotated_id,
        }

        # Human edits in Resolve:
        # - Cut #1 [500,1000]: removed Blue marker -> whole-cut keep
        # - Cut #2 [1400,2200]: split/trimmed Orange clip to [1450, 2120] (pad_before=50, pad_after=80)
        # - Cut #3 [2600,3500]: recolored clip to Green + Green marker '集体念咒' -> shared V1+A1 restore!
        timeline = Mock()
        timeline.GetMarkers.return_value = {
            1400: {'color': 'Blue', 'duration': 800, 'name': '#2 待删静音'},
            2600: {'color': 'Green', 'duration': 900, 'name': '集体念咒'},
        }
        v_clips = [
            _mock_clip(0, 500, ''),
            _mock_clip(500, 1000, CLIP_COLOR),
            _mock_clip(1000, 1450, ''),
            _mock_clip(1450, 2120, CLIP_COLOR),
            _mock_clip(2120, 2600, ''),
            _mock_clip(2600, 3500, RESTORE_CLIP_COLOR),
            _mock_clip(3500, 5000, ''),
        ]
        a_clips = [
            _mock_clip(0, 500, ''),
            _mock_clip(500, 1000, CLIP_COLOR),
            _mock_clip(1000, 1450, ''),
            _mock_clip(1450, 2120, CLIP_COLOR),
            _mock_clip(2120, 2600, ''),
            _mock_clip(2600, 3500, RESTORE_CLIP_COLOR),
            _mock_clip(3500, 5000, ''),
        ]
        timeline.GetItemListInTrack.side_effect = lambda kind, idx: v_clips if kind == 'video' else a_clips

        approved, excluded, details = read_approved_cuts_from_timeline(timeline, packet, return_details=True)
        self.assertEqual(approved, [[1450, 2120]])
        self.assertEqual([e['number'] for e in excluded], [1, 3])
        self.assertEqual(len(details['trimmed']), 1)
        self.assertEqual(details['trimmed'][0]['pad_before_frames'], 50)
        self.assertEqual(details['trimmed'][0]['pad_after_frames'], 80)
        self.assertEqual(len(details['restore_events']), 1)
        self.assertEqual(details['restore_events'][0]['kind'], 'chanting')
        self.assertEqual(details['restore_events'][0]['source_frames'], [2600, 3500])

        # Build & save shared course preferences
        approval = {
            'policy': APPROVAL_POLICY,
            'reviewed_by': 'test-reviewer',
            'review_note': '保留 #1，缩短 #2，补回 #3 原声画念咒',
            'approved_cuts': approved,
            'excluded_cuts': excluded,
        }
        prefs = build_preferences_from_approval(packet, approval, restore_events=details['restore_events'])
        pref_path = default_preferences_path(self.handoff_id_path)
        pref_ref = save_preferences(pref_path, prefs)
        self.assertEqual(pref_path, self.root / 'fine-edit' / 'silence-preferences.json')

        # Auto-discover preferences from French sibling language!
        loaded_path, loaded_prefs = load_course_preferences(self.handoff_fr, self.handoff_fr_path)
        self.assertEqual(loaded_path, pref_path)
        self.assertEqual(loaded_prefs['policy'], PREFERENCES_POLICY)

        # Apply Indonesian preferences to French cuts (different lengths on same slots!)
        fr_groups = [
            {'cue_id': 's1-c1', 'frames': [100, 620]},
            {'cue_id': 's1-c2', 'frames': [900, 1500]},
            {'cue_id': 's1-c3', 'frames': [2000, 2600]},
            {'cue_id': 's1-c4', 'frames': [3500, 3900]},
        ]
        fr_cuts = [[620, 900], [1500, 2000], [2600, 3500]]
        snap_fr = {'tracks': {'video': [{'track': 1, 'start': 0, 'end': 5000, 'src': 0, 'path': str(self.root / 'seg01_fr.mp4')}]}}
        annotated_fr = annotate_cut_slots(
            fr_cuts, rough_groups=fr_groups, snapshot=snap_fr,
            handoff=self.handoff_fr, source_reference=self.source_ref_id,
        )
        res_cuts, res_excl, actions = apply_preferences_to_cuts(annotated_fr, loaded_prefs)
        # Cut #1 excluded by keep rule; Cut #2 trimmed by (50, 80) -> [1550, 1920]; Cut #3 excluded by shared_restore_events
        self.assertEqual(res_cuts, [[1550, 1920]])
        self.assertEqual([e['number'] for e in res_excl], [1, 3])
        self.assertEqual(len(actions), 3)

        # Validate auto-approval using course-silence-preferences-auto
        pkt_path = self.root / 'fr-packet.json'
        obs.atomic(pkt_path, {'policy': GATE_POLICY})
        pkt_ref = record(pkt_path)
        fr_auto_approval = {
            'policy': APPROVAL_POLICY,
            'handoff_id': 'handoff-fr-1',
            'marked_fingerprint': 'fp-marked-fr',
            'comparison_packet': pkt_ref,
            'comparison_packet_sha256': pkt_ref['sha256'],
            'preferences_ref': pref_ref,
            'approved_by_human': True,
            'reviewed_by': 'test-reviewer',
            'review_note': '自动套用印尼语偏好',
            'source': 'course-silence-preferences-auto',
            'proposed_cut_count': 3,
            'approved_cut_count': 1,
            'approved_cuts': res_cuts,
            'excluded_cuts': res_excl,
        }
        val_approved, val_excluded = validate_human_silence_approval(
            fr_auto_approval,
            handoff_id='handoff-fr-1',
            marked_fingerprint='fp-marked-fr',
            packet_ref=pkt_ref,
            proposed_cuts=fr_cuts,
            course_binding=course_preference_binding(self.handoff_fr),
        )
        self.assertEqual(val_approved, [[1550, 1920]])
        self.assertEqual([e['number'] for e in val_excluded], [1, 3])

        # Safety: reject cut outside proposed_cuts even in auto-approval!
        bad_approval = {**fr_auto_approval, 'approved_cuts': [[1499, 1920]]}
        with self.assertRaisesRegex(ValueError, '未在 5.5 计划中'):
            validate_human_silence_approval(
                bad_approval,
                handoff_id='handoff-fr-1',
                marked_fingerprint='fp-marked-fr',
                packet_ref=pkt_ref,
                proposed_cuts=fr_cuts,
                course_binding=course_preference_binding(self.handoff_fr),
            )

        # Safety: reject mismatched course binding!
        wrong_binding = {**self.course_binding, 'shared_plan_sha256': 'other-course-sha'}
        with self.assertRaisesRegex(ValueError, '其他课程或不同版本'):
            validate_preferences(loaded_prefs, expected_binding=wrong_binding)

    def test_explicit_restore_cut_flag(self):
        annotated = [{
            'number': 1, 'frames': [100, 400], 'slot': 's5-c45 -> s5-c46',
            'ordinal': 5, 'source_frames': [110, 410], 'rough_frames': [183642, 183942],
        }]
        packet = {'proposed_cuts': [[100, 400]], 'cut_items': annotated}
        timeline = Mock()
        timeline.GetMarkers.return_value = {100: {'color': 'Blue', 'duration': 300}}
        timeline.GetItemListInTrack.return_value = [_mock_clip(100, 400, CLIP_COLOR)]
        approved, excluded, details = read_approved_cuts_from_timeline(
            timeline, packet, restore_cuts=['1:chanting'], return_details=True,
        )
        self.assertEqual(approved, [])
        self.assertEqual(excluded[0]['reason'], 'explicit-restore-cut:chanting')
        self.assertEqual(details['restore_events'][0]['rough_frames'], [183642, 183942])
        self.assertEqual(details['restore_events'][0]['kind'], 'chanting')
