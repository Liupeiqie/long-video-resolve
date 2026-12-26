"""Production failure regressions using synthetic media and offline upload clients."""
from copy import deepcopy
from contextlib import ExitStack
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import media_engine as me
import delivery_plan as dp
from course_plan import sha
from course_workflow import write
from resolve_revision import fingerprint
from subtitles import Cue, serialize
from test_p0_media_engine import _synth_mov
import test_batch_and_heygen_upload as upload_fixtures
from test_batch_and_heygen_upload import _FakeHeyGenV3Client
from heygen_api_upload import HeyGenV3Client, HeyGenApiError, execute_intent_upload


class BoundedExportTests(unittest.TestCase):
    def test_audio_read_helpers_still_accept_audio_only_wav(self):
        with TemporaryDirectory() as td:
            audio=Path(td)/'audio.wav'
            me.ffmpeg(['-f','lavfi','-i','aevalsrc=0.2*sin(2*PI*440*t)|0.2*sin(2*PI*880*t):s=48000:d=2',
                       '-c:a','pcm_f32le',audio])
            self.assertEqual(me.audio_at(audio,25,5,25).shape,(9600,2))
            self.assertEqual(me._decode_full_pcm(audio).shape,(96000,2))

    def test_small_ranges_do_not_decode_entire_long_source(self):
        with TemporaryDirectory() as td,patch.dict(os.environ,{'LV_DISABLE_HW_DECODE':'1'}):
            root=Path(td);raw=root/'raw.mov';source=root/'source.mov';_synth_mov(raw,duration=12)
            me.ffmpeg(['-i',raw,'-c:v','libx264','-g','25','-keyint_min','25','-sc_threshold','0','-c:a','copy',source])
            original=me.ffmpeg;stats=[]
            def traced(args,**kw):
                kw['capture_output']=True
                result=original(['-v','debug',*args],**kw)
                text=result.stderr.decode(errors='replace')
                stats.extend(int(n) for n in re.findall(r'Input stream #\d+:\d+ \(video\): .*?; (\d+) frames decoded;',text))
                return result
            for index,span in enumerate([(10,35),(200,225)]):
                target=root/f'out{index}.mp4'
                with patch.object(me,'ffmpeg',side_effect=traced):
                    me.encode(source,[span],25,target,preview=True)
                self.assertEqual(me.verify(source,target,[span],25)['frames'],25)
            self.assertEqual(len(stats),2)
            self.assertTrue(all(25<=n<200 for n in stats),stats)

    def test_multispan_seek_maps_caption_input_and_preserves_source_text(self):
        with TemporaryDirectory() as td:
            root=Path(td);source=root/'source.mov';_synth_mov(source,duration=20)
            caption=root/'zh.srt';caption.write_bytes(serialize([
                Cue('1',0,1000,('你好。  ',)),Cue('2',1000,3000,('原文标点！',))]))
            original=caption.read_bytes();target=root/'out.mp4'
            me._caption_preflight(caption,root)
            me.encode(source,[(150,175),(350,400)],25,target,caption=caption,preview=True)
            self.assertEqual(me.verify(source,target,[(150,175),(350,400)],25,caption=caption)['frames'],75)
            self.assertEqual(caption.read_bytes(),original)

    def test_selected_absolute_streams_match_filters(self):
        info={'streams':[
            {'index':0,'codec_type':'video','disposition':{'attached_pic':1}},
            {'index':2,'codec_type':'audio','channels':1,'disposition':{}},
            {'index':4,'codec_type':'video','time_base':'1/60000','start_pts':0,'start_time':'0'},
            {'index':5,'codec_type':'audio','sample_rate':'48000','channels':2,'time_base':'1/48000',
             'start_time':'0','disposition':{'default':1}}]}
        inputs,graph,n=me._bounded_inputs_graph('source.mov',[(600,660)],Fraction(60000,1001),info)
        self.assertEqual(n,1);self.assertIn('-ss',inputs);self.assertIn('-t',inputs)
        self.assertIn('[0:4]',graph[0]);self.assertIn('[0:5]',graph[1])
        self.assertIn('pts,600600,659659',graph[0])

    def test_bounded_ntsc_with_nonzero_origin_and_distinct_stereo(self):
        with TemporaryDirectory() as td:
            root=Path(td);raw=root/'raw.mov';source=root/'offset.mov'
            _synth_mov(raw,duration=6,fps='60000/1001',stereo_diff=True)
            me.ffmpeg(['-i',raw,'-map','0:v:0','-map','0:a:0','-c','copy','-output_ts_offset','5',source])
            target=root/'out.mp4';spans=[(90,140),(230,280)]
            me.encode(source,spans,Fraction(60000,1001),target,preview=True)
            self.assertEqual(me.verify(source,target,spans,Fraction(60000,1001))['frames'],100)

    @unittest.skipUnless(sys.platform=='darwin','VideoToolbox preview path')
    def test_41_ntsc_aac_parts_are_complete_with_one_and_six_workers(self):
        with TemporaryDirectory() as td:
            root=Path(td);raw=root/'raw.mov';source=root/'aac.mp4';rate=Fraction(60000,1001)
            _synth_mov(raw,duration=38,fps=str(rate))
            me.ffmpeg(['-i',raw,'-c:v','copy','-c:a','aac',source])
            spans=[(418,2200)]
            for workers in (1,6):
                target=root/f'{workers}.mp4'
                me._encode_preview_parallel(source,spans,rate,target,max_part_seconds=.75,workers=workers)
                checks=me.verify(source,target,me._preview_spans(spans,rate,.75),rate)
                self.assertEqual(checks['frames'],1782);self.assertEqual(checks['boundary_frames'],82)
                packets=json.loads(subprocess.check_output([me._ffprobe_bin(),'-v','error',
                    '-select_streams','v:0','-show_packets','-show_entries','packet=pts','-of','json',str(target)]))['packets']
                self.assertTrue(all(int(b['pts'])-int(a['pts'])==1001 for a,b in zip(packets,packets[1:])))

    def test_validation_error_never_triggers_another_full_encode(self):
        with TemporaryDirectory() as td:
            run=Path(td);source=run/'source.mov';_synth_mov(source,duration=2)
            chinese=run/'zh.srt';chinese.write_bytes(serialize([Cue('1',0,1000,('文。',))]))
            binding={'project_id':'p','timeline_id':'t','fingerprint':'f'}
            actual={'fingerprint':'f','end':2000}
            with patch.object(me,'context',return_value=({'source':{'path':str(source),'rate':'25'}},{},{},actual,chinese,binding)), \
                 patch.object(me,'read_live',return_value=actual),patch.object(me,'spans_for',return_value=[(0,2000)]), \
                 patch.object(me,'_caption_preflight'),patch.object(me,'_encode_preview_parallel'), \
                 patch.object(me,'verify',side_effect=ValueError('Embedded subtitle differs')), \
                 patch.object(me,'encode') as encode,patch.object(me.sys,'platform','darwin'):
                with self.assertRaisesRegex(ValueError,'Embedded subtitle differs'):me.preview(None,run)
                encode.assert_not_called()


