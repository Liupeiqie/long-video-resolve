"""v10 T01--T15: synthetic media with real evidence, hash, and fine AV gates."""
from copy import deepcopy
from fractions import Fraction
import importlib.util
import inspect
from io import BytesIO
import json
from pathlib import Path
import random
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import aux_media as am
import boundary_adjudicator as ba
import course_plan as cp
import course_workflow as cw
import delivery_plan as dp
import deterministic_compiler as dc
import evidence_integrity as ei
import headless_shared_base as hsb
import headless_timeline as ht
import heygen_return as hr
import media_engine as me
import resolve_course as rc
from resolve_revision import digest, fingerprint
from scene_detection import identity
from subtitles import Cue, serialize
from test_20261215_gates_120s_chanting_layout import _build_minimal_verified_run

REPO = Path(__file__).resolve().parents[2]
FINE = REPO/'long-video-fine-edit-headless'


def write(path, obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    cw.write(path, obj)
    return path


def action(a=50,b=150,event='chant',**kw):
    return dict(event_id=event,protected_audio_kind='mantra',source_frames=[a,b],
                evidence_ref='proof',confirmed=True,has_subtitle=False,
                restore_mode='restore_av_no_dub',**kw)


def simple(root, *, deleted=(),retained=None,subs=(),scope=(50,150)):
    run=root/'run';run.mkdir(exist_ok=True)
    edit={'deleted':list(deleted),'retained':retained or [[0,500,0,1]],'confirmed_interpretation_ranges':[]}
    write(run/'edit.json',edit)
    snap=dict(start=0,end=500,project_id='p',timeline_id='t',fingerprint='fp',markers={},
              settings={'timelineFrameRate':'25'},tracks={'subtitle':[dict(start=a,end=b) for a,b in subs]})
    write(run/'02.sdk.json',snap)
    write(run/'scope.json',{'turns':[dict(start=scope[0],end=scope[1],purpose='mantra',action='keep',has_subtitle=False)]})
    return run,edit,snap


def verified(root, *, split=True):
    """Real CFR stereo source, file-backed 01/02, and a hash-bound synthetic review."""
    root=root.resolve()
    course,m,run,caption,edit_path=_build_minimal_verified_run(root)
    source=Path(m['source']['path'])
    subprocess.run([me._ffmpeg_bin(),'-v','error','-nostdin','-y','-f','lavfi','-i',
        'testsrc2=s=128x96:r=25:d=10','-f','lavfi','-i','sine=f=440:r=48000:d=10',
        '-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-c:a','aac','-ac','2',str(source)],
        check=True,capture_output=True,timeout=60)
    m['resolution']=[128,96];m['source']['identity']=identity(source)
    video=next(v for v in am.media_info(source)['streams'] if v['codec_type']=='video')
    m['source'].update(pts_start=int(video['start_pts']),pts_stride=int(1/(Fraction(25)*Fraction(video['time_base']))))
    m['source_video_sha256']=cp.sha(source)
    from content_contract import build_content_route
    m['content_route']=build_content_route(video_subprofile='course.standard',source_video_sha256=cp.sha(source),
        srt_sha256=m['srt_sha256'],decision_source='synthetic source')
    write(course,m)
    caption.write_bytes(serialize([Cue('1',0,1600,('前句。',)),Cue('2',6000,8800,('后句。',))]))
    (run/'02.otio').unlink()
    (run/'anchored.sdk.json').unlink()
    spans=[[0,100,0,1],[120,250,100,1]] if split else [[0,250,0,1]]
    edit=dp.load(edit_path)
    edit.update(deleted=[[100,120]] if split else [],retained=spans,frames=230 if split else 250,
                course_sha256=cp.sha(course),srt_sha256=cp.sha(caption))
    scenes={'course_sha256':cp.sha(course),'shots':[{'start':0,'end':50,'class':'lecturer'},
            {'start':50,'end':150,'class':'insert'},{'start':150,'end':250,'class':'lecturer'}]}
    write(run/'scenes.json',scenes);edit['scenes_sha256']=cp.sha(run/'scenes.json');write(edit_path,edit)
    snap=ht.make_snapshot(m,run/'02.otio',spans,caption,stage='02')
    snap=ht.publish_timeline(run/'02-unanchored.otio',run/'02.sdk.json',snap,caption)
    original=ht.make_snapshot(m,run/'01.otio',[[0,250,0,1]],None,stage='01')
    ht.publish_timeline(run/'01.otio',run/'01.sdk.json',original,None)
    proof=write(run/'proof.json',{'synthetic_source':dp.record(source),'range':[50,150]})
    req={'content_route':m['content_route'],'baseline_fingerprint':snap['fingerprint'],
         'edit_sha256':cp.sha(edit_path),'anchors':[{'frame':40,'kind':'speaker_boundary',
         'event_id':'speech','name':'讲话边界','evidence_ref':'proof','evidence':'synthetic boundary'}],
         'coverage':{'frames':[0,edit['frames']],'speakers':True,'interaction_resume':True,
                     'display_and_specific_gestures':True,'dialogue_mode_transitions':True},
         'feedback':[],'required_user_anchor_frames':[],'dialogue_transitions':[],
         'evidence_files':{'proof':dict(dp.record(proof),kind='anchor_boundary_review',baseline_fingerprint=snap['fingerprint'])},
         'insert_actions':[dict(event_id='scene-insert-50-150',mode='replace',confirmed=True,
                                reason='synthetic AV insert',evidence_ref='proof',components=['video','audio'])],
         'protected_audio_actions':[action()]}
    write(run/'scope.json',{'turns':[dict(start=50,end=150,purpose='mantra',action='keep',has_subtitle=False)]})
    write(run/'reviews/anchors.json',req)
    return course,m,run,edit,snap,req


def finish_fixture(course,m,run,edit):
    ht.stage(SimpleNamespace(course=course,stage='anchors'),run,m)
    snap=dp.load(run/'anchored.sdk.json');finish=dp.load(run/'finish-report.json')
    finish.update(project_id=snap['project_id'],timeline_id=snap['timeline_id'],
                  candidate_fingerprint=snap['fingerprint'],edit_sha256=cp.sha(run/'edit.json'))
    qc=dp.load(run/'evidence/join-review/editorial-qc.json');qc['edit_sha256']=cp.sha(run/'edit.json')
    write(run/'evidence/join-review/editorial-qc.json',qc)
    finish['editorial_qc_sha256']=cp.sha(run/'evidence/join-review/editorial-qc.json');write(run/'finish-report.json',finish)
    rough=dp.load(run/'rough-delivery.json');frozen=dp.load(run/'anchors.json')
    rough.update(content_route=m['content_route'],candidate_fingerprint=snap['fingerprint'],timeline_id=snap['timeline_id'],
                 chinese_srt_sha256=cp.sha(run/'edited.srt'),insert_boundaries=frozen['insert_boundaries'],
                 protected_audio_actions=frozen['protected_audio_actions'],protected_audio_plan=frozen['protected_audio_plan'],
                 editorial_qc_sha256=finish['editorial_qc_sha256'])
    write(run/'rough-delivery.json',rough)
    ht.stage(SimpleNamespace(course=course,stage='resolve_03'),run,m)
    return dp.context(course,run)


def return_fixture(course,m,run,ctx, *, padded=False):
    _,rough,edit,snap,caption,binding=ctx
    base={'binding':binding,'rate':'25','frames':edit['frames'],'segments':[
        {'ordinal':1,'frames':[0,edit['frames']],'stem':'base','video':m['source']['path']}]}
    if padded:
        from shared_padding import build_plan,remap_srt
        padding=build_plan(binding,'25',edit['frames'],[{'binding':binding,'language_code':'id',
            'interval_frames':[0,40],'safe_point_id':'cue-end','groups':[{'source_cue_ids':['1'],'target_lines':['a'*30]}]}],
            cue_ranges={'1':[0,40]},safe_points=[{'id':'cue-end','frame':40,'kind':'lecture_sentence_end',
                'role':'lecturer','confirmed':True,'evidence_ref':'proof','source_cue_ids':['1'],'binding':binding}])
        base['padding_plan']=dp.record(write(run/'test-padding.json',padding))
        base['frames']=padding['frames'];base['segments'][0]['frames']=[0,padding['frames']]
        mapped=run/'padded-captions.srt';mapped.write_bytes(remap_srt(padding,caption.read_bytes()));caption=mapped
    base_path=write(run/'shared-segments.json',base)
    seg={'ordinal':1,'frames':base['segments'][0]['frames'],'srt':dp.record(caption),
         'source_ids_by_cue':{'1':['1'],'2':['2']},'target_line_counts':{'1':1,'2':1}}
    write(run/'languages/蒙古语/team/segments.json',{'binding':binding,'language':'蒙古语','team_version':'team',
          'language_code':'mn','shared_plan':dp.record(base_path),'segments':[seg]})
    write(run/'verified-exports/01.json',{'status':'file-checks-passed','binding':binding,
          'ordinal':1,'frames':base['segments'][0]['frames'],'video':dp.record(Path(m['source']['path']))})
    req={'binding':binding,'language':'蒙古语','team_version':'team','generation':'human-clicked',
         'account':'synthetic','platform_language':'Mongolian','shared_plan_sha256':cp.sha(base_path),
         'segments':[{'ordinal':1,'task_id':'synthetic-1','proofread_project_id':'test',
          'evidence':'synthetic human registration','base_sha256':cp.sha(m['source']['path']),'final_srt_sha256':cp.sha(caption)}]}
    return write(run/'return-request.json',req),write(run/'return-status.json',{'account':'synthetic','responses_by_task':{}}),base


def park_return(run,m,req_path,base, *,versioned):
    req=dp.load(req_path);captions=dp.load(run/'languages/蒙古语/team/segments.json')
    revision=digest({'request':req,'shared_plan':captions['shared_plan'],'handoff_contract':hr.HANDOFF_INSERT_CONTRACT,
        'protected_inserts_sha256':cp.sha(run/'protected-inserts.json') if (run/'protected-inserts.json').is_file() else None,
        'aux_assets_sha256':cp.sha(run/'aux-assets.json') if (run/'aux-assets.json').is_file() else None,'content_category':'course'})
    directory=Path(m['root'])/'临时'/m['content']/'fine-edit/蒙古语'
    path=Path(m['root'])/'xx视频素材'/('base_蒙古语-HeyGen-'+digest('synthetic-1')[:12]+'.mp4')
    if versioned:
        directory=directory/'handoffs'/revision[:24];path=path.parent/'.fine-returns'/revision[:24]/path.name
    path.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(m['source']['path'],path)
    basis={**{k:req[k] for k in ('binding','account','language','team_version')},
           'ordinal':1,'frames':base['segments'][0]['frames'],'task_id':'synthetic-1','proofread_project_id':'test',
           'base_sha256':req['segments'][0]['base_sha256'],'final_srt_sha256':req['segments'][0]['final_srt_sha256']}
    write(directory/'returns/01.json',{'basis':basis,'video':dp.record(path),'identity':identity(path),
          'video_rate':'25','video_frames':250,'duration_seconds':'10'})
    return revision,directory


def fine_gate(root,handoff):
    """Exercise unchanged fine_edit.py:1000; a bad source length must fail there."""
    scripts=FINE/'vendor/long-video-resolve-fine-edit/scripts';before=list(sys.path)
    try:
        sys.path.insert(0,str(scripts))
        spec=importlib.util.spec_from_file_location('v10_fine_edit',scripts/'fine_edit.py')
        fine=importlib.util.module_from_spec(spec);spec.loader.exec_module(fine)
        video=handoff['segments'][0]['video']['path']
        snapshot={'project_id':'fine','timeline_id':'process','start':0,'end':250,'markers':{},
          'tracks':{'video':[dict(track=1,start=0,end=250,src=0,path=video)],'audio':[],'subtitle':[]}}
        snapshot['fingerprint']=fingerprint(snapshot)
        reference={'policy':__import__('fine_source_reference').POLICY,'handoff_id':handoff['handoff_id'],
                   'review':{'path':'synthetic','sha256':'proof'},'restoration_required':[]}
        proofs={}
        for r in handoff['inserts']:
            sf=r['source_frames']
            reference['restoration_required'].append(dict(event_id=r['event_id'],kind='insert',source_frames=sf,
                restore_components=['video','audio'],audio_source_frames=sf))
            proofs[r['event_id']]={'range':[r['before']['frame'],r['after']['frame']],
                'evidence':'synthetic AV frame boundaries','speech_boundaries_verified':True,'picture_boundaries_verified':True,
                'original_av_verified':True,'restore_components':['video','audio'],'audio_source_frames':sf,
                'source_audio_content_checked':True,'unrelated_source_speech_excluded':True}
        ref=write(root/'source-reference.json',reference)
        write(root/'process.json',{'handoff_id':handoff['handoff_id'],'rate':'25','project_id':'fine',
                                  'timeline_id':'process','source_reference':dp.record(ref)})
        review=write(root/'review.json',{'handoff_id':handoff['handoff_id'],
                     'candidate_fingerprint':snapshot['fingerprint'],'boundaries':proofs})
        return fine.replacement_restore_plan(root,handoff,{},review,current_snapshot=snapshot,
                    subtitle_selection={'segments':[{'display':handoff['segments'][0]['srt']}]})
    finally:sys.path[:]=before


def compiled_verified(root, case='normal'):
    course,m,run,edit,_,_=verified(root,split=False)
    from content_contract import semantic_version_key
    if case=='head_deleted':
        spans=[[0,50,0,1],[70,250,50,1]];deleted=[[50,70]];sf=[50,150];sub_start=200
    elif case=='truncated_seam':
        spans=[[0,100,0,1],[120,250,100,1]];deleted=[[100,120]];sf=[50,170];sub_start=130
    else:
        spans=[[0,250,0,1]];deleted=[];sf=[50,150];sub_start=200
    caption=run/'edited.srt'
    if case=='subtitle_overlap_full':
        cues=[Cue('1',0,10000,('覆盖整段。',))]
    else:
        cues=[Cue('1',0,400,('前句。',)),Cue('2',sub_start*40,8800,('后句。',))]
    caption.write_bytes(serialize(cues))
    scenes={'course_sha256':cp.sha(course),'shots':[{'start':0,'end':250,'class':'lecturer'}]}
    write(run/'scenes.json',scenes)
    edit.update(deleted=deleted,retained=spans,frames=sum(b-a for a,b,_,_ in spans),
                scenes_sha256=cp.sha(run/'scenes.json'),srt_sha256=cp.sha(caption))
    write(run/'edit.json',edit)
    (run/'02-unanchored.otio').unlink();(run/'02.sdk.json').unlink()
    snap=ht.make_snapshot(m,run/'02.otio',spans,caption,stage='02')
    snap=ht.publish_timeline(run/'02-unanchored.otio',run/'02.sdk.json',snap,caption)
    if case=='duration_too_short':sf=[50,51]
    turn={'start':sf[0],'end':sf[1],'purpose':'mantra','action':'keep','has_subtitle':False}
    write(run/'scope.json',{'turns':[turn]})
    media=dp.record(Path(m['source']['path']))
    obs=write(run/'observed.json',{'baseline_fingerprint':snap['fingerprint'],'edit_sha256':cp.sha(run/'edit.json'),
        'window_frames':[0,250],'media_files':[media],
        'result':{'window_frames':[0,250],'audio_observed':True,'reason':'synthetic original sound'}})
    write(run/'evidence/approved-boundaries.json',{'content_route':m['content_route'],
        'speaker_anchors':[],'dialogue_transitions':[],'retained_events':[
            {'purpose':'mantra','source_frames':sf,'obs_path':str(obs),'reason':'synthetic original sound'}]})
    write(run/'evidence/anchors/obs-anchors-visual.json',{
        'version_key':semantic_version_key(m,'stage4'),'baseline_fingerprint':snap['fingerprint'],
        'edit_sha256':cp.sha(run/'edit.json'),'media_files':[{**media,'output_frames':[0,edit['frames']]}],
        'result':{'event_anchors':[],'zero_anchor_reason':'synthetic static',
                  'zero_anchor_windows':[{'output_frames':[0,edit['frames']],'reason':'synthetic static'}]}})
    dc.compile_anchors(course,run)
    return course,m,run,edit,snap,dp.load(run/'reviews/anchors.json')


def compiled_delivery(course,m,run,edit):
    """Run actual delivery producer; no hand-written rough-delivery output."""
    ht.stage(SimpleNamespace(course=course,stage='anchors'),run,m)
    snap=dp.load(run/'anchored.sdk.json')
    finish=dp.load(run/'finish-report.json')
    finish.update(project_id=snap['project_id'],timeline_id=snap['timeline_id'],
        candidate_fingerprint=snap['fingerprint'],edit_sha256=cp.sha(run/'edit.json'))
    qc=dp.load(run/'evidence/join-review/editorial-qc.json');qc['edit_sha256']=cp.sha(run/'edit.json')
    write(run/'evidence/join-review/editorial-qc.json',qc)
    finish['editorial_qc_sha256']=cp.sha(run/'evidence/join-review/editorial-qc.json')
    write(run/'finish-report.json',finish)
    ht.stage(SimpleNamespace(course=course,stage='resolve_03'),run,m)
    args=SimpleNamespace(course=course,run=run,stage='rough_delivery',picture_repair=False,require_residual=False)
    (run/'rough-delivery.json').unlink()
    frozen=dp.load(run/'anchors.json')
    write(run/'anchors.json',{**frozen,'edit_sha256':'stale'})
    with unittest.TestCase().assertRaisesRegex(ValueError,'冻结锚点与 edit.json 不符'):
        cw.run_stage(args)
    assert not (run/'rough-delivery.json').exists()
    write(run/'anchors.json',frozen)
    import time
    with patch.dict('os.environ',{'LV_RECEIVED_AT_EPOCH':str(time.time()-1)}):
        cw.run_stage(args)
    rough=dp.load(run/'rough-delivery.json')
    assert rough['protected_audio_actions']==frozen['protected_audio_actions']
    assert rough['protected_audio_plan']==frozen['protected_audio_plan']
    return dp.context(course,run)


class V10Contracts(unittest.TestCase):
    def test_T01_decode_resource_matrix(self):
        from test_batch_frame_decode import BatchFrameDecodeContractTests
        BatchFrameDecodeContractTests.setUpClass()
        try: BatchFrameDecodeContractTests('test_T01_resource_defaults_and_all_decode_commands').test_T01_resource_defaults_and_all_decode_commands()
        finally: BatchFrameDecodeContractTests.tearDownClass()

    def test_T02_heavy_resource_defaults_and_input_caps(self):
        self.assertEqual(inspect.signature(me._encode_preview_parallel).parameters['workers'].default,3)
        self.assertEqual(inspect.signature(hsb.assemble_stage_a).parameters['max_workers'].default,3)
        for module in (me,hsb,am):
            text=inspect.getsource(module)
            for obsolete in ('len(groups) <= 16','len(groups)>16','preexec_fn'):self.assertNotIn(obsolete,text)
        self.assertIn("min(2, len(pending_jobs))",inspect.getsource(am.export))
        info={'streams':[{'codec_type':'video','index':0,'start_time':'0'},
                         {'codec_type':'audio','index':1,'start_time':'0'}],'format':{'start_time':'0'}}
        args=me._bounded_input('source',Fraction(1),Fraction(2),info)
        self.assertEqual(args[args.index('-threads')+1],'2')

    def test_T03_ppt_and_local_audience_remain_adaptive(self):
        text=inspect.getsource(ba._course_adaptive_enabled)
        self.assertIn("'course.ppt_heavy'",text);self.assertNotIn("and all(s.get('class')",text)
        for profile in ('course.standard','course.ppt_heavy'):
            route={'video_subprofile':profile,'interpretation':'absent','cut_scope':'edges_and_anomaly_silence_only'}
            for local in ('audience','host'):
                self.assertTrue(ba._course_adaptive_enabled(route,[{'class':'lecturer'},{'class':local}],10000,25))
            self.assertFalse(ba._course_adaptive_enabled(route,[{'class':'lecturer'}],2999,25))
            self.assertFalse(ba._course_adaptive_enabled({**route,'interpretation':'present'},[{'class':'lecturer'}],10000,25))
        windows=ba._standard_course_windows(10000,25,[{'start':0,'end':10000,'class':'lecturer'},
            {'start':5000,'end':5025,'class':'host'}],[],[],[],[],900,75)
        self.assertIn('audio_only',str(windows));self.assertIn('audio_visual',str(windows))

    def test_T04_review_order_fragments_and_stale_frozen(self):
        with TemporaryDirectory() as td:
            _,_,run,edit,snap,req=verified(Path(td),split=False)
            write(run/'scope.json',{'turns':[dict(start=a,end=b,action='keep',purpose='mantra') for a,b in [(50,70),(70,100),(100,150)]]})
            write(run/'anchors.json',{'protected_audio_actions':[action(50,70)]})
            req['protected_audio_actions']=[action(),deepcopy(action())]
            for seed in range(3):
                random.Random(seed).shuffle(req['protected_audio_actions']);write(run/'reviews/anchors.json',req)
                cw.prepare_anchors(run);rows=dp.load(run/'anchors.json')['protected_audio_actions']
                self.assertEqual(len(rows),1);self.assertEqual(rows[0]['source_frames'],[50,150])
                self.assertEqual(rows[0]['evidence_ref'],'proof')

    def test_T05_scope_only_is_pending_76(self):
        with TemporaryDirectory() as td:
            _,_,run,_,_,req=verified(Path(td));req['protected_audio_actions']=[]
            write(run/'reviews/anchors.json',req)
            with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
            self.assertEqual(ex.exception.code,76)
            pending=dp.load(run/'anchor-insert-pending.json')
            self.assertTrue(pending['candidates']);self.assertNotIn('rough-cut:',json.dumps(pending))

    def test_T06a_partial_subtitle_120_150_pending(self):
        with TemporaryDirectory() as td:
            _,_,run,edit,snap,req=verified(Path(td),split=False)
            snap['tracks']['subtitle']=[dict(start=90,end=120)]
            snap['fingerprint']=fingerprint(snap);write(run/'02.sdk.json',snap)
            write(run/'scope.json',{'turns':[dict(start=100,end=300,purpose='mantra',action='keep')]})
            edit['retained']=[[0,500,0,1]];write(run/'edit.json',edit)
            req.update(baseline_fingerprint=snap['fingerprint'],edit_sha256=cp.sha(run/'edit.json'),
                       protected_audio_actions=[action(150,300)])
            req['evidence_files']['proof']['baseline_fingerprint']=snap['fingerprint'];write(run/'reviews/anchors.json',req)
            with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
            self.assertEqual(ex.exception.code,76)
            self.assertEqual(dp.load(run/'anchor-insert-pending.json')['candidates'][0]['timeline_frames'],[120,150])

    def test_T06bc_full_subtitles_and_one_frame_residual(self):
        with TemporaryDirectory() as td:
            run,edit,snap=simple(Path(td),subs=[(50,150)])
            for subs in ([dict(start=50,end=150)],[dict(start=51,end=150)]):
                snap['tracks']['subtitle']=subs
                self.assertEqual(rc.chanting_coverage_gaps(run,[],edit=edit,snapshot=snap,request={}),[])

    def test_T06de_rejection_binding_interval_and_real_residual(self):
        with TemporaryDirectory() as td:
            run,edit,snap=simple(Path(td),subs=[(50,150)])
            for reason in ('subtitle_overlap_full','duration_too_short'):
                row=dict(reason_code=reason,axis02_frames=[50,150],edit_sha256=cp.sha(run/'edit.json'),baseline_fingerprint='fp')
                self.assertEqual(rc.chanting_coverage_gaps(run,[],edit=edit,snapshot=snap,request={'protected_audio_rejections':[row]}),[])
                snap['tracks']['subtitle']=[]
                for change in ({},{'edit_sha256':'old'},{'baseline_fingerprint':'old'},{'axis02_frames':[60,140]}):
                    gaps=rc.chanting_coverage_gaps(run,[],edit=edit,snapshot=snap,request={'protected_audio_rejections':[{**row,**change}]})
                    self.assertEqual(gaps[0]['timeline_frames'],[50,150])
                snap['tracks']['subtitle']=[dict(start=50,end=150)]

    def test_T06f_marker_region_rejections_never_exempt(self):
        with TemporaryDirectory() as td:
            run,edit,snap=simple(Path(td))
            for reason in ('marker_conflict','region_conflict'):
                self.assertTrue(rc.chanting_coverage_gaps(run,[],edit=edit,snapshot=snap,request={
                    'protected_audio_rejections':[dict(reason_code=reason,axis02_frames=[50,150],
                    edit_sha256=cp.sha(run/'edit.json'),baseline_fingerprint='fp')]}))

    def test_T07_inverse_mapping_deleted_head_truncation_seam(self):
        with TemporaryDirectory() as td:
            run,edit,snap=simple(Path(td),deleted=[[50,70],[100,120]],
                retained=[[0,50,0,1],[70,100,50,1],[120,500,80,1]])
            for sf,target,expected in [([50,150],[50,110],[[70,100],[120,150]]),([70,150],[65,100],[[85,100],[120,140]])]:
                rows=rc.load_protected_chanting_actions(run,mode='review',edit=edit,snapshot=snap,
                    request={'protected_audio_actions':[action(*sf,axis02_frames=target)]})
                self.assertEqual([r['source_frames'] for r in rows],expected)
                for r in rows:self.assertEqual(r['source_frames'][1]-r['source_frames'][0],r['axis02_frames'][1]-r['axis02_frames'][0])

    def test_T08_existing_markers_do_not_bypass_evidence(self):
        with TemporaryDirectory() as td:
            _,_,run,_,snap,req=verified(Path(td),split=False)
            snap['markers']={str(n):{'color':'Blue','name':'existing','note':'point','duration':1,'customData':'fixture'} for n in (50,150)}
            snap['fingerprint']=fingerprint(snap);write(run/'02.sdk.json',snap)
            req['baseline_fingerprint']=snap['fingerprint'];req['evidence_files']={};write(run/'reviews/anchors.json',req)
            with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
            self.assertEqual(ex.exception.code,76);self.assertTrue(dp.load(run/'anchor-insert-pending.json')['candidates'])
            req['evidence_files']={'proof':dict(dp.record(run/'proof.json'),kind='anchor_boundary_review',
                                               baseline_fingerprint=snap['fingerprint'])}
            req['protected_audio_actions'][0]['evidence_ref']='unregistered'
            write(run/'reviews/anchors.json',req)
            with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
            self.assertEqual(ex.exception.code,76)

    def test_T09_frozen_stale_pseudo_and_empty_legacy(self):
        with TemporaryDirectory() as td:
            run,edit,snap=simple(Path(td))
            for doc in ({'protected_audio_actions':[action()]},{'insert_catalog':[{'evidence_ref':'rough-cut:unsubtitled-chanting'}]}):
                write(run/'anchors.json',doc)
                with self.assertRaises(ValueError):rc.load_protected_chanting_actions(run)
            write(run/'anchors.json',{'anchors':[]});self.assertEqual(rc.load_protected_chanting_actions(run),[])

    def test_T10_T11_AV_slices_share_physical_export_and_real_fine_gate(self):
        with TemporaryDirectory() as td:
            root=Path(td);course,m,run,edit,_,_=verified(root)
            cw.prepare_anchors(run);ctx=finish_fixture(course,m,run,edit);plan=am.prepare(course,run)
            approval=write(run/'approved.json',dict(binding=ctx[-1],purpose='aux-assets',approved=True,
                human_reviewed=True,evidence='synthetic export approval',plan_sha256=cp.sha(plan)))
            with patch.object(am,'export_one',wraps=am.export_one) as encode:
                assets=dp.load(am.export(course,run,plan,approval))
            self.assertEqual(encode.call_count,1)
            self.assertEqual(len(assets['scene_assets']),1)
            self.assertEqual([r['asset_frames'] for r in assets['inserts']],[[0,50],[70,100]])
            self.assertEqual([r['source_frames'] for r in assets['inserts']],[[50,100],[120,150]])
            self.assertEqual([r['asset_source_frames'] for r in assets['inserts']],[[50,150],[50,150]])
            self.assertEqual(assets['inserts'][0]['media'],assets['inserts'][1]['media']);self.assertEqual(assets['audience'],[])
            media=Path(assets['inserts'][0]['media']['path']);stamp=media.stat().st_mtime_ns
            am.export(course,run,plan,approval);self.assertEqual(media.stat().st_mtime_ns,stamp)
            req,status,base=return_fixture(course,m,run,ctx);park_return(run,m,req,base,versioned=True)
            handoff=dp.load(Path(hr.receive(course,run,req,status,versioned=True)['handoff']))
            result=fine_gate(root/'fine',handoff);self.assertEqual(len(dp.load(result)['entries']),2)
            bad=deepcopy(handoff);bad['inserts'][0]['source_frames'][1]+=1
            with self.assertRaisesRegex(ValueError,'等长'):fine_gate(root/'fine-bad',bad)

    def test_T11_audience_does_not_cut_protected_track3(self):
        scenes={'shots':[{'start':50,'end':150,'class':'audience'}]};edit={'confirmed_interpretation_ranges':[[50,150]]}
        self.assertEqual(rc.auxiliary_scene_ranges(scenes,edit,protected_actions=[action()]),[(50,150,2),(50,150,3)])

    def test_T12_names_and_cross_export_path_conflicts(self):
        with TemporaryDirectory() as td:
            course,m,run,edit,_,_=verified(Path(td))
            self.assertIn('念咒001',cp.delivery_name(m,asset='念咒001',extension='.mov'))
            cw.prepare_anchors(run);ctx=finish_fixture(course,m,run,edit);plan=am.prepare(course,run)
            approval=write(run/'approved.json',dict(binding=ctx[-1],purpose='aux-assets',approved=True,
                human_reviewed=True,evidence='synthetic approval',plan_sha256=cp.sha(plan)))
            am.export(course,run,plan,approval)
            spec=write(run/'spec.json',{'inserts':[action(50,100,asset_id='中插001')]})
            with self.assertRaisesRegex(ValueError,'冲突'):am.export_protected_inserts(course,run,spec)

    def test_T13_protected_receipt_split_and_fingerprint(self):
        with TemporaryDirectory() as td:
            course,m,run,edit,_,_=verified(Path(td));cw.prepare_anchors(run);finish_fixture(course,m,run,edit)
            spec=write(run/'spec.json',{'inserts':[action()]});path=am.export_protected_inserts(course,run,spec);doc=dp.load(path)
            self.assertEqual([r['source_frames'] for r in doc['inserts']],[[50,100],[120,150]])
            self.assertEqual([r['timeline_range'] for r in doc['inserts']],[[50,100],[100,130]])
            self.assertEqual(len(am.protected_insert_rows(run,dp.load(run/'anchored.sdk.json'))),2)
            for value in (None,'old'):
                write(path,{**doc,'timeline_fingerprint':value})
                with self.assertRaises(ValueError):am.protected_insert_rows(run,dp.load(run/'anchored.sdk.json'))

            write(path,doc)
            rough=dp.load(run/'rough-delivery.json');rough['insert_boundaries']=[];write(run/'rough-delivery.json',rough)
            frozen=dp.load(run/'anchors.json');frozen['insert_boundaries']=[];write(run/'anchors.json',frozen)
            write(run/'03.receipt.json',{'status':'no-audience-or-inserts'})
            ctx=dp.context(course,run);req,status,base=return_fixture(course,m,run,ctx)
            park_return(run,m,req,base,versioned=True)
            handoff=dp.load(Path(hr.receive(course,run,req,status,versioned=True)['handoff']))
            self.assertEqual([r['source_frames'] for r in handoff['inserts']],[[50,100],[120,150]])
            self.assertEqual(len(dp.load(fine_gate(Path(td)/'fine-protected',handoff))['entries']),2)

    def test_T14_all_input_mutations_and_pointer_rollback(self):
        with TemporaryDirectory() as td:
            course,m,run,edit,_,_=verified(Path(td),split=False);cw.prepare_anchors(run);ctx=finish_fixture(course,m,run,edit)
            rough=dp.load(run/'rough-delivery.json');rough['insert_boundaries']=[];write(run/'rough-delivery.json',rough)
            frozen=dp.load(run/'anchors.json');frozen['insert_boundaries']=[];write(run/'anchors.json',frozen)
            # No 03 assets in this identity-only fixture; media/evidence is exercised in T15.
            write(run/'03.receipt.json',{'status':'no-audience-or-inserts'});ctx=dp.context(course,run)
            req,status,base=return_fixture(course,m,run,ctx);aux=run/'aux-assets.json';prot=run/'protected-inserts.json'
            v9=digest({'request':dp.load(req),'shared_plan':dp.load(run/'languages/蒙古语/team/segments.json')['shared_plan']})
            old_dir=Path(m['root'])/'临时'/m['content']/'fine-edit/蒙古语/handoffs'/v9[:24]
            old=write(old_dir/'handoff.json',{'v9':'immutable'}).read_bytes();revisions={}
            history={}
            for pstate,astate in ((0,0),(0,1),(0,2),(0,0),(1,0),(2,0),(0,0),
                                  (1,1),(2,1),(2,2),(1,2),(1,1),(0,1),(0,0)):
                if astate:write(aux,{'identity':astate})
                else:aux.unlink(missing_ok=True)
                if pstate:write(prot,{'timeline_fingerprint':ctx[3]['fingerprint'],
                    'edit_sha256':cp.sha(run/'edit.json'),'inserts':[], 'synthetic_version':pstate})
                else:prot.unlink(missing_ok=True)
                revision,directory=park_return(run,m,req,base,versioned=True)
                result=hr.receive(course,run,req,status,versioned=True);handoff=dp.load(Path(result['handoff']))
                self.assertEqual(handoff['intake_revision'],revision);self.assertEqual(handoff['content_category'],'course')
                spec=importlib.util.spec_from_file_location('v10_category',FINE/'vendor/long-video-resolve-fine-edit/scripts/fine_content_category.py')
                category=importlib.util.module_from_spec(spec);spec.loader.exec_module(category)
                self.assertEqual(category.resolve(handoff,m,required=True)['category'],'course')
                self.assertEqual(handoff['protected_inserts_sha256'],cp.sha(prot) if prot.is_file() else None)
                self.assertEqual(handoff['aux_assets_sha256'],cp.sha(aux) if aux.is_file() else None)
                pointer=dp.load(directory.parent.parent/'active-handoff.json')
                self.assertEqual(pointer,{'handoff':dp.record(Path(result['handoff'])),'handoff_id':handoff['handoff_id']})
                self.assertEqual(hr.receive(course,run,req,status,versioned=True)['status'],'already-handed-off')
                self.assertEqual(dp.load(directory.parent.parent/'active-handoff.json'),pointer)
                key=(pstate,astate)
                if key in revisions:self.assertEqual(revision,revisions[key])
                revisions[key]=revision;self.assertEqual((old_dir/'handoff.json').read_bytes(),old)
                for path,raw in history.items():self.assertEqual(path.read_bytes(),raw)
                history[Path(result['handoff'])]=Path(result['handoff']).read_bytes()
            self.assertEqual(len(set(revisions.values())),9)
            _,directory=park_return(run,m,req,base,versioned=False)
            legacy=deepcopy(handoff);legacy.pop('intake_revision');legacy.pop('handoff_insert_contract')
            legacy['handoff_id']=digest({k:v for k,v in legacy.items() if k!='handoff_id'});write(directory/'handoff.json',legacy)
            with self.assertRaisesRegex(ValueError,'--new-base'):hr.receive(course,run,req,status)

    def test_T15_real_chain_first_run_receipt_resume_and_preflight(self):
        with TemporaryDirectory() as td:
            root=Path(td);course,m,run,edit,_,_=verified(root)
            cw.prepare_anchors(run);ctx=finish_fixture(course,m,run,edit)
            from course_runner import Runner
            Runner.delivery_receipts(SimpleNamespace(run=run));plan=am.prepare(course,run)
            approval=write(run/'approved.json',dict(binding=ctx[-1],purpose='aux-assets',approved=True,
                human_reviewed=True,evidence='synthetic approval',plan_sha256=cp.sha(plan)))
            am.export(course,run,plan,approval)
            protected=write(run/'protected-spec.json',{'inserts':[{
                **action(0,40,event='subtitled-original'), 'has_subtitle':True, 'restore_mode':'replace_av_keep_subtitle'}]})
            am.export_protected_inserts(course,run,protected)
            req,status,base=return_fixture(course,m,run,ctx,padded=True)
            write(status,{'account':'synthetic','responses_by_task':{'synthetic-1':{
                'id':'synthetic-1','status':'completed','output_language':'Mongolian','video_url':'https://synthetic.test/return.mp4'}}})
            data=Path(m['source']['path']).read_bytes()
            # Offline transport supplies real CFR bytes; download/probe/hash/AV
            # evidence and length gates all execute unmodified.
            with patch.object(hr,'fetch',side_effect=lambda request,reader,**kw:reader(BytesIO(data))):
                result=hr.receive(course,run,req,status,versioned=True)
            hp=Path(result['handoff']);handoff=dp.load(hp)
            self.assertEqual(hr.ready_assets(run,ctx[1],ctx[-1])['audience'],[]);self.assertEqual(len(handoff['inserts']),3)
            restored=next(r for r in handoff['inserts'] if r['event_id']=='subtitled-original')
            self.assertEqual(restored['after']['frame'],40)
            self.assertLessEqual(restored['after']['frame'],base['segments'][0]['frames'][1])
            fine_gate(root/'fine',handoff)
            code="import sys; from pathlib import Path; from fine_runtime import Runtime,load; from fine_headless import preflight; from fine_probe import probe_tool; h=load(Path(sys.argv[1])); c=load(Path(h['course']['path'])); rt=Runtime(Path(sys.argv[2]),{}); rt.attempt={'subprocess_attempts':[]}; assert preflight(rt,h,c,probe_tool(),Path(sys.argv[2])/'cache',2)['status']=='ready'"
            checked=subprocess.run([sys.executable,'-B','-c',code,str(hp),str(root/'preflight')],cwd=FINE/'scripts',
                           capture_output=True,timeout=90)
            self.assertEqual(checked.returncode,0,checked.stderr.decode())
            hashes={p:cp.sha(p) for p in (run/'aux-assets.json',hp)}
            cw.prepare_anchors(run);ht.stage(SimpleNamespace(course=course,stage='resolve_03'),run,m)
            Runner.delivery_receipts(SimpleNamespace(run=run));am.export(course,run,plan,approval)
            self.assertEqual(hr.receive(course,run,req,status,versioned=True)['status'],'already-handed-off')
            self.assertEqual({p:cp.sha(p) for p in hashes},hashes)


    def test_T06d_T06f_T07_compiler_bound_rejections_and_marker_preservation(self):
        from content_contract import semantic_version_key
        for case in ('subtitle_overlap_full','duration_too_short','existing_marker','deleted_head','truncated_seam'):
            with self.subTest(case=case), TemporaryDirectory() as td:
                root=Path(td);run,edit,snap=simple(root)
                write(root/'course.json',{})
                snap.update(start=0,end=500,tracks={'subtitle':[]})
                sf=[50,150]
                if case=='subtitle_overlap_full':snap['tracks']['subtitle']=[dict(start=0,end=500)]
                if case=='duration_too_short':sf=[50,51]
                if case=='existing_marker':
                    snap['markers']={'50':{'color':'Blue','name':'existing','note':'point','duration':1,'customData':'fixture'}}
                if case in ('deleted_head','truncated_seam'):
                    edit.update(deleted=[[50,70],[100,120]],retained=[[0,50,0,1],[70,100,50,1],[120,500,80,1]])
                    sf=[50,150]
                    if case=='truncated_seam':snap['tracks']['subtitle']=[dict(start=100,end=500)]
                write(run/'02.sdk.json',snap);write(run/'edit.json',edit)
                write(run/'scenes.json',{'shots':[]})
                media=run/'synthetic-observation.wav';media.write_bytes(b'synthetic observation source')
                obs=write(run/'observed.json',{'baseline_fingerprint':'fp','edit_sha256':cp.sha(run/'edit.json'),
                    'window_frames':[0,500],'media_files':[dp.record(media)],
                    'result':{'window_frames':[0,500],'audio_observed':True,'reason':'synthetic protected signal'}})
                write(run/'evidence/approved-boundaries.json',{'speaker_anchors':[],'dialogue_transitions':[],
                    'retained_events':[dict(purpose='mantra',source_frames=sf,obs_path=str(obs),reason='synthetic original sound')]})
                write(run/'evidence/anchors/obs-anchors-visual.json',{'baseline_fingerprint':'fp','edit_sha256':cp.sha(run/'edit.json'),
                    'media_files':[dict(dp.record(media),output_frames=[0,500])],
                    'result':{'event_anchors':[],'zero_anchor_reason':'synthetic no gesture',
                              'zero_anchor_windows':[{'output_frames':[0,500],'reason':'synthetic static'}]}})
                dc.compile_anchors(root/'course.json',run)
                result=dp.load(run/'reviews/anchors.json')
                if case in ('subtitle_overlap_full','duration_too_short'):
                    row,=result['protected_audio_rejections']
                    self.assertEqual(row['reason_code'],case)
                    self.assertEqual(row['edit_sha256'],cp.sha(run/'edit.json'))
                    self.assertEqual(row['baseline_fingerprint'],'fp')
                    self.assertEqual(row['source_frames'],sf)
                else:
                    self.assertTrue(result['protected_audio_actions'])
                    for row in result['protected_audio_actions']:
                        self.assertEqual(row['source_frames'][1]-row['source_frames'][0],
                                         row['axis02_frames'][1]-row['axis02_frames'][0])
                    if case=='existing_marker':
                        self.assertTrue(result['protected_audio_actions'][0]['skip_new_marker'])
                    if case=='deleted_head':
                        self.assertEqual([r['source_frames'] for r in result['protected_audio_actions']],[[70,100],[120,150]])
                    if case=='truncated_seam':
                        self.assertEqual([r['source_frames'] for r in result['protected_audio_actions']],[[70,100],[120,140]])

    def test_T13_padding_end_before_and_partial_overlap_tail(self):
        from shared_padding import PaddingMap
        padding=PaddingMap('test',500,510,Fraction(25),'25',(150,),(0,10),(),(), 'binding')
        self.assertEqual(hr._map_axis02_to_base(150,padding,side='before'),150)
        self.assertEqual(hr._map_axis02_to_base(150,padding),160)
        events=hr.extract_protected_audio_events({},[
            dict(event_id='a',protected_audio_kind='mantra',axis02_frames=[50,100]),
            dict(event_id='b',protected_audio_kind='mantra',axis02_frames=[75,150])],
            {'rate':'25','segments':[dict(ordinal=1,frames=[0,150])]})
        self.assertEqual([e['axis02_frames'] for e in events],[[50,100],[100,150]])


    def test_T10_physical_protected_catalog_offsets_and_continuous_shots(self):
        with TemporaryDirectory() as td:
            root=Path(td);course,m,run,_,_,_=verified(root)
            edit={'retained':[[100,120,0,1],[120,140,20,2],[160,200,40,3]],
                  'confirmed_interpretation_ranges':[]}
            cat,rows,_=am.protected_audio_catalog({'shots':[]},edit,[],run,protected_actions=[action(100,200)])
            self.assertEqual(len(cat),1)
            markers=rc.auxiliary_markers([(100,200,3)],cat)
            note=json.loads(markers[0]['note'])
            self.assertEqual(note['timeline_ranges'],[[0,40],[40,80]])
            self.assertEqual(len(note['usages']),2)
            self.assertEqual([r['asset_frames'] for r in rows],[[0,40],[60,100]])
            self.assertEqual([r['source_frames'] for r in rows],[[100,140],[160,200]])
            self.assertEqual([r['asset_source_frames'] for r in rows],[[100,200],[100,200]])
            media=am.export_spans_exact(m['source'],Fraction(25),[(100,200)],root/'physical.mov',root/'physical.json',{})
            for r in rows:r.update(media=media,source_rate='25',ordinal=1)
            handoff={'handoff_id':'synthetic','inserts':rows,'segments':[dict(ordinal=1,
                video=dp.record(Path(m['source']['path'])),srt=dp.record(run/'edited.srt'),source_ids_by_cue={'1':['1'],'2':['2']})]}
            self.assertEqual(len(dp.load(fine_gate(root/'fine-protected',handoff))['entries']),2)

    def test_T12_protected_audio_export_bucket_and_reverse_collision(self):
        with TemporaryDirectory() as td:
            course,m,run,edit,snap,req=verified(Path(td),split=False)
            scenes=dp.load(run/'scenes.json')
            scenes['shots']=[dict(start=0,end=250,**{'class':'lecturer'})]
            write(run/'scenes.json',scenes)
            edit['scenes_sha256']=cp.sha(run/'scenes.json');write(run/'edit.json',edit)
            req['edit_sha256']=cp.sha(run/'edit.json');req['insert_actions']=[];write(run/'reviews/anchors.json',req)
            cw.prepare_anchors(run);ctx=finish_fixture(course,m,run,edit);plan=am.prepare(course,run)
            approval=write(run/'approved.json',dict(binding=ctx[-1],purpose='aux-assets',approved=True,
                human_reviewed=True,evidence='synthetic approval',plan_sha256=cp.sha(plan)))
            # Same-name protected export happens first; aux export must reject it
            # before entering its encoder, even with otherwise current approvals.
            spec=write(run/'spec.json',{'inserts':[action(asset_id='念咒001')]})
            am.export_protected_inserts(course,run,spec)
            with patch.object(am,'export_one',wraps=am.export_one) as encode:
                with self.assertRaisesRegex(ValueError,'冲突'):am.export(course,run,plan,approval)
            self.assertEqual(encode.call_count,0)
            # Use a fresh output name for the separate export, retaining its receipt.
            old=dp.load(run/'protected-inserts.json')
            for r in old['inserts']:Path(r['media']['path']).unlink()
            (run/'protected-inserts.json').unlink()
            result=dp.load(am.export(course,run,plan,approval))
            self.assertEqual(result['audience'],[])
            self.assertEqual(len(result['inserts']),1)
            self.assertEqual(result['scene_assets'][0]['kind'],'protected_audio')
            self.assertIn('/中插素材/',result['inserts'][0]['media']['path'])



    def test_T06e_invalid_rejections_write_pending_and_exit_76(self):
        with TemporaryDirectory() as td:
            _,_,run,edit,snap,req=verified(Path(td))
            req['protected_audio_actions']=[]
            row={'reason_code':'subtitle_overlap_full','axis02_frames':[50,130],
                 'edit_sha256':cp.sha(run/'edit.json'),'baseline_fingerprint':snap['fingerprint']}
            for change in ({'edit_sha256':'old'},{'baseline_fingerprint':'old'},
                           {'axis02_frames':[70,100]},{'reason_code':'marker_conflict'},{'reason_code':'region_conflict'}):
                req['protected_audio_rejections']=[{**row,**change}]
                write(run/'reviews/anchors.json',req)
                with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
                self.assertEqual(ex.exception.code,76)
                pending=dp.load(run/'anchor-insert-pending.json')['candidates']
                self.assertEqual([r['timeline_frames'] for r in pending[:2]],[[50,100],[100,130]])
                self.assertTrue(any('protected_audio_rejections' in r['reason'] for r in pending[2:]))


    def test_r2_F001_compile_to_receive_real_delivery_three_cases(self):
        from course_runner import Runner
        for case in ('normal','head_deleted','truncated_seam'):
            with self.subTest(case=case), TemporaryDirectory() as td:
                root=Path(td)
                course,m,run,edit,snap,packet=compiled_verified(root,case)
                anchor,=packet['anchors']
                self.assertEqual(anchor['color'],'Cyan')
                self.assertNotIn('source_frames',anchor)
                acts=packet['protected_audio_actions']
                if case=='truncated_seam':
                    self.assertEqual([a['source_frames'] for a in acts],[[50,100],[120,150]])
                    self.assertEqual([a['event_id'] for a in acts],[anchor['event_id']+'-k01',anchor['event_id']+'-k02'])
                    self.assertTrue(all(a['parent_event_id']==anchor['event_id'] for a in acts))
                elif case=='head_deleted':
                    self.assertEqual(acts[0]['source_frames'],[70,150])
                else:self.assertEqual(acts[0]['source_frames'],[50,150])
                cw.prepare_anchors(run)
                self.assertEqual(rc.load_protected_chanting_actions(run),dp.load(run/'anchors.json')['protected_audio_actions'])
                ctx=compiled_delivery(course,m,run,edit)
                Runner.delivery_receipts(SimpleNamespace(run=run))
                plan=am.prepare(course,run)
                approval=write(run/'approved.json',dict(binding=ctx[-1],purpose='aux-assets',approved=True,
                    human_reviewed=True,evidence='synthetic approval',plan_sha256=cp.sha(plan)))
                am.export(course,run,plan,approval)
                assets=hr.ready_assets(run,ctx[1],ctx[-1]);self.assertEqual(len(assets['inserts']),len(acts))
                req,status,base=return_fixture(course,m,run,ctx)
                park_return(run,m,req,base,versioned=True)
                result=hr.receive(course,run,req,status,versioned=True)
                self.assertEqual(result['status'],'handoff-ready')
                handoff=dp.load(Path(result['handoff']))
                self.assertEqual(len(handoff['inserts']),len(acts))
                fine_gate(root/'fine-r2',handoff)
                self.assertEqual(hr.receive(course,run,req,status,versioned=True)['status'],'already-handed-off')

    def test_r2_F001_orphan_and_mismatched_cyan_rejected_in_both_modes(self):
        with TemporaryDirectory() as td:
            course,m,run,edit,snap,packet=compiled_verified(Path(td))
            variants=[]
            orphan=deepcopy(packet);orphan['protected_audio_actions']=[];variants.append((orphan,'缺对应'))
            for key,value,error in (('duration',99,'区间不一致'),('evidence_ref','other','不一致'),
                                    ('protected_audio_kind','tibetan-in-chinese-lecture','不一致'),
                                    ('source_frames',[50,151],'源帧不一致')):
                changed=deepcopy(packet);changed['anchors'][0][key]=value;variants.append((changed,error))
            for changed,error in variants:
                write(run/'reviews/anchors.json',changed)
                with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
                self.assertEqual(ex.exception.code,76)
                self.assertIn(error,dp.load(run/'anchor-insert-pending.json')['reason'])
                write(run/'anchors.json',{**changed,'edit_sha256':cp.sha(run/'edit.json'),
                    'review_sha256':cp.sha(run/'reviews/anchors.json'),'protected_audio_schema':rc.PROTECTED_AUDIO_SCHEMA})
                with self.assertRaisesRegex(ValueError,error):rc.load_protected_chanting_actions(run,mode='frozen')
            valid=deepcopy(packet);valid['anchors'][0]['source_frames']=[50,150]
            write(run/'reviews/anchors.json',valid);cw.prepare_anchors(run)
            self.assertTrue(rc.load_protected_chanting_actions(run))

    def test_r2_F002_joins_actual_batch_defaults_explicit_and_env(self):
        import concurrent.futures
        import joins_evidence as je
        import os
        for workers,env in ((None,''),(4,''),(4,'1')):
            with self.subTest(workers=workers,env=env), TemporaryDirectory() as td:
                course,m,run,edit,snap,req=verified(Path(td))
                chunks=[];pools=[]
                original_chunk=ei._decode_chunk_to_bytes
                original_pool=concurrent.futures.ThreadPoolExecutor
                def chunk(*args,**kw):
                    chunks.append(len(args[1]))
                    return original_chunk(*args,**kw)
                def pool(*args,**kw):
                    pools.append(kw['max_workers'])
                    return original_pool(*args,**kw)
                kwargs={} if workers is None else {'max_workers':workers}
                with patch.dict(os.environ,{'LV_FRAME_BATCH_CHUNK_SIZE':'','LV_FRAME_BATCH_MAX_WORKERS':env}), \
                     patch.object(ei,'_probe_video_resolution',return_value=(3840,2160)), \
                     patch.object(ei,'_decode_chunk_to_bytes',side_effect=chunk), \
                     patch.object(concurrent.futures,'ThreadPoolExecutor',side_effect=pool):
                    report=je.prepare_join_evidence(course,run,**kwargs)
                self.assertTrue(report['items'])
                self.assertTrue(chunks);self.assertTrue(pools)
                self.assertLessEqual(max(chunks),3)
                self.assertLessEqual(max(chunks)*max(pools),3 if env else 6)
                self.assertEqual(max(pools),1 if env else 2)

    def test_r2_F003_scope_kind_does_not_shadow_purpose(self):
        with TemporaryDirectory() as td:
            run,edit,snap=simple(Path(td))
            write(run/'scope.json',{'turns':[dict(start=50,end=150,action='keep',kind='speech',purpose='mantra')]})
            self.assertEqual(rc.chanting_coverage_gaps(run,[],edit=edit,snapshot=snap,request={})[0]['timeline_frames'],[50,150])

    def test_r2_F003_active_rejections_without_additional_scope_gap(self):
        for case in ('subtitle_overlap_full','duration_too_short'):
            with self.subTest(case=case), TemporaryDirectory() as td:
                _,_,run,edit,snap,packet=compiled_verified(Path(td),case)
                self.assertFalse(packet['protected_audio_actions'])
                self.assertTrue(packet['protected_audio_rejections'])
                cw.prepare_anchors(run)
                self.assertFalse((dp.load(run/'anchor-insert-pending.json') if (run/'anchor-insert-pending.json').exists() else {}).get('candidates'))
                for change in ({'edit_sha256':'old'},{'baseline_fingerprint':'old'},{'reason_code':'marker_collision'},
                               {'axis02_frames':[10,11,12]},None):
                    bad=deepcopy(packet)
                    if change is None:bad['protected_audio_rejections'][0]='invalid record'
                    else:bad['protected_audio_rejections'][0].update(change)
                    write(run/'reviews/anchors.json',bad)
                    with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
                    self.assertEqual(ex.exception.code,76)
                    self.assertTrue(any(r['reason']=='protected_audio_rejections 绑定/原因或无字幕残余复核不通过'
                        for r in dp.load(run/'anchor-insert-pending.json')['candidates']))
        with TemporaryDirectory() as td:
            _,_,run,edit,snap,packet=compiled_verified(Path(td))
            row={'reason_code':'duration_too_short','axis02_frames':[50,150],
                 'edit_sha256':cp.sha(run/'edit.json'),'baseline_fingerprint':snap['fingerprint']}
            # Scope is fully covered by valid P1; only the invalid rejection adds pending.
            packet['protected_audio_rejections']=[row];write(run/'reviews/anchors.json',packet)
            self.assertTrue(rc.chanting_coverage_gaps(run,packet['protected_audio_actions'],
                edit=edit,snapshot=snap,request=packet))
            with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
            self.assertEqual(ex.exception.code,76)

    def test_r2_F004_marker_skip_flag_and_F001_laughter_compat(self):
        with TemporaryDirectory() as td:
            _,_,run,_,_,req=verified(Path(td))
            req['anchors'][0]['skip_new_marker']=True;write(run/'reviews/anchors.json',req)
            with self.assertRaises(SystemExit) as ex:cw.prepare_anchors(run)
            self.assertEqual(ex.exception.code,76)
            self.assertIn('anchors 不允许携带 skip_new_marker',dp.load(run/'anchor-insert-pending.json')['reason'])
            write(run/'anchors.json',{'anchors':[dict(event_id='old-laugh',kind='no_subtitle_interaction',
                protected_audio_kind='laughter',frame=40,duration=20,evidence_ref='old')],
                'insert_catalog':[{'protected_audio_kind':'laughter'}]})
            self.assertEqual(rc.load_protected_chanting_actions(run,mode='frozen'),[])

    def test_r2_F006_implicit_number_follows_aux_and_all_explicit_names(self):
        with TemporaryDirectory() as td:
            course,m,run,edit,snap,packet=compiled_verified(Path(td));cw.prepare_anchors(run)
            ctx=compiled_delivery(course,m,run,edit)
            plan=am.prepare(course,run);approval=write(run/'approved.json',dict(binding=ctx[-1],
                purpose='aux-assets',approved=True,human_reviewed=True,evidence='synthetic approval',plan_sha256=cp.sha(plan)))
            assets=dp.load(am.export(course,run,plan,approval));self.assertEqual(assets['inserts'][0]['asset_id'],'念咒001')
            act=deepcopy(packet['protected_audio_actions'][0])
            spec=write(run/'spec.json',{'inserts':[act]})
            self.assertEqual(dp.load(am.export_protected_inserts(course,run,spec))['inserts'][0]['asset_id'],'念咒002')
            explicit={**act,'asset_id':'念咒001'}
            write(spec,{'inserts':[explicit]})
            with self.assertRaisesRegex(ValueError,'中插输出路径冲突'):am.export_protected_inserts(course,run,spec)
            # Explicit names reserve their suffix even when an unnamed row occurs earlier.
            write(spec,{'inserts':[{**act,'event_id':'auto','source_frames':[50,70],'axis02_frames':[50,70]},
                                  {**act,'event_id':'named','asset_id':'念咒005','source_frames':[70,90],'axis02_frames':[70,90]}]})
            self.assertEqual([r['asset_id'] for r in dp.load(am.export_protected_inserts(course,run,spec))['inserts']],
                             ['念咒006','念咒005'])


if __name__ == '__main__':
    unittest.main()
