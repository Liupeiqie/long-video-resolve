"""Download/observe an existing HeyGen proofread through an owned ego-browser Page.

Read-only: no save, upload, generation, login or tab creation. The caller selects
the account and claims the existing task space before invoking this script.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def utc_now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def file_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / '.proofread-revision.lock'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        fd = None
        yield
    finally:
        if fd is not None:
            os.close(fd)
        path.unlink()


def publish_json(path, data):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)


def observe(space_id, page_label, expected_url, download_path=None):
    options = {'space': space_id, 'page': page_label, 'url': expected_url,
               'download': str(Path(download_path).resolve()) if download_path else None}
    script = 'const options = ' + json.dumps(options) + ';\n' + r'''
const task = await taskSpace(options.space);
const page = task.page(options.page);
async function meta() {
  const url = new URL(await page.url());
  const expected = new URL(options.url);
  if (url.origin !== expected.origin || url.pathname !== expected.pathname ||
      !url.pathname.startsWith('/video-translation/proofread/'))
    throw new Error('proofread_project_mismatch');
  const data = await page.evaluate(() => {
    const text = document.body.innerText;
    const header = text.slice(0, 800);
    const match = header.match(/(?:版本|version)\s*(\d+)/i);
    return {version: match ? Number(match[1]) : null,
            title: document.querySelector('input[placeholder="未命名"]')?.value || '',
            dirty: /未儲存|未保存|儲存中|保存中|Unsaved|Saving/i.test(header),
            locked: /校對正在編輯中|校对正在编辑中|already being edited/i.test(text)};
  });
  if (data.version === null || data.dirty || data.locked)
    throw new Error('proofread_not_saved_or_locked');
  return {...data, project_url: url.origin + url.pathname,
          observed_at: new Date().toISOString()};
}
const before = await meta();
if (options.download) {
  const menuOpen = await page.evaluate(() => [...document.querySelectorAll('[role="menuitem"]')]
      .some(el => el.textContent.trim() === 'Download'));
  if (!menuOpen) await page.click('loc=css:button[aria-label="打開校對選單"]');
  await page.hover('text="Download"');
  const event = page.waitForEvent('download', {timeout: 30000});
  await page.click('text="Download Excel"');
  const file = await event;
  await file.saveAs(options.download);
}
const after = await meta();
if (before.version !== after.version)
  throw new Error('proofread_changed_during_download');
console.log('PROOFREAD_SNAPSHOT_JSON ' + JSON.stringify({...after,
   space_id: options.space, page_label: options.page,
   before_version: before.version, after_version: after.version}));
'''
    result = subprocess.run(['ego-browser', 'nodejs'], input=script, text=True,
                            capture_output=True, timeout=75)
    # ego-browser routes Node console output to stderr on the current macOS CLI.
    # Accept the unique typed marker from either channel, never arbitrary output.
    stream = result.stdout + '\n' + result.stderr
    lines = [line.split('PROOFREAD_SNAPSHOT_JSON ', 1)[1] for line in stream.splitlines()
             if line.startswith('PROOFREAD_SNAPSHOT_JSON ')]
    if result.returncode or len(lines) != 1:
        raise ValueError('browser_snapshot_failed: ' + (result.stderr or result.stdout)[-1000:])
    meta = json.loads(lines[0])
    meta['provenance'] = 'ego-browser-download' if download_path else 'ego-browser-observation'
    if download_path:
        if not Path(download_path).is_file():
            raise ValueError('browser_did_not_save_download')
        meta['file'] = str(Path(download_path).resolve())
        meta['excel_sha256'] = file_sha(download_path)
        meta['captured_at'] = utc_now()
    return meta


BINDING_FIELDS = ('account','workspace','proofread_project_id','ordinal','language','video_identity')


def validate_binding(actual, expected):
    if not all(str(actual.get(k,''))==str(expected.get(k,'')) and str(expected.get(k,''))
               for k in BINDING_FIELDS):
        raise ValueError('proofread_identity_mismatch')


def page_exchange(profile, *, output=None, upload=None, expected_version=None, expected_settings=None):
    """Official visible UI only. Selectors must be inspected on the owned existing page."""
    if profile.get('route')!='official-proofread-page' or not profile.get('observed_profile_evidence'):
        raise ValueError('missing_observed_browser_profile')
    validate_binding(profile['binding'],profile['binding'])
    from heygen_upload import REQUIRED_HEYGEN_PROOFREAD_SETTINGS, validate_proofread_settings
    options={'profile':profile,'output':str(Path(output).resolve()) if output else None,
             'upload':str(Path(upload).resolve()) if upload else None,'expected_version':expected_version,
             'expected_settings':expected_settings or [],
             'required_proofread_settings':REQUIRED_HEYGEN_PROOFREAD_SETTINGS}
    script='const options = '+json.dumps(options)+';\n'+r"""
