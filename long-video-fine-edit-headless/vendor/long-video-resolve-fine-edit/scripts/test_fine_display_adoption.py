"""Current display bytes reach the same process axis; no live SDK or acoustic calls."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

FINE=Path(__file__).resolve().parent
sys.path[:0]=[str(FINE),str(FINE.parents[1]/'long-video-resolve/scripts')]
import fine_edit as f
from course_plan import frame_cues, load
from fine_subtitle_display import POLICY
from fine_subtitle_display import prepare_display
from fine_subtitle_pauses import DETECTOR, SCHEMA
from resolve_revision import fingerprint
from subtitles import Cue,serialize


class DisplayAdoptionTests(unittest.TestCase):
    def fixture(self, root):
        video=root/'return.mp4';video.write_bytes(b'synthetic media identity, never decoded')
        old=[Cue('1',120,1000,('target one','原文一')),Cue('2',2520,3520,('target two','原文二'))]
        new=[Cue('1',120,2520,old[0].lines),old[1]]
        raw=root/'acoustic.srt';raw.write_bytes(serialize(old))
        shown=root/'display-v4.srt';shown.write_bytes(serialize(new))
        legacy=root/'process.srt';legacy.write_bytes(serialize(old))
        rows=[{'ordinal':1,'range':[0,100],'media':f.record(video),'cuts':[],
               'caption_ids':{'1':'1','2':'2'},'display':f.record(shown),'acoustic':f.record(raw),
               'display_policy':POLICY}]
        snapshot={'project_id':'project','timeline_id':'timeline','name':'过程','settings':{'timelineFrameRate':'25'},
                  'track_meta':{},'start':0,'end':100,'markers':{},'sources':{},
                  'tracks':{'video':[],'audio':[],'subtitle':[
                      {'start':a,'end':b,'track':1,'src':None,'path':None,'name':'\n'.join(c.lines)}
                      for a,b,c in frame_cues(old,25,100)]}}
        snapshot['fingerprint']=fingerprint(snapshot)
        previous={'handoff_id':'handoff','project_id':'project','timeline_id':'timeline','timeline':'过程',
                  'fingerprint':snapshot['fingerprint'],'adopted_srt':f.record(legacy),'main_frames':100,
                  'rate':'25','placements':[{k:v for k,v in rows[0].items() if k not in ('display','acoustic','display_policy')}]}
        f.adopt(root/'process.json',previous)
        shared=root/'shared.json';f.adopt(shared,{'rate':'25'})
        handoff={'shared_plan':f.record(shared),'handoff_id':'handoff','language':'蒙语','binding':{'project_id':'project'}}
        course={'root':str(root),'course':'课程【标题】','content':'演讲','source':{'rate':'25'},'timelines':{'02':'粗剪'}}
        return old,new,rows,snapshot,previous,handoff,course

    def test_content_addressing_preserves_legacy_and_reuses_identical_bytes(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);legacy=root/'process.srt';legacy.write_bytes(b'legacy bytes')
            first=f.process_caption(root,b'new version one')
            self.assertEqual(f.process_caption(root,b'new version one'),first)
            second=f.process_caption(root,b'new version two')
            self.assertNotEqual(first,second)
            self.assertEqual(legacy.read_bytes(),b'legacy bytes')
            self.assertEqual(first.read_bytes(),b'new version one')

    def alignment_fixture(self,root):
        old,new,rows,before,previous,handoff,course=self.fixture(root)
        segment={'ordinal':1,'video':rows[0]['media'],'srt':rows[0]['acoustic'],'video_frames':100,'video_rate':'25'}
        handoff['segments']=[segment]
        f.adopt(root/'alignment.json',{'handoff_id':'handoff','segments':[{
            'basis':{'ordinal':1,'video':segment['video'],'srt':segment['srt']},
            'aligned':rows[0]['acoustic'],'evidence':{'output_timing':'raw-acoustic','display_policy_applied':False}}]})
        pause=root/'pauses.json';f.adopt(pause,{'synthetic':True})
        return old,new,handoff,course,pause

    def test_alignment_to_placements_uses_v4_from_raw_without_changing_old_display(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);old,new,handoff,course,pause=self.alignment_fixture(root)
            legacy=root/'align/01/display-v3-acoustic-gaps.srt';legacy.parent.mkdir(parents=True)
            legacy.write_bytes(serialize(old));original=legacy.read_bytes()
            stack.enter_context(patch('fine_subtitle_display.prepare_pause_evidence',
                return_value=(pause,{'schema':SCHEMA,'detector':DETECTOR,'audio_duration_ms':4000,
                    'audio_frames':64000,'sample_rate':16000,'silence_intervals_samples':[]})))
            stack.enter_context(patch.object(f,'run_alignment_tool',side_effect=AssertionError('no acoustic rerun')))
            first=prepare_display(root,handoff);self.assertEqual(prepare_display(root,handoff),first)
            shown=load(first);self.assertEqual(shown['policy'],POLICY)
            self.assertEqual(Path(shown['segments'][0]['display']['path']).read_bytes(),serialize(new))
            self.assertEqual(Path(shown['segments'][0]['acoustic']['path']).read_bytes(),serialize(old))
            self.assertEqual(legacy.read_bytes(),original)
            scan=root/'scenes/01/scan.json';f.adopt(scan,{'synthetic':True})
            f.adopt(scan.parent/'scan-receipt.json',{'basis':{'handoff_id':'handoff','video':handoff['segments'][0]['video'],
                                                   'identity':f.identity(Path(handoff['segments'][0]['video']['path']))},
                                                   'scan':f.record(scan)})
            source={'frames':100,'rate':'25','path':handoff['segments'][0]['video']['path']}
            stack.enter_context(patch.object(f,'reviewed_scenes',return_value=(source,[])))
            fps,rows,captions,end=f.placements(root,handoff,course)
            self.assertEqual(serialize(captions),serialize(new));self.assertEqual(rows[0]['display_policy'],POLICY)
            self.assertEqual(end,100);self.assertEqual(fps,Fraction(25))

    def test_old_display_cannot_be_adopted_as_raw_a_second_time(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);old,new,handoff,course,pause=self.alignment_fixture(root)
            legacy=root/'display-v3-acoustic-gaps.srt';legacy.write_bytes(serialize(old))
            alignment=load(root/'alignment.json');alignment['segments'][0]['aligned']=f.record(legacy)
            (root/'alignment.json').write_text(__import__('json').dumps(alignment))
            with patch('fine_subtitle_display.prepare_pause_evidence',side_effect=AssertionError('must reject before pause scan')):
                with self.assertRaisesRegex(ValueError,'显示版不能再次'):
                    prepare_display(root,handoff)

    def test_unchanged_axis_updates_only_subtitle_ends_and_preserves_old_receipts(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);old,new,rows,before,previous,handoff,course=self.fixture(root)
            original=(root/'process.srt').read_bytes();manager=Mock();manager.SaveProject.return_value=True
            stack.enter_context(patch.object(f,'placements',return_value=(Fraction(25),rows,new,100)))
            stack.enter_context(patch.object(f,'collect',return_value=before))
            stack.enter_context(patch.object(f,'box',return_value='dependencies'))
            def delta(change,*args):
                self.assertEqual(change['before']['tracks']['video'],change['after']['tracks']['video'])
                self.assertEqual(change['before']['tracks']['audio'],change['after']['tracks']['audio'])
                self.assertEqual(change['before']['markers'],change['after']['markers'])
                self.assertTrue(all(op.get('kind')=='subtitle' if op['op']!='delete' else
                                    all(i['kind']=='subtitle' for i in op['items']) for op in change['operations']))
                return change['after']
            apply=stack.enter_context(patch('timeline_delta.apply',side_effect=delta))
            path=f.refresh_process_display(root,handoff,course,manager,Mock(),Mock(),previous)
            updated=load(path)
            self.assertEqual(updated['display_policy'],POLICY)
            self.assertNotEqual(updated['adopted_srt']['path'],previous['adopted_srt']['path'])
            self.assertEqual(Path(updated['adopted_srt']['path']).read_bytes(),serialize(new))
            self.assertEqual((root/'process.srt').read_bytes(),original)
            self.assertEqual(len(list((root/'process-receipts').glob('*.json'))),2)
            apply.assert_called_once();manager.SaveProject.assert_called_once()
            with patch.object(f,'collect',side_effect=AssertionError('same adopted display does not rewrite')):
                self.assertEqual(f.refresh_process_display(root,handoff,course,manager,Mock(),Mock(),updated),path)
            self.assertEqual(apply.call_count,1)

    def test_later_fine_edit_is_pending_with_both_versions_and_no_writes(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);old,new,rows,before,previous,handoff,course=self.fixture(root)
            original=(root/'process.json').read_bytes();changed=deepcopy(before)
            changed['end']=99;changed['fingerprint']=fingerprint(changed)
            stack.enter_context(patch.object(f,'placements',return_value=(Fraction(25),rows,new,100)))
            stack.enter_context(patch.object(f,'collect',return_value=changed))
            write=stack.enter_context(patch('timeline_delta.apply',side_effect=AssertionError('do not overwrite edited process')))
            result=f.refresh_process_display(root,handoff,course,Mock(),Mock(),Mock(),previous)
            self.assertEqual(result['status'],'pending-display-mapping')
            self.assertEqual(result['timeline_id'],'timeline');self.assertEqual(result['resume_stage'],'assemble')
            self.assertIn('previous_srt',result);self.assertIn('requested_srt',result)
            self.assertEqual((root/'process.json').read_bytes(),original);write.assert_not_called()

    def test_saved_delta_can_resume_after_save_failure_without_replanning(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);old,new,rows,before,previous,handoff,course=self.fixture(root)
            manager=Mock();manager.SaveProject.side_effect=[False,True]
            stack.enter_context(patch.object(f,'placements',return_value=(Fraction(25),rows,new,100)))
            collect=stack.enter_context(patch.object(f,'collect',return_value=before))
            stack.enter_context(patch.object(f,'box',return_value='dependencies'))
            apply=stack.enter_context(patch('timeline_delta.apply',side_effect=lambda change,*args:change['after']))
            with self.assertRaisesRegex(ValueError,'保存失败'):
                f.refresh_process_display(root,handoff,course,manager,Mock(),Mock(),previous)
            self.assertEqual(load(root/'process.json'),previous)
            result=f.refresh_process_display(root,handoff,course,manager,Mock(),Mock(),previous)
            self.assertEqual(load(result)['display_policy'],POLICY)
            self.assertEqual(collect.call_count,1);self.assertEqual(apply.call_count,2)

    def test_fresh_assemble_imports_current_content_path_instead_of_old_process_srt(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);old,new,rows,before,previous,handoff,course=self.fixture(root)
            (root/'source-reference.json').write_text('{}')
            stack.enter_context(patch('fine_source_reference.checked',return_value={'pieces':[],'original':{'segments':{}}}))
            stack.enter_context(patch('fine_source_reference.comparison_clips',return_value=[]))
            (root/'process.json').unlink();original=(root/'process.srt').read_bytes();handoff['audience']=[]
            manager,project,current,pool=Mock(),Mock(),Mock(),Mock()
            manager.SaveProject.return_value=True;project.GetUniqueId.return_value='project'
            project.GetMediaPool.return_value=pool;pool.CreateEmptyTimeline.return_value=current
            current.GetTrackCount.return_value=1
            stack.enter_context(patch.object(f,'sdk_lock',return_value=nullcontext()))
            stack.enter_context(patch.object(f,'activate',return_value=(manager,project)))
            stack.enter_context(patch.object(f,'process_title',return_value='过程'))
            stack.enter_context(patch.object(f,'compatible_process_titles',return_value={'过程'}))
            stack.enter_context(patch.object(f,'get_timeline',side_effect=lambda project,name:Mock() if name=='粗剪' else None))
            stack.enter_context(patch.object(f,'placements',return_value=(Fraction(25),rows,new,100)))
            stack.enter_context(patch.object(f,'box',return_value='language-folder'))
            stack.enter_context(patch.object(f,'get_media',return_value=Mock()))
            internal=stack.enter_context(patch.object(f,'internal_media',return_value='current-subtitle-media'))
            captions=stack.enter_context(patch.object(f,'captions_in'))
            stack.enter_context(patch.object(f,'append_media',return_value=[Mock()]))
            stack.enter_context(patch.object(f,'check_process'))
            stack.enter_context(patch.object(f,'collect',return_value=before))
            path=f.assemble(root,handoff,course)
            imported=Path(internal.call_args.args[2])
            self.assertEqual(imported.read_bytes(),serialize(new))
            self.assertEqual(imported.parent,root/'subtitle-cache')
            self.assertNotEqual(imported,root/'process.srt')
            self.assertEqual(captions.call_args.args[2],'current-subtitle-media')
            self.assertEqual(load(path)['display_policy'],POLICY)
            self.assertEqual((root/'process.srt').read_bytes(),original)


if __name__=='__main__':
    unittest.main()
