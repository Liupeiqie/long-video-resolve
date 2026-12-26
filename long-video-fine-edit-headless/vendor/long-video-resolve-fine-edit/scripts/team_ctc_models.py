#!/usr/bin/env python3
"""Cache the two pinned team models; never uploads audio or modifies the team source."""
from argparse import ArgumentParser
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import time

MODELS={
 'omni':{'repo':'EmreAkgul/omniASR-CTC-300M-v2-ONNX','revision':'6c1096d65763f1d268a7ed61fe8874596f0a4eb8',
         'files':['model.onnx','tokenizer.model'],
         'hashes':{'model.onnx':'5456d762fdd2f37de86999cddcd6829cee93ef0729f2cb485c5fc7830b0ebeeb',
                   'tokenizer.model':'8aa11a1092142ef472537476ef6e76541123e2f0d789b79f3ebd119008240b1e'}},
 'indonesian':{'repo':'cahya/wav2vec2-large-xlsr-indonesian','revision':'fe66c9f1114e958d0c08de5dcc7e82bb8001d4a1',
         'files':['pytorch_model.bin','config.json','preprocessor_config.json','special_tokens_map.json','tokenizer_config.json','vocab.json'],
         'hashes':{'pytorch_model.bin':'c5040535ffd0d67f26d24fbebbc3b9c887450085e7014c9294e25494d7b3954b'}},
}


def main():
 p=ArgumentParser(description=__doc__);p.add_argument('model',choices=MODELS)
 p.add_argument('--receipt',type=Path,required=True);a=p.parse_args()
 os.environ.setdefault('HF_HUB_DISABLE_XET','1')
 os.environ.setdefault('HF_HUB_ETAG_TIMEOUT','20')
 os.environ.setdefault('HF_HUB_DOWNLOAD_TIMEOUT','30')
 from huggingface_hub import snapshot_download
 from fine_platform import file_lock
 a.receipt.parent.mkdir(parents=True,exist_ok=True)
 with file_lock(a.receipt.with_suffix('.lock'),error_cls=BlockingIOError):
  model=MODELS[a.model];attempts=[]
  try:
   for attempt in range(3):
    try:
     folder=Path(snapshot_download(model['repo'],revision=model['revision'],allow_patterns=model['files'],max_workers=2))
     for name,expected in model['hashes'].items():
      with (folder/name).open('rb') as stream:actual=hashlib.file_digest(stream,'sha256').hexdigest()
      if actual!=expected:raise ValueError(f'Model hash mismatch: {name}')
     for name in model['files']:
      if not (folder/name).is_file():raise FileNotFoundError(name)
     result={'status':'model-cached','model':a.model,'identity':model,'folder':str(folder),
             'files':{name:{'bytes':(folder/name).stat().st_size,'resolved':str((folder/name).resolve())} for name in model['files']},
             'sha256_verified':True,'attempts':attempts}
     break
    except Exception as exc:
     attempts.append({'attempt':attempt+1,'error_type':type(exc).__name__,'error':str(exc)[:1500]})
     if attempt==2:raise
     time.sleep(2**attempt)
  except Exception:
   result={'status':'model-cache-failed','model':a.model,'identity':model,'attempts':attempts}
  result['time']=datetime.now(timezone.utc).isoformat()
  a.receipt.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
  print(json.dumps({'status':result['status'],'receipt':str(a.receipt)},ensure_ascii=False))
  if result['status']!='model-cached':raise SystemExit(1)


if __name__=='__main__':main()
