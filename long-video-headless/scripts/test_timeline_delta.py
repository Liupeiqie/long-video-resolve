"""Synthetic SDK objects only; no Resolve connection, media export or network."""
import copy
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from course_plan import delivery_name, language_label
from resolve_revision import fingerprint
from resolve_course import auxiliary_layout, auxiliary_spans, verify
from timeline_delta import plan, state, signature, reconcile, progress_states, deletion_plan, replacement_plan, apply
from aux_media import insert_catalog, asset_lists


def row(a,b,src=None,track=1,path='/fixture/source.mov'):
    return {'start':a,'end':b,'src':a if src is None else src,'track':track,'path':path,
            'name':Path(path).name,'audio_links':[[a,b]],
            'channel_mapping':{'track_mapping':{'1':{'channel_idx':[1,2],'mute':False}}}}


def snapshot():
    value={'schema':2,'provenance':'resolve-sdk-live','project_id':'p','project_name':'fixture',
           'timeline_id':'t','name':'adopted','start':0,'end':600,'markers':{},'sources':{},
           'settings':{'timelineFrameRate':'25'},
           'track_meta':{'video':[{'index':1}], 'audio':[{'index':1,'subtype':'stereo'}], 'subtitle':[{'index':1}]},
           'tracks':{'video':[row(0,200),row(200,400),row(400,600)],
                     'audio':[row(0,200),row(200,400),row(400,600)],'subtitle':[]}}
    value['fingerprint']=fingerprint(value)
    return value


class Item:
    counter=0
    def __init__(self,kind,value):
        Item.counter+=1; self.ident=str(Item.counter); self.kind=kind; self.row=copy.deepcopy(value)
    def GetUniqueId(self): return self.ident
    def GetStart(self): return self.row['start']
    def GetEnd(self): return self.row['end']
    def GetLeftOffset(self): return self.row['src']
    def GetName(self): return self.row['name']
    def GetMediaPoolItem(self): return Mock(**{'GetClipProperty.return_value':self.row['path']})


class Timeline:
    def __init__(self,before):
        self.before=copy.deepcopy(before);self.items={k:[Item(k,r) for r in before['tracks'][k]] for k in ('video','audio','subtitle')}
        self.markers=copy.deepcopy(before['markers']);self.deleted=[];self.moves=[];self.lose_move=False
    def DeleteClips(self,clips,ripple):
        assert ripple is False
        for item in clips: self.items[item.kind].remove(item);self.deleted.append(item.ident)
        return True
    def MoveItems(self,clips,position,linked):
        for item in clips:
            self.moves.append(item.ident); width=item.row['end']-item.row['start']
            item.row.update(start=position['startFrame'],end=position['startFrame']+width)
        if self.lose_move: self.lose_move=False;raise RuntimeError('simulated lost SDK response')
        return True
    def SetClipsLinked(self,clips,linked):
        for item in clips:
            if item.kind=='video':item.row['audio_links']=[[item.row['start'],item.row['end']]]
        return True
    def DeleteMarkerAtFrame(self,f): self.markers.pop(str(f));return True
    def collect(self,*_):
        value=copy.deepcopy(self.before);value['tracks']={k:[copy.deepcopy(i.row) for i in values] for k,values in self.items.items()}
        value['markers']=copy.deepcopy(self.markers)
        value['end']=max([r['end'] for k in ('video','audio') for r in value['tracks'][k]],default=0)
        value['fingerprint']=fingerprint(value);return value


class Pool:
    def __init__(self,timeline):self.timeline=timeline;self.added=[]
    def SetCurrentFolder(self,folder): return True
    def AppendToTimeline(self,infos):
        out=[]
        for info in infos:
            kind='video' if info['mediaType']==1 else 'audio';a=info['recordFrame'];n=info['endFrame']-info['startFrame']
            item=Item(kind,row(a,a+n,info['startFrame'],info['trackIndex'],info['mediaPoolItem']))
            self.timeline.items[kind].append(item);out.append(item);self.added.append(item.ident)
        return out


