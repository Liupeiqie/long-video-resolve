"""Synthetic/offline flight-title tests; the SDK is never connected."""
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import fine_flying_titles as f


def inputs():
    handoff={'handoff_id':'h','language':'蒙语','binding':{'project_id':'p'}}
    process={'handoff_id':'h','project_id':'p','timeline_id':'t','timeline':'测试-蒙语 过程'}
    snapshot={'schema':2,'project_id':'p','timeline_id':'t','name':process['timeline'],
              'start':0,'end':20000,'markers':{'2':{'name':'保护标记'}},
              'settings':{'timelineResolutionWidth':'1920','timelineResolutionHeight':'1080','timelineFrameRate':'50'},
              'tracks':{'video':[],'audio':[],'subtitle':[]},
              'track_meta':{'video':[{'index':1},{'index':2},{'index':3},{'index':4}], 'audio':[],'subtitle':[]},
              'sources':{},'active_captions':{'track':1,'frames':[[50,100],[14950,15050],[17990,18100]]}}
    snapshot['fingerprint']=f.fingerprint(snapshot)
    text={k:{slot:'例 '+slot for slot in row[2]} for k,row in f.KINDS.items()}
    text['chinese_course']['date']='2026/11/26'
    text['target_course']['topic']='Мөр 1\nМөр "2"'
    profiles={k:{slot:{'font':'fixture font','style':'Regular'} for slot in row[2]} for k,row in f.KINDS.items()}
    profiles['target_course']['topic'].update(center_x=0.2,center_y=0.6,tracking=1.2)
    profile={'schema':1,'raster':[1920,1080],'text_direction':'ltr','language':'蒙语',
             'version':'fixture profile v1','evidence':'fixture glyph sample','styles':profiles}
    review={'handoff_id':'h','timeline_fingerprint':snapshot['fingerprint'],'main_frames':[0,19500],
            'caption_timing_verified':True,
            'ending':{'status':'applause','frame':18500,'evidence':'fixture applause'},
            'text':text,'text_evidence':'fixture version'}
    return handoff,process,snapshot,profile,review


def synthetic_plan(*args):
    return f.make_plan(*args, originals=f.native_templates())


