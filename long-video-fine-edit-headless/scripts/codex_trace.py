"""Opt-in project hooks; only metadata, never prompts, commands or tool output."""
import json, os, shlex, subprocess, sys, time
from pathlib import Path
from observability import atomic, load, digest, emit, batch_path, root

HOOKS=('PreModelRequest','PostModelRequest','PreToolUse','PostToolUse','Interrupt','Stop','SessionEnd')

def install_hooks(project):
    project=Path(project).resolve(strict=True)
    if not project.is_dir(): raise ValueError('Project directory required')
    path=project/'.codex'/'hooks.json'
    data=load(path,{})
    if path.exists() and (not isinstance(data,dict) or not data):
        # Do not overwrite malformed or empty config without explicit inspection.
        try: data=json.loads(path.read_text(encoding='utf-8-sig'))
        except Exception: raise ValueError('Existing hooks.json invalid; not modified')
    if not isinstance(data,dict) or not isinstance(data.setdefault('hooks',{}),dict): raise ValueError('Unsupported hooks config')
    script=Path(__file__).with_name('observability.py').resolve()
    argv=[sys.executable,str(script),'hook']
    command=subprocess.list2cmdline(argv) if os.name=='nt' else shlex.join(argv)
    existing=json.dumps(data,ensure_ascii=False,sort_keys=True)
    # Deduplicate our own commands, leave other hooks untouched.
    for name in HOOKS:
        entries=data['hooks'].setdefault(name,[])
        if not isinstance(entries,list): raise ValueError('Unsupported existing hook '+name)
        if any(h.get('command')==command for e in entries if isinstance(e,dict) for h in e.get('hooks',[]) if isinstance(h,dict)): continue
        entries.append({'hooks':[{'type':'command','command':command,'timeout':3 if name in ('SessionEnd','Interrupt') else 10}]})
    if json.dumps(data,ensure_ascii=False,sort_keys=True)!=existing:
        if path.is_file():
            backup=path.with_name('hooks.before-lv-'+str(time.time_ns())+'.json.bak');backup.write_bytes(path.read_bytes())
        atomic(path,data)
    return {'path':str(path),'events':list(HOOKS),'requires_review_and_restart':True,'global_config_changed':False}

def read_turn_usage(data):
    """Extract only usage metadata from the caller-selected Codex JSONL stream."""
    rows=[]; thread=None
    for n,line in enumerate(data.decode('utf-8-sig').splitlines(),1):
        try: event=json.loads(line)
        except ValueError: continue
        if not isinstance(event,dict):continue
        typ=event.get('type')
        if typ=='thread.started': thread=event.get('thread_id')
        if typ in ('turn.completed','turn.failed'):
            usage=event.get('usage')
            fields={k:v for k,v in usage.items() if 'token' in k and type(v) is int and v>=0} if isinstance(usage,dict) else {}
            rows.append({'line':n,'event':typ,'usage':fields,'thread_id':thread})
    return rows


def import_jsonl(run,batch,file):
    """Import a task-only Codex stream for one batch or the entire process."""
    if batch is not None:
        rec=load(batch_path(run,batch))
        if not rec: raise ValueError('Unknown batch')
        if any(r.get('batch_id')==batch and r.get('hook')=='PostModelRequest' for r in __import__('observability').events(run)):
            raise ValueError('Hooks already captured model requests; do not double-count usage')
    from hashlib import sha256
    raw=Path(file).read_bytes()
    key=sha256(raw).hexdigest()
    dest=root(run)/'imports'/(f'{batch}-{key}.json' if batch else 'whole-run-usage.json')
    prior=load(dest)
    if prior and prior['source_sha256']==key:return prior
    rows=read_turn_usage(raw)
    if not rows:
        raise ValueError('No Codex turn usage events found in the selected log')
    result={'batch_id':batch,'source_sha256':key,
            'source':'explicit-single-batch-codex-exec-jsonl' if batch else 'explicit-whole-run-codex-exec-jsonl',
            'turns':rows,'wall_seconds':None}
    atomic(dest,result);return result
