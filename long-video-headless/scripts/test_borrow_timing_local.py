"""Local timing repair uses existing evidence and never touches media or SDK."""
from copy import deepcopy
import unittest

from borrow_timing import planned_rate_windows


class LocalBorrowTimingTests(unittest.TestCase):
    def rows(self):
        # Synthetic one unit per second, not a real language-rate profile.
        return [dict(cue_ids=['a'],start_ms=0,units=1,rate=60),
                dict(cue_ids=['b'],start_ms=2200,units=2,rate=60),
                dict(cue_ids=['c'],start_ms=4000,units=1,rate=60)]

    def guard(self,calls,failure=None):
        def check(i,start,old,proposal):
            calls.append((i,start,old,proposal))
            return failure
        return check

    def proposal(self,start=1900):
        return {'2':{'start_ms':start,'available_picture_ms':[1800,2500],
                     'evidence':'synthetic verified same-speaker voiced picture'}}

    def test_ordinary_overflow_automatically_reaches_guard_without_required_gap(self):
        rows=self.rows();before=deepcopy(rows);calls=[]
        starts,used,warnings=planned_rate_windows(rows,{}, {},{0},7000,self.guard(calls),auto=True)
        self.assertEqual(starts,[0,2000,4000]);self.assertEqual(warnings,[])
        self.assertEqual([(i,a,b) for i,a,b,_ in calls],[(1,2000,2200)])
        self.assertEqual([x['group'] for x in used],['2']);self.assertEqual(rows,before)

    def test_ordinary_overflow_consumes_explicit_proposal_without_required_gap(self):
        calls=[]
        starts,used,warnings=planned_rate_windows(self.rows(),{},self.proposal(),{0},7000,self.guard(calls))
        self.assertEqual(starts,[0,1900,4000]);self.assertEqual(warnings,[])
        self.assertEqual(used[0]['to_ms'],1900);self.assertEqual(len(calls),1)

    def test_fitting_groups_ignore_proposals_and_never_call_guard(self):
        rows=self.rows();rows[2]['start_ms']=4600;before=deepcopy(rows);calls=[]
        starts,used,warnings=planned_rate_windows(rows,{},self.proposal(),{0},7000,self.guard(calls),auto=True)
        self.assertEqual(starts,[0,2200,4600]);self.assertEqual((used,warnings,calls),([],[],[]))
        self.assertEqual(rows,before)

    def test_ordinary_last_group_can_borrow_before_video_end(self):
        calls=[]
        starts,used,warnings=planned_rate_windows(self.rows()[:2],{}, {},{0},4000,self.guard(calls),auto=True)
        self.assertEqual(starts,[0,2000]);self.assertEqual(warnings,[])
        self.assertEqual(used[0]['group'],'2');self.assertEqual(len(calls),1)

    def test_last_group_cannot_designate_gap_even_if_it_already_fits(self):
        calls=[];rows=self.rows();rows[2]['start_ms']=4600
        starts,used,warnings=planned_rate_windows(rows,{2:100},{},{0},7000,self.guard(calls),auto=True)
        self.assertEqual(starts,[0,2200,4600]);self.assertEqual(used,[])
        self.assertEqual(warnings[0]['code'],'invalid_gap_seam');self.assertEqual(calls,[])

    def test_missing_proposal_is_distinct_from_impossible_local_window(self):
        calls=[]
        starts,used,warnings=planned_rate_windows(self.rows(),{}, {},{0},7000,self.guard(calls))
        self.assertEqual(warnings[0]['code'],'borrow_missing')
        self.assertEqual(warnings[0]['failure_kind'],'missing_proposal_evidence')
        self.assertEqual((starts,used,calls),([0,2200,4000],[],[]))

    def test_no_room_never_moves_previous_normal_group_or_changes_rate(self):
        rows=self.rows()[:2];rows[0]['units']=2;before=deepcopy(rows);calls=[]
        starts,used,warnings=planned_rate_windows(rows,{}, {},{0},3500,self.guard(calls),auto=True)
        self.assertEqual(warnings[0]['code'],'borrow_insufficient')
        self.assertEqual(warnings[0]['available_duration_ms'],1500)
        self.assertEqual(warnings[0]['required_duration_ms'],2000)
        self.assertEqual((starts,used,calls),([0,2200],[],[]));self.assertEqual(rows,before)

    def test_prior_required_gap_remains_a_constraint(self):
        calls=[]
        _,used,warnings=planned_rate_windows(self.rows()[:2],{0:1200},{},{0},4000,self.guard(calls),auto=True)
        self.assertEqual(warnings[0]['code'],'borrow_insufficient');self.assertEqual(used,[])
        self.assertEqual(calls,[])

    def test_invalid_later_proposal_never_moves_a_group_backwards(self):
        calls=[]
        starts,used,warnings=planned_rate_windows(self.rows(),{},self.proposal(2300),{0},7000,self.guard(calls),auto=True)
        self.assertEqual(warnings[0]['code'],'borrow_invalid')
        self.assertEqual((starts,used,calls),([0,2200,4000],[],[]))

    def test_fixed_original_start_remains_at_its_frame_even_if_guard_would_allow_it(self):
        calls=[]
        starts,used,warnings=planned_rate_windows(self.rows(),{},{},{0,2200},7000,self.guard(calls),auto=True)
        self.assertEqual(warnings[0]['code'],'borrow_unsafe')
        self.assertEqual(warnings[0]['failure_kind'],'fixed_boundary')
        self.assertEqual(warnings[0]['blocked_by_points_ms'],[2200])
        self.assertEqual((starts,used,calls),([0,2200,4000],[],[]))

    def test_forward_candidate_cannot_cross_an_earlier_hard_point(self):
        calls=[]
        starts,used,warnings=planned_rate_windows(self.rows(),{},{},{0,2100},7000,self.guard(calls),auto=True)
        self.assertEqual(warnings[0]['blocked_by_points_ms'],[2100])
        self.assertEqual((starts,used,calls),([0,2200,4000],[],[]))

    def test_future_hard_point_limits_end_without_moving_next_group(self):
        rows=self.rows();rows[2]['start_ms']=5000;calls=[]
        starts,_,warnings=planned_rate_windows(rows,{},{},{0,4000},7000,self.guard(calls),auto=True)
        self.assertEqual(starts,[0,2000,5000]);self.assertEqual(warnings,[])
        self.assertEqual([(i,a,b) for i,a,b,_ in calls],[(1,2000,2200)])

    def test_existing_audiovisual_guard_still_rejects_unverified_candidate(self):
        calls=[]
        reason='缺少已核准的同一说话人实际发声证据'
        starts,used,warnings=planned_rate_windows(self.rows(),{},{},{0},7000,self.guard(calls,reason),auto=True)
        self.assertEqual(warnings[0]['code'],'borrow_unsafe');self.assertEqual(warnings[0]['reason'],reason)
        self.assertEqual((starts,used),([0,2200,4000],[]));self.assertEqual(len(calls),1)


if __name__=='__main__':unittest.main()