class FlyingTitleTests(unittest.TestCase):
    def test_audited_display_reduction_keeps_full_source_and_university(self):
        from copy import deepcopy
        h,_,_,_,r=inputs();h['binding']['content']='演讲'
        course={'course':'地点 机构【原题】','content':'演讲'}
        heading='Орчин үеийн нийгэм: анхаарал төвлөрөл ба бясалгал'
        short='анхаарал төвлөрөл ба бясалгал'
        venue='АНУ, Нью-Хейвен, Йелийн их сургууль';name='Йелийн их сургууль'
        r['translation_source']={'status':'approved-title-row','language':'蒙古语',
            'sheet':'测试飞标表','row':2,
            'course':{'session':'地点 机构','chinese_title':'原题','content':'演讲'},
            'source_sha256':'a'*64,'workbook_sha256':'b'*64,
            'fields':{'title':heading,'subtitle':'','venue':venue,
                      'date':r['text']['target_course']['date'],'speaker':r['text']['speaker']['target_name']}}
        source=deepcopy(r['translation_source'])
        r['text']['target_course'].update(topic=short,venue=name)
        with self.assertRaisesRegex(ValueError,'已批翻译'):f.validate_translation_source(h,course,r)
        r['copy_fit']={
            'topic':{'before':heading,'after':short,'action':'select-theme-clause',
                     'reason':'保留本课的专注与禅修主题','content_evidence':'测试课程内容摘要：专注和禅修'},
            'venue':{'before':venue,'after':name,'university_name':name,'action':'drop-extra-location',
                     'reason':'去掉附加国家和城市','content_evidence':'测试原始场地记录保留完整大学名'}}
        f.validate_translation_source(h,course,r)
        self.assertEqual(r['translation_source'],source)
        from fine_title_source import apply_row
        self.assertEqual(apply_row(r,source)['text']['target_course'],r['text']['target_course'])
        bad=deepcopy(r);bad['copy_fit']['venue']['university_name']=venue
        with self.assertRaisesRegex(ValueError,'大学正式名称'):f.validate_translation_source(h,course,bad)
        bad=deepcopy(r);bad['text']['target_course']['date']='changed'
        with self.assertRaisesRegex(ValueError,'已批翻译'):f.validate_translation_source(h,course,bad)
        bad=deepcopy(r);bad['text']['target_course']['topic']='new topic';bad['copy_fit']['topic']['after']='new topic'
        with self.assertRaisesRegex(ValueError,'完整部分'):f.validate_translation_source(h,course,bad)

    def test_native_word_spacing_is_editable_read_back_and_does_not_change_badge(self):
        h,pr,s,p,r=inputs();p['styles']['target_course']['topic']['word_spacing']=.8
        _,comps=synthetic_plan(h,pr,s,p,r)
        source=comps['target_course'];nodes=f.kind_blocks(source)
        self.assertEqual(f.word_spacing(nodes[1][2]),.8)
        self.assertEqual(f.word_spacing(nodes[4][2]),1)
        wrong=source.replace('WordSpacing = Input { Value = 0.8 }','WordSpacing = Input { Value = 0.9 }')
        with self.assertRaisesRegex(ValueError,'word_spacing'):
            f.verify_composition('target_course',wrong,source,f.native_templates()['target_course'])
        bad=dict(p['styles']['target_course']['topic']);bad['word_spacing']=0
        p['styles']['target_course']['topic']=bad
        with self.assertRaisesRegex(ValueError,'word_spacing'):f.validate_profile(p,'蒙语',[1920,1080])

    def test_word_spacing_rejects_stale_width_cache(self):
        import fine_title_pack as packs
        p=packs.load_profile('mn',require_verified=False);p['styles']['target_course']['topic']['word_spacing']=.9
        # RC18 packs use native per-course fitting; exercise the still-supported
        # legacy custom-profile cache guard with an explicitly supplied cache.
        p['layout']['metadata_alignment']={'target_course':{'topic':{
            'font':p['styles']['target_course']['topic']['font'],
            'style':p['styles']['target_course']['topic']['style']}}}
        text={'target_course':{'topic':'ӨНӨӨГИЙН НИЙГЭМ','venue':'Еврейн их сургууль','date':'2017.12.18'},
              'speaker':{'target_name':'Хэнпо Содаргье','chinese_name':'索达吉堪布宣讲'},
              'chinese_course':{'topic':'专注与禅修','venue':'大学','date':'2017/12/18'}}
        originals=f.templates_for({'language':'蒙语','language_code':'mn'},p)
        with self.assertRaisesRegex(ValueError,'测量缓存'):f.editable_compositions(p,text,originals)

    def test_supervised_plan_repeats_cycle_clips_at_applause(self):
        self.assertEqual(f.schedule(0,24510,'50'),[
            {'kind':'target_course','frames':[0,15000]},
            {'kind':'speaker','frames':[15000,18000]},
            {'kind':'chinese_course','frames':[18000,24000]},
            {'kind':'target_course','frames':[24000,24510]}])
        p, _ = synthetic_plan(*inputs())
        self.assertEqual(p['clips'][-1],{'kind':'chinese_course','frames':[17990,18500]})
        self.assertEqual(p['binding']['language'],'蒙语')

    def test_caption_aligned_schedule_keeps_nominal_cadence_stop_and_logs_fallback(self):
        result,notes=f.caption_aligned_schedule(100,24110,'50',[(40,210),(14960,15050),(18101,18120)])
        self.assertEqual([c['frames'] for c in result],[[100,15050],[15050,18101],[18101,24100],[24100,24110]])
        self.assertEqual([r['reason'] for r in notes],
                         ['subtitle-boundary','subtitle-boundary','no-boundary-within-3s'])
        self.assertEqual([r['nominal_frame'] for r in notes],[15100,18100,24100])
        with self.assertRaisesRegex(ValueError,'重叠'):
            f.caption_aligned_schedule(0,24000,'50',[(40,210),(209,2000)])

    def test_flights_reject_timing_not_verified(self):
        h,p,s,profile,r=inputs()
        r.pop('caption_timing_verified')
        with self.assertRaisesRegex(ValueError,'最终字幕'):
            synthetic_plan(h,p,s,profile,r)

    def test_fractional_cumulative_rounding_and_rtl_needs_evidence(self):
        from fractions import Fraction
        for rate,real_rate in (('23.976',Fraction(24000,1001)),('29.97',Fraction(30000,1001))):
            plan=f.schedule(0,100000,rate)
            for idx,item in enumerate(plan[:-1]):
                periods,which=divmod(idx,3)
                absolute=(periods*480+(300,360,480)[which])*real_rate
                self.assertLessEqual(abs(item['frames'][1]-absolute),Fraction(1,2))
                self.assertEqual(item['frames'][1],plan[idx+1]['frames'][0])
        h,pr,s,p,r=inputs()
        p['text_direction']='rtl'
        self.assertEqual(synthetic_plan(h,pr,s,p,r)[0]['profile_check'],'needs-rtl-verification')
        p.update(rtl_verified=True,rtl_layout_evidence='approved visible script shaping')
        self.assertEqual(synthetic_plan(h,pr,s,p,r)[0]['profile_check'],'profile-reviewed')

    def test_approved_workbook_row_must_match_authoritative_course_and_content(self):
        h,_,_,_,r=inputs()
        course={'course':'地点 机构【原题】','content':'问答'}
        h['binding']['content']='问答'
        r['translation_source']={'status':'approved-title-row','language':'蒙古语',
            'course':{'session':'地点 机构','chinese_title':'原题','content':'问答'},
            'source_sha256':'a'*64,'workbook_sha256':'b'*64,'fields':
             {'title':r['text']['target_course']['topic'],'subtitle':'确认副标题',
              'venue':r['text']['target_course']['venue'],'date':r['text']['target_course']['date'],
              'speaker':r['text']['speaker']['target_name']}}
        f.validate_translation_source(h,course,r)
        for invalid in ({**course,'course':'地点 机构【不同原题】'},{**course,'content':'演讲'}):
            with self.assertRaisesRegex(ValueError,'课程或内容'):
                f.validate_translation_source(h,invalid,r)
        r['translation_source']['language']='他语'
        with self.assertRaisesRegex(ValueError,'目标语'):
            f.validate_translation_source(h,course,r)
        r['translation_source']['language']='蒙古语'
        r['translation_source']['fields']['title']='修订标题'
        r['text']['target_course']['topic']='修订标题 确认副标题'
        with self.assertRaisesRegex(ValueError,'副标题'):
            f.validate_translation_source(h,course,r)
        r['subtitle_fit_evidence']='版式已经核定'
        f.validate_translation_source(h,course,r)

    def test_unconfirmed_ending_wrong_language_badge_or_occupied_v4_rejected(self):
        h,pr,s,p,r=inputs()
        r['ending'].pop('frame')
        with self.assertRaisesRegex(ValueError,'边界'):
            synthetic_plan(h,pr,s,p,r)
        h,pr,s,p,r=inputs()
        p['language']='法语'
        with self.assertRaisesRegex(ValueError,'本语种'):
            synthetic_plan(h,pr,s,p,r)
        h,pr,s,p,r=inputs()
        p['styles']['speaker']['badge']={'font':'test','style':'R'}
        with self.assertRaisesRegex(ValueError,'角标'):
            synthetic_plan(h,pr,s,p,r)
        h,pr,s,p,r=inputs()
        s['tracks']['video'].append({'track':4})
        s['fingerprint']=f.fingerprint(s)
        r['timeline_fingerprint']=s['fingerprint']
        with self.assertRaisesRegex(ValueError,'已有片段'):
            synthetic_plan(h,pr,s,p,r)

    def test_exact_template_badges_multiline_and_geometry(self):
        h,pr,s,p,r=inputs()
        templates=f.native_templates()
        _, comps=f.make_plan(h,pr,s,p,r,templates)
        for k,(_,_,slots,n,_) in f.KINDS.items():
            orig, rendered=map(f.kind_blocks,(templates[k],comps[k]))
            for i in range(len(slots)+1,n+1):
                self.assertEqual(orig[i][2],rendered[i][2])
        k='target_course'
        heading=f.read_inputs(f.kind_blocks(comps[k])[1][2])
        self.assertEqual(heading['text'],'Мөр 1\nМөр "2"')
        self.assertEqual(heading['center'],[0.2,0.6])
        self.assertEqual(heading['tracking'],1.2)
        tampered=comps[k].replace('Dengan   AI','不允许篡改角标')
        with self.assertRaisesRegex(ValueError,'回读不符'):
            f.verify_composition(k,tampered,comps[k],templates[k])

    def test_locale_templates_require_compatible_assets_with_own_corner(self):
        h,pr,s,p,r=inputs()
        with self.assertRaises(f.LocaleTemplatePending):
            f.make_plan(h,pr,s,p,r)
        stock=f.native_templates()
        self.assertEqual(f.templates_for({'language':'印尼语','language_code':'id'},p),stock)
        with TemporaryDirectory() as tmp:
            p['templates']={}
            for kind,source in stock.items():
                path=Path(tmp)/f'{kind}.setting'
                path.write_text(source.replace('Dengan   AI','本地模板原角标'), encoding='utf-8')
                p['templates'][kind]=f.record(path)
            plan, comps=f.make_plan(h,pr,s,p,r)
            self.assertIn('本地模板原角标',comps['target_course'])
            self.assertIn('template_content_sha256',plan)
            path=Path(p['templates']['target_course']['path'])
            path.write_text(stock['target_course'].replace('HorizontalLeftCenterRight =','CustomScript ='),
                            encoding='utf-8')
            p['templates']['target_course']=f.record(path)
            with self.assertRaisesRegex(ValueError,'非兼容'):
                f.make_plan(h,pr,s,p,r)
            path.write_text(stock['target_course'],encoding='utf-8')
            p['templates']['target_course']=f.record(path)
            with self.assertRaisesRegex(ValueError,'印尼语角标'):
                f.make_plan(h,pr,s,p,r)

    def test_current_target_does_not_switch_active_project(self):
        api=Mock()
        manager=api.GetProjectManager.return_value
        current=manager.GetCurrentProject.return_value
        current.GetUniqueId.return_value='other'
        with patch.object(f,'sdk',return_value=api):
            with self.assertRaisesRegex(ValueError,'不自动切换'):
                f.current_target({'project_id':'p','timeline_id':'t'})
        manager.LoadProject.assert_not_called()
        manager.SaveProject.assert_not_called()

    def mocked_apply(self, *, fail_at=None):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name).resolve()
        folder=root/'flying-titles'
        folder.mkdir()
        handoff,proc,baseline,profile,review=inputs()
        f.write(root/'process.json',proc)
        plan,_=synthetic_plan(handoff,proc,baseline,profile,review)
        plan['inputs']={}
        for k,v in {'snapshot':baseline,'profile':profile,'review':review}.items():
            q=folder/f'{k}.json'
            f.write(q,v)
            plan['inputs'][k]=f.record(q)
        plan_path, auth=folder/'plan-test.json',folder/'approval.json'
        f.write(plan_path,plan)
        f.write(auth,{'purpose':'fine-flying-titles','approved':True,'binding':plan['binding'],
                      'plan_sha256':f.sha(plan_path),'evidence':'fixture approval'})
        ids={}
        calls=[]
        project,timeline,pool,manager=Mock(),Mock(),Mock(),Mock()
        project.GetMediaPool.return_value=pool
        timeline.GetTrackCount.side_effect=lambda kind: 4 if kind=='video' else 1
        timeline.GetIsTrackEnabled.return_value=True
        timeline.Export.side_effect=lambda p,_:bool(Path(p).write_bytes(b'mocked backup only'))
        media=Mock()
        media.GetClipProperty.return_value=str(folder/'透明飞标载体-1920x1080.png')
        def append(rows):
            row,=rows
            start=row['recordFrame']
            end=start+row['endFrame']
            uid=f'id-{start}'
            calls.append(uid)
            item=Mock()
            item.GetUniqueId.return_value=uid
            item.GetMediaPoolItem.return_value=media
            item.GetStart.return_value=start
            item.GetEnd.return_value=end
            item.GetFusionCompCount.return_value=1
            def import_comp(p):
                if start==fail_at:
                    return False
                item.comp=Path(p).read_bytes()
                return True
            item.ImportFusionComp.side_effect=import_comp
            item.ExportFusionComp.side_effect=lambda p,_:bool(Path(p).write_bytes(item.comp))
            ids[uid]=item
            return [item]
        def delete(items, ripple):
            self.assertFalse(ripple)
            for item in items:
                ids.pop(item.GetUniqueId())
            return True
        def collect(*_):
            a={**baseline,'tracks':{**baseline['tracks'],'video':[
                {'track':4,'start':item.GetStart(),'end':item.GetEnd(),
                 'path':media.GetClipProperty('File Path')} for item in ids.values()]}}
            a.pop('active_captions')
            a['fingerprint']=f.fingerprint(a)
            return a
        timeline.DeleteClips.side_effect=delete
        pool.AppendToTimeline.side_effect=append
        from contextlib import ExitStack
        stack=ExitStack()
        stack.enter_context(patch.object(f,'work_folder',return_value=(handoff,{'course':'课程'},root,folder)))
        stack.enter_context(patch.object(f,'sdk_lock',side_effect=lambda **_:nullcontext()))
        stack.enter_context(patch.object(f,'current_target',return_value=(Namespace(EXPORT_DRT='drt'),manager,project,timeline)))
        stack.enter_context(patch.object(f,'collect',side_effect=collect))
        stack.enter_context(patch.object(f,'read_active_captions',return_value=baseline['active_captions']))
        stack.enter_context(patch.object(f,'all_items',side_effect=lambda *x: [(4,i) for i in ids.values()]))
        for name in ('require_writable','save_current','box'):
            stack.enter_context(patch.object(f,name))
        stack.enter_context(patch.object(f,'internal_media',return_value=media))
        stack.enter_context(patch.object(f,'templates_for',return_value=f.native_templates()))
        stack.enter_context(patch.object(f,'verify_live_output'))
        self.addCleanup(stack.close)
        invoke=lambda: f.apply_plan(root/'handoff.json',plan_path,auth)
        return invoke, ids, calls, folder

    def test_carrier_trim_uses_source_offset_not_duration(self):
        clip=Mock()
        clip.GetStart.return_value=1000
        clip.GetEnd.return_value=1414
        clip.GetRightOffset.return_value=9000
        def trim(offset,ripple,roll):
            self.assertEqual((offset,ripple,roll),(9214,False,False))
            clip.GetEnd.return_value=1200
            return True
        clip.SetRightOffset.side_effect=trim
        f.trim_carrier(clip,1000,1200)

    def test_disconnected_live_mediaout_is_connected_and_folded_merge_is_verified(self):
        comp=Mock();macro=Mock();out=Mock();inlet=Mock();output=Mock();connected=Mock()
        comp.FindTool.side_effect=lambda name:macro if name=='FeibiaoCourseID' else out
        out.GetAttrs.return_value={'TOOLS_RegID':'MediaOut'}
        out.FindMainInput.return_value=inlet
        macro.FindMainOutput.return_value=output
        inlet.GetConnectedOutput.side_effect=[None,connected]
        inlet.ConnectTo.return_value=True
        connected.GetTool.return_value.GetAttrs.return_value={'TOOLS_Name':'Merge6','TOOLS_RegID':'Merge'}
        connected.GetAttrs.return_value={'OUTS_ID':'Output'}
        f.verify_live_output(comp,'target_course',connect=True)
        inlet.ConnectTo.assert_called_once_with(output)
        connected.GetTool.return_value.GetAttrs.return_value={'TOOLS_Name':'Merge5','TOOLS_RegID':'Merge'}
        inlet.GetConnectedOutput.side_effect=None;inlet.GetConnectedOutput.return_value=connected
        with self.assertRaisesRegex(ValueError,'最终输出'):f.verify_live_output(comp,'target_course')

    def test_sdk_simulator_round_trip_does_not_duplicate(self):
        run,ids,calls,folder=self.mocked_apply()
        self.assertEqual(run()['status'],'saved-sdk-readback')
        self.assertEqual(run()['status'],'already-applied')
        self.assertEqual(len(ids),3)
        self.assertEqual(len(calls),3)
        self.assertEqual(f.load(next(folder.glob('journal-*')))['visual_check'],'pending-render-preview')

    def test_failed_sdk_write_rolls_back_only_current_clips(self):
        run,ids,calls,folder=self.mocked_apply(fail_at=14950)
        with self.assertRaisesRegex(ValueError,'合成失败'):
            run()
        self.assertFalse(ids)
        state=f.load(next(folder.glob('journal-*')))
        self.assertEqual(state['status'],'rolled-back-invocation')
        self.assertIsNone(state['pending'])
        self.assertEqual(len(calls),2)


if __name__=='__main__':
    unittest.main()