class LocalDeltaTests(unittest.TestCase):
    def fixture(self):
        before=snapshot();change=deletion_plan(before,[[220,260]],[]);return before,change
    def test_only_intersecting_clips_are_rebuilt(self):
        before,change=self.fixture();removed=change['operations'][0]['items']
        self.assertEqual({r['old'][0] for r in removed},{200})
        self.assertEqual(len(removed),2)
        self.assertEqual(change['after']['end'],560)
        self.assertEqual([r['src'] for r in change['after']['tracks']['video']],[0,200,260,400])
        self.assertTrue(any(o['op']=='move' and o['old'][0]==400 for o in change['operations']))
    def test_initial_and_last_uncertain_operation_reconcile_without_replay(self):
        before,change=self.fixture();states=progress_states(change)
        actual=copy.deepcopy(before);first=change['operations'][0]
        for r in first['items']:
            actual['tracks'][r['kind']]=[q for q in actual['tracks'][r['kind']] if list(signature(r['kind'],q))!=r['old']]
        self.assertEqual(reconcile(change,actual,0),1)
        actual['tracks']['video'][0]['src']=9
        with self.assertRaisesRegex(ValueError,'现场不符'): reconcile(change,actual,0)
    def test_deletion_intersecting_protected_marker_is_rejected(self):
        before=snapshot();before['markers']={'230':{'duration':1}};before['fingerprint']=fingerprint(before)
        with self.assertRaisesRegex(ValueError,'标记'): deletion_plan(before,[[220,260]],[])
    def test_live_snapshot_is_reused_for_structure_check_without_sdk_calls(self):
        before=snapshot();timeline=Mock()
        verify(timeline,[[0,200,0,1],[200,400,200,1],[400,600,400,1]],'/fixture/source.mov',[],Fraction(25),duration=600,snapshot=before)
        self.assertEqual(timeline.mock_calls,[])
        before['tracks']['audio'][0]['channel_mapping']['track_mapping']['1']['mute']=True
        with self.assertRaisesRegex(ValueError,'L/R'):verify(timeline,[[0,200,0,1],[200,400,200,1],[400,600,400,1]],'/fixture/source.mov',[],Fraction(25),snapshot=before)


class AssetsAndNamesTests(unittest.TestCase):
    def test_compact_axis_has_no_gaps_and_preserves_source_and_stereo_responsibility(self):
        entries=auxiliary_layout([(100,150,2),(500,560,1),(900,910,2)])
        self.assertEqual([r['axis03_frames'] for r in entries],[[0,50],[50,110],[110,120]])
        self.assertEqual([r['asset_id'] for r in entries],['观众001','中插001','观众002'])
        self.assertEqual(auxiliary_spans([(100,150,2),(500,560,1)]),[[100,150,0,2],[500,560,50,1]])
    def test_one_naming_rule_for_every_language_and_single_or_multiple_segments(self):
        manifest={'course':'大学【讲座】','content':'演讲1'}
        self.assertEqual(delivery_name(manifest,ordinal=1,extension='.mov'),'大学【讲座】演讲1-01.mov')
        self.assertEqual(delivery_name(manifest,ordinal=1,language='蒙古语',extension='.mp4'),'大学【讲座】演讲1-01_蒙语.mp4')
        self.assertEqual(delivery_name(manifest,asset='中插001',extension='.mov'),'大学【讲座】演讲1-中插001_原声.mov')
        with self.assertRaisesRegex(ValueError,'共用素材'):delivery_name(manifest,asset='中插001',language='法语')
    def test_retained_insert_produces_replace_range_on_final_02_not_a_seam(self):
        scenes={'shots':[{'start':100,'end':150,'class':'insert'}]}
        edit={'confirmed_interpretation_ranges':[], 'retained':[[100,150,30,1]]}
        choice={'event_id':'scene-insert-100-150','mode':'replace','confirmed':True,'reason':'fixture','evidence_ref':'proof'}
        catalog,boundaries=insert_catalog(scenes,edit,[{'id':'a','start':0,'end':30},{'id':'b','start':80,'end':100}],{'insert_actions':[choice]})
        self.assertEqual(boundaries[0]['timeline_range'],[30,80]);self.assertEqual(boundaries[0]['asset_frames'],[0,50])
        self.assertEqual(boundaries[0]['before'],{'frame':30,'cue_id':'a'})
        self.assertEqual(catalog[0]['axis03_frames'],[0,50])
    def test_keep_does_not_request_duplicate_insertion_and_missing_choice_is_not_assumed(self):
        scenes={'shots':[{'start':100,'end':150,'class':'insert'}]};edit={'confirmed_interpretation_ranges':[],'retained':[[100,150,0,1]]}
        choice={'event_id':'scene-insert-100-150','mode':'keep','confirmed':True,'reason':'fixture','evidence_ref':'proof'}
        self.assertEqual(insert_catalog(scenes,edit,[],{'insert_actions':[choice]})[1],[])
        with self.assertRaisesRegex(ValueError,'逐项'):insert_catalog(scenes,edit,[],{})
        choice['mode']='insert'
        with self.assertRaisesRegex(ValueError,'已明确抽出'):insert_catalog(scenes,edit,[],{'insert_actions':[choice]})


