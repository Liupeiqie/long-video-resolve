"""Local-only, fail-open timing and request ledger for the headless skill (stdlib)."""
from __future__ import annotations
import argparse, hashlib, json, os, platform, re, subprocess, sys, tempfile, time, uuid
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
    try: return json.loads(Path(p).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError): return default

def sha(p):
    h = hashlib.sha256()
    with Path(p).open('rb') as f:
        for b in iter(lambda: f.read(1024*1024), b''): h.update(b)
    return h.hexdigest()

def digest(x):
    return hashlib.sha256(json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()

def atomic(p, value, *, exclusive=False):
    p=Path(p); p.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=p.parent,prefix='.tmp-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='\n') as f: json.dump(value,f,ensure_ascii=False,indent=2); f.write('\n')
        if not exclusive:
            os.replace(tmp, p)
        elif os.name == 'nt':
            os.rename(tmp, p)
        else:
            os.link(tmp, p)
    finally:
        Path(tmp).unlink(missing_ok=True)

def root(run): return io_path(run).resolve()/'observability'
def ident(): return uuid.uuid4().hex

def task_id(run):
    return digest(os.path.normcase(str(io_path(run))))[:24]


def receive_task(run):
    return emit(run, 'materials_received', task_id=task_id(run))


@contextmanager
def external_work(run, operation, *, script=None, segment=None, batch_id=None, input_paths=()):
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
    record={'schema':SCHEMA,'event_id':ident(),'epoch':time.time(),'monotonic_ns':time.perf_counter_ns(),'kind':kind,**fields}
    atomic(root(run)/'events'/f"{record['event_id']}.json",record)
    return record

def events(run):
    rows=[load(p) for p in (root(run)/'events').glob('*.json')]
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

def observe_resume(run, previous, invocation_id, *, started_epoch=None):
    for req in previous:
        rid=req.get('observability',{}).get('request_id')
        if not rid: continue
        record=load(root(run)/'requests'/f'{rid}.json',{})
        if not record: continue
        before=record['output_hashes_before']; after=existing_hashes(before)
        emit(run,'request_resume',request_id=rid,invocation_id=invocation_id,stage=req['stage'],
             runner_active_start_epoch=started_epoch,
             request_wall_seconds=max(0,time.time()-record['created_epoch']),changed_outputs=sum(before[p]!=after[p] for p in before),
             missing_outputs=sum(v is None for v in after.values()))

def stage_cache_signatures(file_hashes):
    """Keep unclassified files in every stage's input signature."""
    installer_files = {'scripts/install.py', 'scripts/build_packages.py'}
    overlay_assets = 'assets/static-titles/'
    core = {}
    overlay = {}
    for raw, checksum in file_hashes.items():
        name = Path(raw).as_posix()
        if name in installer_files or name in {'PACKAGE.json', 'references/observability.md'}:
            continue
        if name == 'assets/rc19-subtitle-styles.json' or (
                name.startswith(overlay_assets) and name.endswith('.png')):
            overlay[name] = checksum
        else:
            core[name] = checksum
    core_signature = digest(core)
    return {'core': core_signature, 'overlay': digest([core_signature, overlay])}


_CODE_SIG_MEM_CACHE = {}


def _code_sig_cache_path(base):
    return Path(tempfile.gettempdir()) / f'lv-headless-code-sig-{digest(str(base.resolve()))[:16]}.json'


def runtime_metadata():
    # Hash the code and rule assets actually present at each invocation, not the later capture machine.
    # Reuse cached SHA-256 by (size, mtime_ns) so 500+ unchanged package files are not re-hashed.
    base=Path(__file__).resolve().parent.parent; paths=[base/'SKILL.md',base/'requirements.txt',base/'PACKAGE.json']
    for folder in ('scripts','references','assets','vendor'):
        paths.extend(p for p in (base/folder).rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc')
    package=load(base/'PACKAGE.json',{}) or {}
    ffmpeg = None
    try:
        from fine_runtime import resolve_media_binary
        _bin, ver_out = resolve_media_binary('ffmpeg', with_version=True)
        ffmpeg = ver_out.splitlines()[0] if ver_out else None
    except Exception:
        try:
            ffmpeg=subprocess.run(['ffmpeg','-version'],capture_output=True,text=True,timeout=5,check=True).stdout.splitlines()[0]
        except (OSError,subprocess.SubprocessError,IndexError):
            ffmpeg=None
    base_key = str(base.resolve())
    cache_file = _code_sig_cache_path(base)
    cached_entries = _CODE_SIG_MEM_CACHE.get(base_key)
    if cached_entries is None:
        disk = load(cache_file, {})
        cached_entries = disk.get('files', {}) if isinstance(disk, dict) and isinstance(disk.get('files'), dict) else {}
        _CODE_SIG_MEM_CACHE[base_key] = cached_entries
    fingerprints = {}
    dirty = False
    for p in sorted(paths):
        try:
            st = p.stat()
        except OSError:
            continue
        rel = str(p.relative_to(base))
        entry = cached_entries.get(rel)
        if (isinstance(entry, list) and len(entry) == 3
                and entry[0] == st.st_size and entry[1] == st.st_mtime_ns and isinstance(entry[2], str)):
            fingerprints[rel] = entry[2]
        else:
            h = sha(p)
            fingerprints[rel] = h
            cached_entries[rel] = [st.st_size, st.st_mtime_ns, h]
            dirty = True
    if dirty:
        try:
            atomic(cache_file, {'base': base_key, 'files': cached_entries})
        except OSError:
            pass
    return {'version':package.get('version'),'ffmpeg':ffmpeg,'code_signature':digest(fingerprints),
            'stage_cache_signatures':stage_cache_signatures(fingerprints),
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
    if not re.fullmatch(r'[a-f0-9]{32}',batch): raise ValueError('Invalid batch id')
    return root(run)/'batches'/f'{batch}.json'

def bind_session(session, run, batch):
    if not isinstance(session,str) or not session: raise ValueError('Session id required')
    p=active_path(session); old=load(p,{})
    if old and old.get('batch_id')!=batch:
        current=load(batch_path(old['run'],old['batch_id']),{})
        if current.get('status')=='running': raise ValueError('Another batch is active in this session; finish it first')
    atomic(p,{'run':str(Path(run).resolve()),'batch_id':batch,'session_id':session})
    emit(run,'session_bound',batch_id=batch,session_id=session)

def agent_begin(run, request, items=None, session=None):
    run=Path(run).resolve()
    if not re.fullmatch(r'[a-f0-9]{32}',request): raise ValueError('Invalid request id')
    req=load(root(run)/'requests'/f'{request}.json')
    if not req: raise ValueError('Unknown request')
    valid={x['item_id'] for x in req['items']}; selected=sorted(valid if items is None else set(items))
    if not set(selected)<=valid: raise ValueError('Unknown work item')
    batch=ident(); start=time.time(); session=session or os.environ.get('CODEX_THREAD_ID') or None
    record={'batch_id':batch,'request_id':request,'stage':req['stage'],'item_ids':selected,'start_epoch':start,'status':'running','session_id':session}
    atomic(batch_path(run,batch),record)
    emit(run,'agent_begin',batch_id=batch,request_id=request,stage=req['stage'],item_count=len(selected))
    if session: safe(bind_session,session,run,batch)
    # Hooks may observe the exact nonce in the command result if CODEX_THREAD_ID is unavailable.
    safe(atomic,registry()/'pending'/f'{batch}.json',{'run':str(run),'batch_id':batch,'created_epoch':start})
    return {'batch_id':batch,'request_id':request,'item_count':len(selected),'session_id':session,'bind_marker':'LV_OBS_BATCH:'+batch}

def agent_end(run,batch,status,*,token_usage=None,token_source=None):
    p=batch_path(run,batch); rec=load(p)
    if not rec: raise ValueError('Unknown batch')
    if rec['status']!='running': return rec
    rec.update(status=status,end_epoch=time.time());rec['wall_seconds']=max(0,rec['end_epoch']-rec['start_epoch'])
    if isinstance(token_usage,dict):
        cleaned={k:v for k,v in token_usage.items() if isinstance(k,str) and 'token' in k and type(v) is int and v>=0}
        if cleaned:
            rec['reported_token_usage']=cleaned
            rec['reported_token_source']=token_source or 'explicit-agent-end'
    req=load(root(run)/'requests'/f"{rec['request_id']}.json",{})
    rec['review_output_hashes_observed']=safe(existing_hashes,req.get('output_hashes_before',{}))
    atomic(p,rec)
    emit(run,'agent_end',batch_id=batch,request_id=rec['request_id'],stage=rec['stage'],status=status,seconds=rec['wall_seconds'])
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
        if name=='agent-begin':a.add_argument('--request',required=True);a.add_argument('--item',action='append');a.add_argument('--session-id')
        if name=='agent-end':
            a.add_argument('--batch',required=True);a.add_argument('--status',choices=('submitted','blocked','abandoned'),required=True)
            a.add_argument('--input-tokens',type=int);a.add_argument('--output-tokens',type=int)
            a.add_argument('--total-tokens',type=int);a.add_argument('--token-source')
    a=sub.add_parser('task-open');a.add_argument('--run',type=Path,required=True);a.add_argument('--stage',required=True);a.add_argument('--label',default='')
    a=sub.add_parser('wait-begin');a.add_argument('--run',type=Path,required=True);a.add_argument('--kind',choices=('human','platform','external'),required=True)
    a=sub.add_parser('wait-end');a.add_argument('--run',type=Path,required=True);a.add_argument('--wait',required=True)
    a=sub.add_parser('intake')
    a.add_argument('--run',type=Path,required=True)
    a=sub.add_parser('timed-command')
    a.add_argument('--run',type=Path,required=True)
    a.add_argument('--kind',required=True,choices=('ctc','asr','retime','scene-scan','evidence','handoff','transition'))
    a.add_argument('--segment',type=int)
    a.add_argument('--input',action='append',type=Path,default=[])
    a.add_argument('argv',nargs=argparse.REMAINDER)
    a=sub.add_parser('hook')
    a=sub.add_parser('install-hooks');a.add_argument('--project',type=Path,required=True)
    a=sub.add_parser('import-codex-jsonl')
    a.add_argument('--run',type=Path,required=True)
    scope=a.add_mutually_exclusive_group(required=True)
    scope.add_argument('--batch')
    scope.add_argument('--whole-run',action='store_true',help='The selected log is dedicated to this run')
    a.add_argument('--file',type=Path,required=True)
    args=p.parse_args()
    if args.command=='hook':
        try: hook(json.load(sys.stdin))
        except Exception: pass
        return
    if args.command=='intake':
        result = receive_task(args.run)
    elif args.command=='timed-command':
        command = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
        if not command:
            p.error('timed-command requires an executable after --')
        from performance_report import generate
        try:
            with external_work(args.run, args.kind, script=Path(command[0]).name,
                               segment=args.segment, input_paths=args.input):
                subprocess.run(command, check=True)
        except subprocess.CalledProcessError as exc:
            raise SystemExit(exc.returncode) from None
        finally:
            safe(generate, args.run)
        return
    elif args.command=='agent-begin': result=agent_begin(args.run,args.request,args.item,args.session_id)
    elif args.command=='agent-end':
        usage={}
        if args.input_tokens is not None: usage['input_tokens']=args.input_tokens
        if args.output_tokens is not None: usage['output_tokens']=args.output_tokens
        if args.total_tokens is not None: usage['total_tokens']=args.total_tokens
        result=agent_end(args.run,args.batch,args.status,token_usage=usage or None,token_source=args.token_source)
    elif args.command=='task-open':result=task_open(args.run,args.stage,args.label)
    elif args.command=='wait-begin':result=wait_event(args.run,'begin',args.kind)
    elif args.command=='wait-end':result=wait_event(args.run,'end',wait_id=args.wait)
    elif args.command=='install-hooks':
        from codex_trace import install_hooks
        result=install_hooks(args.project)
    elif args.command=='import-codex-jsonl':
        from codex_trace import import_jsonl
        result=import_jsonl(args.run,args.batch,args.file)
    elif args.command=='report':
        from performance_report import generate
        result=generate(args.run)
    else:
        result={'registry':str(registry()),'events':len(events(args.run)),'hooks':dict(Counter(r['hook'] for r in events(args.run) if r['kind']=='codex_hook'))}
    if args.command in ('agent-end','wait-end','import-codex-jsonl'):
        from performance_report import generate
        safe(generate,args.run)
    print(json.dumps(result,ensure_ascii=False,indent=2))

# Called by patched standalone entry points. No new subprocess or requirement for an Agent.
def traced_cli(fn, script, argv=None):
    args=list(sys.argv[1:] if argv is None else argv); run=None
    for i,arg in enumerate(args):
        if arg=='--run' and i+1<len(args):run=Path(args[i+1]);break
        if arg.startswith('--run='):run=Path(arg.split('=',1)[1]);break
    run=run or (Path(os.environ['LV_OBSERVABILITY_RUN']) if os.environ.get('LV_OBSERVABILITY_RUN') else None)
    if run is None and '--course' in args:
        try:
            from course_plan import course_run_directory
            run=Path(course_run_directory(load(args[args.index('--course')+1])))
        except (ImportError,TypeError,KeyError,ValueError,OSError,IndexError):pass
    session=os.environ.get('CODEX_THREAD_ID'); batch=None
    if session:
        binding=load(active_path(session),{})
        if binding:
            active=load(batch_path(binding['run'],binding['batch_id']),{})
            if active.get('status')=='running' and (run is None or run.resolve()==Path(binding['run']).resolve()):
                batch=binding['batch_id'];run=run or Path(binding['run'])
    # A missing --run or active explicit session is not guessed from files or recent sessions.
    if run is None:
        return fn()
    # No full command lines: they may contain credentials or private material.
    op=args[0] if args and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}',args[0]) else None
    from performance_report import generate
    try:
        with external_work(run, op, script=script, batch_id=batch):
            return fn()
    finally:
        safe(generate, run)

if __name__=='__main__': main()
