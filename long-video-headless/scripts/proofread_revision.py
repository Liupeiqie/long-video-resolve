"""Gate scoped HeyGen revisions against a freshly downloaded workbook.

The script reads files and observes an existing browser Page; it never edits the
remote project. Historical regression mode cannot authorize a live edit.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re

from merge_policy import language_policy, expected_duration, interaction_segment_errors
from proofread_snapshot import file_sha, file_lock, observe, publish_json, utc_now
from subtitles import count_units
from xlsx_io import read_xlsx

ROLES = ('speaker', 'start', 'end', 'original', 'translated', 'notes')
DEFAULT_COLUMNS = dict(zip(ROLES, 'ABCDEF'))
DEFAULT_HEADERS = dict(zip(ROLES, ('speaker', 'start_time', 'end_time',
                                  'original_subtitles', 'translated_subtitles', 'notes')))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read_table(path, plan):
    book = read_xlsx(path, plan.get('sheet'))
    require(not book['formulas'] and not book['merged_ranges'], 'unsupported_formula_or_merged_cells')
    columns = plan.get('columns', DEFAULT_COLUMNS)
    require(set(columns) == set(ROLES) and len(set(columns.values())) == len(ROLES), 'invalid_columns')
    cells = book['cells']
    headers = {role: cells.get(col + '1', '') for role, col in columns.items()}
    require(headers == plan.get('expected_headers', DEFAULT_HEADERS), 'header_mapping_mismatch')
    require(all(not value or re.sub(r'\d+$', '', cell) in columns.values()
                for cell, value in cells.items()), 'unmapped_nonempty_column')
    numbers = {int(re.search(r'\d+$', cell)[0]) for cell, value in cells.items()
               if value and int(re.search(r'\d+$', cell)[0]) > 1}
    require(bool(numbers) and numbers == set(range(2, max(numbers) + 1)), 'empty_or_discontinuous_rows')
    rows = {number: {role: cells.get(col + str(number), '') or '' for role, col in columns.items()}
            for number in sorted(numbers)}
    return {'headers': headers, 'rows': rows, 'sheet': book['sheet']}


def time_ms(raw, time_format):
    if time_format == 'seconds':
        value = Decimal(raw) * 1000
        require(value.is_finite() and value >= 0 and value == int(value), 'invalid_millisecond_time')
        return int(value)
    require(time_format == 'hh:mm:ss.mmm', 'unsupported_time_format')
    match = re.fullmatch(r'(\d{2,}):(\d{2}):(\d{2})\.(\d{3})', raw)
    require(match is not None, 'invalid_hhmmss_time')
    h, m, s, ms = map(int, match.groups())
    require(m < 60 and s < 60, 'time_component_out_of_range')
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def bound_baseline(path, receipt, plan, historical=False):
    digest = file_sha(path)
    require(digest == receipt.get('excel_sha256') == plan.get('baseline_sha256'), 'baseline_hash_mismatch')
    require(receipt.get('project_url') == plan.get('project_url'), 'baseline_project_mismatch')
    version = receipt.get('version')
    require(type(version) is int and version >= 1 and version == plan.get('baseline_version'), 'baseline_version_mismatch')
    if not historical:
        require(receipt.get('provenance') == 'ego-browser-download', 'baseline_not_downloaded_by_snapshot_tool')
        require(receipt.get('before_version') == receipt.get('after_version') == version,
                'baseline_changed_during_capture')
        require(bool(receipt.get('captured_at')), 'missing_download_timestamp')
    return digest


def check_observation(receipt, observed):
    require(observed.get('provenance') == 'ego-browser-observation', 'not_a_live_observation')
    require(observed.get('project_url') == receipt.get('project_url'), 'live_project_mismatch')
    require(observed.get('version') == receipt.get('version'), 'remote_version_changed_download_again')
    require(not observed.get('dirty') and not observed.get('locked'), 'remote_not_saved_or_locked')
    return True


def _joined(rows, indices, field, joiners):
    require(isinstance(joiners, list) and len(joiners) == len(indices) - 1,
            f'{field}_joiner_count_mismatch')
    require(all(isinstance(value, str) and (not value or value.isspace()) for value in joiners),
            'joiners_must_be_explicit_whitespace')
    result = rows[indices[0]][field]
    for joiner, index in zip(joiners, indices[1:]):
        result += joiner + rows[index][field]
    return result


def verify_data(before_path, after_path, plan):
    before, after = read_table(before_path, plan), read_table(after_path, plan)
    require(before['headers'] == after['headers'] and before['sheet'] == after['sheet'], 'workbook_structure_changed')
    a, b = before['rows'], after['rows']
    allowed = plan.get('allowed_source_rows')
    require(isinstance(allowed, list) and allowed and len(set(allowed)) == len(allowed)
            and all(type(n) is int and n in a for n in allowed), 'invalid_allowed_source_rows')
    replacements = plan.get('replacements')
    require(isinstance(replacements, list) and replacements, 'missing_replacements')
    require(type(plan.get('duration_ms')) is int and plan['duration_ms'] > 0, 'missing_video_duration')
    policy = language_policy(plan.get('target_language'), plan.get('language_policy'))
    time_format = plan.get('time_format', 'hh:mm:ss.mmm')
    old_cursor = new_cursor = 2
    changed, unchanged, segment_reports = set(), [], []
    last_source = 1
    for replacement in replacements:
        old, new = replacement.get('source_rows'), replacement.get('output_rows')
        require(isinstance(old, list) and old and all(type(n) is int for n in old), 'invalid_source_mapping')
        require(isinstance(new, list) and new and all(type(n) is int for n in new), 'invalid_output_mapping')
        require(old == list(range(old[0], old[-1] + 1)) and old[0] > last_source,
                'source_mapping_repeated_reordered_or_noncontiguous')
        require(set(old) <= set(allowed) and set(old) <= set(a), 'modification_outside_authorized_rows')
        while old_cursor < old[0]:
            require(a.get(old_cursor) == b.get(new_cursor), f'unmodified_row_changed:{old_cursor}:{new_cursor}')
            unchanged.append([old_cursor, new_cursor]);old_cursor += 1;new_cursor += 1
        require(new == list(range(new_cursor, new_cursor + len(new))) and set(new) <= set(b),
                'output_mapping_missing_reordered_or_noncontiguous')
        order = replacement.get('restore_order', new)
        require(len(order) == len(new) and set(order) == set(new), 'restore_order_not_permutation')
        if order != new:
            require(bool(replacement.get('reorder_evidence_ref')), 'reorder_requires_audiovisual_evidence')
        for field in ('original', 'translated'):
            original = _joined(a, old, field, replacement.get('source_' + field + '_joiners', []))
            restored = _joined(b, order, field, replacement.get(field + '_joiners', []))
            require(original == restored, field + '_text_changed_or_omitted')
        segments = replacement.get('segments', [])
        require([segment.get('output_row') for segment in segments] == new, 'segment_mapping_not_exhaustive')
        constraints = plan.get('interaction_constraints', {})
        require(constraints.get('interaction') is True, 'scoped_interaction_requires_declared_constraints')
        fixed_starts = replacement.get('fixed_starts_ms')
        require(isinstance(fixed_starts, list) and all(type(t) is int for t in fixed_starts), 'fixed_starts_must_be_explicit')
        actual_starts = []
        for segment in segments:
            row_number = segment['output_row'];row = b[row_number]
            start, end = time_ms(row['start'], time_format), time_ms(row['end'], time_format)
            require(0 <= start < end <= plan['duration_ms'], 'modified_segment_outside_video')
            require(start == segment.get('start_ms') and end == segment.get('end_ms'), 'segment_time_differs_from_plan')
            require(end - start <= policy['check_duration_ms'] or bool(segment.get('duration_exception_reason')),
                    'segment_over_check_duration_without_reason')
            units = count_units(row['translated'].split('\n'), policy['counter'])
            require(units > 0 and abs(end - start - expected_duration(units, policy['rate'])) <= 1,
                    'modified_segment_not_at_language_rate')
            require(row['speaker'] == segment.get('voice_track'), 'xlsx_voice_track_differs_from_plan')
            require(not row['notes'], 'modified_notes_must_be_empty')
            errors = interaction_segment_errors(segment.get('role'), start, end,
                                                row['speaker'], segment.get('lip_sync_subject'), constraints)
            require(not errors, 'interaction_constraint_failure:' + ';'.join(errors))
            actual_starts.append(start)
            segment_reports.append({'output_row':row_number,'role':segment['role'],
                                    'voice_track':row['speaker'],'lip_sync_subject':segment['lip_sync_subject'],
                                    'start_ms':start,'end_ms':end,'units':units})
        require(set(fixed_starts) <= set(actual_starts), 'fixed_interaction_start_moved_or_missing')
        changed.update(new);last_source = old[-1];old_cursor = old[-1] + 1;new_cursor = new[-1] + 1
    while old_cursor <= max(a):
        require(a.get(old_cursor) == b.get(new_cursor), f'unmodified_row_changed:{old_cursor}:{new_cursor}')
        unchanged.append([old_cursor, new_cursor]);old_cursor += 1;new_cursor += 1
    require(new_cursor == max(b) + 1, 'extra_unmapped_output_rows')
    intervals = {n:(time_ms(row['start'], time_format),time_ms(row['end'], time_format)) for n,row in b.items()}
    for n in changed:
        start,end=intervals[n]
        require(not any(n != other and max(start,a0) < min(end,b0)
                        for other,(a0,b0) in intervals.items()), f'modified_segment_overlaps_another:{n}')
    return {'status':'pass','unmodified_rows_exact':len(unchanged),'unchanged_row_mapping':unchanged,
            'changed_output_rows':sorted(changed),'segments':segment_reports,'language_policy':policy,
            'text_restoration_exact':True,'picture_constraints_passed':True}


def verify_ui(ui, plan, expected_version, segments):
    require(ui.get('project_url') == plan['project_url'] and ui.get('version') == expected_version,
            'ui_evidence_project_or_version_mismatch')
    require(bool(ui.get('observed_at')) and bool(ui.get('evidence_ref')), 'missing_ui_observation_evidence')
    observations=ui.get('segments', [])
    require(len(observations)==len(segments) and len({r.get('output_row') for r in observations})==len(segments),
            'ui_observations_missing_or_duplicated')
    lookup={row['output_row']:row for row in observations}
    for segment in segments:
        item=lookup.get(segment['output_row'], {})
        require(item.get('voice_track') == segment['voice_track'] and
                item.get('lip_sync_subject') == segment['lip_sync_subject'], 'ui_voice_or_face_mismatch')
    return True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['preflight','verify'])
    for name in ('baseline','receipt','plan','report'):parser.add_argument('--'+name,required=True)
    parser.add_argument('--candidate')
    parser.add_argument('--candidate-receipt')
    parser.add_argument('--ui-receipt')
    parser.add_argument('--space',type=int)
    parser.add_argument('--page')
    parser.add_argument('--historical',action='store_true')
    args=parser.parse_args()
    report_path=Path(args.report).resolve()
    require(not report_path.exists(), 'refusing_to_overwrite_report')
    plan=json.loads(Path(args.plan).read_text(encoding='utf-8'));receipt=json.loads(Path(args.receipt).read_text(encoding='utf-8'))
    with file_lock(report_path.parent):
        bound_baseline(args.baseline,receipt,plan,args.historical)
        result={'status':'pass','project_url':plan['project_url'],'baseline_version':receipt['version'],
                'baseline_sha256':file_sha(args.baseline),'plan_sha256':file_sha(args.plan),
                'historical_regression':args.historical,'live_version_verified':False,
                'ui_settings_verified':False,'formal_generation_started':False,'checked_at':utc_now()}
        if args.command=='preflight':
            require(not args.historical and args.space is not None and args.page, 'preflight_requires_live_owned_page')
            current=observe(args.space,args.page,plan['project_url'])
            check_observation(receipt,current)
            result.update(live_version_verified=True,observed=current)
        else:
            require(args.candidate, 'verify_requires_candidate')
        if args.candidate:
            result['data']=verify_data(args.baseline,args.candidate,plan)
            result['candidate_sha256']=file_sha(args.candidate)
        if args.command=='verify' and not args.historical:
            require(args.candidate_receipt, 'saved_readback_requires_new_download_receipt')
            after=json.loads(Path(args.candidate_receipt).read_text(encoding='utf-8'))
            require(after.get('provenance')=='ego-browser-download' and
                    after.get('excel_sha256')==file_sha(args.candidate), 'readback_not_bound_to_download')
            require(after.get('project_url')==plan['project_url'] and
                    type(after.get('version')) is int and after['version']>receipt['version'] and
                    after.get('before_version')==after.get('after_version')==after['version'],
                    'invalid_saved_readback_version')
            result.update(saved_version=after['version'],live_version_verified=True)
            if args.ui_receipt:
                verify_ui(json.loads(Path(args.ui_receipt).read_text(encoding='utf-8')),plan,after['version'],result['data']['segments'])
                result['ui_settings_verified']=True
        result['ready_for_live_edit']=(args.command=='preflight' and bool(result.get('data')) and not args.historical)
        result['saved_revision_verified']=(args.command=='verify' and result['live_version_verified'] and
                                           result['ui_settings_verified'] and not args.historical)
        if args.command=='verify' and not result['saved_revision_verified']:
            result['pending']=['historical_data_only' if args.historical else 'ui_voice_and_lip_sync_observations']
        publish_json(report_path,result)
    print(json.dumps({k:result[k] for k in ('status','historical_regression','ready_for_live_edit','saved_revision_verified')},ensure_ascii=False))


# LV_OBSERVABILITY_V1
if __name__=='__main__':
    try:
        from observability import traced_cli
        traced_cli(main, 'proofread_revision.py')
    except Exception as error:
        # No browser mutations occur in this program, even on failure.
        failure={'status':'fail','stage':'proofread_revision','error':str(error),'checked_at':utc_now()}
        print(json.dumps(failure,ensure_ascii=False))
        raise SystemExit(1)