class ReplaceTests(unittest.TestCase):
    def entry(self,components=None,frames=None):
        return {'event_id':'middle','frame':200,'end':400,'asset_frames':frames or [0,200],
                'components':components or ['video','audio'],'media':{'path':'/fixture/中插001.mov'}}
    def test_retained_insert_replaced_in_place_without_duplicate_or_length_change(self):
        before=snapshot();change=replacement_plan(before,[self.entry()]);after=change['after']
        self.assertEqual(after['end'],600)
        self.assertEqual([(r['start'],r['end']) for r in after['tracks']['video']],[(0,200),(200,400),(400,600)])
        self.assertEqual(after['tracks']['video'][1]['path'],str(Path('/fixture/中插001.mov').resolve()))
        self.assertEqual(after['tracks']['audio'][1]['path'],str(Path('/fixture/中插001.mov').resolve()))
        self.assertEqual(progress_states(change)[-1],state(after))
    def test_picture_only_keeps_original_audio_and_rejects_borrowing_frames(self):
        before=snapshot();change=replacement_plan(before,[self.entry(['video'])])
        self.assertEqual(change['after']['tracks']['audio'],before['tracks']['audio'])
        with self.assertRaisesRegex(ValueError,'等长'):replacement_plan(before,[self.entry(['video'],[0,180])])
    def test_original_av_duration_change_shifts_all_downstream_content(self):
        before=snapshot();before['tracks']['subtitle']=[dict(start=450,end=500,name='原字不动',track=1,src=None,path=None)]
        before['markers']={'500':{'duration':1,'name':'anchor'}}
        after=replacement_plan(before,[self.entry(frames=[0,180])])['after']
        self.assertEqual(after['end'],580);self.assertEqual(after['tracks']['subtitle'][0]['start'],430)
        self.assertIn('480',after['markers']);self.assertEqual(after['tracks']['audio'][-1]['src'],400)
    def test_av_replacement_does_not_silently_destroy_final_subtitles(self):
        before=snapshot();before['tracks']['subtitle']=[dict(start=220,end=260,name='must keep',track=1,src=None,path=None)]
        with self.assertRaisesRegex(ValueError,'字幕归属'):replacement_plan(before,[self.entry()])
    def test_insert_mode_adds_space_and_shifts_following_content(self):
        before=snapshot();entry=self.entry(frames=[0,50]);entry['end']=entry['frame']
        after=replacement_plan(before,[entry])['after']
        self.assertEqual(after['end'],650)
        self.assertEqual([(r['start'],r['end']) for r in after['tracks']['video']],[(0,200),(200,250),(250,450),(450,650)])


