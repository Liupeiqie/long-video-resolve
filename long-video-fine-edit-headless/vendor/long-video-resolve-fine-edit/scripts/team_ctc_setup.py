#!/usr/bin/env python3
"""Bind an already installed, unchanged team ZIP to per-language pending adapters."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import os
import zipfile

from fine_platform import file_lock

ORDER=('my','tr','ta','he','uk','it','id','mg','mn','de','fr')

def sha(path):
 with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()

def save(path,value):
 path.parent.mkdir(parents=True,exist_ok=True)
 with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as stream:
  stream.write((json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode('utf-8'));temp=Path(stream.name)
 os.replace(temp,path)

def main():
 p=ArgumentParser(description=__doc__);p.add_argument('--registry',type=Path,default=Path.home()/'.config/resolve-fine/alignment-adapters.json')
 p.add_argument('--root',type=Path);a=p.parse_args()
 registry=json.loads(a.registry.read_text(encoding='utf-8'));source=registry['sources']['team-ctc']
 baseline=json.loads(json.dumps(registry))
 if sha(source['path'])!=source['sha256']:raise ValueError('Registered ZIP checksum mismatch')
 root=a.root or Path.home()/'.local/share/resolve-fine/team-ctc'/source['sha256'][:16]
 root.mkdir(parents=True,exist_ok=True)
 with file_lock(root/'.setup.lock',error_cls=BlockingIOError):
  origin=root/'source/mfa_srt_alignment-main'
  with zipfile.ZipFile(source['path']) as z:
   source_files={}
   for entry in z.infolist():
    if entry.is_dir():continue
    relative=Path(entry.filename)
    if relative.is_absolute() or '..' in relative.parts:raise ValueError('Unsafe ZIP member')
    path=root/'source'/relative;data=z.read(entry)
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists() and path.read_bytes()!=data:raise ValueError('Existing team source changed: '+str(path))
    if not path.exists():path.write_bytes(data)
    source_files[str(relative.relative_to('mfa_srt_alignment-main'))]=hashlib.sha256(data).hexdigest()
  ffmpeg=shutil.which('ffmpeg');ffprobe=shutil.which('ffprobe')
  if not ffmpeg or not ffprobe:raise RuntimeError('FFmpeg/ffprobe missing')
  save(root/'source-integrity.json',{'source':source,'files':source_files})
  if not (root/'registry-before.json').exists():save(root/'registry-before.json',registry)
  results={}
  for code in ORDER:
   entry=registry['languages'][code];group='indonesian' if code=='id' else 'omni'
   if entry.get('status')=='verified-local':
    results[code]=entry.get('installation',{'preserved_verified_registration':True})
    print(json.dumps({'language':code,'status':'preserved-verified-local'}),flush=True)
    continue
   python=root/f'envs/{group}-py311/bin/python'
   try:model_receipt=json.loads((root/f'models-{group}.json').read_text(encoding='utf-8'))
   except (OSError,ValueError) as exc:
    result={'dependencies_installed':python.is_file(),'model_cached':False,'unified_entry_test_passed':False,
            'accuracy_verified':False,'missing':['model cache receipt missing or invalid'],'error':str(exc)}
    results[code]=result;entry.update(status='pending',installation=result)
    print(json.dumps({'language':code,'status':'pending-model-cache','error':str(exc)}),flush=True)
    continue
   relevant={name:value for name,value in source_files.items() if name.startswith(entry['directory']+'/')}
   runtime={'schema':1,'language_code':code,'directory':entry['directory'],'model_group':group,
    'source_root':str(origin),'source_files':relevant,'source_zip_sha256':source['sha256'],
    'model':model_receipt['identity'],'model_folder':model_receipt.get('folder'),
    'ffmpeg':ffmpeg,'ffprobe':ffprobe,'inference_lock':str(root/'.inference.lock'),'timeout':14400}
   runtime_path=root/'configs'/f'{code}-runtime.json';save(runtime_path,runtime)
   config={'language_code':code,'method':'acoustic','version':'team-ctc-raw-v1-'+source['sha256'][:12],
    'output_timing':'raw-acoustic','display_policy_applied':False,'timeout':14500,
    'argv':[str(python),str(Path(__file__).with_name('team_ctc_adapter.py').resolve()),'--runtime',str(runtime_path),
            '--language-code',code,'--audio','{audio}','--target','{target}','--aligned','{aligned}','--report','{report}']}
   config_path=root/'configs'/f'{code}.json';save(config_path,config)
   # CLI startup is recorded separately and never promotes verification status.
   cli=origin/entry['directory']/'script/align_srt.py';log=root/'logs'/f'{code}-cli-help.log'
   try:
    with log.open('wb') as stream:
     subprocess.run([str(python),str(cli),'--help'],stdout=stream,stderr=subprocess.STDOUT,check=True,timeout=60,
                    env={**__import__('os').environ,'PYTHONDONTWRITEBYTECODE':'1','PYTHONUTF8':'1','HF_HUB_OFFLINE':'1'})
    cli_ok=True;error=None
   except (OSError,subprocess.SubprocessError) as exc:cli_ok=False;error=str(exc)
   result={'dependencies_installed':cli_ok,'model_cached':model_receipt['status']=='model-cached',
    'cli_startup_passed':cli_ok,'unified_entry_test_passed':False,'accuracy_verified':False,
    'missing':['same-language short sample with version-matched text and independently checked raw acoustic boundaries'],
    'cli_log':str(log),'error':error}
   results[code]=result
   entry.update(status='pending',config={'path':str(config_path),'sha256':sha(config_path)},
                runtime={'path':str(runtime_path),'sha256':sha(runtime_path)},installation=result)
   print(json.dumps({'language':code,'dependencies':cli_ok,'model':result['model_cached'],'status':'pending'},ensure_ascii=False),flush=True)
  save(root/'installation.json',{'schema':1,'time':datetime.now(timezone.utc).isoformat(),'priority':ORDER,
        'source':source,'python_version':'3.11.15','ffmpeg':ffmpeg,'ffprobe':ffprobe,'languages':results})
  # Re-read just before write so a concurrent registry edit is not lost.
  if json.loads(a.registry.read_text(encoding='utf-8'))!=baseline:
   raise RuntimeError('Registry changed during setup; per-language configs saved, registry not overwritten')
  save(a.registry,registry)

if __name__=='__main__':main()