class SubtitleProtectionTests(unittest.TestCase):
    def test_nine_frame_recitation_overhang_merges_without_borrowing_protected_time(self):
        from batch_merge import run_batch_merge
        from test_20261215_gates_120s_chanting_layout import _build_minimal_verified_run
        cues = [Cue('1130', 4050800, 4060000, ('前句。',)),
                Cue('1131', 4064920, 4067080, ('经常念莲花生大士的心咒',)),
                Cue('1132', 4067080, 4069680, ('嗡啊吽班匝格热巴玛色德吽',))]
        with TemporaryDirectory() as td:
            root = Path(td)
            course, _, run, source, _ = _build_minimal_verified_run(
                root, frames=204000, rate='50', custom_cues=cues)
            write(run/'scope.json', {'turns': [{'start': 203345, 'end': 203484, 'action': 'keep',
                                               'purpose': 'mantra', 'protected': True}]})
            before = (sha(source), sha(run/'scope.json'))
            roles = {cue.id: 'lecturer' for cue in cues}
            write(root/'review.json', {'merge_constraints': {'speakers_by_cue': roles}})
            teams = []
            for code, counts in [('mn', (110, 48, 20)), ('it', (150, 55, 20))]:
                target = root/f'{code}.srt'
                target.write_bytes(serialize([Cue(c.id, c.start, c.end, ('a' * n,))
                                              for c, n in zip(cues, counts)]))
                teams.append({'code': code, 'srt_path': str(target)})
            write(root/'teams.json', teams)
            result = run_batch_merge(course, run, root/'review.json', teams_manifest=root/'teams.json',
                                     checkpoints_confirmed=True, workers=1)
            self.assertEqual(result['ready_count'], 2, result)
            master = dp.load(run/'batch-merge/chinese-master-groups.json')
            self.assertEqual([g['cue_ids'] for g in master['groups']], [['1130', '1131'], ['1132']])
            self.assertEqual(master['groups'][0]['end_ms'], 4066900)
            self.assertEqual(master['groups'][1]['start_ms'], 4067080)
            for entry in result['languages']:
                receipt = dp.load(entry['merge_path'])
                self.assertLessEqual(receipt['groups'][0]['frames'][1], 203345)
                self.assertEqual(receipt['groups'][1]['frames'][0], 203354)
                self.assertEqual(receipt['rate_adjustment_summary']['forced_fit_for_fine_edit'], 0)
            self.assertEqual(before, (sha(source), sha(run/'scope.json')))

    def test_recitation_neighbours_require_short_minor_overlap_and_a_main_cue(self):
        cues = [{'start': 0, 'end': 100}, {'start': 100, 'end': 170}, {'start': 170, 'end': 260}]
        turn = {'start': 91, 'end': 179, 'action': 'keep', 'purpose': 'mantra', 'protected': True}
        self.assertEqual(self.boundaries([turn], cues), ([91, 100, 170, 179], [(91, 100), (170, 179)]))
        for start in (50, 75):
            self.assertEqual(self.boundaries([dict(turn, start=start, end=170)], cues), ([0, 100, 170], []))
        short = [{'start': 82, 'end': 100}, cues[1]]
        self.assertEqual(self.boundaries([dict(turn, end=170)], short), ([82, 100, 170], []))
        self.assertEqual(self.boundaries([dict(turn, end=109)], cues), ([0, 100, 170], []))

    def boundaries(self,turns,cues):
        with TemporaryDirectory() as td:
            run=Path(td);write(run/'scope.json',{'turns':turns});write(run/'anchor-report.json',{})
            before=(run/'scope.json').read_bytes()
            result=dp.subtitle_boundaries(run,{'deleted':[]},{'markers':{},'tracks':{'subtitle':cues}},[])
            self.assertEqual((run/'scope.json').read_bytes(),before)
            return result

    def test_subtitled_recitation_keeps_all_uncovered_protected_fragments(self):
        turns=[{'start':20,'end':70,'action':'keep','purpose':'mantra','protected':True}]
        points,ranges=self.boundaries(turns,[{'start':10,'end':40},{'start':50,'end':60}])
        self.assertEqual(ranges,[(40,50),(60,70)])
        self.assertEqual(points,[10,40,50,60,70])

    def test_fragmented_recitation_inside_one_atomic_cue_has_no_internal_fixed_point(self):
        turns=[{'start':a,'end':b,'action':'keep','purpose':'tibetan_recitation','protected':True}
               for a,b in [(20,30),(40,50),(70,90)]]
        self.assertEqual(self.boundaries(turns,[{'start':10,'end':100}]),([10,100],[]))

    def test_laughter_and_review_are_not_dropped_due_to_one_frame_overlap(self):
        for purpose,action in [('laughter','keep'),('unknown','review')]:
            turns=[{'start':39,'end':70,'action':action,'purpose':purpose,'protected':True}]
            self.assertEqual(self.boundaries(turns,[{'start':10,'end':40}]),([39,70],[(39,70)]))

    def test_only_fully_restored_audio_blocks_lose_dubbing_speedup_warning(self):
        adjustments=[{'group':'1','frames':[20,40],'tier':'forced_fit_for_fine_edit',
                      'resolve_clip_color':'Chocolate','needs_fine_edit_review':True},
                     {'group':'2','frames':[35,60],'tier':'forced_fit_for_fine_edit',
                      'resolve_clip_color':'Chocolate','needs_fine_edit_review':True}]
        dp._mark_original_audio_adjustments(adjustments,{'turns':[
            {'start':20,'end':40,'purpose':'mantra','protected':True,'action':'keep'}]}, {'deleted':[]})
        self.assertTrue(adjustments[0]['dubbing_rate_exempt'])
        self.assertIsNone(adjustments[0]['resolve_clip_color'])
        self.assertTrue(adjustments[0]['requires_original_av_restore'])
        self.assertEqual(adjustments[1]['audio_handling'],'mixed_original_and_dub')
        self.assertEqual(adjustments[1]['resolve_clip_color'],'Chocolate')
        self.assertTrue(adjustments[1]['needs_fine_edit_review'])
        from merged_workbook import _adjustment_note
        self.assertIn('不计配音提速',_adjustment_note(adjustments[0]))


