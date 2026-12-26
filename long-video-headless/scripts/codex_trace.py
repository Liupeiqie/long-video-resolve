"""Opt-in project hooks and offline transcript importers; only metadata, never prompts, commands or tool output."""
from collections import Counter
from datetime import datetime
import json, os, shlex, subprocess, sys, time
from pathlib import Path
from observability import atomic, load, digest, emit, batch_path, root, sha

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

def import_jsonl(run,batch,file):
    """Optional import of an explicitly selected, single-batch `codex exec --json` stream.
    Never reads full chat history, never starts Codex. Turn usage is not model-request usage.
    """
    rec=load(batch_path(run,batch))
    if not rec: raise ValueError('Unknown batch')
    if any(r.get('batch_id')==batch and r.get('hook')=='PostModelRequest' for r in __import__('observability').events(run)):
        raise ValueError('Hooks already captured model requests; do not double-count usage')
    key=sha(file);dest=root(run)/'imports'/f'{batch}-{key}.json'
    prior=load(dest)
    if prior: return prior
    rows=[]; thread=None
    for n,line in enumerate(Path(file).read_text(encoding='utf-8-sig').splitlines(),1):
        try: data=json.loads(line)
        except ValueError: continue
        if not isinstance(data,dict):continue
        typ=data.get('type')
        if typ=='thread.started': thread=data.get('thread_id')
        if typ in ('turn.completed','turn.failed'):
            usage=data.get('usage') or {};usage=usage if isinstance(usage,dict) else {};rows.append({'line':n,'event':typ,'usage':{k:v for k,v in usage.items() if 'token' in k and type(v) is int and v>=0},'thread_id':thread})
    result={'batch_id':batch,'source_sha256':key,'source':'explicit-single-batch-codex-exec-jsonl','turns':rows,'wall_seconds':None}
    atomic(dest,result);return result


def _parse_iso_epoch(raw):
    if not isinstance(raw,str) or not raw: return None
    try: return datetime.fromisoformat(raw.replace('Z','+00:00')).timestamp()
    except ValueError: return None


