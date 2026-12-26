"""Shared-base upload/return contracts on files; no render, network or SDK."""
from contextlib import ExitStack
from fractions import Fraction
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import delivery_plan as d
import heygen_return as h
from scene_detection import identity
from shared_padding import map_frame,map_ms,validate_plan
from subtitles import Cue,parse,serialize
import test_shared_base_workflow as workflow


class SharedBaseBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess, sys, tarfile, io
        cls._fine_tmp = None
        cls._added_paths = []
        cls.fine = None
        root = Path(d.__file__).resolve().parents[2]
        candidates = [
            root / 'long-video-resolve-fine-edit/scripts/fine_edit.py',
            root / 'long-video-fine-edit-headless/vendor/long-video-resolve-fine-edit/scripts/fine_edit.py',
        ]
        path = next((p for p in candidates if p.is_file()), None)
        if path is None:
            proc = subprocess.run(
                ['git', '-C', str(root), 'archive', '--format=tar', 'origin/rc18', 'long-video-resolve-fine-edit/scripts'],
                capture_output=True,
            )
            if proc.returncode == 0 and proc.stdout:
                cls._fine_tmp = TemporaryDirectory()
                with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode='r:') as tf:
                    tf.extractall(cls._fine_tmp.name, filter='data')
                extracted = Path(cls._fine_tmp.name) / 'long-video-resolve-fine-edit/scripts/fine_edit.py'
                if extracted.is_file():
                    path = extracted
        if path is not None:
            before = list(sys.path)
            spec = importlib.util.spec_from_file_location('fine_shared_base_boundary', path)
            cls.fine = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.fine)
            cls._added_paths = [p for p in sys.path if p not in before]

    @classmethod
    def tearDownClass(cls):
        import sys
        for p in getattr(cls, '_added_paths', []):
            while p in sys.path:
                sys.path.remove(p)
        if getattr(cls, '_fine_tmp', None) is not None:
            cls._fine_tmp.cleanup()
            cls._fine_tmp = None

    def fixture(self,root,stack):
        # Actual course_plan manifests store a canonical project root.
        root=root.resolve()
        course,run,inputs,padding_review,source_review,dump,binding=workflow.SharedBaseWorkflowTests().fixture(root,stack)
        manifest,rough,edit,snapshot,chinese,_=d.context(course,run)
        manifest.update(project='synthetic-course')
        manifest['source']['frames']=edit['frames']
        course.write_text(json.dumps(manifest))
        scene=dump('run/scenes.json',{'course_sha256':d.sha(course),'shots':[{'start':0,'end':edit['frames']}]})
        edit['scenes_sha256']=d.sha(scene);dump('run/edit.json',edit)
        snapshot.update(project_id='p',timeline_id='t02',start=0,end=500)
        snapshot['markers']['225']={'customData':'long-video-resolve:anchor:insert-before'}
        snapshot['fingerprint']=d.fingerprint(snapshot)
        binding.update(project=manifest['project'],content=manifest['content'],project_id='p',
                       timeline_id='t02',fingerprint=snapshot['fingerprint'])
        anchors=dump('run/anchors.sdk.json',snapshot)
        before={'frame':225,'cue_id':'1','event_id':'insert-before'}
        after={'frame':250,'cue_id':'2','event_id':'insert-after'}
        insert={'event_id':'insert-1','source_frames':[225,250],'before':before,'after':after,
                'axis02_frames':[225,250],'axis03_frames':[0,25],'mode':'replace'}
        rough.update(anchor_snapshot=str(anchors),insert_boundaries=[insert])
        # The adopted course metadata and every input file use this same binding.
        for code,(team_path,review_path) in inputs.items():
            team=d.load(team_path);team['binding']=binding;team_path.write_text(json.dumps(team))
            review=d.load(review_path);review['team_manifest_sha256']=d.sha(team_path)
            review_path.write_text(json.dumps(review))
        review=d.load(padding_review);review['binding']=binding
        for point in review['safe_points']:point['binding']=binding
        padding_review.write_text(json.dumps(review))
        reviewed_source=d.load(source_review);reviewed_source['binding']=binding
        source_review.write_text(json.dumps(reviewed_source))
        stack.enter_context(patch('delivery_plan.subtitle_boundaries',return_value=([225,250],[])))
        stack.enter_context(patch('heygen_return.context',return_value=(manifest,rough,edit,snapshot,chinese,binding)))

        measured=d.team_merge(course,run,*inputs['mn'])
        ready=d.team_merge(course,run,*inputs['it'])
        self.assertEqual(measured['status'],'needs-shared-padding')
        planned=d.prepare_shared_padding(course,run,padding_review,[Path(measured['path']),ready])
        plan_path=d.bound_file(planned['plan']);plan=validate_plan(d.load(plan_path),binding)
        final={'mn':d.team_merge(course,run,*inputs['mn'],padding_plan_path=plan_path)}
        source_merge=d.prepare_source_merge(course,run,source_review)
        split_review=dump('split.json',{'binding':binding,'languages':['蒙古语','意大利语'],'natural_breaks':[]})
        shared_path=d.prepare_segments(course,run,split_review,list(final.values()),source_merge,padding_plan_path=plan_path)
        shared=d.load(shared_path);segment=shared['segments'][0]

        # Only the unavailable render step is represented by synthetic file bytes
        # and its mock receipt. The version/hash/caption chain below is real.
        video=Path(segment['video']);video.parent.mkdir(parents=True,exist_ok=True)
        video.write_bytes(b'synthetic-render-output-not-a-real-course')
        export={'status':'file-checks-passed','binding':binding,'ordinal':1,'frames':segment['frames'],
                'plan_sha256':d.sha(shared_path),'video':d.record(video),'bytes':video.stat().st_size,
                'picture_without_subtitles':True,
                'media':{'mime_type':d.MOV_MIME,'video':{'codec':'hevc','profile':'Main'}}}
        exported=d.segment_receipt(run/'verified-exports','01',shared_path)
        d.adopt(exported,export)
        approval=dump('upload-approved.json',{'binding':binding,'purpose':'heygen-upload',
            'plan_sha256':d.sha(shared_path),'approved':True,'human_reviewed':True,
            'evidence':'synthetic offline authorization fixture','segments':[1],
            'account':'account-test','workspace':'workspace-test','route':'heygen-oauth-proofread'})

        asset=root/'assets/insert.mov';asset.parent.mkdir(parents=True,exist_ok=True)
        asset.write_bytes(b'synthetic-source-insert-not-rendered')
        axis={'status':'structural-pass','project_id':'p','timeline_id':'t03'}
        d.adopt(run/'03.receipt.json',axis)
        d.adopt(run/'aux-plan.json',{'binding':binding,'axis03':axis,
                                   'assets':[dict(insert,kind='insert')]})
        d.adopt(run/'aux-assets.json',{'binding':binding,'axis03':axis,
                    'inserts':[dict(insert,media=d.record(asset))],'audience':[]})
        return {'course':course,'run':run,'manifest':manifest,'rough':rough,'binding':binding,
                'plan':plan,'plan_path':plan_path,'shared':shared,'shared_path':shared_path,
                'source':chinese,'source_merge':source_merge,'final':final,'exported':exported,
                'export':export,'approval':approval,'dump':dump,'insert':insert}

    def test_upload_packet_uses_mapped_chinese_and_original_reviewed_source_proof(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            ctx=self.fixture(Path(tmp),stack);receipt=d.load(ctx['final']['mn'])
            packet=d.upload_packet(ctx['course'],ctx['run'],ctx['approval'],'蒙古语',receipt['team_version'],1)
            self.assertEqual(packet['action'],'upload-video-and-create-proofread')
            self.assertFalse(packet['network_executed']);self.assertFalse(packet['generation_allowed'])
            self.assertEqual(packet['shared_plan'],d.record(ctx['shared_path']))
            self.assertEqual(packet['source_merge'],d.record(ctx['source_merge']))
            source_receipt,_=d.checked_source_merge(ctx['source_merge'],ctx['binding'],ctx['source'])
            _,mapped=d.padded_source(ctx['plan'],source_receipt,ctx['source'].read_bytes())
            actual=d.bound_file(packet['source_srt']).read_bytes()
            self.assertEqual(actual,serialize(mapped))
            cues=parse(actual).cues
            self.assertEqual(cues[0].end,map_ms(ctx['plan'],9000,side='before'))
            self.assertEqual(cues[1].start,d.frame_ms(map_frame(ctx['plan'],250),Fraction(25)))
            self.assertEqual(tuple(line for c in cues for line in c.lines),('原文一','原文二'))

    def test_old_export_receipt_cannot_authorize_new_shared_base(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            ctx=self.fixture(Path(tmp),stack);receipt=d.load(ctx['final']['mn'])
            old=dict(ctx['export'],plan_sha256='0'*64)
            ctx['exported'].write_text(json.dumps(old))
            with self.assertRaisesRegex(ValueError,'同段无字幕 MOV'):
                d.upload_packet(ctx['course'],ctx['run'],ctx['approval'],'蒙古语',receipt['team_version'],1)

    def test_original_chinese_times_cannot_masquerade_as_mapped_chinese(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            ctx=self.fixture(Path(tmp),stack);receipt=d.load(ctx['final']['mn'])
            captions=d.segment_receipt(ctx['run']/'languages/中文','source-segments',ctx['shared_path'])
            source=d.load(captions);path=d.bound_file(source['segments'][0]['srt'])
            original=parse(ctx['source'].read_bytes()).cues
            path.write_bytes(serialize(original));source['segments'][0]['srt']=d.record(path)
            captions.write_text(json.dumps(source))
            with self.assertRaisesRegex(ValueError,'中文分段稿不符'):
                d.upload_packet(ctx['course'],ctx['run'],ctx['approval'],'蒙古语',receipt['team_version'],1)

    def test_actual_return_handoff_maps_insert_and_is_accepted_by_fine_skill(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp);ctx=self.fixture(root,stack);receipt=d.load(ctx['final']['mn'])
            version=receipt['team_version'];shared=ctx['shared'];segment=shared['segments'][0]
            captions=d.load(d.segment_receipt(ctx['run']/'languages/蒙古语'/version,'segments',ctx['shared_path']))
            caption=captions['segments'][0]
            request={'binding':ctx['binding'],'language':'蒙古语','team_version':version,
                'generation':'human-clicked','account':'account-test','platform_language':'Mongolian',
                'shared_plan_sha256':d.sha(ctx['shared_path']),
                'segments':[{'ordinal':1,'task_id':'synthetic-return-mn-1','proofread_project_id':'existing-project',
                    'evidence':'synthetic record of human generation','base_sha256':ctx['export']['video']['sha256'],
                    'final_srt_sha256':caption['srt']['sha256']}]}
            request_path=ctx['dump']('request.json',request)
            # Resume a previously completed local download. No fake network
            # success is substituted for the producer's task and caption checks.
            video=root/'xx视频素材'/d.delivery_name(ctx['manifest'],ordinal=1,language='蒙古语',extension='.mp4')
            video.parent.mkdir(parents=True,exist_ok=True);video.write_bytes(b'synthetic-downloaded-return')
            observed=identity(video)
            basis={'binding':ctx['binding'],'account':request['account'],'language':'蒙古语','team_version':version,
                'ordinal':1,'frames':segment['frames'],'task_id':'synthetic-return-mn-1',
                'proofread_project_id':'existing-project','base_sha256':ctx['export']['video']['sha256'],
                'final_srt_sha256':caption['srt']['sha256']}
            parked={'basis':basis,'video':dict(d.record(video),identity=observed),'identity':observed,
                    'video_frames':ctx['plan']['frames'],'video_rate':'25',
                    'duration_seconds':str(Fraction(ctx['plan']['frames'],25)),'platform_caption_available':True}
            returns=root/'临时/演讲/fine-edit/蒙古语/returns/01.json';d.adopt(returns,parked)
            with (patch('heygen_return.api_status',side_effect=AssertionError('no network')),
                  patch('heygen_return.download',side_effect=AssertionError('resume existing download'))):
                result=h.receive(ctx['course'],ctx['run'],request_path,account='account-test')
            self.assertEqual(result['status'],'handoff-ready')
            if self.fine is None:
                self.skipTest('RC18 fine_edit.py unavailable outside git monorepo')
            handoff_path=Path(result['handoff']);handoff,course=self.fine.read_handoff(handoff_path)
            self.assertEqual(handoff['padding_plan'],d.record(ctx['plan_path']))
            insert=handoff['inserts'][0]
            left,right=map_frame(ctx['plan'],225),map_frame(ctx['plan'],250,side='before')
            self.assertEqual(insert['axis02_frames'],[left,right]);self.assertEqual(insert['ordinal'],1)
            self.assertEqual(insert['bottom_plate_offset_ms'],d.frame_ms(left,Fraction(25)))
            self.assertEqual(insert['original_axis02'],{'before':ctx['insert']['before'],'after':ctx['insert']['after']})
            self.assertEqual(insert['source_frames'],[225,250])
            self.assertEqual(handoff['segments'][0]['srt'],caption['srt'])
            self.assertTrue(handoff['segments'][0]['platform_caption_available'])
            self.assertEqual(handoff['segments'][0]['source_ids_by_cue'],caption['source_ids_by_cue'])
            self.assertEqual(course['project'],'synthetic-course')
            alias=root/'run-alias';alias.symlink_to(ctx['run'],target_is_directory=True)
            resumed=h.receive(ctx['course'],alias,request_path,account='account-test')
            self.assertEqual(resumed['status'],'already-handed-off')

    def test_normal_explicit_borrow_stays_original_when_other_language_needs_black(self):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            root=Path(tmp).resolve()
            course,run,inputs,padding_review,_,dump,binding=workflow.SharedBaseWorkflowTests().fixture(root,stack)
            manifest,_,edit,snapshot,source,_=d.context(course,run)
            source.write_bytes(serialize([Cue('1',0,114000,('原文一',)),Cue('2',115000,124000,('原文二',))]))
            binding['source_srt_sha256']=d.sha(source);edit['frames']=3125
            manifest['source']['frames']=3125;course.write_text(json.dumps(manifest))
            scene=dump('run/scenes.json',{'course_sha256':d.sha(course),'shots':[{'start':0,'end':3125}]})
            edit['scenes_sha256']=d.sha(scene);dump('run/edit.json',edit)
            snapshot['tracks']['video'][0]['end']=3125
            for code,counts in [('mn',(1463,20)),('it',(1375,128))]:
                team_path,review_path=inputs[code];team=d.load(team_path)
                target=Path(team['srt']['path'])
                target.write_bytes(serialize([Cue('1',0,114000,('a'*counts[0],)),
                                              Cue('2',115000,124000,('b'*counts[1],))]))
                team.update(binding=binding,srt=d.record(target));team_path.write_text(json.dumps(team))
                review=d.load(review_path);review['team_manifest_sha256']=d.sha(team_path)
                if code=='it':
                    review['groups'][0]['duration_exception_reason']='synthetic reviewed complete long sentence'
                    review['borrow_by_group']={'2':{'start_ms':114700,'available_picture_ms':[114600,115000],
                        'evidence':'synthetic original-axis same-speaker window'}}
                review_path.write_text(json.dumps(review))
            packet=d.load(padding_review);packet['binding']=binding
            packet['safe_points'][0].update(frame=2850,binding=binding)
            padding_review.write_text(json.dumps(packet))
            stack.enter_context(patch('delivery_plan.subtitle_boundaries',return_value=([0],[])))
            measured=d.team_merge(course,run,*inputs['mn']);self.assertEqual(measured['status'],'needs-shared-padding')
            baseline=d.team_merge(course,run,*inputs['it']);self.assertIsInstance(baseline,Path)
            before=parse(d.bound_file(d.load(baseline)['srt']).read_bytes()).cues
            self.assertEqual(before[1].start,114700)
            planned=d.prepare_shared_padding(course,run,padding_review,[Path(measured['path']),baseline])
            plan_path=d.bound_file(planned['plan']);plan=validate_plan(d.load(plan_path),binding)
            self.assertTrue(plan['entries'])
            with self.assertRaisesRegex(ValueError,'只有缺时语种'):
                d.team_merge(course,run,*inputs['it'],padding_plan_path=plan_path)
            result=d.team_merge(course,run,*inputs['it'])
            self.assertIsInstance(result,Path)
            actual=parse(d.bound_file(d.load(result)['srt']).read_bytes()).cues
            self.assertEqual([(c.start,c.end,c.lines) for c in actual],[(c.start,c.end,c.lines) for c in before])
            self.assertEqual(actual[1].start,114700)
            self.assertNotIn('padding_plan',d.load(result))


if __name__=='__main__':unittest.main()
