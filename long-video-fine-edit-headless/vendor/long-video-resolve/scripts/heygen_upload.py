"""Prepare one-video intents; submit verified Excel only to an authorized existing proofread."""
import hashlib
import json

from course_plan import course_temporary_path, delivery_name, load, require, safe
from course_runner import run_lock
from delivery_plan import adopt, bound_file, record
from pathlib import Path
import shutil


# Shared by upload-packet, official API creation, remote registration and page readback.
# keep_background_sound / proofread_before_translate / generation_allowed are local
# contract fields; the API encodes them via disable_music_track and /proofreads.
REQUIRED_HEYGEN_PROOFREAD_SETTINGS = {
    'mode': 'precision',
    'enable_video_stretching': False,
    'disable_music_track': True,
    'enable_speech_enhancement': False,
    'keep_the_same_format': True,
    'keep_background_sound': False,
    'proofread_before_translate': True,
    'generation_allowed': False,
}


def proofread_contract():
    """Fresh flat fields retain existing consumers; nested settings are audit-friendly."""
    return {**REQUIRED_HEYGEN_PROOFREAD_SETTINGS,
            'proofread_settings': dict(REQUIRED_HEYGEN_PROOFREAD_SETTINGS)}


def validate_proofread_settings(value, *, require_all=True, context='HeyGen'):
    """Reject every explicit conflict, including flat/nested contradictions.

    Only historical read-only reconciliation may omit newly introduced fields.
    Never fill missing observed settings with defaults and call them verified.
    """
    require(isinstance(value, dict), f'{context} 缺少固定配置对象')
    sources = [value]
    for name in ('proofread_settings', 'settings'):
        if name in value and (name == 'proofread_settings' or isinstance(value[name], dict)):
            require(isinstance(value[name], dict), f'{context} {name} 须为固定配置对象')
            sources.append(value[name])
    for key, expected in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
        found = [source[key] for source in sources if key in source]
        label = 'keep_background_sound（背景声）' if key == 'keep_background_sound' else key
        require(not require_all or bool(found), f'{context} 缺少固定配置 {label}；新建/登记/提交前须完整核验 Precision 及全部开关')
        require(all(type(actual) is type(expected) and actual == expected for actual in found),
                f'{context} 固定配置违规 {label}：必须为 {expected!r}（引擎必须 Precision，严禁 Speed）')


def onboarding_guide(*, account=None, workspace=None):
    """Return a plain-Chinese first-time HeyGen OAuth & proofread workflow onboarding checklist."""
    return {
        'schema': 'heygen-onboarding-v1',
        'account_configured': bool(account),
        'workspace_configured': bool(workspace),
        'guide_doc': 'references/heygen-onboarding-and-upload.md',
        **proofread_contract(),
        'steps': [
            '1. 首次使用请先完成 HeyGen OAuth 登录：在客户端触发 HeyGen OAuth 授权页，登录团队账号并选定正确 Workspace（工作区），确认回显的 account 与 workspace 名称。',
            '2. 网页默认常为 Speed，提交/建项目前必须手动切换翻译引擎 Precision（mode=precision）；关闭动态时长 Dynamic Duration / Video Stretching（enable_video_stretching=false）、语音优化 Speech Enhancement（enable_speech_enhancement=false）和保留原音乐/背景声 Keep Background Sound / Music Track（disable_music_track=true / keep_background_sound=false）；开启保留原始质量与格式 Keep Same Quality & Format（keep_the_same_format=true），选择校对后再翻译 Proofread before translate（proofread_before_translate=true）。来源逐字稿使用同段合并纯中文 SRT；蒙古语选 Mongolian (Mongolia)。受保护原声画按 handoff.json 在精剪恢复。',
            '3. 建好校对项目后会进入强制等待停点（await-manual-track-speaker-setup）：请先在 HeyGen 网页选好全部 Speaker、Track 与 Voice 并点击 Save 保存，再通知 Agent。',
            '4. 收到确认后，同视频段仅从 HeyGen 下载唯一 1 次 master-proofread.xlsx，其余所有语种共享复用该表生成待上传 Excel，不再重复下载。',
            '5. 最终生成（Generate/Translate）由人工亲自在 HeyGen 页面确认点击，脚本永不自动触发生成。',
        ],
    }