def import_antigravity_transcript(run,batch,file):
    """Offline zero-blocking import of Antigravity transcript.jsonl metadata for a specific batch window.
    Stores only aggregate counts and turn latency summary — never raw prompts, args or tool outputs.
    """
    rec=load(batch_path(run,batch))
    if not rec: raise ValueError('Unknown batch')
    start=rec.get('start_epoch'); end=rec.get('end_epoch')
    lo=(start-2.0) if isinstance(start,(int,float)) else None
    hi=(end+2.0) if isinstance(end,(int,float)) else None
    key=sha(file); dest=root(run)/'imports'/f'{batch}-ag-{key}.json'
    prior=load(dest)
    if prior: return prior
    rows=[]
    for line in Path(file).read_text(encoding='utf-8-sig',errors='replace').splitlines():
        if not line.strip(): continue
        try: data=json.loads(line)
        except ValueError: continue
        if isinstance(data,dict): rows.append(data)
    turn_dts=[]; reads=Counter(); failed_reads=Counter(); cmds=Counter(); error_steps=0; single_tool_turns=0; multi_tool_turns=0
    planner_responses=0; token_totals=Counter(); token_turns=0; models_seen=Counter(); by_model={}
    for i,d in enumerate(rows):
        ts=_parse_iso_epoch(d.get('created_at'))
        if ts is not None:
            if lo is not None and ts<lo: continue
            if hi is not None and ts>hi: continue
        tcs=d.get('tool_calls') or []
        if d.get('type')=='PLANNER_RESPONSE':
            planner_responses+=1
            mname=d.get('model') if isinstance(d.get('model'),str) and d.get('model').strip() else None
            if mname: models_seen[mname]+=1
            step_tok={}
            for tk in ('input_tokens','cache_read_tokens','cache_creation_tokens','output_tokens','reasoning_tokens','total_tokens'):
                v=d.get(tk)
                if type(v) is int and v>=0:
                    step_tok[tk]=v
            if step_tok:
                if 'total_tokens' not in step_tok:
                    step_tok['total_tokens']=step_tok.get('input_tokens',0)+step_tok.get('output_tokens',0)
                token_totals.update(step_tok); token_turns+=1
                if mname:
                    bucket=by_model.setdefault(mname,Counter())
                    bucket.update(step_tok)
            real=[tc for tc in tcs if tc.get('name') not in ('update_focus','update_steps')]
            if len(real)==1: single_tool_turns+=1
            elif len(real)>1: multi_tool_turns+=1
            nxt=_parse_iso_epoch(rows[i+1].get('created_at')) if i+1<len(rows) else None
            if ts is not None and nxt is not None and 0<=nxt-ts<=600:
                turn_dts.append(nxt-ts)
        # Collect immediate paired GENERIC results following this PLANNER_RESPONSE (in exact call order)
        paired_generics=[]
        if d.get('type')=='PLANNER_RESPONSE' and tcs:
            j=i+1
            while j<len(rows) and rows[j].get('type')=='GENERIC' and len(paired_generics)<len(tcs):
                paired_generics.append(rows[j]); j+=1
        for tc_idx,tc in enumerate(tcs):
            tname=tc.get('name'); args=tc.get('args') if isinstance(tc.get('args'),dict) else {}
            paired=paired_generics[tc_idx] if tc_idx<len(paired_generics) else None
            paired_failed=(paired is not None and paired.get('status')=='ERROR')
            if tname=='read_file':
                fp=str(args.get('Path','')).strip().strip('"')
                ext=Path(fp).suffix.lower()
                bucket_key=('py' if ext=='.py' else 'md' if ext=='.md' else
                            'image' if ext in ('.jpg','.jpeg','.png','.webp') else
                            'audio' if ext in ('.wav','.mp3','.m4a') else
                            'video' if ext in ('.mp4','.mov') else
                            'json' if ext=='.json' else 'other')
                if paired_failed: failed_reads[bucket_key]+=1
                else: reads[bucket_key]+=1
            elif tname=='run_command':
                cmd=str(args.get('CommandLine',''))
                if 'course_runner.py' in cmd: cmds['course_runner']+=1
                elif 'observability.py' in cmd: cmds['observability']+=1
                elif 'media_engine.py' in cmd: cmds['media_engine']+=1
                elif 'asr_evidence.py' in cmd: cmds['asr_evidence']+=1
                elif 'review_compiler.py' in cmd: cmds['review_compiler']+=1
                elif 'review_packager.py' in cmd: cmds['review_packager']+=1
                elif 'speech_evidence.py' in cmd: cmds['speech_evidence']+=1
                else: cmds['ad_hoc_script']+=1
        blob=json.dumps(d,ensure_ascii=False)
        if d.get('status')=='ERROR' or 'Command exited with code 1' in blob or 'ValueError:' in blob:
            error_steps+=1
    latency=None
    if turn_dts:
        k=max(1,len(turn_dts)//3)
        f_avg=sum(turn_dts[:k])/k; l_avg=sum(turn_dts[-k:])/k
        latency={'turns':len(turn_dts),'first_third_avg_s':round(f_avg,2),'last_third_avg_s':round(l_avg,2),
                 'max_s':round(max(turn_dts),2),'inflation_ratio':round(l_avg/f_avg,2) if f_avg>0.01 else None}
    missing_tokens=max(0,planner_responses-token_turns)
    result={'batch_id':batch,'source_sha256':key,'source':'antigravity-transcript-metadata',
            'planner_turns':planner_responses,'timed_turns':len(turn_dts),
            'single_tool_turns':single_tool_turns,'multi_tool_turns':multi_tool_turns,
            'turn_latency':latency,'read_file_counts':dict(reads),'failed_read_file_counts':dict(failed_reads),
            'run_command_counts':dict(cmds),
            'error_steps':error_steps,'models':sorted(models_seen),
            'token_observations':token_turns,'missing_token_responses':missing_tokens,
            'token_coverage_complete':bool(planner_responses>0 and token_turns==planner_responses),
            'token_usage':dict(token_totals) if token_turns else None,
            'token_usage_by_model':{m:dict(c) for m,c in sorted(by_model.items())} if by_model else None}
    atomic(dest,result);return result