const p=options.profile;
const task=await taskSpace(p.space);
const page=task.page(p.page);
async function meta() {
  const url=new URL(await page.url());
  const expected=new URL(p.project_url);
  if(url.origin!=='https://app.heygen.com' || url.origin!==expected.origin ||
     url.pathname!==expected.pathname || !url.pathname.startsWith('/video-translation/proofread/'))
    throw new Error('proofread_project_mismatch');
  return await page.evaluate((p)=>{
    const {required,strict}=p;
    function read(spec,root=document) {
      const found=[...root.querySelectorAll(spec.selector)].filter(e=>e.getClientRects().length);
      if(found.length!==1) throw new Error('visible_selector_not_unique:'+spec.selector);
      let text=spec.attribute ? found[0].getAttribute(spec.attribute) :
                 (found[0].value===undefined ? found[0].textContent : found[0].value);
      text=String(text||'').trim();
      if(spec.regex) {const m=text.match(new RegExp(spec.regex));if(!m)throw new Error('visible_field_unmatched');text=m[1];}
      return text;
    }
    const binding={};for(const [k,spec] of Object.entries(p.identity))binding[k]=read(spec);
    for(const [k,v] of Object.entries(p.binding))
      if(String(binding[k])!==String(v))throw new Error('proofread_identity_mismatch:'+k);
    if(/校對正在編輯中|校对正在编辑中|already being edited/i.test(document.body.innerText))throw new Error('page_edit_locked');
    const version=Number(read(p.version));
    if(!Number.isInteger(version)||version<1)throw new Error('missing_saved_version');
    if(/未儲存|未保存|儲存中|保存中|Unsaved|Saving/i.test(document.body.innerText.slice(0,1200)))
      throw new Error('unsaved_page');
    const settings=[...document.querySelectorAll(p.settings.row)].filter(e=>e.getClientRects().length)
      .map(row=>Object.fromEntries(['speaker','track','voice'].map(k=>[k,read(p.settings[k],row)])));
    if(!settings.length || settings.some(x=>!x.speaker||!x.track||!x.voice))throw new Error('missing_visible_voice_track');
    let keep_background_sound;
    if(p.keep_background_sound) {
      const spec=p.keep_background_sound;
      if(typeof spec.false_value!=='string'||typeof spec.true_value!=='string'||spec.false_value===spec.true_value)
        throw new Error('missing_background_sound_value_mapping');
      const value=read(spec);
      if(value===spec.false_value)keep_background_sound=false;
      else if(value===spec.true_value)keep_background_sound=true;
      else throw new Error('unknown_background_sound_state');
    }
    const proofread_settings={generation_allowed:false}; // This adapter never clicks Generate.
    if(keep_background_sound!==undefined)proofread_settings.keep_background_sound=keep_background_sound;
    for(const [key,spec] of Object.entries(p.proofread_controls||{})) {
      if(!(key in required)||key==='generation_allowed')throw new Error('unsupported_proofread_control:'+key);
      const value=read(spec);
      let actual;
      if(typeof required[key]==='boolean') {
        if(typeof spec.false_value!=='string'||typeof spec.true_value!=='string'||spec.false_value===spec.true_value)
          throw new Error('missing_proofread_value_mapping:'+key);
        if(value===spec.false_value)actual=false;
        else if(value===spec.true_value)actual=true;
      } else if(spec.values && Object.hasOwn(spec.values,value))actual=spec.values[value];
      if(actual===undefined)throw new Error('unknown_proofread_setting:'+key);
      if(key in proofread_settings && proofread_settings[key]!==actual)throw new Error('conflicting_proofread_setting:'+key);
      proofread_settings[key]=actual;
    }
    // Both music fields describe the same witnessed switch, with opposite polarity.
    if('keep_background_sound' in proofread_settings && !('disable_music_track' in proofread_settings))
      proofread_settings.disable_music_track=!proofread_settings.keep_background_sound;
    if('disable_music_track' in proofread_settings && !('keep_background_sound' in proofread_settings))
      proofread_settings.keep_background_sound=!proofread_settings.disable_music_track;
    for(const [key,want] of Object.entries(required)) {
      if(!(key in proofread_settings)) {if(strict)throw new Error('missing_proofread_setting:'+key);}
      else if(proofread_settings[key]!==want)throw new Error('unsafe_proofread_setting:'+key+':required='+want);
    }
    return {binding,version,settings,...proofread_settings,proofread_settings,
            dirty:false,locked:false,observed_at:new Date().toISOString()};
  },{...p, required:options.required_proofread_settings, strict:!!options.upload});
}
async function action(a) {
  // Mutation controls must be witnessed, uniquely selected, and labelled. Never generation.
  const label=await page.evaluate((selector)=>{
    const els=[...document.querySelectorAll(selector)].filter(e=>e.getClientRects().length);
    if(els.length!==1)throw new Error('action_not_unique');
    return (els[0].textContent||els[0].getAttribute('aria-label')||'').trim();
  },a.selector);
  if(!a.text || label!==a.text || /generate|translate|生成|翻译|翻譯/i.test(label))throw new Error('unsafe_or_changed_control');
  if(a.kind==='hover')await page.hover(a.selector);else if(a.kind==='click')await page.click(a.selector);
  else throw new Error('unsupported_action');
}
const before=await meta();
if(options.expected_version!==null && before.version!==options.expected_version)throw new Error('stale_saved_version');
if(options.upload) {
  // Apply only witnessed native Track/Voice selectors. Custom widgets need an inspected adapter.
  const unique=new Map();
  for(const wanted of options.expected_settings) {
    const old=unique.get(wanted.speaker);
    if(old && (old.track!==wanted.track || old.voice!==wanted.voice))throw new Error('ambiguous_speaker_settings');
    unique.set(wanted.speaker,wanted);
  }
  for(const wanted of unique.values()) {
    const current=before.settings.find(x=>x.speaker===wanted.speaker);
    for(const key of ['track','voice']) {
      if(current && current[key]===wanted[key])continue;
      const control=p.settings_controls?.[wanted.speaker]?.[key];
      if(!control)throw new Error('unverified_track_voice_control:'+wanted.speaker+':'+key);
      await meta();
      const valid=await page.evaluate(({selector,value})=>{
        const found=[...document.querySelectorAll(selector)].filter(e=>e.getClientRects().length);
        return found.length===1 && found[0].tagName==='SELECT' && [...found[0].options].some(o=>o.value===value);
      },{selector:control.selector,value:wanted[key]});
      if(!valid)throw new Error('unsupported_voice_control_or_value');
      await page.selectOption(control.selector,wanted[key]);
    }
  }
  for(const a of p.actions.upload_open||[])await action(a);
  await meta();
  const input=await page.evaluate((selector)=>{
    const els=[...document.querySelectorAll(selector)];
    return els.length===1 && els[0].tagName==='INPUT' && els[0].type==='file' &&
           (!els[0].accept || /xlsx|spreadsheet/.test(els[0].accept));
  },p.file_input);
  if(!input)throw new Error('missing_excel_file_input');
  await page.setInputFiles(p.file_input,options.upload);
  for(const a of p.actions.import_confirm||[])await action(a);
  for(const a of p.actions.save||[])await action(a);
  let saved=false;
  for(let i=0;i<80;i++) {
    await new Promise(r=>setTimeout(r,250));
    try {const m=await meta();if(m.version>before.version){saved=true;break;}} catch(e) {
      if(!/unsaved_page/.test(e.message))throw e;
    }
  }
  if(!saved)throw new Error('save_not_confirmed');
}
const saved=await meta();
if(options.output) {
  for(const a of p.actions.download_open||[])await action(a);
  const event=page.waitForEvent('download',{timeout:30000});
  await action(p.actions.download_excel);
  const file=await event;await file.saveAs(options.output);
}
const after=await meta();
if(after.version!==saved.version)throw new Error('proofread_changed_during_download');
console.log('PROOFREAD_EXCHANGE_JSON '+JSON.stringify({...after,before_version:saved.version,
 after_version:after.version,project_url:p.project_url,provenance:options.output?'ego-browser-download':'ego-browser-observation',
 captured_at:new Date().toISOString(),mutation_attempted:!!options.upload}));