def shared_master_excel_dir(course, key, ordinal):
    content = safe(course.get('content') or '未分类')
    return course_temporary_path(course, '合并字幕', content, 'shared-heygen-excel', key, f'{int(ordinal):02d}')


def get_shared_master_excel(course, key, ordinal):
    """Return cached single-download master Excel & receipt for this (media_key, ordinal) if present."""
    folder = shared_master_excel_dir(course, key, ordinal)
    xlsx = folder / 'master-proofread.xlsx'
    meta = folder / 'master-proofread.json'
    if xlsx.is_file() and meta.is_file():
        return {'exists': True, 'xlsx': record(xlsx), 'receipt': record(meta), 'meta': load(meta)}
    return {'exists': False, 'directory': str(folder)}


def register_shared_master_excel(
    course,
    key,
    ordinal,
    xlsx_path,
    receipt_path,
    *,
    track_speaker_manually_confirmed=False,
    refresh=False,
):
    """Store one shared master proofread Excel per (media_key, ordinal) after manual Track/Speaker confirmation.

    All languages for the same segment reuse this single downloaded workbook instead of re-downloading per language.
    """
    require(
        track_speaker_manually_confirmed is True,
        '下载/登记基准 Excel 前须先在 await-manual-track-speaker-setup 停点等待人工在 HeyGen 选好 Track 和 Speaker 并点击保存',
    )
    folder = shared_master_excel_dir(course, key, ordinal)
    folder.mkdir(parents=True, exist_ok=True)
    receipt = load(receipt_path)
    src_xlsx = Path(xlsx_path).resolve()
    require(src_xlsx.is_file(), f'缺少已下载的基准 Excel 文件：{src_xlsx}')
    settings = receipt.get('settings') or []
    if isinstance(settings, list) and settings:
        missing = [
            idx + 1 for idx, row in enumerate(settings)
            if not (isinstance(row, dict) and str(row.get('speaker') or '').strip() and str(row.get('track') or '').strip())
        ]
        require(not missing, f'基准 Excel 存在未选好 Speaker/Track 的行：{missing[:10]}；请先在 HeyGen 选完并保存')

    with run_lock(folder / '.lock', wait=True):
        master_xlsx = folder / 'master-proofread.xlsx'
        master_json = folder / 'master-proofread.json'
        if master_xlsx.is_file() and master_json.is_file() and not refresh:
            existing = load(master_json)
            return {
                'status': 'reused-existing-master-excel',
                'download_skipped': True,
                'reuse_scope': 'all-languages-same-segment',
                'xlsx': record(master_xlsx),
                'receipt': record(master_json),
                'saved_version': existing.get('saved_version'),
            }
        if master_xlsx.is_file() and master_json.is_file() and refresh:
            prev = load(master_json)
            old_ver = safe(str(prev.get('saved_version') or 'prev'))
            hist = folder / '历史' / f'v{old_ver}'
            hist.mkdir(parents=True, exist_ok=True)
            shutil.copy2(master_xlsx, hist / 'master-proofread.xlsx')
            shutil.copy2(master_json, hist / 'master-proofread.json')

        shutil.copy2(src_xlsx, master_xlsx)
        enriched = {
            **receipt,
            'schema': 'shared-master-proofread-v1',
            'media_key': key,
            'ordinal': int(ordinal),
            'track_speaker_manually_confirmed': True,
            'reuse_scope': 'all-languages-same-segment',
            'master_xlsx': record(master_xlsx),
        }
        master_json.write_text(json.dumps(enriched, ensure_ascii=False, indent=2), encoding='utf-8')
        return {
            'status': 'registered-shared-master-excel',
            'download_skipped': False,
            'reuse_scope': 'all-languages-same-segment',
            'xlsx': record(master_xlsx),
            'receipt': record(master_json),
            'saved_version': enriched.get('saved_version'),
        }


