"""Audit independent evidence for each fine-cut stage; never edit Resolve."""
from argparse import ArgumentParser
from pathlib import Path
import json
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import load, require
from delivery_plan import bound_file, record

# The named checks are verified claims from the cited same-version report,
# not statements inferred from the existence of a process timeline.
STAGES = {
    'sentence_alignment': ('同版逐句双语拍屏稿', ('voices_aligned','bilingual_sentences','display_gaps','published'), set()),
    'source_reference': ('原画原声与回片内容对应', ('original_media_bound','rough_return_mapping','protected_events_reviewed'), set()),
    'assembly': ('过程轴组装', ('project_timeline','ordered_return_segments','captions_readback','comparison_tracks_isolated'), set()),
    'sound_level': ('音量', ('actual_a1_measured','levels_verified'), {'no_adjustment_needed'}),
    'silence_markers': ('静音与保护标记', ('actual_a1_a2_scanned','protected_sound_preserved','marker_positions_readback'), {'no_silence_candidates'}),
    'approved_silence_edits': ('安全蓝标空段删剪', ('protected_sound_preserved','audio_video_captions_readback'), {'no_auto_eligible_blue'}),
    'insert_restore': ('中插回填', ('all_required_assets','verified_anchor_pairs','audio_video_readback'), {'no_insert_required'}),
    'cutaways': ('切口、短残镜与补镜', ('cuts_inspected','no_unsafe_cutaways','short_shots_resolved','timeline_readback'), {'no_cutaways_needed'}),
    'caption_edges': ('字幕切点与接头复核', ('near_cuts_checked','speech_onsets_preserved','subtitle_readback',
                       'outgoing_tail_6frames_reviewed','native_audio_fades_8frames_reviewed',
                       'cutaway_subtitle_edges_reviewed'), {'no_edge_changes_needed'}),
    'flying_titles': ('飞标铺设', ('source_text_verified','correct_profiles','fixed_badge_preserved','timeline_readback'), set()),
    'subtitle_style': ('字幕样式', ('bilingual_text_and_timing','language_glyphs_visible','long_lines_and_badge_clear'), set()),
    'human_review': ('人工成片验收', ('actual_timeline_played','human_accepted'), set()),
    'delivery': ('正式成片交付', ('export_authorized','three_versions_opened','external_srt_sync'), set()),
}
PROCESS_STAGES=tuple(STAGES)[:-2]


def verify_silence_outcome(handoff,timeline,revision,content):
    from resolve_revision import fingerprint
    require(content.get('blue_plan'),'5.6 缺本课蓝标实音计划，不能按未授权跳过')
    plan=load(bound_file(content['blue_plan']))
    basis={'handoff_id':handoff['handoff_id'],'project_id':handoff['binding']['project_id'],
           'timeline_id':timeline,'language':handoff['language']}
    from fine_silence import POLICY
    from fine_finishing import EXTRA_TAIL_FRAMES
    require(plan.get('policy')==POLICY
            and plan.get('tail_policy')=={'base_margin_ms_each_side':100,'extra_outgoing_tail_frames':EXTRA_TAIL_FRAMES}
            and all(plan.get('binding',{}).get(k)==v for k,v in basis.items()),
            '蓝标计划不是当前课、工程、过程轴或语种')
    from fine_source_reference import checked
    require(plan.get('source_reference'),'蓝标缺原画与回片对应依据')
    checked(bound_file(plan['source_reference']),handoff)
    from fine_content_evidence import checked_decisions,source_allows
    decisions={}
    if any(r.get('content_decision') for r in plan.get('checks',[])):
        require(plan.get('inputs',{}).get('review'),'无效内容通道缺同版审查输入')
        review=load(bound_file(plan['inputs']['review']))
        decisions=checked_decisions(review,plan['binding'],plan['source_reference'])
    require(all((source_allows(r.get('source_check',{}),decisions[tuple(r['frames'])])
                 if r.get('content_decision') and tuple(r['frames']) in decisions
                 else r.get('source_check',{}).get('status')=='confirmed-empty-wait')
                for r in plan.get('checks',[]) if r.get('status')=='eligible'),
            '可删候选未逐处核准同版无效内容')
    stage_revision=content.get('silence_stage_revision',revision)
    require(stage_revision==revision or content.get('observed',{}).get('silence_outcome_preserved') is True,
            '后续编辑已经变更修订，须核对蓝标结果没有被撤销或改变')
    if content['status']=='skipped':
        require(plan.get('status')=='no-auto-eligible-blue' and plan.get('remove_frames')==[]
                and plan['binding'].get('timeline_revision')==stage_revision,
                '本版仍有可自动删的蓝标、或蓝标分析不是当前修订，不能跳过')
        return
    require(plan.get('status')=='offline-ripple-planned' and bool(plan.get('remove_frames'))
            and plan.get('predicted') and content.get('post_edit_snapshot'),
            '有蓝标计划不等于已删除，缺编辑后 SDK 回读')
    actual=load(bound_file(content['post_edit_snapshot']))
    require(actual.get('provenance')=='resolve-sdk-live' and actual.get('project_id')==basis['project_id']
            and actual.get('timeline_id')==timeline and actual.get('fingerprint')==stage_revision==fingerprint(actual)
            and all(actual.get(k)==v for k,v in plan['predicted'].items()),
            '蓝标删剪后实际音画、字幕、标记或时长不符合计划')