class ResolveReviewTests(unittest.TestCase):
    def snapshots(self,root):
        source=str(root/'source.mov')
        picture={'track':1,'start':0,'end':100,'src':5,'path':source,'name':'source'}
        audio={**picture,'channel_mapping':{'track_mapping':{'1':{'channel_idx':[1,2],'mute':False}}}}
        expected={'start':0,'end':100,'project_id':'headless','timeline_id':'02.otio',
                  'settings':{'timelineFrameRate':'60000/1001','timelineResolutionWidth':'3840','timelineResolutionHeight':'2160'},
                  'tracks':{'video':[picture],'audio':[audio],
                            'subtitle':[{'track':1,'start':1,'end':90,'name':'你好。'}]},'markers':{}}
        expected['fingerprint']=fingerprint(expected)
        native=deepcopy(expected);native.update(project_id='resolve',timeline_id='native',provenance='resolve-sdk-live',start=90000,end=90100)
        native['settings']['timelineFrameRate']='59.94'
        for rows in native['tracks'].values():
            for r in rows:r['start']+=90000;r['end']+=90000
        native['fingerprint']=fingerprint(native)
        return expected,native

    def test_native_acceptance_needs_no_preview_but_rejects_stale_native_edits(self):
        with TemporaryDirectory() as td:
            root=Path(td);expected,native=self.snapshots(root);caption=root/'zh.srt';caption.write_text('source captions')
            binding={'project_id':'headless','timeline_id':'02.otio','fingerprint':expected['fingerprint']}
            with patch.object(me,'context',return_value=({}, {}, {},expected,caption,binding)), \
                 patch.object(me,'read_live',return_value=expected), \
                 patch.object(me,'_capture_resolve_review',return_value=native):
                receipt=me.accept_resolve(None,root,'用户确认已审阅通过','项目','二号轴')
                self.assertTrue(receipt['approved']);self.assertFalse((root/'02-review.mp4').exists())
                me._verify_review_acceptance(root,binding,expected)
            stale=deepcopy(native);stale['markers']={'1':{'name':'changed'}};stale['fingerprint']=fingerprint(stale)
            with patch.object(me,'_capture_resolve_review',return_value=stale):
                with self.assertRaisesRegex(ValueError,'changed after acceptance'):
                    me._verify_review_acceptance(root,binding,expected)
            stale=deepcopy(native);stale['tracks']['video'][0]['src']+=1;stale['fingerprint']=fingerprint(stale)
            with self.assertRaisesRegex(ValueError,'source mapping differs'):me._verify_resolve_review(expected,stale)
            stale=deepcopy(native);stale['tracks']['subtitle'][0]['name']='改过';stale['fingerprint']=fingerprint(stale)
            with self.assertRaisesRegex(ValueError,'subtitles differ'):me._verify_resolve_review(expected,stale)


