"""Bind original media to actual return content; never infer events from silence or retime media."""
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path

from course_plan import load, require
from delivery_plan import adopt, bound_file, record, segment_receipt
from scene_detection import identity

POLICY='source-return-content-v4-no-visual-wait-exemption'
LEGACY_POLICIES={'source-return-content-v2-uploaded-rough','source-return-content-v3-native-events-only'}
NATIVE_EVENTS={'laughter','applause','interaction','chanting','insert','smile','meaningful_action'}
EVENTS=NATIVE_EVENTS|{'speech'}
KINDS=EVENTS|{'waiting','unknown'}
VISUAL_EVENTS={'smile','meaningful_action'}
AV_SYNC_REQUIRED_AUDIO_EVENTS={'chanting','insert'}
FIELD_AUDIO_EVENTS={'laughter','applause','interaction'}


def _has_off_camera_audio_only_proof(row, proof=None):
    for container in (proof, row):
        if not isinstance(container, dict):
            continue
        if container.get('off_camera_audio_only') is True:
            evidence = container.get('mouth_sync_evidence')
            if isinstance(evidence, str) and evidence.strip():
                return True
    return False


class SourceReferenceInputError(ValueError):
    def __init__(self, path, cause, **details):
        self.path = Path(path)
        self.details = details
        super().__init__(f'{self.path}: {cause}')


@contextmanager
def reference_input(path, **details):
    try:
        yield
    except SourceReferenceInputError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SourceReferenceInputError(getattr(exc, 'filename', None) or path, exc, **details) from exc


def span(value, limit, *, point=False):
    require(isinstance(value,list) and len(value)==2 and all(type(x) is int for x in value)
            and 0<=value[0]<=value[1]<=limit and (point or value[0]<value[1]),'原画/回片范围须为合法半开原生帧')
    return value


def restoration_components(row, proof=None):
    """Only verified native events can restore sound; picture does not imply audio."""
    require(row.get('kind') in NATIVE_EVENTS,
            '普通原语讲话仅作内容对应与保护，不能恢复原语短词；目标语缺句须修复目标语内容')
    components=row.get('restore_components')
    require(components in (['video'],['audio'],['video','audio']),
            '恢复事件须明确 restore_components，不默认连带原声音轨')
    if row['kind'] in VISUAL_EVENTS:
        require(components==['video'],'笑容或重要动作只恢复画面；现场声音须另列实际声音事件')
    if row['kind'] in AV_SYNC_REQUIRED_AUDIO_EVENTS and 'audio' in components:
        require(components==['video','audio'],
                '念诵（chanting）与含原声中插（insert）严禁仅恢复音频，必须使用 ["video", "audio"] 同步恢复底板原画 V1 与原声 A1，避免有波形但嘴巴闭着')
    if row['kind'] in FIELD_AUDIO_EVENTS and components==['audio']:
        require(_has_off_camera_audio_only_proof(row, proof),
                '现场声事件默认须使用 ["video", "audio"] 同步恢复原画 V1 与原声 A1；仅当确系镜头外声音且无口型冲突时，方可填写 off_camera_audio_only: true 与 mouth_sync_evidence 后仅恢复 ["audio"]')
    if proof is not None:
        require(proof.get('restore_components')==components,'恢复声画组件与同版核准依据不符')
    if 'audio' in components:
        a,b=span(row.get('audio_source_frames'),row['source_frames'][1])
        require(row['source_frames'][0]<=a<b,'恢复声音范围越过已核准原画事件')
        if proof is not None:
            require(proof.get('audio_source_frames')==[a,b]
                    and proof.get('source_audio_content_checked') is True
                    and proof.get('unrelated_source_speech_excluded') is True
                    and isinstance(proof.get('audio_boundary_evidence'),str)
                    and proof['audio_boundary_evidence'].strip(),
                    '恢复原声须逐处核准实际事件声音边界，排除前后普通讲课短词')
    else:
        require(row.get('audio_source_frames') is None,'只恢复画面不得夹带原声范围')
    return components


PROTECTED_AUDIO_INSERT_KINDS = frozenset(('chanting', 'applause', 'laughter', 'interaction'))