def media_key(account, workspace, video_sha256):
    value = json.dumps([account,workspace,video_sha256],ensure_ascii=False,separators=(',',':'))
    return hashlib.sha256(value.encode()).hexdigest()


def ledger(course, key):
    require(isinstance(key,str) and len(key)==64 and all(c in '0123456789abcdef' for c in key),
            '上传记录键无效')
    return course_temporary_path(course,'heygen-upload',key)


def plan_upload(course, payload):
    """Only the first invocation may emit an upload intent; repeats await reconciliation."""
    validate_proofread_settings(payload, require_all=False, context='上传准备输入')
    key = media_key(payload['account'],payload['workspace'],payload['video']['sha256'])
    folder = ledger(course,key)
    folder.mkdir(parents=True,exist_ok=True)
    with run_lock(folder/'.lock',wait=True):
        intent_path,remote_path = folder/'intent.json',folder/'proofread.json'
        common = {k:payload[k] for k in ('binding','shared_plan','ordinal','frames','account','workspace','route')}
        common.update(schema=3,media_key=key,video_sha256=payload['video']['sha256'],
                      network_executed=False,**proofread_contract(),
                      protected_inserts='retain-original-audio-and-picture')
        if not intent_path.exists():
            naming = {}
            if course.get('course') and course.get('content'):
                from workspace_guard import verify_export_and_upload_names
                naming_defaults = verify_export_and_upload_names(
                    course,
                    ordinal=payload['ordinal'],
                    upload_video_filename=payload.get('upload_video_filename'),
                    upload_srt_filename=payload.get('upload_srt_filename'),
                    heygen_title=payload.get('heygen_title'),
                )
                naming = {
                    'upload_video_filename': payload.get('upload_video_filename') or naming_defaults['expected_video_filename'],
                    'upload_srt_filename': payload.get('upload_srt_filename') or naming_defaults['expected_srt_filename'],
                    'heygen_title': payload.get('heygen_title') or naming_defaults['expected_heygen_title'],
                }
                if payload.get('delivery_source_srt'):
                    naming['delivery_source_srt'] = payload['delivery_source_srt']
            intent = {**common,'source_srt':payload['source_srt'],'source_merge':payload['source_merge'],
                      **naming,
                      'video':payload['video'],'action':'upload-video-and-create-proofread',
                      'status':'prepared-not-uploaded','source_language':'zh',
                      'initial_language':payload['language'],
                      'next_action':'add-language-in-same-proofread'}
            require(not remote_path.exists(),'校对记录缺对应初次准备依据，须核对历史记录')
            adopt(intent_path,intent)
            return {**intent,'intent':record(intent_path)}
        intent = load(intent_path)
        validate_proofread_settings(intent, require_all=False, context='既有上传 intent')
        require(all(intent.get(k)==common[k] for k in ('binding','shared_plan','ordinal','frames','account','workspace','route','media_key','video_sha256'))
                and intent['source_srt']==payload['source_srt'] and intent['source_merge']==payload['source_merge'],
                '同一视频已有不同版本的初次校对记录；先核对既有项目，不重复上传')
        bound_file(intent['source_srt'])
        if not remote_path.exists():
            return {**common,'action':'await-existing-proofread','status':'pending-remote-confirmation',
                    'intent':record(intent_path),'language':payload['language'],'team_version':payload['team_version'],
                    'reason':'初次准备已登记；先回读上传资产及校对项目，禁止重复上传视频'}
        remote = load(remote_path)
        validate_remote(intent,remote)
        if not payload.get('workbook_bundle'):
            return {**common,'action':'await-verified-excel','status':'pending-workbook',
                    'proofread_project_id':remote['proofread_project_id'],'asset_id':remote['asset_id'],
                    'language':payload['language'],'upload_video':False,'allow_create_project':False,
                    'reason':'缺少核验后的合并 Excel；不使用 SRT 代替后续语言上传'}
        from merged_workbook import checked_upload
        excel = checked_upload(payload['workbook_bundle'],payload,remote)
        result = {**common,**excel,'action':'add-language-in-same-proofread','status':'prepared-not-submitted',
                  'asset_id':remote['asset_id'],'proofread_project_id':remote['proofread_project_id'],
                  'language':payload['language'],'team_version':payload['team_version'],
                  'upload_format':'xlsx','companion_srt':payload['companion_srt'],'final_srt':payload['final_srt'],
                  'source_ids_by_cue':payload['source_ids_by_cue'],'existing_project':record(remote_path),
                  'upload_video':False,'allow_create_project':False}
        request = hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest()
        packet_path = folder/'languages'/f'{request}.json'
        adopt(packet_path,result)
        return {**result,'packet':record(packet_path)}


