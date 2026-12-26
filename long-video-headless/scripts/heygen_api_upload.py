#!/usr/bin/env python3
# coding: utf-8
"""Official HeyGen v3 API video upload and proofread session creator.

Consumes a schema-3 `intent.json` produced by `delivery_plan.py upload-packet`,
uploads the verified MOV/MP4 segment and merged Chinese source SRT via HeyGen's
official v3 direct-upload flow, creates ONE proofread session with production
settings (mode='precision', disable_music_track=True / keep_background_sound=False,
enable_video_stretching=False, enable_speech_enhancement=False,
keep_the_same_format=True), and registers the returned `asset_id` &
`proofread_project_id` into the local ledger.

Hard safety invariants:
- NEVER calls `/generate` (`generation_started: False` always).
- NEVER blindly re-uploads: reconciles `proofread.json` and `api-upload-journal.json`
  under `run_lock` before issuing any network request.
- NEVER forwards `X-API-Key` across redirects or onto presigned S3 upload URLs.
- Saves complete rejection diagnostics (HTTP status, error body, MIME, byte size)
  if HeyGen rejects an upload, preserving the local intent untouched.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import http.client
import json
import mimetypes
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, getproxies, proxy_bypass
import uuid

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from course_plan import delivery_name, load, require
from course_runner import run_lock
from course_workflow import write
from delivery_plan import adopt, bound_file, record
from heygen_upload import (
    REQUIRED_HEYGEN_PROOFREAD_SETTINGS, ledger, proofread_contract,
    validate_proofread_settings, validate_remote,
)

API_BASE = 'https://api.heygen.com'

# Canonical HeyGen platform language names matching references/delivery.md
DEFAULT_PLATFORM_LANGUAGES = {
    'uk': 'Ukrainian',
    '乌克兰语': 'Ukrainian',
    'it': 'Italian',
    '意大利语': 'Italian',
    'mg': 'Malagasy',
    '马达加斯加语': 'Malagasy',
    'he': 'Hebrew',
    '希伯来语': 'Hebrew',
    'fr': 'French',
    '法语': 'French',
    'my': 'Burmese',
    '缅甸语': 'Burmese',
    'tr': 'Turkish',
    '土耳其语': 'Turkish',
    'de': 'German',
    '德语': 'German',
    'ta': 'Tamil',
    '泰米尔语': 'Tamil',
    'mn': 'Mongolian (Mongolia)',
    '蒙古语': 'Mongolian (Mongolia)',
    '蒙语': 'Mongolian (Mongolia)',
    'id': 'Indonesian',
    '印尼语': 'Indonesian',
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_api_key() -> str:
    env_val = (os.environ.get('HEYGEN_API_KEY') or '').strip()
    if env_val:
        return env_val
    from setup_env import resolve_heygen_api_key
    key_val, _ = resolve_heygen_api_key()
    require(key_val, '缺少 HEYGEN_API_KEY（请设置环境变量或运行 setup_env.py configure-heygen）')
    return key_val


class _StrictHttpsRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(
            urlsplit(newurl).scheme == 'https' and not req.has_header('X-api-key'),
            '拒绝降级 HTTP 或跨域名转发 HeyGen API 凭据',
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HeyGenApiError(RuntimeError):
    def __init__(self, stage: str, message: str, *, http_status: int | None = None, body: str = ''):
        super().__init__(message)
        self.stage = stage
        self.http_status = http_status
        self.body = body


class HeyGenV3Client:
    """Minimal stdlib HTTPS client for HeyGen v3 direct-uploads and proofreads."""

    def __init__(self, api_key: str, *, base_url: str = API_BASE, timeout: int = 60):
        require(urlsplit(base_url).scheme == 'https', 'HeyGen API 地址须为 HTTPS')
        self.api_key = api_key
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self._opener = build_opener(_StrictHttpsRedirect())

    def _json_request(self, method: str, path: str, payload: dict | None = None, *,
                      extra_headers: dict[str, str] | None = None, stage: str, retries: int = 3,
                      deadline: float | None = None) -> dict:
        url = f'{self.base_url}{path}'
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
        headers = {'X-API-Key': self.api_key, 'Accept': 'application/json'}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        if extra_headers:
            headers.update(extra_headers)
        for attempt in range(retries):
            left=deadline-time.monotonic() if deadline is not None else self.timeout
            if left<=0:raise HeyGenApiError(stage,f'HeyGen {stage} 总等待时限已耗尽')
            req = Request(url, data=body, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=min(self.timeout,left)) as resp:
                    raw = resp.read().decode('utf-8', errors='replace')
                    return json.loads(raw) if raw.strip() else {}
            except HTTPError as exc:
                err_body = exc.read().decode('utf-8', errors='replace')[:2000]
                retryable = exc.code in (408, 429, 500, 502, 503, 504)
                if not retryable or attempt + 1 == retries:
                    raise HeyGenApiError(
                        stage,
                        f'HeyGen {stage} 返回 HTTP {exc.code}: {err_body[:400]}',
                        http_status=exc.code,
                        body=err_body,
                    ) from None
            except (URLError, TimeoutError, ConnectionError) as exc:
                if attempt + 1 == retries:
                    raise HeyGenApiError(stage, f'HeyGen {stage} 网络失败: {exc}') from None
            delay=2**attempt
            if deadline is not None:delay=min(delay,max(0,deadline-time.monotonic()))
            time.sleep(delay)
        raise HeyGenApiError(stage, f'HeyGen {stage} 重试耗尽')

    def create_direct_upload(self, filename: str, content_type: str, size_bytes: int) -> dict:
        resp = self._json_request(
            'POST',
            '/v3/assets/direct-uploads',
            {'filename': filename, 'content_type': content_type, 'size_bytes': int(size_bytes)},
            stage='create-direct-upload',
        )
        data = resp.get('data') if isinstance(resp.get('data'), dict) else resp
        asset_id = data.get('asset_id') or data.get('id')
        upload_url = data.get('upload_url') or data.get('url')
        upload_headers = data.get('upload_headers') or data.get('headers') or {}
        require(asset_id and upload_url and urlsplit(upload_url).scheme == 'https',
                f'direct-uploads 响应缺少有效 asset_id 或 HTTPS upload_url: {resp}')
        return {'asset_id': str(asset_id), 'upload_url': str(upload_url), 'upload_headers': dict(upload_headers)}

    @staticmethod
    def _resolve_https_proxy(target_host: str) -> str | None:
        if target_host and proxy_bypass(target_host):
            return None
        raw = (
            os.environ.get('HTTPS_PROXY')
            or os.environ.get('https_proxy')
            or getproxies().get('https')
            or ''
        ).strip()
        return raw or None

    def _open_https_connection(self, target_host: str, target_port: int, *, timeout: int) -> http.client.HTTPSConnection:
        proxy_url = self._resolve_https_proxy(target_host)
        if not proxy_url:
            return http.client.HTTPSConnection(target_host, target_port, timeout=timeout)
        p = urlsplit(proxy_url if '://' in proxy_url else f'http://{proxy_url}')
        require(bool(p.hostname), f'无效的 HTTPS_PROXY 地址: {proxy_url!r}')
        proxy_port = p.port or (443 if p.scheme == 'https' else 80)
        conn = http.client.HTTPSConnection(p.hostname, proxy_port, timeout=timeout)
        tunnel_headers: dict[str, str] = {}
        if p.username is not None:
            cred = f'{unquote(p.username)}:{unquote(p.password or "")}'.encode('utf-8')
            tunnel_headers['Proxy-Authorization'] = 'Basic ' + base64.b64encode(cred).decode('ascii')
        conn.set_tunnel(target_host, target_port, headers=tunnel_headers or None)
        return conn

    def put_presigned_file(self, upload_url: str, file_path: Path, upload_headers: dict[str, str], *,
                           content_type: str, retries: int = 3) -> int:
        """Stream file_path via HTTPS PUT to presigned S3 URL (with proxy & retry support, never attaching X-API-Key)."""
        parsed = urlsplit(upload_url)
        require(parsed.scheme == 'https' and parsed.hostname, '预签名上传地址须为 HTTPS')
        size_bytes = file_path.stat().st_size
        headers = {k: str(v) for k, v in upload_headers.items() if k.lower() != 'x-api-key'}
        if not any(k.lower() == 'content-type' for k in headers):
            headers['Content-Type'] = content_type
        headers['Content-Length'] = str(size_bytes)

        path_with_query = parsed.path + (f'?{parsed.query}' if parsed.query else '')
        eff_retries = max(1, int(retries))
        last_err: Exception | None = None
        for attempt in range(eff_retries):
            conn = self._open_https_connection(parsed.hostname, parsed.port or 443, timeout=max(300, self.timeout))
            try:
                conn.putrequest('PUT', path_with_query)
                for k, v in headers.items():
                    conn.putheader(k, v)
                conn.endheaders()
                sent = 0
                with file_path.open('rb') as fh:
                    while chunk := fh.read(1024 * 1024):
                        conn.send(chunk)
                        sent += len(chunk)
                require(sent == size_bytes, f'流式上传字节数不符：{sent} != {size_bytes}')
                resp = conn.getresponse()
                body = resp.read().decode('utf-8', errors='replace')[:1000]
                if resp.status in (200, 201, 204):
                    return resp.status
                retryable = resp.status in (408, 429, 500, 502, 503, 504)
                err = HeyGenApiError(
                    's3-put',
                    f'S3 预签名上传失败 HTTP {resp.status}: {body[:400]}',
                    http_status=resp.status,
                    body=body,
                )
                if not retryable or attempt + 1 == eff_retries:
                    raise err
                last_err = err
            except HeyGenApiError:
                raise
            except (OSError, http.client.HTTPException, TimeoutError, ConnectionError) as exc:
                last_err = HeyGenApiError('s3-put', f'S3 预签名上传网络失败: {exc}')
                if attempt + 1 == eff_retries:
                    raise last_err from None
            finally:
                conn.close()
            time.sleep(2 ** attempt)
        raise last_err or HeyGenApiError('s3-put', 'S3 预签名上传重试耗尽')

    def complete_direct_upload(self, asset_id: str, *, max_wait_attempts: int = 20,
                               max_wait_seconds: float = 300) -> dict:
        encoded = quote(str(asset_id), safe='')
        require(max_wait_seconds>0,'完成上传等待时限须大于零')
        deadline=time.monotonic()+max_wait_seconds
        for attempt in range(max(1, int(max_wait_attempts))):
            try:
                return self._json_request('POST', f'/v3/assets/{encoded}/complete', {},
                                          stage='complete-direct-upload',deadline=deadline)
            except HeyGenApiError as exc:
                if exc.http_status == 409 and 'resource_not_ready' in (exc.body or str(exc)) and attempt + 1 < max_wait_attempts:
                    left=deadline-time.monotonic()
                    if left<=0:raise
                    delay=min(15,2**min(attempt,4),left)
                    print(json.dumps({'event':'heygen_retry','stage':'complete-direct-upload',
                                      'http_status':409,'attempt':attempt+1,'wait_seconds':delay}),file=sys.stderr)
                    time.sleep(delay)
                    continue
                raise

    def create_proofread(self, *, video_asset_id: str, srt_asset_id: str | None, output_language: str,
                         title: str, idempotency_key: str, speaker_num: int | None = None,
                         folder_id: str | None = None) -> dict:
        require(bool(srt_asset_id), '校对来源须提供同段合并纯中文 SRT 资产')
        settings = proofread_contract()
        validate_proofread_settings(settings, context='API 建项配置')
        payload = {
            'video': {'type': 'asset_id', 'asset_id': video_asset_id},
            'output_languages': [output_language],
            'title': title,
            **{key: settings[key] for key in (
                'mode', 'enable_video_stretching', 'disable_music_track',
                'enable_speech_enhancement', 'keep_the_same_format')},
        }
        if srt_asset_id:
            payload['srt'] = {'type': 'asset_id', 'asset_id': srt_asset_id}
        if speaker_num is not None:
            payload['speaker_num'] = int(speaker_num)
        if folder_id:
            payload['folder_id'] = str(folder_id)
        resp = self._json_request(
            'POST',
            '/v3/video-translations/proofreads',
            payload,
            extra_headers={'Idempotency-Key': idempotency_key},
            stage='create-proofread',
            retries=2,
        )
        data = resp.get('data') if isinstance(resp.get('data'), dict) else resp
        # The endpoint is proofread-before-translate, never a generation endpoint.
        # An ID alone is not evidence of remote settings: reject any explicit conflict.
        for observed in (resp, data):
            validate_proofread_settings(observed, require_all=False, context='API 建项响应')
        pids = data.get('proofread_ids') or []
        proofread_id = (
            data.get('proofread_project_id')
            or data.get('proofread_id')
            or data.get('id')
            or (pids[0] if isinstance(pids, list) and pids else None)
        )
        require(proofread_id, f'create-proofread 响应未返回 proofread_id: {resp}')
        return {'proofread_project_id': str(proofread_id), 'raw': resp,
                'request_payload': payload, **settings}


def _detect_video_mime(video_path: Path) -> str:
    ext = video_path.suffix.lower()
    if ext == '.mov':
        return 'video/quicktime'
    if ext == '.mp4':
        return 'video/mp4'
    guessed, _ = mimetypes.guess_type(video_path.name)
    return guessed or 'application/octet-stream'


def execute_intent_upload(
    course_path: Path,
    intent_path: Path,
    *,
    account: str,
    platform_language: str | None = None,
    title: str | None = None,
    speaker_num: int | None = None,
    folder_id: str | None = None,
    dry_run: bool = False,
    client: HeyGenV3Client | None = None,
) -> dict:
    """Execute one verified schema-3 upload intent via official HeyGen v3 API (never auto-generates)."""
    course = load(course_path)
    intent = load(intent_path)
    require(intent.get('schema') == 3 and intent.get('action') == 'upload-video-and-create-proofread',
            '仅接受 upload-packet 生成的 schema 3 初次上传 intent.json')
    validate_proofread_settings(intent, require_all=False, context='API 上传 intent')
    require(account == intent.get('account'),
            f'命令行 --account ({account}) 与 intent 账户 ({intent.get("account")}) 不一致')

    video_path = bound_file(intent['video'])
    srt_path = bound_file(intent['source_srt'])
    video_size = video_path.stat().st_size
    srt_size = srt_path.stat().st_size
    video_mime = _detect_video_mime(video_path)
    init_lang = str(intent.get('initial_language') or '')
    resolved_lang = platform_language or DEFAULT_PLATFORM_LANGUAGES.get(init_lang) or init_lang
    require(resolved_lang, '缺少目标语种（请指定 --platform-language）')

    ordinal_num = int(intent.get('ordinal', 1))
    has_named_course = bool(course.get('course') and course.get('content'))
    resolved_title = (
        title
        or intent.get('heygen_title')
        or (delivery_name(course, ordinal=ordinal_num) if has_named_course else f'{course.get("course", video_path.stem)}-段{ordinal_num:02d}')
    )
    upload_video_name = intent.get('upload_video_filename') or (
        delivery_name(course, ordinal=ordinal_num, extension=video_path.suffix or '.mov')
        if has_named_course else video_path.name
    )
    upload_srt_name = intent.get('upload_srt_filename') or (
        delivery_name(course, ordinal=ordinal_num, language='中文', extension='.srt')
        if has_named_course else srt_path.name
    )
    if has_named_course and not title:
        from workspace_guard import verify_export_and_upload_names
        verify_export_and_upload_names(
            course,
            ordinal=ordinal_num,
            upload_video_filename=upload_video_name if upload_video_name.endswith('.mov') else None,
            upload_srt_filename=upload_srt_name,
            heygen_title=resolved_title,
        )
    idem_key = str(uuid.uuid5(uuid.NAMESPACE_URL, f'heygen-proofread:{intent["media_key"]}'))

    folder = ledger(course, intent['media_key'])
    require(folder.is_dir(), '本地缺少该视频的 heygen-upload 账本目录')
    with run_lock(folder / '.lock', wait=True):
        proofread_path = folder / 'proofread.json'
        if proofread_path.is_file():
            existing = load(proofread_path)
            validate_remote(intent, existing)
            return {
                'status': 'already-registered',
                'network_executed': False,
                'generation_started': False,
                'media_key': intent['media_key'],
                'asset_id': existing['asset_id'],
                'proofread_project_id': existing['proofread_project_id'],
                'proofread_record': str(proofread_path),
            }

        # Only the already-registered read-only path may accept a legacy contract.
        validate_proofread_settings(intent, context='API 上传 intent')
        plan_preview = {
            'media_key': intent['media_key'],
            'account': account,
            'workspace': intent['workspace'],
            'video_path': str(video_path),
            'video_bytes': video_size,
            'video_mime': video_mime,
            'video_sha256': intent['video']['sha256'],
            'source_srt_path': str(srt_path),
            'source_srt_bytes': srt_size,
            'platform_language': resolved_lang,
            'title': resolved_title,
            'idempotency_key': idem_key,
            **proofread_contract(),
        }
        if dry_run:
            return {'status': 'dry-run-ready', 'network_executed': False, 'generation_started': False, **plan_preview}

        api = client or HeyGenV3Client(_resolve_api_key())
        journal_path = folder / 'api-upload-journal.json'
        journal = load(journal_path) if journal_path.is_file() else {
            'schema': 1,
            'media_key': intent['media_key'],
            'idempotency_key': idem_key,
            'started_at': _utc_now(),
        }
        input_binding={'media_key':intent['media_key'],'account':account,'workspace':intent['workspace'],
                       'video_sha256':intent['video']['sha256'],'video_bytes':video_size,
                       'source_srt_sha256':intent['source_srt']['sha256'],'source_srt_bytes':srt_size,
                       'settings':proofread_contract()}
        require(journal.get('media_key',intent['media_key'])==intent['media_key']
                and journal.get('idempotency_key',idem_key)==idem_key,'上传恢复账本身份不符')
        require(journal.get('input_binding',input_binding)==input_binding,'上传恢复账本输入版本不符')
        if journal.get('proofread_project_id'):
            validate_proofread_settings(journal, context='API 校对续跑账本')
            response = journal.get('proofread_response') or {}
            for observed in (journal.get('proofread_request') or {}, response, response.get('data') or {}):
                validate_proofread_settings(observed, require_all=False, context='API 校对续跑证据')

        try:
            journal['input_binding']=input_binding
            write(journal_path,journal)
            def upload_asset(kind,path,mime,size,upload_name=None):
                completed=f'{kind}_completed';asset_key=f'{kind}_asset_id'
                put_key=f'{kind}_put_completed';slot_key=f'{kind}_upload_slot'
                if journal.get(completed):return journal[asset_key]
                aid=journal.get(asset_key)
                # Old journals have no PUT phase. Reconcile their existing asset first;
                # never infer from an allocated ID alone that new uploads finished PUT.
                if aid and journal.get(put_key) is not False:
                    try:
                        api.complete_direct_upload(aid)
                        journal.update({completed:True,f'{kind}_completed_at':_utc_now()})
                        journal.pop(slot_key,None);write(journal_path,journal)
                        return aid
                    except HeyGenApiError as exc:
                        if exc.http_status not in (404,410):raise
                        aid=None
                slot=journal.get(slot_key) if aid else None
                if not slot:
                    slot=api.create_direct_upload(upload_name or path.name,mime,size)
                    journal.update({asset_key:slot['asset_id'],slot_key:slot,put_key:False,completed:False,
                                    f'{kind}_upload_started_at':_utc_now()})
                    # write() uses a 0600 temporary file and atomic replace. This private
                    # recovery record holds a short-lived signed URL; never print the slot.
                    write(journal_path,journal)
                try:
                    api.put_presigned_file(slot['upload_url'],path,slot['upload_headers'],content_type=mime)
                except HeyGenApiError as exc:
                    if exc.http_status==403 and any(s in exc.body for s in ('ExpiredToken','RequestExpired','Request has expired')):
                        journal.pop(slot_key,None);journal.pop(asset_key,None);write(journal_path,journal)
                    raise
                journal.update({put_key:True,f'{kind}_put_completed_at':_utc_now()})
                write(journal_path,journal)
                api.complete_direct_upload(slot['asset_id'])
                journal.update({completed:True,f'{kind}_completed_at':_utc_now()})
                journal.pop(slot_key,None);write(journal_path,journal)
                return slot['asset_id']
            video_asset_id=upload_asset('video',video_path,video_mime,video_size,upload_video_name)
            srt_asset_id=upload_asset('srt',srt_path,'application/x-subrip',srt_size,upload_srt_name)

            # 3) Create proofread session (idempotent; check journal before calling API, NEVER calls /generate)
            proofread_id = journal.get('proofread_project_id')
            if not (isinstance(proofread_id, str) and proofread_id.strip()):
                created = api.create_proofread(
                    video_asset_id=video_asset_id,
                    srt_asset_id=srt_asset_id,
                    output_language=resolved_lang,
                    title=resolved_title,
                    idempotency_key=idem_key,
                    speaker_num=speaker_num,
                    folder_id=folder_id,
                )
                proofread_id = created['proofread_project_id']
                validate_proofread_settings(created, context='API 建项回执')
                validate_proofread_settings(created['request_payload'], require_all=False, context='API 建项请求')
                for observed in (created['raw'], created['raw'].get('data', {})):
                    validate_proofread_settings(observed, require_all=False, context='API 建项回读')
                journal.update(
                    proofread_project_id=proofread_id,
                    proofread_created_at=_utc_now(),
                    status='proofread-created',
                    proofread_settings=dict(created['proofread_settings']),
                    proofread_request=created['request_payload'],
                    proofread_response=created['raw'],
                )
                write(journal_path, journal)
            # A legacy interrupted journal must be reconciled, not silently stamped
            # Precision or retried as a new project.
            validate_proofread_settings(journal, context='API 校对续跑账本')
        except HeyGenApiError as exc:
            diag = {
                'status': 'rejected-or-failed',
                'stage': exc.stage,
                'http_status': exc.http_status,
                'error': str(exc),
                'body': exc.body,
                'video_mime': video_mime,
                'video_bytes': video_size,
                'failed_at': _utc_now(),
            }
            write(folder / 'rejection-diagnostics.json', diag)
            raise

        # 4) Register verified proofread receipt atomically while still holding folder / '.lock'
        remote_receipt = {
            'media_key': intent['media_key'],
            'account': account,
            'workspace': intent['workspace'],
            'video_sha256': intent['video']['sha256'],
            'asset_id': video_asset_id,
            'srt_asset_id': srt_asset_id,
            'proofread_project_id': proofread_id,
            'remote_verified': True,
            **{key: journal['proofread_settings'][key] for key in REQUIRED_HEYGEN_PROOFREAD_SETTINGS},
            'proofread_settings': dict(journal['proofread_settings']),
            'settings_evidence': 'official-proofreads-request; explicit response fields checked',
            'proofread_request': journal.get('proofread_request'),
            'proofread_response': journal.get('proofread_response'),
            'evidence': f'HeyGen v3 API create-proofread ({_utc_now()}), disable_music_track=true, mode=precision, idempotency_key={idem_key}',
        }
        receipt_path = folder / 'api-remote-receipt.json'
        write(receipt_path, remote_receipt)
        local_intent = load(folder / 'intent.json')
        validate_remote(local_intent, remote_receipt, require_all=True)
        adopt(proofread_path, remote_receipt)
        proofread_rec = record(proofread_path)

    return {
        'status': 'uploaded-and-registered',
        'network_executed': True,
        'generation_started': False,
        'media_key': intent['media_key'],
        'asset_id': video_asset_id,
        'srt_asset_id': srt_asset_id,
        'proofread_project_id': proofread_id,
        'proofread_record': proofread_rec,
        'next_step': '后续语种请直接在同一 proofread_project_id 下运行 upload-packet --workbook-bundle 与 heygen_upload.py submit-existing（禁止重传视频，禁止自动点生成）',
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--course', type=Path, required=True)
    p.add_argument('--intent', type=Path, required=True, help='Schema-3 intent.json from delivery_plan.py upload-packet')
    p.add_argument('--account', required=True, help='Must match intent.account')
    p.add_argument('--platform-language', default=None, help='HeyGen output_languages entry (e.g. "Mongolian (Mongolia)", "German")')
    p.add_argument('--title', default=None)
    p.add_argument('--speaker-num', type=int, default=None)
    p.add_argument('--folder-id', default=None)
    p.add_argument('--dry-run', action='store_true', help='Validate intent, hashes, and settings locally with zero network calls')
    a = p.parse_args(argv)
    try:
        res = execute_intent_upload(
            a.course,
            a.intent,
            account=a.account,
            platform_language=a.platform_language,
            title=a.title,
            speaker_num=a.speaker_num,
            folder_id=a.folder_id,
            dry_run=a.dry_run,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({
            'status': 'failed',
            'stage': getattr(exc, 'stage', 'heygen-api-upload'),
            'http_status': getattr(exc, 'http_status', None),
            'error': str(exc),
            'generation_started': False,
        }, ensure_ascii=False, indent=2))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
