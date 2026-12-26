# coding: utf-8
"""Offline regression for failed SDK reads and native marker intent protection."""
import copy
import unittest
from unittest.mock import Mock, patch
from resolve_course import all_items, add_marker, markers
from resolve_revision import collect, marker_check
from anchor_review import collect_snapshot
from resolve_safety import check_marker_delete, protected_marker_ids, USER_PREFIX, COLORS


class Timeline:
    def __init__(self, result):self.result=result
    def GetTrackCount(self,kind):return 1
    def GetItemListInTrack(self,*a):return self.result
    def GetUniqueId(self):return 't'
    def GetName(self):return 'timeline'
    def GetStartFrame(self):return 0
    def GetEndFrame(self):return 100
    def GetSetting(self,k):return '50'
    def GetMarkers(self):return {}
    def GetTrackName(self,*a):return 'track'
    def GetTrackSubType(self,*a):return 'stereo'


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.project=Mock();self.project.GetUniqueId.return_value='p';self.project.GetName.return_value='project'
        self.marker={'color':'Cream','duration':1,'name':'user mark','note':'verbatim','customData':''}
    def test_empty_list_is_a_successful_empty_track(self):
        self.assertEqual(all_items(Timeline([]),'video'),[])
        self.assertEqual(collect(self.project,Timeline([]))['tracks'],{'video':[],'audio':[],'subtitle':[]})
    def test_none_or_invalid_track_results_never_become_empty(self):
        for value in (None,{},(),[None]):
            for kind in ('video','audio','subtitle'):
                with self.subTest(value=value,kind=kind),self.assertRaisesRegex(ValueError,'sdk_read_failed'):
                    all_items(Timeline(value),kind)
    def test_track_count_failure_is_not_zero_tracks(self):
        for value in (None,-1,True,'1'):
            t=Timeline([]);t.GetTrackCount=lambda *_:value
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,'track_count'):all_items(t,'video')
    def test_both_snapshot_entrypoints_reject_unreadable_tracks(self):
        t=Timeline(None);self.project.GetCurrentTimeline.return_value=t
        resolve=Mock();resolve.GetProjectManager.return_value.GetCurrentProject.return_value=self.project
        with self.assertRaisesRegex(ValueError,'track_items'):collect(self.project,t)
        with patch('resolve_course.sdk',return_value=resolve),self.assertRaisesRegex(ValueError,'track_items'):collect_snapshot()
    def test_unreadable_markers_are_not_an_empty_marker_set(self):
        t=Timeline([]);t.GetMarkers=lambda:None
        with self.assertRaisesRegex(ValueError,'markers'):markers(t)
        with self.assertRaisesRegex(ValueError,'markers'):collect(self.project,t)
    def test_new_write_rejects_white_and_accepts_native_cream(self):
        t=Mock();t.AddMarker.return_value=True
        for bad in ('White','Orange'):
            with self.subTest(color=bad),self.assertRaisesRegex(ValueError,'unsupported_resolve_color'):
                add_marker(t,10,dict(self.marker,color=bad))
        t.AddMarker.assert_not_called();add_marker(t,10,self.marker);t.AddMarker.assert_called_once()
        self.assertIn('Cream',COLORS)
    def test_user_metadata_protects_any_native_color_without_a_frame_list(self):
        for color in ('Cream','Blue','Green'):
            m=dict(self.marker,color=color,customData='{"purpose":"user_requested"}')
            self.assertEqual(protected_marker_ids({'10':m},{}),{'10'})
            with self.subTest(color=color),self.assertRaisesRegex(ValueError,'protected_marker'):check_marker_delete(10,m,{})
    def test_stable_user_prefix_and_explicit_intent_are_protected(self):
        for m,p in [(dict(self.marker,customData=USER_PREFIX+'event'),{}),
                    (self.marker,{'marker_intents':{'10':{'purpose':'user_requested','evidence_ref':'user-review'}}}),
                    (self.marker,{'preserve_marker_ids':[10]})]:
            with self.subTest(marker=m,plan=p),self.assertRaisesRegex(ValueError,'protected_marker'):check_marker_delete(10,m,p)
    def test_unclassified_cream_cannot_be_deleted_or_archived(self):
        with self.assertRaisesRegex(ValueError,'intent_unresolved'):check_marker_delete(10,self.marker,{})
        plan={'archive_feedback_marker_ids':[10],'feedback_marker_ids':[10],
              'feedback':[{'marker_frame':10,'status':'resolved','evidence_ref':'review'}]}
        with self.assertRaisesRegex(ValueError,'intent_unresolved'):
            marker_check({'markers':{'10':self.marker}},{'markers':{}},plan,[[10,11]])
    def test_feedback_cream_is_not_blanket_protected(self):
        p={'marker_intents':{'10':{'purpose':'feedback','evidence_ref':'user-review'}}}
        self.assertEqual(protected_marker_ids({'10':self.marker},p),set());check_marker_delete(10,self.marker,p)
        # Intact unclassified Cream needs no forced relabeling or write.
        marker_check({'markers':{'10':self.marker}},{'markers':{'10':copy.deepcopy(self.marker)}},{},[])
    def test_generic_permission_cannot_override_user_marker(self):
        m=dict(self.marker,customData='{"user_protected":true}')
        p={'allowed_marker_ids':[10],'marker_intents':{'10':{'purpose':'feedback','evidence_ref':'review'}}}
        with self.assertRaisesRegex(ValueError,'protected_marker'):check_marker_delete(10,m,p)
        changed=dict(m,note='changed')
        with self.assertRaisesRegex(ValueError,'protected_marker'):marker_check({'markers':{'10':m}},{'markers':{'10':changed}},p,[])
    def test_historical_white_is_protected_but_never_sent_to_sdk(self):
        m=dict(self.marker,color='White');self.assertEqual(protected_marker_ids({'10':m},{}),{'10'})
        with self.assertRaisesRegex(ValueError,'protected_marker'):check_marker_delete(10,m,{})


if __name__=='__main__':unittest.main()