def evaluate(handoff, evidence):
    language=handoff['language']
    require(handoff.get('status')=='ready' and isinstance(handoff.get('handoff_id'),str)
            and handoff['handoff_id'], '缺有效精剪交接')
    require(evidence.get('handoff_id')==handoff['handoff_id']
            and evidence.get('language')==language, '验收记录与本轮交接/语种不符')
    timeline=evidence.get('timeline_id')
    revision=evidence.get('timeline_revision')
    rows=evidence.get('stages',{})
    require(isinstance(rows,dict) and set(rows) <= set(STAGES), '未知精剪步骤')
    require(evidence.get('goal','process') in {'process','delivery'}, '目标只可为过程轴或正式交付')
    results={}
    notices=[]
    source_reference=None
    for key,(label,checks,skips) in STAGES.items():
        declaration=rows.get(key,{})
        status=declaration.get('status','pending')
        require(status in {'passed','skipped','blocked','pending'}, f'{label} 状态未知')
        reason=declaration.get('reason')
        detail={'stage':key,'label':label,'status':status}
        if status in {'passed','skipped'}:
            proof=declaration.get('evidence')
            require(proof and reason, f'{label} 缺版本绑定的证据或依据')
            content=load(bound_file(proof))
            require(content.get('handoff_id')==handoff['handoff_id']
                    and content.get('language')==language
                    and content.get('stage')==key and content.get('status')==status,
                    f'{label} 证据串步骤、版本或语种')
            if key not in {'sentence_alignment','source_reference'}:
                require(timeline and revision and content.get('timeline_id')==timeline
                        and content.get('timeline_revision')==revision, f'{label} 缺当前过程轴修订证据')
            if key=='source_reference':
                from fine_source_reference import checked
                require(content.get('source_reference'),'缺原画内容对应文件')
                source_reference=checked(bound_file(content['source_reference']),handoff)
            if key=='insert_restore' and source_reference and source_reference['restoration_required']:
                require(status=='passed','原声现场事件待恢复，不能按无中插跳过')
                restored=content.get('restored_source_events',{})
                for event in source_reference['restoration_required']:
                    receipt=restored.get(event['event_id'])
                    require(receipt,'原画现场事件仍待实际恢复及回读：'+event['event_id'])
                    item=load(bound_file(receipt))
                    require(item.get('handoff_id')==handoff['handoff_id'] and item.get('language')==language
                            and item.get('timeline_id')==timeline and item.get('timeline_revision')==revision
                            and item.get('event_id')==event['event_id'] and item.get('source_frames')==event['source_frames']
                            and all(item.get(k) is True for k in ('original_event_preserved','speech_boundaries_preserved','actual_timeline_readback')),
                            '原声事件恢复缺同版实际声画及字幕边界核验')
            if key=='approved_silence_edits':
                verify_silence_outcome(handoff,timeline,revision,content)
            if key=='cutaways':
                from fine_short_shots import scan,check_outcomes
                require(content.get('short_scan'),'缺本版不足3秒镜头复扫，不能只加标记通过')
                short=load(bound_file(content['short_scan']))
                actual=load(bound_file(short['inputs']['snapshot']))
                process=load(bound_file(short['inputs']['process']))
                expected=scan(actual,handoff,process,main_end=short['main_frames'][1])
                require(all(short.get(k)==v for k,v in expected.items()) and actual['timeline_id']==timeline
                        and actual['fingerprint']==revision, '短残镜报告与当前过程轴不符')
                check_outcomes(short,content.get('short_shot_resolutions',[]),actual)
            if key=='caption_edges':
                require(all(content.get('observed',{}).get(check) is True for check in
                            ('outgoing_tail_6frames_reviewed','native_audio_fades_8frames_reviewed',
                             'cutaway_subtitle_edges_reviewed')),
                        '即使未改字幕，也须复核 6 帧尾量、8 帧淡化及观众补镜字幕边缘')
            if key=='caption_edges':
                from fine_caption_gaps import check_receipt
                require(content.get('final_caption_receipt'), '字幕检查缺最终收尾回读')
                check_receipt(content['final_caption_receipt'],handoff,timeline,revision)
            if status=='passed':
                if key=='flying_titles':
                    from fine_title_width import check_receipt
                    width=content.get('width_receipt')
                    require(width,'飞标未提供实际主标题宽度回执，不能正式通过')
                    check_receipt(load(bound_file(width)),{'handoff_id':handoff['handoff_id'],
                                                           'project_id':handoff['binding']['project_id'],'language':language,
                                                           'timeline_id':timeline,'timeline_revision':revision})
                require(all(content.get('observed',{}).get(check) is True for check in checks),
                        f'{label} 缺必需检查项')
            else:
                code=declaration.get('skip_code')
                require(code in skips and content.get('skip_code')==code, f'{label} 不允许这样跳过')
                if key=='insert_restore':
                    require(handoff.get('inserts')==[], '交接有中插不能跳过')
            detail['evidence']=proof
        if status=='blocked':
            require(isinstance(reason,str) and reason.strip(), f'{label} 缺具体阻塞')
            notices.append({'stage':key,'language':language,'timecode':declaration.get('timecode'),
                            'reason':reason})
        if reason:
            detail['reason']=reason
        results[key]=detail
    def finished(keys):
        return all(results[k]['status'] in {'passed','skipped'} for k in keys)
    goal=evidence.get('goal','process')
    selected=PROCESS_STAGES if goal=='process' else tuple(STAGES)
    ready=finished(selected)
    return {'status':('ready-for-human-review' if goal=='process' else 'final-delivered') if ready else
            ('blocked' if any(results[k]['status']=='blocked' for k in selected) else 'incomplete'),
            'language':language,'handoff_id':handoff['handoff_id'],'timeline_id':timeline,
            'timeline_revision':revision,'goal':goal,'stages':results,'must_notify_user':bool(notices),
            'notices':notices,'next':next((k for k in selected if not finished([k])),None)}


def main():
    p=ArgumentParser(description=__doc__)
    p.add_argument('--handoff',type=Path,required=True)
    p.add_argument('--review',type=Path,required=True)
    args=p.parse_args()
    from fine_edit import read_handoff
    handoff,_=read_handoff(args.handoff)
    report=evaluate(handoff,load(args.review))
    report['review']=record(args.review)
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':
    main()