class MergeEntryTests(unittest.TestCase):
    def test_batch_public_entry_calls_real_native_import_name(self):
        import batch_merge as batch
        import headless_timeline
        with TemporaryDirectory() as td:
            root=Path(td);run=root/'run';run.mkdir();source=root/'zh.srt';target=root/'mn.srt'
            source.write_bytes(serialize([Cue('1',0,1000,('中文。',))]));target.write_bytes(serialize([Cue('1',0,1000,('монгол',))]))
            course=root/'course.json';write(course,{'course':'fixture'})
            review=root/'review.json';write(review,{})
            master=root/'master.json';write(master,{'groups':[{'cue_ids':['1']}],'st1_chinese_srt':dp.record(source)})
            teams=root/'teams.json';write(teams,{'languages':[{'code':'mn','name':'蒙古语','srt_path':str(target)}]})
            ready={'status':'ready','code':'mn','name':'蒙古语','srt_path':str(target),
                   'merge_path':str(root/'merge.json'),'blocks':1}
            with patch.object(batch,'context',return_value=({'course':'fixture'},{},{},{},source,{})), \
                 patch.object(batch,'build_checkpoint_inventory',return_value={}), \
                 patch.object(batch,'_merge_one_worker',return_value=ready), \
                 patch.object(headless_timeline,'import_merged_subtitles_to_resolve',return_value={'status':'verified'}) as native:
                result=batch.run_batch_merge(course,run,review,teams_manifest=teams,
                    master_groups_path=master,checkpoints_confirmed=True,workers=1,import_resolve=True)
                self.assertEqual(result['resolve_import']['status'],'verified')
                self.assertEqual(native.call_count,1)
                self.assertEqual(native.call_args.args[0],run.resolve())

    def test_master_duration_exception_reaches_actual_group_validator(self):
        import test_shared_base_workflow as fixtures
        with TemporaryDirectory() as td,ExitStack() as stack:
            root=Path(td);course,run,inputs,*_=fixtures.SharedBaseWorkflowTests().fixture(root,stack)
            team,review=inputs['it'];master=root/'master.json'
            reason='人工核准的完整长句例外'
            write(master,{'groups':[{'cue_ids':[str(i)],'sentence_reviewed':True,'duration_exception_reason':reason} for i in (1,2)]})
            original=dp.merge;plans=[]
            def checked(data,plan):
                plans.append(deepcopy(plan));return original(data,plan)
            with patch.object(dp,'merge',side_effect=checked):
                result=dp.team_merge(course,run,team,review,master_groups_path=master)
            self.assertIsInstance(result,Path)
            self.assertTrue(plans)
            self.assertTrue(all(g.get('duration_exception_reason')==reason for p in plans for g in p['groups']))