"""
    result=subprocess.run(['ego-browser','nodejs'],input=script,text=True,capture_output=True,timeout=75)
    lines=[x.split('PROOFREAD_EXCHANGE_JSON ',1)[1] for x in (result.stdout+'\n'+result.stderr).splitlines()
           if x.startswith('PROOFREAD_EXCHANGE_JSON ')]
    if result.returncode or len(lines)!=1:
        raise ValueError('official_page_exchange_failed:'+ (result.stderr or result.stdout)[-1200:])
    meta=json.loads(lines[0]);validate_binding(meta['binding'],profile['binding'])
    validate_proofread_settings(meta, require_all=bool(upload), context='HeyGen 网页观察')
    if output:
        meta.update(file=str(Path(output).resolve()),excel_sha256=file_sha(output))
    return meta


def read_exchange(profile, *, output=None):
    """Bounded backoff only for reads; never automatically replay an import."""
    import time
    for attempt in range(3):
        try:return page_exchange(profile,output=output)
        except Exception as error:
            print(json.dumps({'stage':'heygen-read','attempt':attempt+1,'status':'failed','error':str(error)},ensure_ascii=False),file=__import__('sys').stderr)
            if attempt==2:raise
            if output and Path(output).exists():Path(output).unlink()
            time.sleep(2**attempt)


def capture_raw(course, profile):
    from heygen_xlsx import course_workbooks
    paths=course_workbooks(course,profile['binding']['language'],int(profile['binding']['ordinal']))
    with file_lock(paths['raw'].parent):
        receipt=paths['raw'].with_suffix('.json')
        if paths['raw'].exists() or receipt.exists():raise ValueError('raw_export_exists_keep_history')
        meta=read_exchange(profile,output=paths['raw'])
        meta.update(roles_reviewed=False,reference_allowed=False)
        publish_json(receipt,meta)
        return meta


def capture_reference(course, profile, *, reviewed, evidence):
    from heygen_xlsx import course_workbooks
    from course_plan import load
    from delivery_plan import record
    validate_binding(profile['binding'],profile['binding'])
    paths=course_workbooks(course,profile['binding']['language'],int(profile['binding']['ordinal']))
    folder=paths['reference'].parent
    if not reviewed or not evidence:raise ValueError('roles_must_be_reviewed_and_saved')
    with file_lock(folder):
        current=read_exchange(profile)
        receipt_path=folder/'已校对.json'
        if receipt_path.exists():
            old=load(receipt_path)
            if old.get('binding')==current['binding'] and old.get('version')==current['version']:
                if old.get('settings')!=current['settings'] or old.get('excel_sha256')!=file_sha(paths['reference']):
                    raise ValueError('reference_settings_or_file_changed_without_saved_version')
                return {**old,'cache_hit':True}
            # Version change: keep previous immutable reference before replacing the canonical file.
            history=folder/'历史'/('v'+str(old['version']))
            history.mkdir(parents=True,exist_ok=True)
            import shutil
            for f in [paths['reference'],receipt_path]:
                dest=history/f.name
                if dest.exists():raise ValueError('reference_history_conflict')
                shutil.copy2(f,dest)
        temp=folder/'reference-download.tmp.xlsx'
        meta=read_exchange(profile,output=temp)
        if meta['binding']!=current['binding'] or meta['version']!=current['version']:raise ValueError('reference_changed_during_capture')
        meta.update(roles_reviewed=True,evidence=evidence,cache_hit=False)
        os.replace(temp,paths['reference'])
        meta['file']=str(paths['reference'])
        # Atomic receipt replacement keeps subsequent reuse tied to the canonical download.
        temp_json=folder/'reference-receipt.tmp.json';temp_json.write_text(json.dumps(meta,ensure_ascii=False,indent=2)+'\n')
        os.replace(temp_json,receipt_path)
        return meta


def inspect_profile_candidates(space_id, page_label, expected_url=None):
    """Read-only DOM inspection of an already-open HeyGen proofread page to aid verified profile creation.

    Performs zero clicks, uploads, or mutations. Returns visible selector candidates observed on the live page.
    """
    options = {'space': space_id, 'page': page_label, 'expected_url': expected_url}
    script = 'const options = ' + json.dumps(options) + ';\n' + r'''
const task = await taskSpace(options.space);
const page = task.page(options.page);
const url = new URL(await page.url());
if (url.origin !== 'https://app.heygen.com' || !url.pathname.startsWith('/video-translation/proofread/'))
  throw new Error('not_on_official_heygen_proofread_page:' + url.href);
if (options.expected_url) {
  const exp = new URL(options.expected_url);
  if (url.origin !== exp.origin || url.pathname !== exp.pathname)
    throw new Error('proofread_project_mismatch');
}
const inspected = await page.evaluate(() => {
  const vis = (el) => el && el.getClientRects && el.getClientRects().length > 0;
  const desc = (el) => ({
    tag: el.tagName.toLowerCase(),
    id: el.id || null,
    role: el.getAttribute('role') || null,
    ariaLabel: el.getAttribute('aria-label') || null,
    dataTestId: el.getAttribute('data-testid') || null,
    type: el.getAttribute('type') || null,
    accept: el.getAttribute('accept') || null,
    text: (el.innerText || el.textContent || '').trim().slice(0, 120),
  });
  const headerText = (document.body.innerText || '').slice(0, 1000);
  const verMatch = headerText.match(/(?:版本|version)\s*(\d+)/i);
  const buttons = [...document.querySelectorAll('button,[role="button"],[role="menuitem"]')]
    .filter(vis)
    .map(desc)
    .filter(x => x.ariaLabel || x.dataTestId || /download|upload|import|export|save|excel|下載|下载|上傳|上传|匯入|导入|儲存|保存|背景|background|sound|music|選單|菜单/i.test(x.text + ' ' + (x.ariaLabel || '')));
  const toggles = [...document.querySelectorAll('input[type="checkbox"],[role="switch"]')]
    .filter(vis)
    .map(el => ({
      ...desc(el),
      checked: el.checked ?? (el.getAttribute('aria-checked') === 'true'),
      parentText: (el.closest('label,div,section')?.innerText || '').trim().slice(0, 160),
    }));
  const fileInputs = [...document.querySelectorAll('input[type="file"]')].map(desc);
  const selects = [...document.querySelectorAll('select,[role="combobox"]')].filter(vis).map(desc).slice(0, 20);
  return {
    observed_version: verMatch ? Number(verMatch[1]) : null,
    header_excerpt: headerText.slice(0, 400),
    candidate_buttons: buttons.slice(0, 40),
    candidate_toggles: toggles.slice(0, 15),
    file_inputs: fileInputs.slice(0, 10),
    selects,
  };
});
console.log('PROOFREAD_INSPECT_JSON ' + JSON.stringify({
  space: options.space,
  page: options.page,
  project_url: url.origin + url.pathname,
  proofread_project_id: url.pathname.split('/').filter(Boolean).pop(),
  observed_at: new Date().toISOString(),
  ...inspected,
}));
'''
    result = subprocess.run(['ego-browser', 'nodejs'], input=script, text=True, capture_output=True, timeout=75)
    stream = result.stdout + '\n' + result.stderr
    lines = [ln.split('PROOFREAD_INSPECT_JSON ', 1)[1] for ln in stream.splitlines()
             if ln.startswith('PROOFREAD_INSPECT_JSON ')]
    if result.returncode or len(lines) != 1:
        raise ValueError('browser_inspect_failed: ' + (result.stderr or result.stdout)[-1000:])
    return json.loads(lines[0])


def main():
    import sys
    if len(sys.argv)>1 and sys.argv[1] == 'inspect-profile':
        p = argparse.ArgumentParser(description='Read-only DOM selector inspection on an open HeyGen proofread page')
        p.add_argument('command')
        p.add_argument('--space', type=int, required=True)
        p.add_argument('--page', required=True)
        p.add_argument('--project-url', default=None)
        p.add_argument('--out', type=Path, default=None)
        a = p.parse_args()
        res = inspect_profile_candidates(a.space, a.page, a.project_url)
        if a.out:
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_text(json.dumps(res, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if len(sys.argv)>1 and sys.argv[1] in ('reference','raw'):
        p=argparse.ArgumentParser();p.add_argument('command');p.add_argument('--course',required=True);p.add_argument('--profile',required=True)
        p.add_argument('--roles-reviewed',action='store_true');p.add_argument('--evidence',required=True)
        a=p.parse_args();course=json.loads(Path(a.course).read_text());profile=json.loads(Path(a.profile).read_text())
        result=(capture_raw(course,profile) if a.command=='raw' else capture_reference(course,profile,reviewed=a.roles_reviewed,evidence=a.evidence))
        print(json.dumps(result,ensure_ascii=False));return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['capture', 'observe'])
    parser.add_argument('--space', type=int, required=True)
    parser.add_argument('--page', required=True)
    parser.add_argument('--project-url', required=True)
    parser.add_argument('--receipt', required=True)
    parser.add_argument('--output', help='New XLSX path, required for capture')
    args = parser.parse_args()
    receipt = Path(args.receipt).resolve()
    output = Path(args.output).resolve() if args.output else None
    if args.command == 'capture' and output is None:
        parser.error('capture requires --output')
    if args.command == 'observe' and output is not None:
        parser.error('observe does not download a workbook')
    if receipt.exists() or (output is not None and output.exists()):
        raise ValueError('refusing_to_overwrite_snapshot')
    with file_lock(receipt.parent):
        if output:
            output.parent.mkdir(parents=True, exist_ok=True)
        meta = observe(args.space, args.page, args.project_url, output)
        publish_json(receipt, meta)
    print(json.dumps({'status': 'pass', 'receipt': str(receipt), 'version': meta['version']}))


# LV_OBSERVABILITY_V1
if __name__ == '__main__':
    try:
        from observability import traced_cli
        traced_cli(main, 'proofread_snapshot.py')
    except Exception as error:
        print(json.dumps({'status': 'fail', 'stage': 'proofread_snapshot',
                          'error': str(error)}, ensure_ascii=False))
        raise SystemExit(1)