def validate_remote(intent, remote, *, require_all=False):
    # Partial legacy receipts remain readable; new registration always passes require_all=True.
    validate_proofread_settings(intent, require_all=False, context='上传 intent')
    validate_proofread_settings(remote, require_all=require_all, context='远端校对回读')
    require(remote.get('keep_background_sound') is False,
            '须回读HeyGen背景声为不保留；旧项目先核实该选项，保留中插原声素材供精剪恢复')
    require(all(remote.get(k)==intent[k] for k in ('media_key','account','workspace','video_sha256'))
            and isinstance(remote.get('asset_id'),str) and remote['asset_id'].strip()
            and isinstance(remote.get('proofread_project_id'),str) and remote['proofread_project_id'].strip()
            and remote.get('remote_verified') is True
            and isinstance(remote.get('evidence'),str) and remote['evidence'].strip(),
            '已有校对项目缺同账户、工作区、视频哈希或实际远端回读依据')


def register_proofread(course, receipt_path):
    """Record IDs observed by an authorized operator; this does not create anything remotely."""
    receipt = load(receipt_path)
    folder = ledger(course,receipt['media_key'])
    require(folder.is_dir(),'本地缺该视频的初次准备记录，不猜校对项目')
    with run_lock(folder/'.lock',wait=True):
        intent = load(folder/'intent.json')
        validate_remote(intent,receipt,require_all=True)
        # Materialize both representations only after every value was observed and validated.
        receipt = {**receipt, **proofread_contract()}
        path = folder/'proofread.json'
        if path.exists():
            previous=load(path)
            require(all(previous[k]==receipt[k] for k in ('media_key','account','workspace','video_sha256','asset_id','proofread_project_id')),
                    '已有校对项目身份或版本不同，不能用背景声设置更新替换项目')
            from resolve_revision import digest
            from course_workflow import write
            for value in (previous,receipt):adopt(folder/'proofread-receipts'/(digest(value)+'.json'),value)
            write(path,receipt)
        else:adopt(path,receipt)
        manual_done = bool(receipt.get('track_speaker_manually_confirmed'))
        return {'status':'recorded-existing-proofread','record':record(path),
                'proofread_project_id':receipt['proofread_project_id'],'network_executed':False,
                'next_action':'download-shared-master-excel' if manual_done else 'await-manual-track-speaker-setup',
                'manual_track_speaker_wait_required':not manual_done,
                'operator_prompt':(
                    '已确认人工选好 Track/Speaker 并保存，可下载本段唯一共享基准 Excel（全语种复用）。'
                    if manual_done else
                    '⏸ 请先在 HeyGen 校对页手动选好全部 Speaker、Track 与 Voice，逐项复核 Precision、关闭动态时长/语音优化/背景声、开启原始质量与格式、校对后再翻译并点击 Save 保存；完成后再通知我下载本段唯一一份共享基准 Excel（全语种复用）。'
                )}