def _is_protected_audio_insert(item):
    return bool(item.get('protected_audio_kind') or item.get('kind') == 'protected_audio')


def insert_restore_components(reference, item, proof):
    """Check a handoff insert before planning or writing any original A1 audio."""
    events=[r for r in reference['restoration_required'] if r['event_id']==item['event_id']]
    allowed_kinds = ({'insert'} | PROTECTED_AUDIO_INSERT_KINDS) if _is_protected_audio_insert(item) else {'insert'}
    require(len(events)==1 and events[0]['kind'] in allowed_kinds,
            '回插素材不在本版已核准中插恢复清单，普通讲话不得伪装中插')
    event=events[0]
    asset_frames = item.get('asset_frames', [0, item['source_frames'][1] - item['source_frames'][0]])
    asset_len = asset_frames[1] - asset_frames[0]
    event_len = event['source_frames'][1] - event['source_frames'][0]
    if event['source_frames'] != item['source_frames']:
        before = (item.get('before') or {}).get('frame')
        after = (item.get('after') or {}).get('frame')
        require(item.get('mode') == 'replace'
                and isinstance(before, int) and isinstance(after, int)
                and event.get('rough_frames') == [before, after]
                and event_len == asset_len == after - before,
                '回插素材不在本版已核准中插恢复清单，普通讲话不得伪装中插')
    components=restoration_components(event)
    item_components = item.get('components')
    components_ok = (
        item_components is None
        or item_components == components
        or (event.get('restore_original_audio') is True and set(components) <= set(item_components))
    )
    require(proof.get('restore_components')==components and components_ok,
            '中插声画组件未明确核准或与交接不符')
    if 'audio' in components:
        require(event['audio_source_frames']==event['source_frames'],
                '中插声音只允许实际事件区间；声画边界不同时先拆分资产，不整段带回普通讲话')
        require(proof.get('audio_source_frames')==event['audio_source_frames']
                and proof.get('source_audio_content_checked') is True
                and proof.get('unrelated_source_speech_excluded') is True,
                '中插缺原声边界和普通讲话排除核对')
    return components


def verify_restored_event(event, receipt):
    components=restoration_components(event)
    require(receipt.get('restored_components')==components,'恢复回读的声画组件与核准事件不符')
    if 'audio' in components:
        require(receipt.get('audio_source_frames')==event['audio_source_frames']
                and receipt.get('source_audio_content_checked') is True
                and receipt.get('unrelated_source_speech_excluded') is True,
                '恢复回读缺实际声音范围或仍夹带普通原语讲话')
    else:
        require(receipt.get('target_audio_preserved') is True
                and receipt.get('original_audio_added') is False,
                '只恢复画面须回读目标语音轨保持且没有添加原声音轨')



def local_original_basis(handoff):
    from fractions import Fraction
    provenance = handoff['provenance']
    require(provenance.get('scope')=='user-confirmed-local-source' and
            provenance.get('user_instruction') and provenance.get('remote_platform_receipts') is None,
            '本地底板须有用户选用记录')
    shared_path = bound_file(handoff['shared_plan'])
    shared = load(shared_path)
    registry_ref = provenance['local_media_registration']
    registry_path = bound_file(registry_ref)
    require(shared['binding']==handoff['binding'] and registry_path != shared_path,
            '本地底板计划与交接不符')
    registry = load(registry_path)
    originals = {}
    for seg,target in zip(shared['segments'],handoff['segments'],strict=True):
        key = str(seg['ordinal'])
        row = registry[key]
        require(row['ordinal']==target['ordinal']==seg['ordinal'] and
                row['language']==handoff['language'] and row['record_kind']=='user-confirmed-local-media' and
                row['local_return_id']==target['task_id'] and row['return_media']==target['video'] and
                row['original_media']==target['base']==seg['base'],
                f'第 {key} 段的本地底板和回片未绑定')
        base = bound_file(row['original_media'])
        require(base==Path(seg['video']).resolve() and base!=Path(row['return_media']['path']).resolve(),
                f'第 {key} 段底板文件不符')
        receipt=load(bound_file(row['export_receipt']))
        count=seg['frames'][1]-seg['frames'][0]
        require(receipt['status']=='locally-file-verified' and receipt['ordinal']==target['ordinal'] and
                receipt['video']==row['original_media'] and receipt['frames']==seg['frames']==target['frames'] and
                receipt['video_frames']==count and Fraction(receipt['rate'])==Fraction(shared['rate'])==Fraction(target['video_rate']),
                f'第 {key} 段既有的底板帧读回与本次素材不符')
        originals[key]={'media':row['original_media'],'path':str(base),'identity':identity(base),
            'rate':shared['rate'],'frames':count,'rough_frames':seg['frames'],
            'export_receipt':row['export_receipt'],'task_binding':{'kind':'user-confirmed-local-source',
                'local_return_id':row['local_return_id'],'base_sha256':row['original_media']['sha256']}}
    require(set(originals)==set(registry),'本地素材登记含多余分段')
    return {'kind':'uploaded-rough-original-picture-and-audio','segments':originals}


