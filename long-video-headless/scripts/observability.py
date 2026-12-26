"""Local-only, fail-open timing and request ledger for the headless skill (stdlib)."""
from __future__ import annotations
import argparse, hashlib, json, os, platform, re, shutil, subprocess, sys, tempfile, threading, time, uuid
from collections import Counter
from pathlib import Path
from contextlib import contextmanager

SCHEMA = 1


def io_path(path):
    """Use the Windows extended namespace for generated files under deep course folders."""
    path = Path(path)
    if os.name != 'nt':
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(('\\\\?\\', '\\\\.\\')):
        return Path(absolute)
    if absolute.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + absolute[2:])
    return Path('\\\\?\\' + absolute)


def load(p, default=None):
    try: return json.loads(io_path(p).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError): return default

def sha(p):
    h = hashlib.sha256()
    with io_path(p).open('rb') as f:
        for b in iter(lambda: f.read(1024*1024), b''): h.update(b)
    return h.hexdigest()

def digest(x):
    return hashlib.sha256(json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()

def atomic(p, value):
    p=io_path(p); p.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=p.parent,prefix='.tmp-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='\n') as f: json.dump(value,f,ensure_ascii=False,indent=2); f.write('\n')
        os.replace(tmp,p)
    finally:
        Path(tmp).unlink(missing_ok=True)

def root(run): return io_path(run).resolve()/'observability'
def ident(): return uuid.uuid4().hex

def task_id(run):
    return digest(os.path.normcase(str(io_path(run).resolve())))[:24]

def receive_task(run):
    return emit(run, 'materials_received', task_id=task_id(run))

@contextmanager
def external_work(run, operation, *, script=None, segment=None, batch_id=None, input_paths=()):
    """Record a standalone external command with before/after input tamper detection."""
    fields = {'command_id': ident(), 'task_id': task_id(run), 'operation': operation,
              'script': script, 'segment': segment, 'batch_id': batch_id}
    start_epoch = time.time()
    started = time.monotonic()
    safe(emit, run, 'external_command_begin', **fields)
    inputs = []
    status, error = 'passed', None
    try:
        identities = {}
        for path in map(io_path, input_paths):
            before = path.stat()
            checksum = sha(path)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
                raise ValueError(f'Timed command input changed during hashing: {path.name}')
            inputs.append({'name': path.name, 'sha256': checksum})
            identities[path] = (after.st_size, after.st_mtime_ns, after.st_ino)
        yield
        for path, expected in identities.items():
            stat = path.stat()
            if (stat.st_size, stat.st_mtime_ns, stat.st_ino) != expected:
                raise ValueError(f'Timed command input changed during execution: {path.name}')
    except BaseException as exc:
        status = 'passed' if isinstance(exc, SystemExit) and exc.code in (0, None) else 'failed'
        error = type(exc).__name__ if status == 'failed' else None
        raise
    finally:
        safe(emit, run, 'external_command_end', **fields, start_epoch=start_epoch,
             inputs=inputs, status=status, error_type=error, seconds=time.monotonic()-started)

def safe(fn, *args, **kw):
    try: return fn(*args, **kw)
    except Exception as e:
        print('observability (non-blocking): '+type(e).__name__,file=sys.stderr)
        return None

def emit(run, kind, **fields):
    # Immutable per-event files: no cross-process append races. Aggregate JSONL is regenerated.
    record={'schema':SCHEMA,'event_id':ident(),'epoch':time.time(),'monotonic_ns':time.monotonic_ns(),'kind':kind,**fields}
    atomic(root(run)/'events'/f"{record['event_id']}.json",record)
    return record

def events(run):
    rows=[load(p) for p in (root(run)/'events').glob('*.json') if not p.name.startswith('._')]
    return sorted((r for r in rows if isinstance(r,dict)),key=lambda r:(r['epoch'],r.get('monotonic_ns',0),r['event_id']))

@contextmanager
def clock(attempt, key):
    t=time.monotonic()
    try: yield
    finally: attempt[key]=attempt.get(key,0)+time.monotonic()-t

def existing_hashes(paths):
    return {str(p):sha(p) if Path(p).is_file() else None for p in paths}

# No media rehash or transcript collection here; only review JSONs and report metadata.
def request_items(run, request):
    result={}
    for loc in request.get('frame_locations',[]):
        report=Path(loc['report']); data=load(report,{})
        field=loc['field']
        if field=='subtitle_gaps' and 'tracks' in data:
            spans=sorted((r['start'],r['end']) for r in data['tracks'].get('subtitle',[])); cursor=0; rows=[]
            for a,b in spans:
                if a>cursor: rows.append([cursor,a])
                cursor=max(cursor,b)
            if cursor<data['end']: rows.append([cursor,data['end']])
        else:
            rows=data
            for part in field.split('.'): rows=rows.get(part,[]) if isinstance(rows,dict) else []
        if not isinstance(rows,list): continue
        for row in rows:
            if isinstance(row,dict):
                key={k:row[k] for k in ('id','candidate_id','source_frames','timeline_frames','frame','start','end','range','output_range','kind','role','boundary_frame') if k in row}
                if not key: key={'content_hash':digest(row)}
            else: key={'range':row}
            # Prefer stable source coordinates over the changing output coordinates on a re-edit.
            canonical=dict(key)
            if 'source_frames' in canonical: canonical.pop('timeline_frames',None)
            uid=digest([str(Path(run).resolve()),request['stage'],report.name,field,canonical])[:24]
            cid=key.get('candidate_id') or key.get('id')
            logical=digest([str(Path(run).resolve()),request['stage'],cid,canonical.get('source_frames')])[:24] if cid and canonical.get('source_frames') else uid
            reasons={k:row[k] for k in ('kind','reason','reasons','conflict') if isinstance(row,dict) and k in row}
            reasons={k:(v[:300] if isinstance(v,str) else v[:20] if isinstance(v,list) else str(v)[:300]) for k,v in reasons.items()}
            result[uid]={'item_id':uid,'logical_id':logical,'report':report.name,'field':field,'coordinates':loc['coordinates'],**key,'diagnostics':reasons}
    return list(result.values())

def register_request(run, request, invocation_id, kind):
    req=dict(request); items=request_items(run,req); rid=ident()
    record={'request_id':rid,'invocation_id':invocation_id,'stage':req['stage'],'reason':kind,'created_epoch':time.time(),
            'item_count':len(items),'items':items,'output_hashes_before':existing_hashes(req.get('outputs_needed_from_agent',[]))}
    atomic(root(run)/'requests'/f'{rid}.json',record)
    emit(run,'request_open',request_id=rid,invocation_id=invocation_id,stage=req['stage'],reason=kind,item_count=len(items))
    req.update(observability={'request_id':rid,'item_count':len(items),'items_path':str(root(run)/'requests'/f'{rid}.json'),
               'instruction':'使用 observability.py agent-begin / agent-end 记录实际处理批次；不改变现有 review 文件及续跑。'})
    return req

def observe_resume(run, previous, invocation_id):
    for req in previous:
        rid=req.get('observability',{}).get('request_id')
        if not rid: continue
        record=load(root(run)/'requests'/f'{rid}.json',{})
        if not record: continue
        before=record['output_hashes_before']; after=existing_hashes(before)
        emit(run,'request_resume',request_id=rid,invocation_id=invocation_id,stage=req['stage'],
             request_wall_seconds=max(0,time.time()-record['created_epoch']),changed_outputs=sum(before[p]!=after[p] for p in before),
             missing_outputs=sum(v is None for v in after.values()))

_RUNTIME_META_LOCK = threading.Lock()
_RUNTIME_SHA_MEM_CACHE = {}
_RUNTIME_FFMPEG_MEM_CACHE = {}


def _cached_runtime_sha(p, disk_entries, dirty_flag):
    st = p.stat()
    key = str(p)
    sig = (st.st_mtime_ns, st.st_size)
    mem = _RUNTIME_SHA_MEM_CACHE.get(key)
    if mem is not None and mem[0] == sig:
        return mem[1]
    disk = disk_entries.get(key)
    if isinstance(disk, list) and len(disk) == 3 and disk[0] == sig[0] and disk[1] == sig[1] and isinstance(disk[2], str):
        _RUNTIME_SHA_MEM_CACHE[key] = (sig, disk[2])
        return disk[2]
    h = sha(p)
    _RUNTIME_SHA_MEM_CACHE[key] = (sig, h)
    disk_entries[key] = [sig[0], sig[1], h]
    dirty_flag[0] = True
    return h


def _cached_ffmpeg_version(disk_ffmpeg, dirty_flag):
    try:
        from ffmpeg_env import ffmpeg_bin
        ffmpeg_cmd = ffmpeg_bin()
    except ImportError:
        ffmpeg_cmd = os.environ.get('LV_FFMPEG_BIN') or 'ffmpeg'
    resolved = shutil.which(ffmpeg_cmd) or (ffmpeg_cmd if Path(ffmpeg_cmd).is_file() else None)
    if not resolved:
        return None
    try:
        rp = Path(resolved).resolve()
        st = rp.stat()
        key = str(rp)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        key, sig = resolved, None
    if sig is not None:
        mem = _RUNTIME_FFMPEG_MEM_CACHE.get(key)
        if mem is not None and mem[0] == sig:
            return mem[1]
        disk = disk_ffmpeg.get(key)
        if isinstance(disk, list) and len(disk) == 3 and disk[0] == sig[0] and disk[1] == sig[1]:
            _RUNTIME_FFMPEG_MEM_CACHE[key] = (sig, disk[2])
            return disk[2]
    try:
        version_line = subprocess.run([ffmpeg_cmd, '-version'], capture_output=True, text=True, timeout=5, check=True).stdout.splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        version_line = None
    if sig is not None:
        _RUNTIME_FFMPEG_MEM_CACHE[key] = (sig, version_line)
        disk_ffmpeg[key] = [sig[0], sig[1], version_line]
        dirty_flag[0] = True
    return version_line


def runtime_metadata():
    # Hash the code and rule assets actually present at each invocation, not the later capture machine.
    base=Path(__file__).resolve().parent.parent; paths=[base/'SKILL.md',base/'requirements.txt',base/'PACKAGE.json',base/'BASELINE.json']
    for folder in ('scripts','references','assets'):
        folder_path = base / folder
        if folder_path.is_dir():
            paths.extend(p for p in folder_path.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc' and not p.name.startswith('._') and p.name!='.DS_Store')
    package=load(base/'PACKAGE.json',{}) or {}
    cache_path = None
    try:
        cache_path = registry() / 'runtime-metadata-cache.json'
    except Exception:
        cache_path = None
    with _RUNTIME_META_LOCK:
        disk_cache = load(cache_path, {}) if cache_path is not None else {}
        if not isinstance(disk_cache, dict):
            disk_cache = {}
        disk_files = disk_cache.get('files') if isinstance(disk_cache.get('files'), dict) else {}
        disk_ffmpeg = disk_cache.get('ffmpeg') if isinstance(disk_cache.get('ffmpeg'), dict) else {}
        dirty = [False]
        ffmpeg = _cached_ffmpeg_version(disk_ffmpeg, dirty)
        file_hashes = {
            str(p.relative_to(base)): _cached_runtime_sha(p, disk_files, dirty)
            for p in sorted(paths) if p.is_file()
        }
        if dirty[0] and cache_path is not None:
            try:
                if len(disk_files) > 2048:
                    valid_keys = {str(p) for p in paths if p.is_file()}
                    disk_files = {k: v for k, v in disk_files.items() if k in valid_keys}
                atomic(cache_path, {'schema': 1, 'files': disk_files, 'ffmpeg': disk_ffmpeg})
            except OSError:
                pass
    return {'version':package.get('version'),'ffmpeg':ffmpeg,'code_signature':digest(file_hashes),
            'python':platform.python_version(),'platform':platform.platform(),'processor':platform.processor(),'logical_cpu_count':os.cpu_count()}

def invocation_finished(run, state, invocation):
    iid=invocation['trace_id']
    emit(run,'invocation_end',invocation_id=iid,status=invocation['status'],seconds=invocation.get('machine_wall_seconds'))
    for ev in events(run):
        if ev['kind']!='request_resume' or ev.get('invocation_id')!=iid: continue
        stage=state['stages'].get(ev['stage'],{}); attempts=[a for a in stage.get('attempts',[]) if a.get('invocation_id')==iid]
        status=attempts[-1]['status'] if attempts else 'not_executed'
        emit(run,'request_validation',request_id=ev['request_id'],invocation_id=iid,stage=ev['stage'],status=status)
    from performance_report import generate
    generate(run)

def registry(): return Path(os.environ.get('LV_OBSERVABILITY_REGISTRY') or (Path(os.environ.get('CODEX_HOME',Path.home()/'.codex'))/'long-video-headless-observability')).resolve()
def active_path(session): return registry()/'sessions'/f'{digest(session)}.json'
def batch_path(run,batch):
    if not re.fullmatch(r'^[0-9a-f]{32}(?:-r(?:[2-9]|[1-9]\d+))?$',batch): raise ValueError('Invalid batch id')
    return root(run)/'batches'/f'{batch}.json'


SUBSCRIPTION_TO_REQUEST_STAGE = {
    'stage1': 'scenes',
    'stage2': 'decisions',
    'stage2-followups': 'decisions',
    'stage3': 'residual_review',
    'stage3-recut': 'residual_review',
    'stage4': 'anchor_plan',
    'stage6': 'finish_check',
}
_TOKEN_KEYS = (
    'input_tokens', 'cache_read_tokens', 'cache_creation_tokens',
    'output_tokens', 'reasoning_tokens', 'candidate_tokens',
    'thoughts_tokens', 'total_tokens',
)


def normalize_token_usage(raw):
    """Normalize token usage dicts into non-negative integer counts; return None when unobserved."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for k in _TOKEN_KEYS:
        v = raw.get(k)
        if type(v) is int and v >= 0:
            out[k] = v
    if not out:
        return None
    if 'output_tokens' not in out and ('candidate_tokens' in out or 'thoughts_tokens' in out):
        out['output_tokens'] = out.get('candidate_tokens', 0) + out.get('thoughts_tokens', 0)
    if 'total_tokens' not in out:
        core = sum(out.get(k, 0) for k in ('input_tokens', 'cache_read_tokens', 'cache_creation_tokens', 'output_tokens'))
        out['total_tokens'] = core if core or any(k in out for k in ('input_tokens', 'cache_read_tokens', 'cache_creation_tokens', 'output_tokens')) else sum(out.values())
    return out


def find_open_request_id(run, stage):
    """Find the most recent open observability request_id matching a runner or subscription stage."""
    run_p = io_path(run).resolve()
    target_stages = {stage}
    if stage in SUBSCRIPTION_TO_REQUEST_STAGE:
        target_stages.add(SUBSCRIPTION_TO_REQUEST_STAGE[stage])
    evs = events(run_p)
    closed = {e.get('request_id') for e in evs if e.get('kind') == 'request_resume' and e.get('request_id')}
    for ev in reversed(evs):
        if ev.get('kind') == 'request_open' and ev.get('stage') in target_stages:
            rid = ev.get('request_id')
            if rid and rid not in closed and (root(run_p) / 'requests' / f'{rid}.json').is_file():
                return rid
    req_dir = root(run_p) / 'requests'
    if req_dir.is_dir():
        candidates = []
        for p in req_dir.glob('*.json'):
            if p.name.startswith('._'):
                continue
            r = load(p)
            if isinstance(r, dict) and r.get('stage') in target_stages:
                rid = r.get('request_id')
                if rid and rid not in closed:
                    candidates.append((float(r.get('created_epoch') or 0.0), rid))
        if candidates:
            candidates.sort()
            return candidates[-1][1]
    return None


def record_subscription_batch(
    run, *, batch_id=None, request_id=None, stage, task_ids, start_epoch, end_epoch,
    status='submitted', audio_capability='unknown', model=None, token_usage=None,
    token_source=None, attribution_source='plan_to_record', label=None,
    payload_digest=None, timing_key=None, submission_id=None,
):
    """Idempotently record a subscription batch attempt (and rework -rN attempts) without binding session locks."""
    run_p = io_path(run).resolve()
    if audio_capability not in ('native_audio', 'text_only', 'unknown'):
        audio_capability = 'unknown'
    norm_tokens = normalize_token_usage(token_usage)
    tids = sorted(str(t) for t in (task_ids or []))
    if batch_id is not None:
        if not re.fullmatch(r'^[0-9a-f]{32}$', str(batch_id)):
            raise ValueError('Invalid base batch id')
        base_batch_id = str(batch_id)
    else:
        base_batch_id = digest([str(run_p), stage, tids])[:32]

    eff_timing_key = timing_key if isinstance(timing_key, dict) else {'mode': 'implicit'}
    sub_digest = digest({
        'batch_id': base_batch_id,
        'task_ids': tids,
        'payload_digest': payload_digest,
        'timing_key': eff_timing_key,
        'token_usage': norm_tokens,
        'submission_id': submission_id,
    })

    batches_dir = root(run_p) / 'batches'
    attempts_found = {}
    if batches_dir.is_dir():
        pat = re.compile(rf'^{re.escape(base_batch_id)}(?:-r([2-9]|[1-9]\d+))?\.json$')
        for bp in sorted(batches_dir.glob(f'{base_batch_id}*.json')):
            if bp.name.startswith('._'):
                continue
            m = pat.fullmatch(bp.name)
            if not m:
                continue
            rec = load(bp)
            if not isinstance(rec, dict):
                continue
            att_num = int(m.group(1)) if m.group(1) else 1
            attempts_found[att_num] = (bp, rec)
            if rec.get('submission_digest') == sub_digest:
                return {**rec, 'deduplicated': True}

    req_id = request_id or find_open_request_id(run_p, stage)
    eff_start = float(start_epoch)
    eff_end = max(eff_start, float(end_epoch))
    eff_attr = attribution_source

    if not attempts_found:
        attempt = 1
        attempt_id = base_batch_id
        parent_batch_id = None
    elif (
        1 in attempts_found
        and attempts_found[1][1].get('status') == 'running'
        and not attempts_found[1][1].get('submission_digest')
    ):
        attempt = 1
        attempt_id = base_batch_id
        parent_batch_id = attempts_found[1][1].get('parent_batch_id')
        if eff_timing_key.get('mode') == 'implicit' and isinstance(attempts_found[1][1].get('start_epoch'), (int, float)):
            eff_start = float(attempts_found[1][1]['start_epoch'])
            eff_end = max(eff_start, float(end_epoch))
    else:
        max_att = max(attempts_found.keys())
        attempt = max_att + 1
        attempt_id = f'{base_batch_id}-r{attempt}'
        parent_batch_id = base_batch_id
        if eff_timing_key.get('mode') == 'implicit':
            prev_end = attempts_found[max_att][1].get('end_epoch')
            if isinstance(prev_end, (int, float)):
                eff_start = float(prev_end)
                eff_end = max(eff_start, float(end_epoch))
            if eff_attr == 'plan_to_record':
                eff_attr = 'rework_record'

    wall_s = max(0.0, eff_end - eff_start)
    record = {
        'batch_id': attempt_id,
        **({'parent_batch_id': parent_batch_id} if parent_batch_id else {}),
        'attempt': attempt,
        'request_id': req_id,
        'stage': stage,
        **({'label': label} if label else {}),
        'task_ids': tids,
        'item_ids': tids,
        'start_epoch': eff_start,
        'end_epoch': eff_end,
        'wall_seconds': wall_s,
        'status': status,
        'session_id': None,
        'audio_capability': audio_capability,
        'declared_model': model,
        'attribution_source': eff_attr,
        'submission_digest': sub_digest,
        'timing_key': eff_timing_key,
        'reported_token_usage': norm_tokens,
        'reported_token_source': (token_source or 'subscription-reported') if norm_tokens else None,
        'reported_token_observations': 1 if norm_tokens else 0,
        'reported_token_coverage_complete': False,
    }
    atomic(batch_path(run_p, attempt_id), record)
    emit(run_p, 'agent_begin', batch_id=attempt_id, request_id=req_id, stage=stage,
         item_count=len(tids), audio_capability=audio_capability, declared_model=model,
         attribution_source=eff_attr, recorded_epoch=eff_start)
    emit(run_p, 'agent_end', batch_id=attempt_id, request_id=req_id, stage=stage,
         status=status, seconds=wall_s, has_tokens=bool(norm_tokens))
    return record

def bind_session(session, run, batch):
    if not isinstance(session,str) or not session: raise ValueError('Session id required')
    p=active_path(session); old=load(p,{})
    if old and old.get('batch_id')!=batch:
        current=load(batch_path(old['run'],old['batch_id']),{})
        if current.get('status')=='running': raise ValueError('Another batch is active in this session; finish it first')
    atomic(p,{'run':str(Path(run).resolve()),'batch_id':batch,'session_id':session})
    emit(run,'session_bound',batch_id=batch,session_id=session)

def agent_begin(run, request, items=None, session=None, *, audio_capability='unknown', model=None, prompt_version=None, packet=None):
    run=Path(run).resolve()
    if not re.fullmatch(r'[a-f0-9]{32}',request): raise ValueError('Invalid request id')
    if audio_capability not in ('native_audio','text_only','unknown'): raise ValueError('Invalid audio_capability')
    req=load(root(run)/'requests'/f'{request}.json')
    if not req: raise ValueError('Unknown request')
    valid={x['item_id'] for x in req['items']}; selected=sorted(valid if items is None else set(items))
    if not set(selected)<=valid: raise ValueError('Unknown work item')
    packet_meta=None
    if packet:
        pp=Path(packet).resolve()
        if pp.is_file():
            packet_meta={'path':str(pp),'bytes':pp.stat().st_size,'sha256':sha(pp)}
    batch=ident(); start=time.time(); session=session or os.environ.get('CODEX_THREAD_ID') or None
    record={'batch_id':batch,'request_id':request,'stage':req['stage'],'item_ids':selected,'start_epoch':start,'status':'running',
            'session_id':session,'audio_capability':audio_capability,'declared_model':model,'prompt_version':prompt_version,'packet_meta':packet_meta}
    atomic(batch_path(run,batch),record)
    emit(run,'agent_begin',batch_id=batch,request_id=request,stage=req['stage'],item_count=len(selected),
         audio_capability=audio_capability,declared_model=model,prompt_version=prompt_version)
    if session: safe(bind_session,session,run,batch)
    # Hooks may observe the exact nonce in the command result if CODEX_THREAD_ID is unavailable.
    safe(atomic,registry()/'pending'/f'{batch}.json',{'run':str(run),'batch_id':batch,'created_epoch':start})
    return {'batch_id':batch,'request_id':request,'item_count':len(selected),'session_id':session,'audio_capability':audio_capability,'bind_marker':'LV_OBS_BATCH:'+batch}

WHOLE_CLIP_INDEX_KINDS={'same_course_voice_scores','speech_inventory'}
SEGMENT_JUDGMENT_KINDS={'continuous_picture_review','semantic_review','raw_audio_analysis','role_match_review','subtitle_gap_review','machine_audio_review','subtitle_audio_alignment'}

def audit_review_outputs(run, paths):
    """Detect whole-clip generic judgment evidence (e.g. pic-full or uncomputed whole-clip alignment) while allowing genuine whole-clip objective indexes."""
    run=Path(run).resolve(); state=load(run/'state.json',{}) or {}; course=load(state.get('course_path'),{}) if state.get('course_path') else {}
    total_frames=(course or {}).get('source',{}).get('frames')
    warnings=[]
    for raw_path in paths or []:
        p=Path(raw_path)
        if not p.is_file(): continue
        data=load(p,{})
        if not isinstance(data,dict) or not isinstance(data.get('evidence_files'),dict): continue
        for ref,meta in data['evidence_files'].items():
            if not isinstance(meta,dict): continue
            kind=meta.get('kind')
            if kind in WHOLE_CLIP_INDEX_KINDS or kind not in SEGMENT_JUDGMENT_KINDS: continue
            ep=Path(meta.get('path',''))
            ev=load(ep,{}) if ep.is_file() else {}
            # Whole-clip subtitle_audio_alignment is only exempted if objectively computed (non-empty cue_alignments)
            if kind=='subtitle_audio_alignment' and isinstance(ev,dict) and ev.get('alignment_computed') is True and ev.get('cue_alignments'):
                continue
            rng=ev.get('reviewed_range') if isinstance(ev,dict) else None
            if isinstance(rng,list) and len(rng)==2 and all(type(x) is int for x in rng) and rng[1]>rng[0]:
                span=rng[1]-rng[0]
                ratio=(span/total_frames) if isinstance(total_frames,int) and total_frames>0 else None
                if (ratio is not None and ratio>=0.5) or (ratio is None and span>=30000):
                    warnings.append({'file':p.name,'ref':ref,'kind':kind,'span_frames':span,'total_frames':total_frames,
                                     'coverage_ratio':round(ratio,4) if ratio is not None else None,
                                     'reason':'whole_clip_generic_judgment_evidence'})
    return warnings

def agent_end(run,batch,status,*,compact_output=None):
    p=batch_path(run,batch); rec=load(p)
    if not rec: raise ValueError('Unknown batch')
    if rec['status']!='running': return rec
    rec.update(status=status,end_epoch=time.time());rec['wall_seconds']=max(0,rec['end_epoch']-rec['start_epoch'])
    req=load(root(run)/'requests'/f"{rec['request_id']}.json",{})
    out_paths=list(req.get('output_hashes_before',{}).keys())
    rec['review_output_hashes_observed']=safe(existing_hashes,req.get('output_hashes_before',{}))
    if compact_output:
        cp=Path(compact_output).resolve()
        if cp.is_file():
            text=cp.read_text(encoding='utf-8',errors='replace')
            rec['compact_output_meta']={'path':str(cp),'bytes':cp.stat().st_size,'lines':text.count('\n')+1,'sha256':sha(cp)}
    rec['evidence_audit_warnings']=safe(audit_review_outputs,run,out_paths) or []
    atomic(p,rec)
    emit(run,'agent_end',batch_id=batch,request_id=rec['request_id'],stage=rec['stage'],status=status,seconds=rec['wall_seconds'],
         audit_warning_count=len(rec['evidence_audit_warnings']))
    safe((registry()/'pending'/f'{batch}.json').unlink,missing_ok=True)
    return rec

def hook(payload):
    name=payload.get('hook_event_name'); session=payload.get('session_id')
    if not isinstance(session,str) or not session: return
    # Only recognize this skill's own returned random bind marker; never store raw commands/responses.
    if name=='PostToolUse':
        inp=payload.get('tool_input'); cmd=inp.get('command','') if isinstance(inp,dict) else ''
        if isinstance(cmd,str) and 'observability.py' in cmd and 'agent-begin' in cmd:
            matches=set(re.findall(r'LV_OBS_BATCH:([a-f0-9]{32})',json.dumps(payload.get('tool_response'),ensure_ascii=False)))
            if len(matches)==1:
                bid=next(iter(matches)); pending=load(registry()/'pending'/f'{bid}.json',{})
                if pending and time.time()-pending['created_epoch']<600:
                    rec=load(batch_path(pending['run'],bid),{})
                    if rec.get('status')=='running' and rec.get('session_id') in (None,session): bind_session(session,pending['run'],bid)
    binding=load(active_path(session),{})
    if not binding or binding.get('session_id')!=session: return
    run,batch=binding['run'],binding['batch_id']; rec=load(batch_path(run,batch),{})
    if rec.get('status')!='running': return
    if name not in ('PreModelRequest','PostModelRequest','PreToolUse','PostToolUse','Interrupt','Stop','SessionEnd'): return
    row={k:payload[k] for k in ('model','turn_id','agent_id','agent_type','tool_name','tool_use_id','status') if isinstance(payload.get(k),str)}
    usage=payload.get('token_usage');row['token_usage']={k:v for k,v in usage.items() if isinstance(k,str) and 'token' in k and type(v) is int and v>=0} if isinstance(usage,dict) else None
    emit(run,'codex_hook',hook=name,batch_id=batch,request_id=rec['request_id'],stage=rec['stage'],session_id=session,**row)
    # Prevent unrelated subsequent turns from being attributed to an open batch.
    if name in ('Stop','Interrupt','SessionEnd'):
        agent_end(run,batch,'turn_ended_unclosed' if name=='Stop' else 'interrupted')

def task_open(run, stage, label):
    if not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}',stage):raise ValueError('Invalid stage name')
    req=register_request(run,{'stage':stage,'outputs_needed_from_agent':[],'frame_locations':[]},None,'downstream-task')
    rid=req['observability']['request_id'];emit(run,'downstream_task_open',request_id=rid,stage=stage,label=label[:200])
    return req['observability']

def wait_event(run, action, kind=None, wait_id=None):
    if action=='begin':
        wait_id=ident(); row={'wait_id':wait_id,'kind':kind,'start_epoch':time.time(),'status':'waiting'}
        atomic(root(run)/'waits'/f'{wait_id}.json',row);emit(run,'wait_begin',wait_id=wait_id,wait_kind=kind);return row
    if not re.fullmatch(r'[a-f0-9]{32}',wait_id or ''):raise ValueError('Invalid wait ID')
    p=root(run)/'waits'/f'{wait_id}.json';row=load(p)
    if not row:raise ValueError('Unknown wait ID')
    if row['status']=='waiting':
        row.update(status='ended',end_epoch=time.time());row['seconds']=max(0,row['end_epoch']-row['start_epoch']);atomic(p,row)
        emit(run,'wait_end',wait_id=wait_id,wait_kind=row['kind'],seconds=row['seconds'])
    return row

def main():
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='command',required=True)
    for name in ('agent-begin','agent-end','report','status'):
        a=sub.add_parser(name);a.add_argument('--run',type=Path,required=True)
        if name=='agent-begin':
            a.add_argument('--request',required=True);a.add_argument('--item',action='append');a.add_argument('--session-id')
            a.add_argument('--audio-capability',choices=('native_audio','text_only','unknown'),default='unknown')
            a.add_argument('--model');a.add_argument('--prompt-version');a.add_argument('--packet',type=Path)
        if name=='agent-end':
            a.add_argument('--batch',required=True);a.add_argument('--status',choices=('submitted','blocked','abandoned'),required=True)
            a.add_argument('--compact-output',type=Path)
    a=sub.add_parser('task-open');a.add_argument('--run',type=Path,required=True);a.add_argument('--stage',required=True);a.add_argument('--label',default='')
    a=sub.add_parser('wait-begin');a.add_argument('--run',type=Path,required=True);a.add_argument('--kind',choices=('human','platform','external'),required=True)
    a=sub.add_parser('wait-end');a.add_argument('--run',type=Path,required=True);a.add_argument('--wait',required=True)
    a=sub.add_parser('intake');a.add_argument('--run',type=Path,required=True)
    a=sub.add_parser('timed-command');a.add_argument('--run',type=Path,required=True)
    a.add_argument('--kind',required=True,choices=('ctc','asr','retime','scene-scan','evidence','handoff','transition','merge-jobs','shared-padding','export'))
    a.add_argument('--segment',type=int);a.add_argument('--input',action='append',type=Path,default=[]);a.add_argument('argv',nargs=argparse.REMAINDER)
    a=sub.add_parser('hook')
    a=sub.add_parser('install-hooks');a.add_argument('--project',type=Path,required=True)
    a=sub.add_parser('import-codex-jsonl');a.add_argument('--run',type=Path,required=True);a.add_argument('--batch',required=True);a.add_argument('--file',type=Path,required=True)
    a=sub.add_parser('import-antigravity-transcript');a.add_argument('--run',type=Path,required=True);a.add_argument('--batch',required=True);a.add_argument('--file',type=Path,required=True)
    args=p.parse_args()
    if args.command=='hook':
        try: hook(json.load(sys.stdin))
        except Exception: pass
        return
    if args.command=='intake':
        result=receive_task(args.run)
    elif args.command=='timed-command':
        command=args.argv[1:] if args.argv[:1]==['--'] else args.argv
        if not command: p.error('timed-command requires an executable after --')
        from performance_report import generate
        try:
            with external_work(args.run,args.kind,script=Path(command[0]).name,segment=args.segment,input_paths=args.input):
                subprocess.run(command,check=True)
        except subprocess.CalledProcessError as exc:
            raise SystemExit(exc.returncode) from None
        finally:
            safe(generate,args.run)
        return
    elif args.command=='agent-begin':
        result=agent_begin(args.run,args.request,args.item,args.session_id,audio_capability=args.audio_capability,
                           model=args.model,prompt_version=args.prompt_version,packet=args.packet)
    elif args.command=='agent-end':
        result=agent_end(args.run,args.batch,args.status,compact_output=args.compact_output)
    elif args.command=='task-open':result=task_open(args.run,args.stage,args.label)
    elif args.command=='wait-begin':result=wait_event(args.run,'begin',args.kind)
    elif args.command=='wait-end':result=wait_event(args.run,'end',wait_id=args.wait)
    elif args.command=='install-hooks':
        from codex_trace import install_hooks
        result=install_hooks(args.project)
    elif args.command=='import-codex-jsonl':
        from codex_trace import import_jsonl
        result=import_jsonl(args.run,args.batch,args.file)
    elif args.command=='import-antigravity-transcript':
        from codex_trace import import_antigravity_transcript
        result=import_antigravity_transcript(args.run,args.batch,args.file)
    elif args.command=='report':
        from performance_report import generate
        result=generate(args.run)
    else:
        result={'registry':str(registry()),'events':len(events(args.run)),'hooks':dict(Counter(r['hook'] for r in events(args.run) if r['kind']=='codex_hook'))}
    if args.command in ('agent-end','wait-end','import-codex-jsonl','import-antigravity-transcript'):
        from performance_report import generate
        safe(generate,args.run)
    print(json.dumps(result,ensure_ascii=False,indent=2))

def _resolve_run_from_argv(args):
    """Resolve run directory from --run, LV_OBSERVABILITY_RUN, --course, or --plan without failing on missing files."""
    run = None
    plan_arg = None
    course_arg = None
    for i, arg in enumerate(args):
        if arg == '--run' and i + 1 < len(args):
            run = Path(args[i + 1])
            break
        if arg.startswith('--run='):
            run = Path(arg.split('=', 1)[1])
            break
        if arg == '--course' and i + 1 < len(args) and course_arg is None:
            course_arg = args[i + 1]
        elif arg.startswith('--course=') and course_arg is None:
            course_arg = arg.split('=', 1)[1]
        elif arg == '--plan' and i + 1 < len(args) and plan_arg is None:
            plan_arg = args[i + 1]
        elif arg.startswith('--plan=') and plan_arg is None:
            plan_arg = arg.split('=', 1)[1]
    if run is None and os.environ.get('LV_OBSERVABILITY_RUN'):
        run = Path(os.environ['LV_OBSERVABILITY_RUN'])
    if run is None and course_arg:
        try:
            from course_plan import course_run_directory
            run = Path(course_run_directory(load(course_arg)))
        except (ImportError, TypeError, KeyError, ValueError, OSError):
            pass
    if run is None and plan_arg:
        try:
            pp = Path(plan_arg)
            pdoc = load(pp)
            if isinstance(pdoc, dict) and pdoc.get('run'):
                run = Path(pdoc['run'])
            else:
                cand = pp.resolve().parent.parent.parent
                if (io_path(cand) / 'state.json').is_file():
                    run = cand
        except (TypeError, ValueError, OSError):
            pass
    return run


# Called by patched standalone entry points. No new subprocess or requirement for an Agent.
def traced_cli(fn, script, argv=None):
    args=list(sys.argv[1:] if argv is None else argv)
    run = _resolve_run_from_argv(args)
    session=os.environ.get('CODEX_THREAD_ID'); batch=None
    if session:
        binding=load(active_path(session),{})
        if binding:
            active=load(batch_path(binding['run'],binding['batch_id']),{})
            if active.get('status')=='running' and (run is None or run.resolve()==Path(binding['run']).resolve()):
                batch=binding['batch_id'];run=run or Path(binding['run'])
    # A missing --run or active explicit session is not guessed from files or recent sessions.
    if run is None or not (io_path(run)/'state.json').is_file():return fn()
    # No full command lines: may contain credentials or private material.
    op=args[0] if args and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}',args[0]) else None
    try:
        with external_work(run, op, script=script, batch_id=batch):
            return fn()
    finally:
        # Defer full report HTML/JSON regeneration to invocation_finished / report CLI by default
        # so multi-command runs avoid O(E^2) full-event scans on every intermediate subscript exit.
        if os.environ.get('LV_OBSERVABILITY_EAGER_REPORT') == '1':
            from performance_report import generate
            safe(generate, run)

ALLOWED_AUDIO_CAPS = {'native_audio', 'text_only'}


def verify_batch_audio_capability(run, stage, compact):
    """Cross-check declared audio_capability against observability batch record if present."""
    from course_plan import require
    audio_cap = compact.get('audio_capability')
    require(audio_cap in ALLOWED_AUDIO_CAPS,
            f'Compact input must declare audio_capability in {sorted(ALLOWED_AUDIO_CAPS)}, got {audio_cap!r}')
    batches_dir = Path(run) / 'observability' / 'batches'
    bid = compact.get('batch_id')
    if bid:
        bp = batches_dir / f'{bid}.json'
        require(bp.is_file(), f'Declared observability batch_id not found: {bid}')
        rec = load(bp)
        rec_cap = rec.get('audio_capability', 'unknown')
        require(rec_cap == 'unknown' or rec_cap == audio_cap,
                f'audio_capability mismatch: compact declares {audio_cap!r}, observability batch {bid} recorded {rec_cap!r}')
        return audio_cap, bid
    if batches_dir.is_dir():
        running = []
        for bp in sorted(p for p in batches_dir.glob('*.json') if not p.name.startswith('._')):
            rec = load(bp)
            if isinstance(rec, dict) and rec.get('stage') == stage and rec.get('status') == 'running':
                running.append(rec)
        if len(running) == 1:
            rec = running[0]
            rec_cap = rec.get('audio_capability', 'unknown')
            require(rec_cap == 'unknown' or rec_cap == audio_cap,
                    f'audio_capability mismatch with active batch {rec["batch_id"]}: compact={audio_cap!r}, batch={rec_cap!r}')
            return audio_cap, rec['batch_id']
    return audio_cap, None


if __name__=='__main__': main()