def verify_readback(expected, actual, spec, expected_settings, observed):
    """Semantic millisecond times, exact text/order/roles; workbook ZIP bytes may differ."""
    import io
    from xlsx_io import read_xlsx
    from proofread_revision import time_ms
    validate_proofread_settings(observed, require_all=False, context='HeyGen 页面回读')
    left=read_xlsx(io.BytesIO(expected),spec['sheet']);right=read_xlsx(io.BytesIO(actual),spec['sheet'])
    cols=spec['columns']
    require(not right['formulas'] and not right['merged_ranges'],'平台导出含公式或合并单元格')
    require(all(right['cells'].get(c+'1')==spec['expected_headers'][k] for k,c in cols.items()),'平台回读表头变化')
    def rows(book):
        # Row 11 is data too; do not use string suffix to identify header rows.
        numbers=sorted({int(__import__('re').search(r'\d+$',a)[0]) for a,v in book['cells'].items() if v and int(__import__('re').search(r'\d+$',a)[0])>1})
        require(numbers==list(range(2,len(numbers)+2)),'平台行顺序或覆盖变化')
        result=[]
        for n in numbers:
            row={k:book['cells'].get(c+str(n),'') for k,c in cols.items()}
            for k in ('start','end'):row[k]=time_ms(row[k],spec['time_format'])
            result.append(row)
        return result
    want,got=rows(left),rows(right)
    require(want==got,'平台改写正文、分组、顺序、起止时码或 Speaker / Track / Voice')
    require(observed.get('keep_background_sound') is False, 'HeyGen页面未回读背景声关闭')
    wanted={tuple(r[k] for k in ('speaker','track','voice')) for r in expected_settings}
    have={tuple(r[k] for k in ('speaker','track','voice')) for r in observed['settings']}
    require(wanted<=have,'平台页面 Voice / Track 与采用设置不一致')
    return {'rows':len(got),'text_times_roles_exact':True,'ui_settings_verified':True}