def original_basis(handoff, course):
    """The original picture/audio IS the verified rough-cut video actually uploaded."""
    if handoff.get('provenance', {}).get('scope')=='user-confirmed-local-source':
        return local_original_basis(handoff)
    with reference_input(handoff['shared_plan']['path']):
        plan_path = bound_file(handoff['shared_plan'])
        shared = load(plan_path)
        require(shared.get('binding') == handoff['binding'], '上传分段计划与本轮交接不符')
    registry_path = plan_path.parent / 'return-tasks.json'
    with reference_input(registry_path):
        registry = load(registry_path)
        require(isinstance(registry, dict) and all(isinstance(row, dict) for row in registry.values()),
                'Invalid upload task registry')
    originals = {}
    returned = {str(Path(s['video']['path']).resolve()) for s in handoff['segments']}
    for seg in shared['segments']:
        ordinal = seg['ordinal']
        targets = [s for s in handoff['segments'] if s['ordinal'] == ordinal]
        with reference_input(registry_path):
            matches = [row for row in registry.values() if targets and row.get('task_id') == targets[0].get('task_id')
                       and row.get('ordinal') == ordinal and row.get('language') == handoff['language']]
            require(len(matches) == 1 and matches[0].get('binding') == handoff['binding']
                    and matches[0].get('proofread_project_id'),
                    f"第 {ordinal} 段缺少与本轮交接匹配的真实回片任务或校对项目 ID")
        receipt_path = segment_receipt(plan_path.parent / 'verified-exports', f'{ordinal:02d}', plan_path)
        with reference_input(receipt_path):
            receipt = load(receipt_path)
            require(receipt.get('status') == 'file-checks-passed' and receipt.get('binding') == handoff['binding']
                    and receipt.get('ordinal') == ordinal and receipt.get('frames') == seg['frames']
                    and Path(receipt.get('video', {}).get('path', '')).resolve() == Path(seg.get('video', '')).resolve(),
                    '缺同版实际上传粗剪底片的导出回执，不能以原片替代')
            export_receipt = record(receipt_path)
        with reference_input(receipt['video']['path']):
            path = bound_file(receipt['video'])
            require(str(path) not in returned, '不能把回片当作上传前原画原声')
            media_identity = identity(path)
        with reference_input(registry_path):
            require(matches[0].get('base_sha256') == receipt['video']['sha256'],
                    f'第 {ordinal} 段实际回片任务与上传粗剪文件哈希不绑定')
        originals[str(ordinal)] = {'media': receipt['video'], 'path': str(path), 'identity': media_identity,
            'rate': str(shared['rate']), 'frames': seg['frames'][1] - seg['frames'][0],
            'rough_frames': seg['frames'], 'export_receipt': export_receipt,
            'task_binding': {k: matches[0][k] for k in ('task_id', 'proofread_project_id', 'base_sha256')}}
    with reference_input(plan_path):
        require(set(originals) == {str(s['ordinal']) for s in handoff['segments']}, '上传粗剪与回片分段无法完整对应')
    return {'kind': 'uploaded-rough-original-picture-and-audio', 'segments': originals}

def covers(a,b,ranges):
    cursor=a
    for left,right in sorted(ranges):
        if left>cursor:break
        cursor=max(cursor,right)
    return cursor>=b


