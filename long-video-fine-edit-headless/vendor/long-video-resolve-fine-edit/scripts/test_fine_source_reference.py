"""Synthetic, offline content mapping; does not claim listening or live Resolve verification."""
from pathlib import Path
from tempfile import TemporaryDirectory
from copy import deepcopy
import unittest

import fine_silence  # Shared module search path used by the real local entry.
import fine_source_reference as f
from course_plan import load
from delivery_plan import adopt, record
from scene_detection import identity


def fixture(root, language='希伯来语', kind='waiting', frame_sync=True):
    original=root/'original.mov'
    if not original.exists():original.write_bytes(b'synthetic original media')
    video=root/'return.mov'
    if not video.exists():video.write_bytes(b'synthetic localized media')
    course={'source':{'path':str(original.resolve()),'identity':identity(original),'rate':'25','frames':300}}
    course_path=root/'course.json';adopt(course_path,course)
    shared=root/'shared.json';adopt(shared,{'binding':{'project_id':'p'},'rate':'25','frames':100,'segments':[{'ordinal':1,'frames':[0,100],'video':str(original)}]})
    adopt(root/'verified-exports/01.json',{'status':'file-checks-passed','binding':{'project_id':'p'},'ordinal':1,'frames':[0,100],'video':record(original)})
    adopt(root/'return-tasks.json',{'fixture':{'task_id':'task1','language':language,'ordinal':1,'binding':{'project_id':'p'},
          'base_sha256':record(original)['sha256'],'proofread_project_id':'proof1'}})
    edit=root/'edit.json';adopt(edit,{'course_sha256':record(course_path)['sha256'],'frames':100,'retained':[[100,200,0,1]]})
    handoff={'handoff_id':'h','language':language,'language_code':'he','status':'ready','binding':{'project_id':'p'},
             'course':record(course_path),'shared_plan':record(shared),'inserts':[],
             'segments':[{'ordinal':1,'task_id':'task1','frames':[0,100],'video':record(video),'video_rate':'25','video_frames':100}]}
    original=f.original_basis(handoff,course)
    row={'id':'part-1','ordinal':1,'source_frames':[0,100],'rough_frames':[0,100],
         'return_frames':[0,100],'kind':kind,'frame_sync':frame_sync,
         'anchors':[{'source_frame':0,'rough_frame':0,'return_frame':0},
                    {'source_frame':100,'rough_frame':100,'return_frame':100}]}
    proof={'handoff_id':'h','language':language,'original':original,'video':handoff['segments'][0]['video'],
           'source_frames':row['source_frames'],'return_frames':row['return_frames'],'kind':kind,
           'method':'local_source_return_review','original_picture_checked':True,'original_audio_checked':True,
           'return_picture_checked':True,'return_audio_checked':True,'frame_sync_verified':frame_sync,
           'evidence':'Synthetic offline fixture, not real listening.','return_preserved':True}
    proof_path=root/'piece-evidence.json';adopt(proof_path,proof);row['evidence']=record(proof_path)
    review={'handoff_id':'h','language':language,'original':original,'rough_edit':record(edit),'pieces':[row],'events':[]}
    if kind in f.NATIVE_EVENTS:review['events']=[{**deepcopy(row),'event_id':'native-event','return_preserved':True}]
    review_path=root/'source-review.json';adopt(review_path,review)
    return handoff,course,review_path