def submit_existing(packet, profile, authorization, *, state_directory):
    """Single mutation, always reconcile first; never upload a video or create/generate."""
    from pathlib import Path
    import hashlib
    from proofread_snapshot import validate_binding, read_exchange, page_exchange, utc_now
    from merged_workbook import checked_upload
    from course_plan import safe
    binding=profile['binding']
    validate_proofread_settings(packet, context='Excel 上传包')
    require(packet.get('action')=='add-language-in-same-proofread' and packet.get('upload_format')=='xlsx'
            and packet.get('upload_video') is False and packet.get('allow_create_project') is False
            and packet.get('generation_allowed') is False,'只允许已有项目 Excel 提交')
    require(binding['account']==packet['account'] and binding['workspace']==packet['workspace']
            and binding['proofread_project_id']==packet['proofread_project_id']
            and str(binding['ordinal'])==str(packet['ordinal']) and binding['language']==packet['language']
            and binding['video_identity']==packet['asset_id'],'页面与上传包身份不一致')
    require(authorization.get('purpose')=='heygen-excel-existing' and authorization.get('approved') is True
            and authorization.get('evidence') and authorization.get('binding')==binding
            and authorization.get('upload_sha256')==packet['upload_xlsx']['sha256']
            and type(authorization.get('saved_version')) is int,'缺少同版既有项目 Excel 授权')
    # Verify bundle again immediately before every operation, including a retry.
    bundle_path=bound_file(packet['workbook_evidence']);bundle=load(bundle_path)
    checked_upload(bundle_path,packet,{'proofread_project_id':packet['proofread_project_id']})
    plan=load(bound_file(bundle['plan']));report=load(bound_file(bundle['report']))
    from heygen_xlsx import verify_upload
    actual=bound_file(packet['upload_xlsx'])
    verify_upload(actual.read_bytes(),bound_file(bundle['reference']).read_bytes(),bound_file(bundle['template']).read_bytes(),plan,report)
    expected=report['expected_settings'];require(bool(expected),'缺少已核准设置')
    if plan.get('template_sample'):
        bound_file(plan['template_sample'])
        build=load(bound_file(plan['template_build_report']))
        require(build.get('template_sha256')==plan['template_sample']['sha256']
                and build.get('output_sha256')==bundle['template']['sha256'],'模板样本与实际生成底表链路不符，不能登记可复用')
    folder=Path(state_directory);folder.mkdir(parents=True,exist_ok=True)
    key=hashlib.sha256(json.dumps(binding,sort_keys=True).encode()).hexdigest()
    journal=folder/(key+'.json')
    with run_lock(folder/(key+'.lock'),wait=True):
        previous=load(journal) if journal.exists() else None
        attempt_dir=folder/(key+'-'+utc_now().replace(':','').replace('.',''))
        attempt_dir.mkdir()
        before_path=attempt_dir/'before.xlsx'
        before=read_exchange(profile,output=before_path);validate_binding(before['binding'],binding)
        validate_proofread_settings(before, context='Excel 提交前页面回读')
        require(before.get('keep_background_sound') is False, '先核实当前项目背景声关闭；保留既有项目，不导入新表绕过')
        def matches(path,meta):
            try:return verify_readback(actual.read_bytes(),path.read_bytes(),plan['target'],expected,meta)
            except ValueError:return None
        checked=matches(before_path,before)
        if checked:
            result={'status':'saved-readback-verified','already_saved':True,'binding':binding,
                    'saved_version':before['version'],'upload_xlsx':packet['upload_xlsx'],
                    'download':record(before_path),'observed':before,'checks':checked,
                    'network_executed':True,'generation_started':False,'video_uploaded':False}
        else:
            # Previous unknown/completed attempt gets no automatic mutation.
            require(previous is None,'此前提交结果需核实，当前保存内容不同；禁止盲重传')
            require(before['version']==authorization['saved_version'],'远端保存版本变化，重新下载并核对')
            # For six-column exports, UI settings must already be verified on the selected language.
            wanted={tuple(x[k] for k in ('speaker','track','voice')) for x in expected}
            present={tuple(x[k] for k in ('speaker','track','voice')) for x in before['settings']}
            require(wanted<=present or bool(profile.get('settings_controls')),'目标语页面声音或轨道未核准，缺少已观察的设置控件；保留本地表并报告该语种')
            adopt(journal,{'status':'submission-attempted','binding':binding,'upload_xlsx':packet['upload_xlsx'],
                           'before_version':before['version'],'observed':before,'attempt':str(attempt_dir)})
            after_path=attempt_dir/'saved.xlsx'
            # Any timeout here leaves the journal. Next call only reconciles the saved page.
            after=page_exchange(profile,output=after_path,upload=actual,expected_version=before['version'],expected_settings=expected)
            validate_binding(after['binding'],binding)
            validate_proofread_settings(after, context='Excel 保存后页面回读')
            checked=verify_readback(actual.read_bytes(),after_path.read_bytes(),plan['target'],expected,after)
            require(after['version']>before['version'],'保存版本未推进')
            result={'status':'saved-readback-verified','already_saved':False,'binding':binding,
                    'saved_version':after['version'],'upload_xlsx':packet['upload_xlsx'],
                    'download':record(after_path),'observed':after,'checks':checked,
                    'network_executed':True,'generation_started':False,'video_uploaded':False}
        if plan.get('template_sample'):result['template_sample_sha256']=plan['template_sample']['sha256']
        adopt(attempt_dir/'result.json',result)
        return {**result,'receipt':record(attempt_dir/'result.json')}


def main():
    import argparse
    from pathlib import Path
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['submit-existing'])
    for name in ('packet','profile','authorization','state-directory'):p.add_argument('--'+name,type=Path,required=True)
    a=p.parse_args()
    try:
        result=submit_existing(load(a.packet),load(a.profile),load(a.authorization),state_directory=a.state_directory)
        print(json.dumps(result,ensure_ascii=False))
    except Exception as error:
        failure={'status':'failed','stage':'heygen-excel-existing','error':str(error),'generation_started':False}
        print(json.dumps(failure,ensure_ascii=False));raise SystemExit(1)


if __name__ == '__main__':
    # LV_OBSERVABILITY_V1
    from observability import traced_cli
    traced_cli(main, 'heygen_upload.py')