def evidence(row, handoff, original, segment, *, review_path=None, event=False):
    path = row['evidence']['path']
    details = {'piece_id': row.get('id') or row.get('event_id'), 'ordinal': row['ordinal']}
    if review_path is not None:
        details['review_path'] = str(review_path)
    expected = {'handoff_id': handoff['handoff_id'], 'language': handoff['language'],
                'original': original, 'video': segment['video'],
                **{key: row[key] for key in ('source_frames', 'return_frames', 'kind')}}
    checks = ['original_picture_checked', 'original_audio_checked', 'return_picture_checked', 'return_audio_checked']
    text_fields = ['evidence']
    if event:
        expected['return_preserved'] = row.get('return_preserved')
        if row.get('restore_original_audio'):
            expected['restore_original_audio'] = True
        if row.get('return_preserved') is False or row.get('restore_original_audio'):
            components = restoration_components(row)
            expected['restore_components'] = components
            if 'audio' in components:
                expected['audio_source_frames'] = row['audio_source_frames']
                checks.extend(('source_audio_content_checked', 'unrelated_source_speech_excluded'))
                text_fields.append('audio_boundary_evidence')
    if row.get('frame_sync') is True:
        checks.append('frame_sync_verified')
    with reference_input(path, **details):
        proof = load(bound_file(row['evidence']))
        require(isinstance(proof, dict), '片段凭据必须是 JSON 对象')
        failed = [key for key, value in expected.items() if proof.get(key) != value]
        failed.extend(key for key in checks if proof.get(key) is not True)
        failed.extend(key for key in text_fields if not isinstance(proof.get(key), str) or not proof[key].strip())
        if proof.get('method') not in ('local_source_return_review', 'human_local_review', 'user_confirmed_local_review'):
            failed.append('method')
        if failed:
            raise SourceReferenceInputError(path, f"片段 {details['piece_id']} 的现场核验字段不符：{', '.join(failed)}",
                                            fields=failed, **details)
    return proof


