"""Read-only glossary XLSX validation. No translation, filling, or workbook edits."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

from xlsx_io import read_xlsx


LANGUAGES = [
    ('中文', '汉语', '简体中文', '繁体中文', 'Chinese', 'zh', 'zh-CN', 'zh-TW'),
    ('印尼语', '印度尼西亚语', 'Indonesian', 'Bahasa Indonesia', 'id', 'id-ID'),
    ('英语', '英文', 'English', 'en', 'en-US', 'en-GB'),
    ('法语', '法文', 'French', 'fr', 'fr-FR'),
    ('西班牙语', '西班牙文', 'Spanish', 'Español', 'es', 'es-ES'),
    ('德语', '德文', 'German', 'Deutsch', 'de', 'de-DE'),
    ('葡萄牙语', '葡萄牙文', 'Portuguese', 'pt', 'pt-BR', 'pt-PT'),
    ('俄语', '俄文', 'Russian', 'ru', 'ru-RU'),
    ('日语', '日文', 'Japanese', 'ja', 'ja-JP'),
    ('韩语', '韩文', '朝鲜语', 'Korean', 'ko', 'ko-KR'),
    ('泰语', '泰文', 'Thai', 'th', 'th-TH'),
    ('越南语', '越南文', 'Vietnamese', 'vi', 'vi-VN'),
    ('马来语', 'Malay', 'Bahasa Melayu', 'ms', 'ms-MY'),
    ('阿拉伯语', '阿拉伯文', 'Arabic', 'ar'),
    ('印地语', 'Hindi', 'hi', 'hi-IN'),
    ('藏语', '藏文', 'Tibetan', 'bo'),
    ('蒙古语', '蒙古文', 'Mongolian', 'mn'),
    ('意大利语', '意大利文', 'Italian', 'it', 'it-IT'),
    ('土耳其语', 'Turkish', 'tr', 'tr-TR'),
    ('荷兰语', 'Dutch', 'nl'),
]


def normalized(value):
    # Only headers/language aliases; glossary term values are never normalized.
    return re.sub(r'[\s_\-（）()]+', '', str(value)).casefold()


def language_aliases(target):
    key = normalized(target)
    group = next((g for g in LANGUAGES if key in {normalized(v) for v in g}), (target,))
    aliases = {normalized(v) for v in group}
    aliases |= {normalized('目标语言' + v) for v in group}
    return group[0], aliases


def blank(value):
    return not any(not char.isspace() and unicodedata.category(char) != 'Cf' for char in str(value))


def header_matches(value, aliases):
    if normalized(value) in aliases:
        return True
    # Explicit bilingual labels are valid only when every part names the same language.
    parts = [part.strip() for part in re.split(r'[()（）/／|｜]+', str(value)) if part.strip()]
    return len(parts) > 1 and all(normalized(part) in aliases for part in parts)


def check_glossary(source, target_language, sheet=None):
    path = Path(source)
    issues, warnings, pairs = [], [], []
    label, target_aliases = language_aliases(target_language)
    report = {'status': 'FAIL', 'source': str(path.resolve()), 'target_language': label,
              'sheet': sheet, 'pair_count': 0, 'issues': issues, 'warnings': warnings,
              'pairs': pairs, 'scope': 'Selected worksheet: required columns and complete row pairing; translation meaning is not validated'}

    def issue(code, message, **location):
        issues.append({'code': code, 'message': message, **location})

    if blank(target_language):
        issue('target_missing', '请先输入目标语言。')
        return report
    if path.suffix.lower() != '.xlsx':
        issue('file_format', '请上传真正的 Excel .xlsx 术语表；旧版 .xls 或 CSV 请先另存为 .xlsx，不能只改扩展名。')
        return report
    try:
        data = path.read_bytes()
        report['source_sha256'] = hashlib.sha256(data).hexdigest()
        with zipfile.ZipFile(path) as archive:
            ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
            names = [s.get('name') for s in ET.fromstring(archive.read('xl/workbook.xml')).findall('m:sheets/m:sheet', ns)]
        report['sheet_names'] = names
        if sheet is None and len(names) != 1:
            issue('sheet_selection', '文件有多个工作表，请明确使用哪张术语表；不会自动跳过其他表。', sheets=names)
            return report
        if sheet is not None and sheet not in names:
            issue('sheet_missing', f'找不到工作表“{sheet}”。', sheets=names)
            return report
        book = read_xlsx(path, sheet)
    except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, IndexError, StopIteration) as error:
        issue('workbook_read', f'无法读取有效的 Excel 工作簿：{error}。请检查文件是否损坏、加密或格式不正确。')
        return report
    report['sheet'] = book['sheet']
    zh_aliases = {normalized(v) for v in LANGUAGES[0]}
    rows = {}
    for address, value in book['cells'].items():
        match = re.fullmatch(r'([A-Z]+)(\d+)', address)
        if match and not blank(value):
            column, row = match.groups()
            rows.setdefault(int(row), {})[column] = value
    candidates, partial = [], []
    for row, values in sorted(rows.items()):
        chinese = [c for c, value in values.items() if header_matches(value, zh_aliases)]
        target = [c for c, value in values.items() if header_matches(value, target_aliases)]
        if chinese and target:
            candidates.append((row, values, chinese, target))
        elif chinese or target:
            partial.append((row, values, chinese, target))
    if len(candidates) > 1:
        issue('ambiguous_header', '检测到多行中文及目标语言表头，无法确定唯一术语区域；请明确实际表头并检查有无重复表头。', rows=[r[0] for r in candidates])
        return report
    if candidates:
        header_row, headers, zh_columns, target_columns = candidates[0]
    elif partial:
        header_row, headers, zh_columns, target_columns = partial[0]
    else:
        header_row = min(rows, default=1)
        headers, zh_columns, target_columns = rows.get(header_row, {}), [], []
    report['header_row'] = header_row
    report['headers'] = headers
    for columns, title, code in [(zh_columns, '中文', 'chinese_column'), (target_columns, label, 'target_column')]:
        if len(columns) != 1:
            issue(code, f'表头第{header_row}行必须有且仅有一列标明“{title}”；当前找到{len(columns)}列。请补充或改正列名。', row=header_row, columns=columns)
    if issues:
        return report
    zh_col, target_col = zh_columns[0], target_columns[0]
    if zh_col == target_col:
        issue('same_language', '中文与目标语言必须是两个不同的列；请确认目标语言。')
        return report
    report['columns'] = {'chinese': zh_col, 'target': target_col}

    def column_number(name):
        number = 0
        for char in name:
            number = number * 26 + ord(char) - 64
        return number

    required = {column_number(zh_col), column_number(target_col)}
    for merged in book['merged_ranges']:
        match = re.fullmatch(r'([A-Z]+)(\d+):([A-Z]+)(\d+)', merged or '')
        if match:
            left, top, right, bottom = match.groups()
            if int(bottom) >= header_row and any(column_number(left) <= col <= column_number(right) for col in required):
                issue('merged_cells', '中文或目标语言列存在合并单元格，不能确认逐行一一对应；请取消合并并逐行填写。', cells=merged)
    populated_rows = [int(re.search(r'\d+$', address).group()) for address, value in book['cells'].items()
                      if not blank(value) and int(re.search(r'\d+$', address).group()) > header_row]
    # Ignore trailing styled/empty rows; interior blank rows remain visible errors.
    last_row = max(populated_rows, default=header_row)
    if last_row == header_row:
        issue('no_terms', '表格只有列名，没有可用术语。请至少填写一组中文与目标语言术语。')
    seen = {}
    for row in range(header_row + 1, last_row + 1):
        left, right = f'{zh_col}{row}', f'{target_col}{row}'
        chinese, target = book['cells'].get(left, ''), book['cells'].get(right, '')
        row_bad = False
        for address, value, title in [(left, chinese, '中文'), (right, target, label)]:
            if blank(value):
                issue('missing_term', f'第{row}行“{title}”为空，需与同一行另一语言一一对应。', row=row, cell=address, column=title)
                row_bad = True
            if address in book['formulas']:
                issue('formula', f'{address} 是公式，不能作为已确认术语；请粘贴为文本值。', row=row, cell=address)
                row_bad = True
            if book['types'].get(address) == 'e':
                issue('cell_error', f'{address} 是 Excel 错误值“{value}”，请改为正确术语。', row=row, cell=address)
                row_bad = True
        if row_bad:
            continue
        if chinese in seen:
            previous, previous_row = seen[chinese]
            if previous != target:
                issue('conflicting_mapping', f'第{row}行与第{previous_row}行的中文相同，但目标语言不同；请明确对应译法。', row=row, cell=right, previous_row=previous_row)
            else:
                warnings.append({'code': 'duplicate_pair', 'row': row, 'previous_row': previous_row, 'message': '存在完全重复的术语对，已保留原记录。'})
        else:
            seen[chinese] = (target, row)
        pairs.append({'row': row, 'chinese': chinese, 'target': target})
    if path.read_bytes() != data:
        issue('source_changed', '检查过程中源文件发生变化，请重新检查。')
    report['pair_count'] = len(pairs)
    report['status'] = 'FAIL' if issues else 'PASS'
    if issues:
        report['next_action'] = '按工作表、行号、单元格说明修正后重新上传；修正并通过检查前不开始翻译，也不自动改用无术语表模式。'
    return report


if __name__ == '__main__':
    import argparse, json
    p = argparse.ArgumentParser()
    p.add_argument('--source', required=True)
    p.add_argument('--target-language', required=True)
    p.add_argument('--sheet')
    p.add_argument('--report', required=True)
    a = p.parse_args()
    result = check_glossary(a.source, a.target_language, a.sheet)
    with open(a.report, 'x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    print(result['status'])
    raise SystemExit(0 if result['status'] == 'PASS' else 2)