class UploadRecoveryTests(unittest.TestCase):
    def fixture(self,root):
        # Reuse the real upload planning contract; no SDK, network or generation.
        return upload_fixtures.BatchMergeAndHeyGenTests().upload_fixture(root)

    def test_put_complete_phase_survives_409_without_reuploading_video_or_srt(self):
        for fail_asset in ('asset-001','asset-002'):
            with TemporaryDirectory() as td:
                root=Path(td);course,cp,intent=self.fixture(root);client=_FakeHeyGenV3Client()
                complete=client.complete_direct_upload;failed=[False]
                def fail_once(aid):
                    if aid==fail_asset and not failed[0]:
                        failed[0]=True
                        raise HeyGenApiError('complete-direct-upload','not ready',http_status=409,body='resource_not_ready')
                    return complete(aid)
                client.complete_direct_upload=fail_once
                with self.assertRaises(HeyGenApiError):execute_intent_upload(cp,intent,account='offline@test.invalid',client=client)
                before=sum(c[0]=='put_presigned_file' for c in client.calls)
                result=execute_intent_upload(cp,intent,account='offline@test.invalid',client=client)
                self.assertEqual(result['status'],'uploaded-and-registered')
                self.assertEqual(sum(c[0]=='put_presigned_file' for c in client.calls),2)
                self.assertIn(before,(1,2))
                journal=json.loads((intent.parent/'api-upload-journal.json').read_text())
                self.assertNotIn('video_upload_slot',journal);self.assertNotIn('srt_upload_slot',journal)
                self.assertTrue(journal['video_put_completed']);self.assertTrue(journal['srt_put_completed'])

    def test_interrupted_put_reuses_allocated_slot_then_uploads_full_object(self):
        with TemporaryDirectory() as td:
            root=Path(td);course,cp,intent=self.fixture(root);client=_FakeHeyGenV3Client()
            put=client.put_presigned_file;failed=[False]
            def interrupted(*args,**kw):
                if not failed[0]:failed[0]=True;raise HeyGenApiError('s3-put','connection interrupted')
                return put(*args,**kw)
            client.put_presigned_file=interrupted
            with self.assertRaises(HeyGenApiError):execute_intent_upload(cp,intent,account='offline@test.invalid',client=client)
            execute_intent_upload(cp,intent,account='offline@test.invalid',client=client)
            allocated=[c for c in client.calls if c[0]=='create_direct_upload']
            self.assertEqual(len(allocated),2) # one video, one SRT, no replacement video asset
            self.assertEqual(allocated[1][2],'application/x-subrip')

    def test_changed_journal_input_is_rejected_before_network(self):
        with TemporaryDirectory() as td:
            root=Path(td);course,cp,intent=self.fixture(root);client=_FakeHeyGenV3Client(fail_on_proofread_once=True)
            with self.assertRaises(HeyGenApiError):execute_intent_upload(cp,intent,account='offline@test.invalid',client=client)
            jp=intent.parent/'api-upload-journal.json';journal=json.loads(jp.read_text());journal['input_binding']['source_srt_sha256']='wrong';write(jp,journal)
            calls=len(client.calls)
            with self.assertRaisesRegex(ValueError,'输入版本不符'):execute_intent_upload(cp,intent,account='offline@test.invalid',client=client)
            self.assertEqual(len(client.calls),calls)

    def test_409_wait_is_exponential_and_has_request_deadline(self):
        client=HeyGenV3Client('offline');error=HeyGenApiError('complete-direct-upload','not ready',http_status=409,body='resource_not_ready')
        with patch.object(client,'_json_request',side_effect=[error,error,{'ok':True}]) as call,patch('heygen_api_upload.time.sleep') as sleep:
            self.assertEqual(client.complete_direct_upload('asset')['ok'],True)
            self.assertEqual([c.args[0] for c in sleep.call_args_list],[1,2])
            self.assertTrue(all('deadline' in c.kwargs for c in call.call_args_list))
        with patch('heygen_api_upload.time.monotonic',return_value=2),patch.object(client._opener,'open') as opened:
            with self.assertRaisesRegex(HeyGenApiError,'总等待时限'):
                # The deadline is checked before opening any connection.
                client._json_request('POST','/unused',{},stage='complete-direct-upload',deadline=1)
            opened.assert_not_called()


if __name__=='__main__':unittest.main()