def prepare(root, handoff, course, review_path, *, publish=True):
    review=load(review_path);original=original_basis(handoff,course)
    require(review.get('handoff_id')==handoff['handoff_id'] and review.get('language')==handoff['language']
            and review.get('original')==original,'原画对应审查串课程、回片或语种')
    shared=load(bound_file(handoff['shared_plan']))
    segments={s['ordinal']:s for s in handoff['segments']}
    for seg in segments.values():bound_file(seg['video'])
    def validate(row, *, event=False):
        require(row.get('kind') in KINDS and row.get('ordinal') in segments,'未知事件类型或回片段')
        seg=segments[row['ordinal']]
        source=original['segments'][str(row['ordinal'])]
        extracted=event and row['kind']=='insert' and row['rough_frames'][0]==row['rough_frames'][1]
        limit=max(source['frames'],row['source_frames'][1]) if extracted else source['frames']
        a,b=span(row['source_frames'],limit)
        x,y=span(row['return_frames'],seg['video_frames'],point=event)
        rough=span(row['rough_frames'],shared['frames'],point=event)
        require(seg['frames'][0]<=rough[0]<=rough[1]<=seg['frames'][1],'原画内容串上传分段')
        if rough[0]==rough[1]:
            known=[i for i in handoff.get('inserts',[]) if i['event_id']==row.get('event_id')]
            require(event and row['kind']=='insert' and len(known)==1 and known[0]['source_frames']==[a,b]
                    and known[0]['before']['frame']==rough[0], '仅交接已抽出的中插允许粗剪零长锚点')
        else:require([source['rough_frames'][0]+a,source['rough_frames'][0]+b]==rough,'上传粗剪段内源帧与全片坐标不符')
        anchors=row.get('anchors',[])
        require(len(anchors)==2 and anchors==[
            {'source_frame':a,'rough_frame':rough[0],'return_frame':x},
            {'source_frame':b,'rough_frame':rough[1],'return_frame':y}], '须核准内容两侧对应，不能只做段首平移')
        require(not event or row['kind'] in NATIVE_EVENTS,
                '普通原语讲话仅作内容对应与保护，不能登记为原声恢复事件')
        evidence(row, handoff, original, seg, review_path=review_path, event=event)
        if row.get('frame_sync') is True:
            require(Fraction(source['rate'])==Fraction(seg['video_rate'])
                    and b-a==y-x,'原画对照区间未证明逐帧同步；禁止拉伸或借帧')
        return row
    pieces=[validate(row) for row in review.get('pieces',[])]
    require(pieces,'缺少原画与回片的实际内容对应')
    require(len({r['id'] for r in pieces})==len(pieces),'原画对应编号重复')
    pending=[]
    for n,seg in segments.items():
        ranges=sorted((r['return_frames'] for r in pieces if r['ordinal']==n))
        require(all(a[1]<=b[0] for a,b in zip(ranges,ranges[1:])),'同段原画内容映射重叠')
        ordered=sorted((r for r in pieces if r['ordinal']==n),key=lambda r:r['return_frames'])
        require(all(a['rough_frames'][1]<=b['rough_frames'][0] for a,b in zip(ordered,ordered[1:])),
                '原画内容对应顺序反转或重复，不按相同时码强配')
        cursor=0
        for a,b in ranges:
            if cursor<a:pending.append({'ordinal':n,'return_frames':[cursor,a],'reason':'该局部尚无原画对照'})
            cursor=b
        if cursor<seg['video_frames']:pending.append({'ordinal':n,'return_frames':[cursor,seg['video_frames']],'reason':'该局部尚无原画对照'})
    events=[validate(row,event=True) for row in review.get('events',[])]
    require(all(r['kind'] in NATIVE_EVENTS and r.get('event_id') and type(r.get('return_preserved')) is bool for r in events),
            '保护事件须核实回片是否保留原事件')
    require(len({r['event_id'] for r in events})==len(events),'保护事件编号重复')
    for row in pieces:
        if row['kind'] in NATIVE_EVENTS:
            require(any(e['ordinal']==row['ordinal'] and e['kind']==row['kind']
                        and e['source_frames']==row['source_frames'] for e in events),
                    '已识别的现场事件须登记回片保留或恢复状态：'+row['id'])
    require({i['event_id'] for i in handoff.get('inserts',[])}<={r['event_id'] for r in events},
            '交接中插须在删剪前逐件登记对应及保护锚点')
    for row in events:
        if 'restore_original_audio' in row:
            require(row['restore_original_audio'] is True and row['return_preserved']
                    and row['kind'] in NATIVE_EVENTS - VISUAL_EVENTS
                    and row.get('restore_components') in (['audio'], ['video', 'audio'])
                    and row['rough_frames'][0] < row['rough_frames'][1],
                    '仅可为已保留的现场声登记明确要求的原声画或原声音频替换')
    restoration=[r for r in events if r['kind'] in NATIVE_EVENTS-VISUAL_EVENTS
                 and (not r['return_preserved'] or r.get('restore_original_audio'))]
    for event in restoration:
        if 'audio' not in event['restore_components']:continue
        # Extracted insert source frames belong to its handed-off asset, not
        # to the uploaded rough file's ordinary-speech coordinate space.
        if event['kind']=='insert' and event['rough_frames'][0]==event['rough_frames'][1]:continue
        a,b=event['audio_source_frames']
        require(not any(p['ordinal']==event['ordinal'] and p['kind']=='speech'
                        and a<p['source_frames'][1] and p['source_frames'][0]<b for p in pieces),
                '恢复声音与普通原语讲话对应区间重叠；须先按实际事件重新核准局部分类及声音边界')
    result={'policy':POLICY,'handoff_id':handoff['handoff_id'],'language':handoff['language'],
            'original':original,'shared_plan':handoff['shared_plan'],
            'returns':{str(n):s['video'] for n,s in segments.items()},'review':record(review_path),
            'pieces':pieces,'events':events,'restoration_required':restoration,'pending':pending,
            'coverage_complete':not pending,'status':'source-content-mapped' if not pending else 'partial-source-content-mapped',
            'applied':False}
    if not publish:return result
    target=root/'source-reference.json'
    if target.exists() and load(target)!=result:
        old=load(target)
        require(old.get('policy') in LEGACY_POLICIES|{POLICY}
                and all(old.get(k)==result[k] for k in ('handoff_id','language','original','shared_plan','returns')),
                '原画或回片基线更换，不能覆盖本轮对应')
        from course_plan import sha
        history=root/'source-reference-history'/(sha(target)+'.json');adopt(history,old)
        import json,os
        temp=target.with_suffix('.tmp.json');temp.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n', encoding='utf-8')
        os.replace(temp,target)
    else:adopt(target,result)
    return target


