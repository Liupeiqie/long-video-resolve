"""Source-frame fixtures only: no real course, SDK session, or listening claims."""
import copy
import unittest
from unittest.mock import patch
from course_plan import make_edit
from resolve_course import auxiliary_scene_ranges
from aux_media import asset_lists
from test_speech_junctions import scenario, mock_artifact


class AudienceInterpretationTests(unittest.TestCase):
    def compile(self, shots=None, decision=None):
        m,s,d,c = scenario('response')
        with patch('speech_junctions.artifact', side_effect=mock_artifact):
            edit,caps = make_edit(m, shots or s, decision or d, c)
        return edit,caps

    def test_lecturer_voice_over_audience_stays_in_base_picture(self):
        shots=[dict(start=0,end=350,**{'class':'audience'}),
               dict(start=350,end=1000,**{'class':'lecturer'})]
        edit,_=self.compile(shots)
        self.assertEqual(edit['retained'][0],[0,350,0,1])
        self.assertEqual(auxiliary_scene_ranges({'shots':shots},edit),[])

    def test_interpreter_only_audience_is_extracted_and_removed_with_audio(self):
        shots=[dict(start=0,end=400,**{'class':'lecturer'}),
               dict(start=400,end=600,**{'class':'audience'}),
               dict(start=600,end=1000,**{'class':'lecturer'})]
        edit,_=self.compile(shots)
        self.assertEqual(edit['deleted'],[[400,600]])
        self.assertFalse(any(a<600 and 400<b for a,b,_,_ in edit['retained']))
        self.assertEqual(auxiliary_scene_ranges({'shots':shots},edit),[(400,600,2)])

    def test_crossing_shot_is_split_at_audio_boundaries_not_scene_edges(self):
        shots=[dict(start=0,end=1000,**{'class':'audience'})]
        edit,_=self.compile(shots)
        self.assertEqual(edit['retained'],[[0,400,0,1],[600,1000,400,1]])
        expected=auxiliary_scene_ranges({'shots':shots},edit)
        self.assertEqual(expected,[(400,600,2)])
        assets,_=asset_lists(expected,[])
        self.assertEqual(assets[0]['source_frames'],[400,600])

    def test_no_interpretation_extracts_no_audience_but_keeps_insert(self):
        m,s,d,c=scenario('response')
        for turn in d['turns']:
            turn.update(action='keep',speaker='lecturer',actual_speakers=['lecturer'],purpose='speech')
        d['speech_junctions']=[]
        shots=[dict(start=0,end=600,**{'class':'audience'}),
               dict(start=600,end=1000,**{'class':'insert'})]
        edit,_=self.compile(shots,d)
        self.assertEqual(edit['confirmed_interpretation_ranges'],[])
        self.assertEqual(edit['deleted'],[])
        self.assertEqual(auxiliary_scene_ranges({'shots':shots},edit),[(600,1000,1)])
        self.assertTrue(all(track==1 for *_,track in edit['retained']))

    def test_scene_hints_do_not_confirm_interpretation(self):
        scenes={'shots':[dict(start=0,end=1000,**{'class':'audience'})],
                'interpretation_hints':[{'source_frames':[0,1000]}]}
        self.assertEqual(auxiliary_scene_ranges(scenes,{'confirmed_interpretation_ranges':[]}),[])
        with self.assertRaisesRegex(ValueError,'重新编译'):
            auxiliary_scene_ranges(scenes,{'deleted':[[0,1000]]})

    def test_protected_reaction_between_interpretation_parts_survives_whole(self):
        for purpose in ('interaction','laughter','applause'):
            with self.subTest(purpose=purpose):
                m,s,d,c=scenario('response')
                first=copy.deepcopy(d['turns'][2]);first['end']=450
                reaction=copy.deepcopy(d['turns'][1]);reaction.update(start=450,end=500,purpose=purpose)
                second=copy.deepcopy(first);second.update(start=500,end=600)
                d['turns']=d['turns'][:2]+[first,reaction,second,d['turns'][-1]]
                template=d['speech_junctions'][0]
                d['speech_junctions']=[{**template,'delete_range':[a,b],
                                      'actual_substantive_end_frame':a} for a,b in ((400,450),(500,600))]
                def proof(bundle,ref,kind):
                    # Only the fixture adapter supplies evidence; there is no audio access.
                    record=mock_artifact(bundle,ref,kind)
                    if kind=='human_audio_review':
                        # check() processes the two source-frame deletes in order.
                        record['actual_substantive_end_frame']=next(boundaries)
                    return record
                boundaries=iter((400,500))
                # Each cut uses a distinct evidence reference, as real cached artifacts do.
                for i,j in enumerate(d['speech_junctions']):
                    j['listening_ref']=f'listen-{i}'
                shots=[dict(start=0,end=1000,**{'class':'audience'})]
                with patch('speech_junctions.artifact',side_effect=proof):
                    edit,_=make_edit(m,shots,d,c)
                self.assertEqual(edit['deleted'],[[400,450],[500,600]])
                self.assertIn([450,500,400,1],edit['retained'])
                self.assertEqual(auxiliary_scene_ranges({'shots':shots},edit),[(400,450,2),(500,600,2)])

    def test_unresolved_turn_is_not_an_extraction_authority(self):
        m,s,d,c=scenario('response')
        d['turns'][2].update(action='review',conflict=True)
        edit,_=make_edit(m,[dict(start=0,end=1000,**{'class':'audience'})],d,c)
        self.assertEqual(edit['confirmed_interpretation_ranges'],[])
        self.assertEqual(edit['deleted'],[])

    def test_complete_applause_cannot_be_cut_as_interpretation(self):
        from speech_junctions import check
        _,_,d,_=scenario('response')
        d['turns'][2]['purpose']='applause'
        with self.assertRaisesRegex(ValueError,'不得切断'):
            check([],d['turns'],[[400,600]],d)

    def test_sdk_three_axis_copies_one_then_writes_exact_selected_av(self):
        from argparse import Namespace
        from contextlib import ExitStack
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        import resolve_course as rc
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            m={'root':tmp,'source':{'frames':1000,'rate':'50','path':'fixture.mov'},
               'timelines':{'01':'original','03':'auxiliary'}}
            scenes={'course_sha256':'course-hash','shots':[{'start':0,'end':1000,'class':'audience'}]}
            edit={'course_sha256':'course-hash','scenes_sha256':'scenes-hash',
                  'confirmed_interpretation_ranges':[[400,600]]}
            original,target,pool,media,project,manager=[Mock() for _ in range(6)]
            original.DuplicateTimeline.return_value=target
            inherited=[Mock(),Mock(),Mock()]
            def override(name,**kw):
                return stack.enter_context(patch('resolve_course.'+name,**kw))
            override('load',side_effect=lambda path:{'course':m,'scenes':scenes,'edit':edit}[str(path)])
            override('sha',side_effect=lambda path:str(path)+'-hash')
            override('check_source',return_value=[])
            override('course_run_directory',return_value=Path(tmp))
            override('sdk_manager',return_value=manager)
            override('require_writable')
            override('setup',return_value=(project,pool,Mock()))
            override('get_media',return_value=media)
            override('get_timeline',side_effect=lambda p,title: original if title=='original' else None)
            override('verify_display')
            verify=override('verify')
            stored_markers={}
            override('markers',side_effect=lambda t:dict(stored_markers))
            override('add_marker',side_effect=lambda t,f,r:stored_markers.update({f:r}))
            override('all_items',side_effect=lambda t,kind:[(1,inherited[{'video':0,'audio':1,'subtitle':2}[kind]])])
            append=override('append')
            override('save_current')
            stack.enter_context(patch('resolve_revision.collect',return_value={'timeline_id':'new03'}))
            result=rc.apply(Namespace(course='course',scenes='scenes',edit='edit',stage='03',save_only=True),lock_held=True)
            original.DuplicateTimeline.assert_called_once_with('auxiliary（写入中）')
            target.DeleteClips.assert_called_once_with([inherited[2],inherited[0],inherited[1]],False)
            append.assert_called_once_with(target,pool,media,[[400,600,0,2]])
            self.assertEqual(result['snapshot']['timeline_id'],'new03')
            self.assertTrue(any(call.args[1]==[[400,600,0,2]] and call.args[5] is True
                                for call in verify.call_args_list if len(call.args)>5))

    def test_subsecond_audience_track_move_does_not_change_deletion_rule(self):
        from short_shots import trim_kind
        for track in (1,2):
            self.assertEqual(trim_kind({'output_range':[0,20],'rows':[{'track':track}]},
                                      {'class':'audience'},50),'incidental_under_three_seconds')

    def test_adjacent_interpretation_and_scene_do_not_overlap(self):
        scenes={'shots':[{'start':0,'end':400,'class':'audience'},
                         {'start':400,'end':600,'class':'lecturer'},
                         {'start':600,'end':1000,'class':'audience'}]}
        self.assertEqual(auxiliary_scene_ranges(scenes,{'confirmed_interpretation_ranges':[[400,600]]}),[])


if __name__=='__main__':
    unittest.main()
