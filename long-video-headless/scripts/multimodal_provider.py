#!/usr/bin/env python3
"""Pluggable multimodal perception client for long-video-headless.

Supports two clean, sanctioned execution backends without code changes:
  - `subscription` (default): delegates stateless multimodal JSON perception to the host agent runtime
    (Antigravity `run_workflow` parallel workers, Claude Code subagents, Codex, etc.) at ZERO extra API cost.
  - `api`: direct stateless HTTPS REST requests via Python stdlib `urllib.request` with ThreadPoolExecutor
    concurrency, supporting Gemini REST API (`generativelanguage.googleapis.com`), OpenAI (`gpt-audio-1.5` +
    `gpt-4o`), and OpenAI-compatible gateways with configurable proxy, permanent-error short-circuit (HTTP
    401/402/403), and full token/latency observability logging.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import random
import sys
import time
import urllib.error
import urllib.request

from setup_env import provider_config_path, resolve_api_key_value


PERMANENT_HTTP_CODES = {400, 401, 402, 403, 404}


def load_provider_config(override: dict | None = None) -> dict:
    cfg = {}
    cp = provider_config_path()
    if cp.is_file():
        try:
            cfg = json.loads(cp.read_text(encoding='utf-8'))
        except Exception:
            cfg = {}
    if override:
        cfg.update({k: v for k, v in override.items() if v is not None})

    backend = os.environ.get('LV_HEADLESS_BACKEND') or cfg.get('backend')
    if not backend:
        if os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY') or os.environ.get('OPENAI_API_KEY'):
            backend = 'api'
        else:
            backend = 'subscription'

    provider = os.environ.get('LV_HEADLESS_API_PROVIDER') or cfg.get('provider')
    if not provider:
        if backend == 'subscription':
            provider = 'host_subscription'
        elif os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY'):
            provider = 'gemini'
        else:
            provider = 'openai'

    model = os.environ.get('LV_HEADLESS_API_MODEL') or cfg.get('model')
    if not model:
        model = 'gemini-3.8-flash' if provider == 'gemini' else 'gpt-audio-1.5' if provider == 'openai' else 'flash'

    api_key_env = cfg.get('api_key_env') or (
        'GEMINI_API_KEY' if provider == 'gemini' else 'OPENAI_API_KEY' if provider in ('openai', 'openai_compatible') else None
    )
    proxy = os.environ.get('LV_HEADLESS_PROXY') or cfg.get('proxy') or os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy')
    base_url = os.environ.get('LV_HEADLESS_BASE_URL') or cfg.get('base_url')
    if not base_url:
        base_url = (
            'https://generativelanguage.googleapis.com/v1beta'
            if provider == 'gemini'
            else 'https://api.openai.com/v1'
            if provider == 'openai'
            else None
        )
    raw_tb = os.environ.get('LV_HEADLESS_THINKING_BUDGET')
    if raw_tb is not None and raw_tb != '':
        thinking_budget = None if raw_tb.lower() in ('none', 'default', 'auto') else int(raw_tb)
    elif 'thinking_budget' in cfg:
        thinking_budget = cfg['thinking_budget']
    else:
        # Default thinking_budget=0 for Gemini perception API calls: eliminates 75-85% hidden thoughtsTokenCount
        # latency and billing bloat on structured audio/image JSON extraction while keeping full perceptual fidelity.
        thinking_budget = 0 if provider == 'gemini' else None
    thinking_level = os.environ.get('LV_HEADLESS_THINKING_LEVEL') or cfg.get('thinking_level')
    return {
        'backend': backend,
        'provider': provider,
        'model': model,
        'api_key_env': api_key_env,
        'base_url': base_url,
        'proxy': proxy,
        'thinking_budget': thinking_budget,
        'thinking_level': thinking_level,
    }


def _resolve_api_key(cfg: dict) -> str:
    env_name = cfg.get('api_key_env')
    key = resolve_api_key_value(cfg)
    if not key:
        raise RuntimeError(
            f"API backend requested (provider={cfg.get('provider')}) but neither API key env {env_name!r} "
            "nor ~/.config/long-video-headless/*.key is configured. "
            f"Set {env_name}, save the key file, or switch to `--backend subscription` / `t3-cross-provider`."
        )
    return key.strip()


def _make_opener(proxy: str | None):
    if proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
    return urllib.request.build_opener()


def _strip_json_fences(txt: str) -> str:
    s = txt.strip()
    if s.startswith('```'):
        s = s.split('\n', 1)[1] if '\n' in s else s[3:]
        if '```' in s:
            s = s.rsplit('```', 1)[0]
    return s.strip()


def _parse_json_response(txt: str):
    """Parse JSON from model text, tolerating code fences or leaked preamble text before a single complete trailing JSON object/array."""
    s = _strip_json_fences(txt)
    try:
        return json.loads(s)
    except json.JSONDecodeError as orig_err:
        # 1. Check for an embedded fenced ```json ... ``` block after leaked preamble (e.g. "thought\n```json\n{...}\n```").
        if '```' in txt:
            parts = txt.split('```')
            for i in range(len(parts) - 2, 0, -2):
                block = parts[i].strip()
                if block.lower().startswith('json'):
                    block = block[4:].strip()
                if block.startswith(('{', '[')):
                    try:
                        return json.loads(block)
                    except json.JSONDecodeError:
                        continue
        # 2. Scan for the outermost complete JSON object/array that reaches the end of the response
        #    (handles leaked audio-tag prefixes like 'en{...}' or leaked thinking prose before final '{...}').
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(s):
            if ch not in ('{', '['):
                continue
            try:
                obj, end = decoder.raw_decode(s, idx)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, (dict, list)):
                continue
            tail = s[end:].strip()
            if not tail or tail == '```':
                return obj
        raise json.JSONDecodeError(
            f'{orig_err.msg} (raw preview: {s[:160]!r})',
            orig_err.doc,
            orig_err.pos,
        ) from None


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == '.wav':
        return 'audio/wav'
    if ext in ('.jpg', '.jpeg'):
        return 'image/jpeg'
    if ext == '.png':
        return 'image/png'
    if ext == '.mp4':
        return 'video/mp4'
    return mimetypes.guess_type(str(path))[0] or 'application/octet-stream'


def call_gemini_rest(
    prompt: str,
    media_paths: list[Path],
    cfg: dict,
    *,
    timeout: int = 120,
    max_output_tokens: int = 12000,
    thinking_budget: int | None = None,
    thinking_level: str | None = None,
) -> dict:
    """Single stateless Gemini REST API call with audio/image inline_data, thinkingConfig control, and forced JSON output."""
    key = _resolve_api_key(cfg)
    opener = _make_opener(cfg.get('proxy'))
    parts = [{'text': prompt}]
    for mp in media_paths:
        p = Path(mp)
        parts.append({
            'inline_data': {
                'mime_type': _guess_mime(p),
                'data': base64.b64encode(p.read_bytes()).decode('ascii'),
            }
        })
    eff_level = thinking_level if thinking_level is not None else cfg.get('thinking_level')
    eff_budget = thinking_budget if thinking_budget is not None else cfg.get('thinking_budget')
    eff_max_tokens = int(max_output_tokens)
    if eff_level:
        lvl = str(eff_level).strip().lower()
        eff_max_tokens = max(eff_max_tokens, 4096 if lvl in ('high', 'medium') else 2048)
    elif eff_budget is not None and int(eff_budget) > 0:
        eff_max_tokens = max(eff_max_tokens, eff_max_tokens + int(eff_budget))
    gen_cfg: dict = {
        'responseMimeType': 'application/json',
        'temperature': 0,
        'maxOutputTokens': eff_max_tokens,
    }
    if eff_level:
        gen_cfg['thinkingConfig'] = {'thinkingLevel': str(eff_level)}
    elif eff_budget is not None:
        gen_cfg['thinkingConfig'] = {'thinkingBudget': int(eff_budget)}
    url = f"{cfg['base_url'].rstrip('/')}/models/{cfg['model']}:generateContent"

    last_err = None
    last_was_json_err = False
    for attempt in range(4):
        t0 = time.time()
        try:
            att_cfg = dict(gen_cfg)
            att_parts = list(parts)
            if attempt > 0:
                att_cfg['temperature'] = round(min(0.4, 0.1 * attempt), 2)
                if last_was_json_err:
                    # On repeated empty-text / JSON grammar stalls with Gemini thinking models,
                    # drop responseMimeType='application/json' on attempts 2-3 (letting the model emit
                    # normal JSON or ```json```) and give a small thinkingBudget fallback on attempt 3.
                    if attempt >= 2:
                        att_cfg.pop('responseMimeType', None)
                    if attempt >= 3 and (att_cfg.get('thinkingConfig') or {}).get('thinkingBudget') == 0:
                        att_cfg['thinkingConfig'] = {'thinkingBudget': 256}
                        att_cfg['maxOutputTokens'] = max(int(att_cfg.get('maxOutputTokens') or 0), 2048)
                    if att_parts and isinstance(att_parts[0], dict) and 'text' in att_parts[0]:
                        att_parts[0] = {
                            'text': att_parts[0]['text']
                            + '\n\nIMPORTANT: Return STRICT RFC 8259 JSON ONLY. Use valid JSON booleans (true or false, never true|false), '
                            'escape any double quotes inside strings, and emit a single complete JSON object or array.'
                        }
            body = json.dumps({
                'contents': [{'role': 'user', 'parts': att_parts}],
                'generationConfig': att_cfg,
            }, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(url, data=body, headers={
                'Content-Type': 'application/json',
                'x-goog-api-key': key,
            })
            with opener.open(req, timeout=timeout) as resp:
                raw = json.load(resp)
            cand = (raw.get('candidates') or [{}])[0]
            txt = ''.join(
                p.get('text', '') for p in (cand.get('content') or {}).get('parts') or []
                if not p.get('thought')
            )
            if not txt.strip():
                last_was_json_err = True
                raise ValueError(
                    f"Empty Gemini candidate text (finishReason={cand.get('finishReason')!r}, "
                    f"promptFeedback={raw.get('promptFeedback')!r})"
                )
            try:
                parsed = _parse_json_response(txt)
            except json.JSONDecodeError:
                last_was_json_err = True
                raise
            um = raw.get('usageMetadata') or {}
            cand_toks = int(um.get('candidatesTokenCount') or 0)
            thought_toks = int(um.get('thoughtsTokenCount') or 0)
            usage = {
                'input_tokens': int(um.get('promptTokenCount') or 0),
                'cache_read_tokens': int(um.get('cachedContentTokenCount') or 0),
                'candidate_tokens': cand_toks,
                'thoughts_tokens': thought_toks,
                'output_tokens': cand_toks + thought_toks,
                'total_tokens': int(um.get('totalTokenCount') or 0),
            }
            return {
                'provider': 'gemini',
                'model': cfg['model'],
                'thinking_config': att_cfg.get('thinkingConfig'),
                'wall_seconds': round(time.time() - t0, 3),
                'usage': usage,
                'result': parsed,
            }
        except urllib.error.HTTPError as exc:
            last_was_json_err = False
            detail = exc.read().decode('utf-8', errors='replace')[:800].replace(key, '[REDACTED]')
            last_err = f'HTTP {exc.code}: {detail}'
            if exc.code in PERMANENT_HTTP_CODES:
                raise RuntimeError(f'Permanent Gemini API error ({exc.code}, stopping retries): {detail}') from None
        except Exception as exc:
            last_err = str(exc).replace(key, '[REDACTED]')
        if attempt < 3:
            time.sleep((2 ** attempt) + random.random())
    raise RuntimeError(f'Gemini REST API failed after 4 attempts: {last_err}')


def call_openai_rest(
    prompt: str,
    media_paths: list[Path],
    cfg: dict,
    *,
    timeout: int = 180,
    max_output_tokens: int = 8000,
) -> dict:
    """Stateless OpenAI / compatible REST call (supports audio-only, image-only, or two-step audio->vision fusion)."""
    key = _resolve_api_key(cfg)
    opener = _make_opener(cfg.get('proxy'))
    url = f"{cfg['base_url'].rstrip('/')}/chat/completions"

    audios = [Path(p) for p in media_paths if _guess_mime(Path(p)).startswith('audio/')]
    images = [Path(p) for p in media_paths if _guess_mime(Path(p)).startswith('image/')]

    def _post(body_obj):
        payload = json.dumps(body_obj, ensure_ascii=False).encode('utf-8')
        last_err = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=payload, headers={
                    'Authorization': f'Bearer {key}',
                    'Content-Type': 'application/json',
                })
                with opener.open(req, timeout=timeout) as resp:
                    raw = json.load(resp)
                msg = raw['choices'][0]['message']
                txt = msg.get('content') or (msg.get('audio') or {}).get('transcript') or ''
                u = raw.get('usage') or {}
                usage = {
                    'input_tokens': int(u.get('prompt_tokens') or 0),
                    'cache_read_tokens': int(((u.get('prompt_tokens_details') or {}).get('cached_tokens')) or 0),
                    'output_tokens': int(u.get('completion_tokens') or 0),
                    'total_tokens': int(u.get('total_tokens') or 0),
                }
                return _parse_json_response(txt), usage, raw.get('model', body_obj['model'])
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode('utf-8', errors='replace')[:800].replace(key, '[REDACTED]')
                last_err = f'HTTP {exc.code}: {detail}'
                if exc.code in PERMANENT_HTTP_CODES:
                    raise RuntimeError(f'Permanent OpenAI API error ({exc.code}, stopping retries): {detail}') from None
            except Exception as exc:
                last_err = str(exc).replace(key, '[REDACTED]')
            if attempt < 2:
                time.sleep((2 ** attempt) + random.random())
        raise RuntimeError(f'OpenAI REST API failed after 3 attempts: {last_err}')

    t0 = time.time()
    total_u = {'input_tokens': 0, 'cache_read_tokens': 0, 'output_tokens': 0, 'total_tokens': 0}
    aud_res = None
    models_used = []

    if audios:
        content = [{'type': 'text', 'text': 'Return ONLY valid JSON matching the requested schema.\n' + prompt}]
        for ap in audios:
            content.append({'type': 'input_audio', 'input_audio': {'data': base64.b64encode(ap.read_bytes()).decode('ascii'), 'format': 'wav'}})
        aud_model = cfg['model'] if 'audio' in cfg['model'] else 'gpt-audio-1.5'
        aud_res, u1, m1 = _post({
            'model': aud_model, 'modalities': ['text'],
            'messages': [{'role': 'user', 'content': content}],
            'max_completion_tokens': max_output_tokens, 'store': False,
        })
        for k in total_u:
            total_u[k] += u1[k]
        models_used.append(m1)

    if images:
        vprompt = prompt
        if aud_res is not None:
            vprompt += '\n\nINDEPENDENT AUDIO OBSERVATION:\n' + json.dumps(aud_res, ensure_ascii=False)
        content = [{'type': 'text', 'text': vprompt}]
        for ip in images:
            mime = _guess_mime(ip)
            content.append({'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{base64.b64encode(ip.read_bytes()).decode("ascii")}', 'detail': 'high'}})
        vis_model = 'gpt-4o' if cfg['provider'] == 'openai' and 'audio' in cfg['model'] else cfg['model']
        vis_res, u2, m2 = _post({
            'model': vis_model,
            'messages': [{'role': 'user', 'content': content}],
            'response_format': {'type': 'json_object'}, 'temperature': 0,
            'max_completion_tokens': max_output_tokens, 'store': False,
        })
        for k in total_u:
            total_u[k] += u2[k]
        models_used.append(m2)
        final_res = vis_res
    else:
        final_res = aud_res

    return {
        'provider': cfg['provider'],
        'model': ' + '.join(models_used),
        'wall_seconds': round(time.time() - t0, 3),
        'usage': total_u,
        'result': final_res,
    }


def compute_task_sha256(
    prompt: str,
    media_files: list[dict],
    cfg: dict,
    *,
    version_key: str = '',
    thinking_budget: int | None = None,
    thinking_level: str | None = None,
    schema_version: str = '',
    normalizer_version: str = '',
) -> str:
    """Content-addressed fingerprint binding version, contract schema/normalizer versions, live media SHA256s, prompt, model, and thinkingConfig."""
    payload = {
        'version_key': str(version_key or ''),
        'schema_version': str(schema_version or ''),
        'normalizer_version': str(normalizer_version or ''),
        'provider': cfg.get('provider'),
        'model': cfg.get('model'),
        'thinking_budget': thinking_budget if thinking_budget is not None else cfg.get('thinking_budget'),
        'thinking_level': thinking_level if thinking_level is not None else cfg.get('thinking_level'),
        'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
        'media': [{'path': m['path'], 'sha256': m['sha256']} for m in media_files],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _merge_usage(u1: dict | None, u2: dict | None) -> dict:
    a = u1 or {}
    b = u2 or {}
    keys = ('input_tokens', 'cache_read_tokens', 'candidate_tokens', 'thoughts_tokens', 'output_tokens', 'total_tokens')
    return {k: int(a.get(k) or 0) + int(b.get(k) or 0) for k in keys}


def run_api_batch(tasks: list[dict], cfg: dict, *, max_workers: int = 24) -> list[dict]:
    """Execute a list of {task_id, prompt, media_paths, output_path, meta} tasks concurrently via REST API.

    Contract & cache guarantees:
    - `task_sha256` binds version_key + schema_version + normalizer_version + live disk media SHA256s + prompt + model + thinkingConfig.
    - Cache hits MUST pass BOTH live media SHA256 match AND `task['validator']` (when provided); invalid caches are invalidated and re-queried.
    - Pre-write validation runs before touching disk; on schema violation, retries ONCE carrying the exact original media
      (NEVER fabricating boolean observation facts) before failing closed without polluting disk/cache.
    - All writes use thread-safe `atomic_write_json` (tmp.<pid>.<tid> + fsync + os.replace).
    """
    from obs_contracts import ContractViolationError, NORMALIZER_VERSION, atomic_write_json

    caller = call_gemini_rest if cfg['provider'] == 'gemini' else call_openai_rest

    def _one(task):
        out_p = Path(task['output_path'])
        media_paths = [Path(p) for p in task['media_paths']]
        media_files = [
            {'path': str(p.resolve()), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
            for p in media_paths
        ]
        tb = task.get('thinking_budget')
        tl = task.get('thinking_level')
        s_ver = str(task.get('schema_version') or '')
        n_ver = str(task.get('normalizer_version') or (NORMALIZER_VERSION if s_ver else ''))
        version_key = str(task.get('version_key') or '')
        validator = task.get('validator')
        post = task.get('postprocess')

        t_sha = task.get('task_sha256') or compute_task_sha256(
            task['prompt'], media_files, cfg,
            version_key=version_key,
            thinking_budget=tb, thinking_level=tl,
            schema_version=s_ver, normalizer_version=n_ver,
        )
        if out_p.is_file():
            try:
                cached = json.loads(out_p.read_text(encoding='utf-8'))
            except Exception:
                cached = None
            if (
                isinstance(cached, dict)
                and cached.get('task_sha256') == t_sha
                and cached.get('version_key') in (None, version_key)
                and (not s_ver or cached.get('schema_version') == s_ver)
                and (not n_ver or cached.get('normalizer_version') == n_ver)
            ):
                # Verify live disk media matches cached media_files (never serve stale/mismatched cache!)
                c_map = {str(Path(m['path']).resolve()): m['sha256'] for m in (cached.get('media_files') or []) if isinstance(m, dict) and m.get('path')}
                media_ok = all(c_map.get(m['path']) == m['sha256'] for m in media_files)
                if media_ok:
                    cache_valid = True
                    if callable(validator):
                        try:
                            validator(cached.get('result'))
                        except Exception:
                            cache_valid = False
                    if cache_valid:
                        # Older REST records omitted the field, but the computed
                        # task hash already bound the exact version and media.
                        if 'version_key' not in cached and not task.get('task_sha256'):
                            cached = {**cached, 'version_key': version_key}
                            atomic_write_json(out_p, cached)
                        return {**cached, 'cache_hit': True}

        call_kw = {}
        if caller is call_gemini_rest:
            if tb is not None:
                call_kw['thinking_budget'] = tb
            if tl is not None:
                call_kw['thinking_level'] = tl
            if task.get('max_output_tokens'):
                call_kw['max_output_tokens'] = int(task['max_output_tokens'])

        cur_prompt = task['prompt']
        resp = None
        acc_usage = None
        acc_wall = 0.0
        max_schema_attempts = 2 if callable(validator) else 1
        last_schema_err: Exception | None = None

        for attempt in range(max_schema_attempts):
            cur_resp = caller(cur_prompt, media_paths, cfg, **call_kw)
            acc_usage = _merge_usage(acc_usage, cur_resp.get('usage'))
            acc_wall += float(cur_resp.get('wall_seconds') or 0.0)
            raw_res = cur_resp.get('result')
            try:
                norm_res = post(raw_res) if callable(post) else raw_res
                if callable(validator):
                    validated = validator(norm_res)
                    if validated is not None:
                        norm_res = validated
                resp = {**cur_resp, 'result': norm_res, 'usage': acc_usage, 'wall_seconds': round(acc_wall, 3)}
                last_schema_err = None
                break
            except Exception as exc:
                last_schema_err = exc
                if attempt + 1 < max_schema_attempts:
                    # Carry original media and ask the model to re-observe truthfully (NEVER fabricate facts!)
                    cur_prompt = (
                        f"{task['prompt']}\n\n"
                        f"SCHEMA VALIDATION ERROR ON PREVIOUS ATTEMPT: {exc}\n"
                        "Re-examine the attached audio/image media directly and return ONLY valid JSON "
                        "matching every required key, type, and frame bound truthfully from the media."
                    )

        if last_schema_err is not None or resp is None:
            raise ContractViolationError(
                f"Task {task['task_id']!r} failed schema validation after {max_schema_attempts} attempt(s): {last_schema_err}"
            ) from last_schema_err

        rec = {
            'schema': task.get('schema') or 'multimodal-observation-v1',
            'schema_version': s_ver,
            'normalizer_version': n_ver,
            'task_id': task['task_id'],
            'task_sha256': t_sha,
            'backend': 'api',
            'human_listening': False,
            'observed_at': datetime.now(timezone.utc).isoformat(),
            'media_files': media_files,
            'meta': task.get('meta') or {},
            **resp,
            'version_key': version_key,
        }
        atomic_write_json(out_p, rec)
        return {**rec, 'cache_hit': False}

    with ThreadPoolExecutor(max_workers=max(1, min(36, max_workers))) as pool:
        return list(pool.map(_one, tasks))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('status', help='Print active provider/backend config')
    rb = sub.add_parser('run-batch', help='Execute a tasks JSON file using configured API backend')
    rb.add_argument('--tasks', type=Path, required=True)
    rb.add_argument('--provider', default=None)
    rb.add_argument('--model', default=None)
    rb.add_argument('--thinking-budget', type=int, default=None)
    rb.add_argument('--thinking-level', default=None)
    rb.add_argument('--max-workers', type=int, default=24)
    args = p.parse_args()

    if args.cmd == 'status':
        print(json.dumps(load_provider_config(), ensure_ascii=False, indent=2))
    elif args.cmd == 'run-batch':
        cfg = load_provider_config({
            'backend': 'api',
            'provider': args.provider,
            'model': args.model,
            'thinking_budget': args.thinking_budget,
            'thinking_level': args.thinking_level,
        })
        tasks = json.loads(args.tasks.read_text(encoding='utf-8'))
        t0 = time.time()
        res = run_api_batch(tasks, cfg, max_workers=args.max_workers)
        in_tok = sum((r.get('usage') or {}).get('input_tokens', 0) for r in res if not r.get('cache_hit'))
        cand_tok = sum((r.get('usage') or {}).get('candidate_tokens', 0) for r in res if not r.get('cache_hit'))
        th_tok = sum((r.get('usage') or {}).get('thoughts_tokens', 0) for r in res if not r.get('cache_hit'))
        out_tok = sum((r.get('usage') or {}).get('output_tokens', 0) for r in res if not r.get('cache_hit'))
        print(json.dumps({
            'completed': len(res),
            'cache_hits': sum(1 for r in res if r.get('cache_hit')),
            'api_calls': sum(1 for r in res if not r.get('cache_hit')),
            'wall_seconds': round(time.time() - t0, 2),
            'input_tokens': in_tok,
            'candidate_tokens': cand_tok,
            'thoughts_tokens': th_tok,
            'output_tokens': out_tok,
            'total_tokens': in_tok + out_tok,
        }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