class SourceReference(unittest.TestCase):
    def test_each_language_uses_original_source_not_return_copy(self):
        for lang in ('希伯来语','蒙语','法语'):
            with self.subTest(language=lang),TemporaryDirectory() as tmp:
                root=Path(tmp);h,c,r=fixture(root,lang);path=f.prepare(root,h,c,r);ref=f.checked(path,h,c)
                clips=f.comparison_clips(ref,h,__import__('fractions').Fraction(25))
                self.assertEqual(clips[0]['path'],c['source']['path']);self.assertEqual(clips[0]['src'],0)
                self.assertNotEqual(clips[0]['path'],h['segments'][0]['video']['path'])
                snap={'tracks':{'video':[{'track':1,'path':h['segments'][0]['video']['path'],'src':0,'start':1000,'end':1100}]}}
                self.assertEqual(f.classify(ref,h,snap,1010,1030)['status'],'confirmed-empty-wait')

    def test_all_events_protected_even_if_actual_return_audio_is_silent(self):
        for kind in sorted(f.EVENTS):
            with self.subTest(kind=kind),TemporaryDirectory() as tmp:
                root=Path(tmp);h,c,r=fixture(root,kind=kind);ref=f.checked(f.prepare(root,h,c,r),h,c)
                snapshot={'tracks':{'video':[{'track':1,'path':h['segments'][0]['video']['path'],'src':0,'start':0,'end':100}]}}
                self.assertEqual(f.classify(ref,h,snapshot,10,30)['status'],'protected')

    def test_non_linear_timing_is_seek_only_never_stretched(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=fixture(root,frame_sync=False)
            review=load(r);review['pieces'][0]['return_frames']=[0,80];review['pieces'][0]['anchors'][1]['return_frame']=80
            proof=load(root/'piece-evidence.json');proof['return_frames']=[0,80]
            (root/'piece-evidence.json').write_text(__import__('json').dumps(proof))
            review['pieces'][0]['evidence']=record(root/'piece-evidence.json');r.write_text(__import__('json').dumps(review))
            ref=f.checked(f.prepare(root,h,c,r),h,c)
            self.assertEqual(f.comparison_clips(ref,h,__import__('fractions').Fraction(25)),[])
            self.assertEqual(ref['pending'][0]['return_frames'],[80,100])
            snapshot={'tracks':{'video':[{'track':1,'path':h['segments'][0]['video']['path'],'src':0,'start':0,'end':100}]}}
            self.assertEqual(f.classify(ref,h,snapshot,85,95)['status'],'pending')
            self.assertEqual(f.classify(ref,h,snapshot,5,20)['status'],'confirmed-empty-wait')

    def test_mapping_follows_current_return_source_frames_after_ripple(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=fixture(root);ref=f.checked(f.prepare(root,h,c,r),h,c)
            snapshot={'tracks':{'video':[{'track':1,'path':h['segments'][0]['video']['path'],'src':50,'start':10,'end':60}]}}
            result=f.classify(ref,h,snapshot,20,30)
            self.assertEqual(result['contexts'][0]['return_frames'],[60,70])

    def test_missing_evidence_wrong_rough_chain_and_tampering_rejected(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=fixture(root);review=load(r)
            for key,value in [('rough_frames',[1,99]),('anchors',[]),('evidence',{'path':'missing','sha256':'bad'})]:
                bad=deepcopy(review);bad['pieces'][0][key]=value;p=root/'bad.json';p.write_text(__import__('json').dumps(bad))
                with self.subTest(key=key),self.assertRaises((ValueError,FileNotFoundError)):f.prepare(root,h,c,p)
            path=f.prepare(root,h,c,r);data=load(path);data['coverage_complete']=False;path.write_text(__import__('json').dumps(data))
            with self.assertRaises(ValueError):f.checked(path,h,c)
            Path(c['source']['path']).write_bytes(b'changed original')
            with self.assertRaises(ValueError):f.prepare(root,h,c,r,publish=False)

    def test_missing_native_event_goes_to_restoration_queue_and_protects_join(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=fixture(root,kind='chanting');data=load(r)
            data['events'][0].update(return_preserved=False,restore_components=['audio'],audio_source_frames=[0,100])
            proof_path=root/'piece-evidence.json';proof=load(proof_path);proof.update(return_preserved=False,restore_components=['audio'],audio_source_frames=[0,100],source_audio_content_checked=True,
                         unrelated_source_speech_excluded=True,audio_boundary_evidence='Offline fixture: complete chanting only')
            proof_path.write_text(__import__('json').dumps(proof))
            data['events'][0]['evidence']=data['pieces'][0]['evidence']=record(proof_path)
            r.write_text(__import__('json').dumps(data));ref=f.checked(f.prepare(root,h,c,r),h,c)
            self.assertEqual(ref['restoration_required'][0]['event_id'],'native-event')
            snapshot={'tracks':{'video':[{'track':1,'path':h['segments'][0]['video']['path'],'src':0,'start':0,'end':100}]}}
            self.assertEqual(f.classify(ref,h,snapshot,10,30)['status'],'protected')

    def test_extracted_insert_zero_length_anchor_protected_before_delete(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=fixture(root);h['inserts']=[{'event_id':'ppt','source_frames':[200,220],'before':{'frame':100}}]
            review=load(r);event={'event_id':'ppt','kind':'insert','ordinal':1,'source_frames':[200,220],
                  'rough_frames':[100,100],'return_frames':[100,100],'return_preserved':False,'restore_components':['video'],
                  'anchors':[{'source_frame':200,'rough_frame':100,'return_frame':100},
                             {'source_frame':220,'rough_frame':100,'return_frame':100}]}
            proof=load(root/'piece-evidence.json');proof.update(source_frames=[200,220],return_frames=[100,100],kind='insert',return_preserved=False,restore_components=['video'])
            ep=root/'insert-evidence.json';adopt(ep,proof);event['evidence']=record(ep)
            review['events']=[event];r.write_text(__import__('json').dumps(review))
            ref=f.checked(f.prepare(root,h,c,r),h,c)
            snapshot={'tracks':{'video':[{'track':1,'path':h['segments'][0]['video']['path'],'src':0,'start':0,'end':100}]}}
            self.assertEqual(f.classify(ref,h,snapshot,80,100)['status'],'protected')
            self.assertEqual(len(ref['restoration_required']),1)

    def test_new_local_evidence_is_versioned_without_touching_existing_process(self):
        from delivery_plan import bound_file
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=fixture(root);ref=f.prepare(root,h,c,r);old=record(ref)
            process=root/'process.json';process.write_text('existing timeline receipt sentinel')
            data=load(r);proof_path=root/'piece-evidence.json';proof=load(proof_path);proof['evidence']='Additional offline local context'
            proof_path.write_text(__import__('json').dumps(proof));data['pieces'][0]['evidence']=record(proof_path)
            r.write_text(__import__('json').dumps(data));f.prepare(root,h,c,r)
            self.assertEqual(process.read_text(),'existing timeline receipt sentinel')
            self.assertEqual(len(list((root/'source-reference-history').glob('*.json'))),1)
            with self.assertRaises(ValueError):bound_file(old)
            f.checked(ref,h,c)

    def test_assembly_places_original_native_clips_in_comparison_tracks(self):
        from unittest.mock import Mock,patch
        from contextlib import nullcontext
        from fractions import Fraction
        import fine_edit as edit
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,c,r=fixture(root);f.prepare(root,h,c,r)
            c.update(course='测试课程',content='演讲',timelines={'02':'二号'});h['audience']=[]
            manager=Mock();project=Mock();project.GetUniqueId.return_value='p'
            current=Mock();current.GetTrackCount.return_value=0;pool=project.GetMediaPool.return_value
            pool.CreateEmptyTimeline.return_value=current
            sample=Mock();calls=[]
            def append(pool,media,spans,kind,track):
                calls.append((media,spans,kind,track));return [Mock() for _ in spans]
            rows=[{'ordinal':1,'range':[0,100],'media':h['segments'][0]['video'],'cuts':[],'caption_ids':{},'display':h['segments'][0]['video'],'acoustic':h['segments'][0]['video']}]
            with patch.object(edit,'sdk_lock',return_value=nullcontext()),patch.object(edit,'activate',return_value=(manager,project)),\
                 patch.object(edit,'get_timeline',side_effect=lambda p,name:sample if name=='二号' else None),\
                 patch.object(edit,'placements',return_value=(Fraction(25),rows,[],100)),\
                 patch.object(edit,'get_media',side_effect=lambda p,f,path:str(path)),\
                 patch.object(edit,'internal_media',side_effect=lambda p,f,path:str(path)),\
                 patch.object(edit,'append_media',side_effect=append),patch.object(edit,'box',return_value=Mock()),patch.object(edit,'captions_in'),\
                 patch.object(edit,'check_process'),patch.object(edit,'collect',return_value={'timeline_id':'t','fingerprint':'offline'}):
                result=edit.assemble(root,h,c)
            self.assertTrue(all(media==c['source']['path'] for media,_,_,track in calls if track==2))
            self.assertEqual([spans for _,spans,_,track in calls if track==2],[[(0,100,0)],[(0,100,0)]])
            self.assertEqual(load(result)['source_reference'],record(root/'source-reference.json'))

    def test_missing_original_stops_assembly_before_sdk(self):
        from unittest.mock import patch
        from fine_edit import assemble
        with TemporaryDirectory() as tmp,patch('fine_edit.sdk_lock') as sdk:
            with self.assertRaisesRegex(ValueError,'组装前'):assemble(Path(tmp),{'language':'希伯来语'},{})
            sdk.assert_not_called()

if __name__=='__main__':unittest.main()