class SDKEntryRegression(unittest.TestCase):
    def test_anchor_apply_returns_fresh_post_snapshot_without_requiring_user_listening(self):
        from contextlib import ExitStack
        from argparse import Namespace
        import resolve_course as rc
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);caption=root/'caption.srt';caption.write_bytes(b'')
            m={'root':tmp,'content':'演讲','project':'fixture','source':{'path':'/fixture/source.mov','rate':'25','frames':1000},
               'timelines':{'01':'one','02':'two'}}
            scenes={'course_sha256':'course-hash','shots':[{'start':0,'end':1000,'class':'lecturer'}]}
            edit={'course_sha256':'course-hash','scenes_sha256':'scenes-hash','srt_sha256':'caption-hash','retained':[[0,1000,0,1]],'frames':1000}
            before={'timeline_id':'two-id','project_id':'p'}
            scope={'operation':'anchors','deleted_ranges':[],'anchors':[]}
            plan={'edit_sha256':'edit-hash','anchors':[]}
            values={'course':m,'scenes':scenes,'edit':edit,'snapshot':before,'scope':scope,'anchors':plan}
            project=Mock();project.GetUniqueId.return_value='p';project.GetName.return_value='fixture'
            manager=Mock();manager.GetCurrentProject.return_value=project
            target=Mock();target.GetUniqueId.return_value='two-id';original=Mock()
            def mock(name,**kw):return stack.enter_context(patch('resolve_course.'+name,**kw))
            mock('load',side_effect=lambda path:values[str(path)]);mock('sha',side_effect=lambda path:'caption-hash' if Path(path)==caption else str(path)+'-hash')
            mock('check_source',return_value=[]);mock('parse',return_value=Namespace(cues=[]))
            mock('course_run_directory',return_value=root);mock('sdk_manager',return_value=manager)
            mock('require_writable');mock('save_current');mock('setup',return_value=(project,Mock(),Mock()))
            mock('get_media');mock('get_timeline',side_effect=lambda p,title:original if title=='one' else target)
            mock('verify');mock('verify_display');mock('markers',return_value={})
            stack.enter_context(patch('resolve_revision.preflight',return_value={'ready_for_live_edit':True}))
            stack.enter_context(patch('resolve_revision.assert_latest'))
            stack.enter_context(patch('resolve_revision.read_live',return_value=before))
            post={'project_id':'p','timeline_id':'two-id','post_write':True}
            stack.enter_context(patch('resolve_revision.collect',return_value=post))
            stack.enter_context(patch('resolve_revision.validate',return_value={'mechanical_structure_pass':True}))
            result=rc.apply(Namespace(course='course',scenes='scenes',edit='edit',caption=caption,stage='anchors',
                                     anchors='anchors',snapshot='snapshot',revision_plan='scope',save_only=True),lock_held=True)
            self.assertEqual(result['snapshot'],post)

    def test_picture_only_replacement_does_not_split_unaffected_audio_or_comparison_track(self):
        before=snapshot();before['tracks']['audio']=[row(0,600)]
        before['tracks']['video'] += [row(0,600,track=2)]
        entry={'event_id':'middle','frame':200,'end':400,'asset_frames':[0,200],
               'components':['video'],'media':{'path':'/fixture/insert.mov'}}
        after=replacement_plan(before,[entry])['after']
        self.assertEqual(after['tracks']['audio'],before['tracks']['audio'])
        self.assertEqual([r for r in after['tracks']['video'] if r['track']==2],[row(0,600,track=2)])

    def test_partial_retained_insert_uses_local_asset_offsets_and_never_reinserts_deleted_translation(self):
        scenes={'shots':[{'start':100,'end':200,'class':'insert'}]}
        edit={'confirmed_interpretation_ranges':[],'retained':[[100,140,0,1],[160,200,40,1]]}
        choice={'event_id':'scene-insert-100-200','mode':'replace','confirmed':True,'reason':'fixture','evidence_ref':'proof','components':['video']}
        catalog,restore=insert_catalog(scenes,edit,[],{'insert_actions':[choice]})
        self.assertEqual([r['asset_frames'] for r in restore],[[0,40],[60,100]])
        self.assertEqual([r['timeline_range'] for r in restore],[[0,40],[40,80]])
        self.assertEqual(len(catalog),1)
        scenes_out,assets=asset_lists([[100,200,1]],restore)
        self.assertEqual(assets[0]['asset_id'],assets[1]['asset_id'])


if __name__=='__main__':unittest.main()
