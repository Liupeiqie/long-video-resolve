"""Deterministic companion XLSX; blank roles are drafts, never upload authorization."""
import io
import zipfile
from xml.sax.saxutils import escape
from subtitles import parse, partition

HEADERS = ['Speaker','Track','Voice','Start','End','Original','Translated','Notes']

def _adjustment_note(adj):
    if not adj:
        return ''
    if adj.get('dubbing_rate_exempt'):
        return '【原声画替换·保留字幕｜不计配音提速】'
    tier = adj.get('tier')
    ratio = adj.get('speedup_ratio', 1.0)
    base_r = adj.get('base_rate')
    app_r = adj.get('applied_rate')
    prefix='【含原声替换区·配音部分仍须复核】' if adj.get('audio_handling')=='mixed_original_and_dub' else ''
    if tier == 'forced_fit_for_fine_edit':
        return prefix+f'【强行塞回·精剪必查 {ratio:.2f}x｜{base_r}→{app_r} 有效字符/分】'
    if tier == 'moderate_rate_up':
        return prefix+f'【适度提速 {ratio:.2f}x｜{base_r}→{app_r} 有效字符/分】'
    if tier == 'gap_compressed':
        return '【缩减字幕空隙｜1.00x原速】'
    return ''


def workbook(source, layout=None, rate_adjustments=None):
    rows = [HEADERS]
    adj_list = rate_adjustments if rate_adjustments is not None else (layout.get('rate_adjustments') if isinstance(layout, dict) else None)
    by_group = {str(a['group']): a for a in (adj_list or []) if isinstance(a, dict) and a.get('group') is not None}
    for cue in parse(source).cues:
        if layout and layout.get('mode') == 'bilingual':
            target, original = partition(cue, layout)
        else:
            original, target = cue.lines, ()
        note = _adjustment_note(by_group.get(cue.id))
        rows.append(['','','',f'{cue.start/1000:.3f}',f'{cue.end/1000:.3f}',
                     '\n'.join(original),'\n'.join(target),note])
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    body=''.join('<row r="%s">'%i+''.join(
        '<c r="%s%s" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'%(col,i,escape(value))
        for col,value in zip('ABCDEFGH',values))+'</row>' for i,values in enumerate(rows,1))
    files={
      '[Content_Types].xml':'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
      '_rels/.rels':'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
      'xl/workbook.xml':f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Export" sheetId="1" r:id="r1"/></sheets></workbook>',
      'xl/_rels/workbook.xml.rels':'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
      'xl/worksheets/sheet1.xml':f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>'}
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
        for name,data in files.items():
            info=zipfile.ZipInfo(name,(1980,1,1,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            z.writestr(info,data.encode())
    return out.getvalue()

def companion(srt, layout=None, rate_adjustments=None):
    from delivery_plan import adopt, record
    target=srt.with_suffix('.xlsx')
    adopt(target,workbook(srt.read_bytes(),layout,rate_adjustments=rate_adjustments))
    return record(target)


def checked_upload(bundle_path, payload, remote):
    from course_plan import load, require
    from delivery_plan import bound_file, record
    from heygen_xlsx import verify_upload
    bundle=load(bundle_path)
    plan=load(bound_file(bundle['plan']))
    manifest=load(bound_file(plan['target']['segments']))
    require(plan['proofread_project_id']==remote['proofread_project_id']
            and plan['ordinal']==payload['ordinal']
            and manifest['binding']==payload['binding']
            and manifest['shared_plan']==payload['shared_plan']
            and manifest['language']==payload['language']
            and manifest['team_version']==payload['team_version'], 'Excel 与当前校对项目、语种或版本不符')
    segment,=[s for s in manifest['segments'] if s['ordinal']==payload['ordinal']]
    require(segment['srt']==payload['final_srt']
            and segment['source_ids_by_cue']==payload['source_ids_by_cue'], 'Excel 与采用字幕映射不符')
    actual=bound_file(bundle['output'])
    require(actual.suffix.lower()=='.xlsx','须上传 Excel .xlsx')
    verify_upload(actual.read_bytes(),bound_file(bundle['reference']).read_bytes(),
                  bound_file(bundle['template']).read_bytes(),plan,load(bound_file(bundle['report'])))
    return {'upload_xlsx':record(actual),'workbook_evidence':record(bundle_path)}