def checked(path, handoff, course=None):
    ref=load(path)
    require(ref.get('policy')==POLICY and ref.get('handoff_id')==handoff['handoff_id']
            and ref.get('language')==handoff['language'],
            '原画对照不是本课本版或仍为旧恢复规则；须在现有过程轴重新核准局部事件，不自动沿用旧回填清单')
    if course is None:course=load(bound_file(handoff['course']))
    with reference_input(ref['review']['path']):
        actual = prepare(path.parent, handoff, course, bound_file(ref['review']), publish=False)
    require(actual==ref,'原画对应、事件清单或文件身份变化，必须重新核准对应版本')
    return ref


def comparison_clips(ref, handoff, fps):
    offsets={};start=0;clips=[]
    for s in handoff['segments']:
        require(Fraction(s['video_rate'])==fps,'组装回片帧网格不一致')
        offsets[s['ordinal']]=start;start+=s['video_frames']
    for row in ref['pieces']:
        if row.get('frame_sync') is not True:continue
        a,b=row['return_frames'];x,y=row['source_frames']
        require(y-x==b-a and Fraction(ref['original']['segments'][str(row['ordinal'])]['rate'])==fps,'原画对照禁止调速')
        clips.append({'path':ref['original']['segments'][str(row['ordinal'])]['path'],'src':x,'start':offsets[row['ordinal']]+a,
                      'end':offsets[row['ordinal']]+b,'piece_id':row['id']})
    return clips


def classify(ref, handoff, snapshot, a, b):
    """Follow surviving V1 return source frames after ripple; never use old timeline offsets."""
    source_ranges=[];contexts=[];protected=[]
    segments={Path(s['video']['path']).resolve():s for s in handoff['segments']}
    for clip in snapshot['tracks']['video']:
        left,right=max(a,clip['start']),min(b,clip['end'])
        if clip['track']!=1 or left>=right:continue
        seg=segments.get(Path(clip['path']).resolve()) if clip.get('path') else None
        if seg is None or clip.get('src') is None:return {'status':'pending','reason':'V1 不是唯一同版回片源帧'}
        x,y=clip['src']+left-clip['start'],clip['src']+right-clip['start']
        mappings=[]
        for row in ref['pieces']:
            p,q=row['return_frames']
            if row['ordinal']!=seg['ordinal'] or not x<q or not p<y:continue
            u,v=max(x,p),min(y,q);mappings.append([u,v])
            contexts.append({'piece_id':row['id'],'kind':row['kind'],'ordinal':seg['ordinal'],
                             'source_frames':row['source_frames'],'return_frames':[u,v], 'evidence':row['evidence']})
            if row['kind'] in EVENTS-VISUAL_EVENTS:protected.append(row['kind'])
            elif row['kind'] not in VISUAL_EVENTS|{'waiting'}:protected.append('unknown')
        if not covers(x,y,mappings):return {'status':'pending','reason':'只补该候选缺失的原画/原声对应','contexts':contexts}
        source_ranges.append([left,right])
        for event in ref['events']:
            p,q=event['return_frames']
            if event['kind'] not in VISUAL_EVENTS and event['ordinal']==seg['ordinal'] and (x<q and p<y or p==q and x<=p<=y):
                protected.append(event['kind'])
    if not covers(a,b,source_ranges) or sum(y-x for x,y in source_ranges)!=b-a:
        return {'status':'pending','reason':'候选音画源帧覆盖缺失或重复，不能证明对应'}
    if protected:return {'status':'protected','reason':'原画内容保护：'+','.join(sorted(set(protected))),
                         'protected_events':sorted(set(protected)),'contexts':contexts}
    return {'status':'confirmed-empty-wait','reason':'同版原画、原声与回片逐处确认无内容等待','contexts':contexts}
