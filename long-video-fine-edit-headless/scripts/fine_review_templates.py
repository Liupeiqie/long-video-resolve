"""Pre-bound review JSON templates emitted into request-items/<stage>.json.

Every pending review stage receives a concrete, schema-exact `review_template`
with all deterministic bindings (`handoff_id`, `candidate_fingerprint`,
`measurement_sha256`, `a1_speech_scan`, candidate IDs, etc.) already populated,
so agents only fill in real inspection decisions and evidence instead of
reading Python source files to rediscover field names.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import json


_REVIEWS = 'references/reviews.md'
_NATIVE = 'vendor/long-video-resolve-fine-edit/references/'
_CUT_RULES = [(_REVIEWS, '5.8 剪口、收尾与短镜头'), (_NATIVE + 'finishing-plan.md',)]
_RULES = {
    '5.1_alignment': [(_NATIVE + 'sentence-alignment.md',)],
    '5.2_source_reference': [(_NATIVE + 'source-return-reference.md',), (_REVIEWS, '5.2 现场声音核查')],
    '5.2_assembly': [(_REVIEWS, '5.2 场景候选')],
    '5.5_5.6_silence': [(_REVIEWS, '5.5／5.6 保护与静音'), ('references/red-blue-green.md',)],
    '5.7_restore': [(_REVIEWS, '5.7 恢复审查'), (_REVIEWS, '5.7 现场声画恢复与回读')],
    '5.8_cuts': _CUT_RULES,
    '5.8_finishing': _CUT_RULES,
    '5.8_final_short_scan': _CUT_RULES,
    '5.9_subtitle_timing': [(_REVIEWS, '5.9 字幕定时与间隙')],
    '5.9_final_caption_gaps': [(_REVIEWS, '5.9 字幕定时与间隙')],
    '5.10_a1_volume': [(_REVIEWS, '5.10 音量审查'), (_REVIEWS, '5.10 音量回执')],
    '5.11_5.12_overlays': [
        (_REVIEWS, '5.11 飞标审查'), ('references/execution.md', '内容分类与飞标'),
        (_NATIVE + 'left-title-layout.md',), (_REVIEWS, '5.12 正文字幕样式'),
    ],
}
_INPUT_STAGE = {
    '5.7_restore': '5.2_assembly',
    '5.5_5.6_silence': '5.7_restore',
    '5.8_cuts': '5.5_5.6_silence',
    '5.8_finishing': '5.8_cuts',
    '5.8_final_short_scan': '5.8_finishing',
    '5.9_subtitle_timing': '5.8_finishing',
    '5.9_final_caption_gaps': '5.9_subtitle_timing',
    '5.10_a1_volume': '5.9_final_caption_gaps',
    '5.11_5.12_overlays': '5.10_a1_volume',
}


def review_context(stage, status, reason, state, template, resume):
    """Point at the current evidence and applicable sections of the packaged rules."""
    rules = [(_REVIEWS, '局部取证与审查'), *_RULES.get(stage, [(_REVIEWS,)])]
    context = {
        'stage': stage,
        'status': status,
        'reason': reason,
        'handoff_id': state['binding'].get('handoff_id'),
        'package_root': str(Path(__file__).resolve().parents[1]),
        'package_version': state['invocations'][-1]['runtime_metadata'].get('version'),
        'rules': [dict(path=path, **({'heading': heading[0]} if heading else {})) for path, *heading in rules],
    }
    if template and template.get('candidate_fingerprint'):
        context['candidate_fingerprint'] = template['candidate_fingerprint']
    upstream = _INPUT_STAGE.get(stage)
    result = state['stages'].get(upstream, {}).get('result', {})
    if result.get('snapshot'):
        context['input_snapshot'] = result['snapshot']
    if resume is not None:
        context['resume'] = resume
    elif state['invocations'][-1].get('dispatch_id'):
        context['resume_hint'] = '沿用原批处理清单与命令续跑。'
    return context


def _load_existing(path):
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_bytes().decode('utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_sha(path):
    p = Path(path)
    return sha256(p.read_bytes()).hexdigest() if p.is_file() else '<SCAN_SHA256>'


def _latest_stage_snapshot_fingerprint(state, stage_names):
    stages = (state or {}).get('stages') or {}
    for name in stage_names:
        res = (stages.get(name) or {}).get('result') or {}
        snap_ref = res.get('snapshot')
        if isinstance(snap_ref, dict) and snap_ref.get('path'):
            snap = _load_existing(snap_ref['path'])
            if snap.get('fingerprint'):
                return snap['fingerprint'], snap
    return '<CANDIDATE_FINGERPRINT>', None


def _alignment_template(handoff_id, items):
    segments = {}
    for row in items or []:
        if not isinstance(row, dict) or 'ordinal' not in row:
            continue
        ordinal = str(row['ordinal'])
        cand = row.get('candidate_aligned') or {}
        flagged = row.get('flagged_cues') or []
        entry = {
            'candidate_sha256': cand.get('sha256', '<CANDIDATE_ALIGNED_SHA256>'),
            'audio_sha256': row.get('audio_sha256', '<AUDIO_SHA256>'),
            'target_sha256': row.get('target_sha256', '<TARGET_SHA256>'),
            'checkpoints': {
                'head': {'cue_id': '<FIRST_CUE_ID>', 'matched': None, 'evidence': '<FILL_HEAD_CHECKPOINT_EVIDENCE>'},
                'middle': {'cue_id': '<MID_CUE_ID>', 'matched': None, 'evidence': '<FILL_MID_CHECKPOINT_EVIDENCE>'},
                'tail': {'cue_id': '<LAST_CUE_ID>', 'matched': None, 'evidence': '<FILL_TAIL_CHECKPOINT_EVIDENCE>'},
            },
        }
        if flagged:
            entry['flagged_cue_reviews'] = {
                str(cid): {'evidence': '<FILL_CUE_AUDITION_EVIDENCE>'}
                for cid in flagged
            }
        segments[ordinal] = entry
    return {
        'handoff_id': handoff_id,
        'segments': segments,
    }


def _source_reference_template(handoff_id, items, *, handoff=None, original=None):
    orig = original
    if orig is None:
        segs = {}
        for row in items or []:
            if isinstance(row, dict) and str(row.get('id', '')).startswith('original-') and isinstance(row.get('original'), dict):
                ord_key = str(row['id']).split('-', 1)[1]
                segs[ord_key] = row['original']
        orig = {
            'kind': 'uploaded-rough-original-picture-and-audio',
            'segments': segs,
        }
    return {
        'handoff_id': handoff_id,
        'language': (handoff or {}).get('language', '<LANGUAGE_NAME>'),
        'original': orig,
        'pieces': [
            {
                'id': 'seg1-piece-1',
                'ordinal': 1,
                'source_frames': [0, 100],
                'return_frames': [0, 100],
                'frame_sync': True,
                'kind': 'speech',
                'evidence': {'path': '<PROBE_PROOF_JSON_PATH>', 'sha256': '<PROOF_SHA256>'},
            }
        ],
        'events': [
            {
                'event_id': 'seg1-event-1',
                'ordinal': 1,
                'kind': '<applause|laughter|music|insert|chanting>',
                'source_frames': [0, 100],
                'return_frames': [0, 100],
                'return_preserved': True,
                'evidence': {'path': '<PROBE_PROOF_JSON_PATH>', 'sha256': '<PROOF_SHA256>'},
            }
        ],
    }


def _scene_review_template(path, items):
    scan_path = Path(path).parent / 'scan.json'
    decisions = []
    for row in items or []:
        if isinstance(row, dict) and 'frame' in row:
            decisions.append({
                'frame': row['frame'],
                'action': '<keep|reject>',
                'reason': '<FILL_VISUAL_SCENE_EVIDENCE>',
            })
    return {
        'scan_sha256': _safe_sha(scan_path),
        'decisions': decisions,
    }


def _volume_template(handoff_id, fp, path, items):
    first = (items or [{}])[0] if items else {}
    item_id = first.get('id')
    meas = first.get('measurement') or {}
    zones = first.get('review_zones') or []
    local_cands = first.get('local_candidates') or []
    existing = _load_existing(path)

    if item_id == 'A1-adjusted':
        base = deepcopy(existing) if (
            existing.get('handoff_id') == handoff_id
            and existing.get('candidate_fingerprint') == fp
        ) else {
            'handoff_id': handoff_id,
            'candidate_fingerprint': fp,
            'level_decision': 'locally_adjusted_and_remeasured',
            'use_recommended_auto_gains': True,
            'gains_db': {},
            'gain_regions': [],
            'evidence': '<FILL_OVERALL_A1_AUDITION_SUMMARY>',
        }
        obs_flags = dict(base.get('observed') or {})
        obs_flags.setdefault('uneven_regions_auditioned', None)
        obs_flags.update({
            'adjusted_distribution_remeasured': None,
            'sync_verified': None,
            'cut_joints_auditioned': None,
        })
        base['observed'] = obs_flags
        base['adjusted_measurement_sha256'] = meas.get('sha256', '<ADJUSTED_MEASUREMENT_SHA256>')
        if zones:
            base['adjusted_zone_decisions'] = [
                {
                    'zone_id': z['zone_id'],
                    'result': '<keep|adjust>',
                    'evidence': '<FILL_ADJUSTED_ZONE_AUDITION_EVIDENCE>',
                }
                for z in zones
            ]
        else:
            base['adjusted_local_decisions'] = [
                {
                    'id': c['id'],
                    'result': '<keep|adjust>',
                    'evidence': '<FILL_ADJUSTED_LOCAL_AUDITION_EVIDENCE>',
                }
                for c in local_cands
            ]
        return base

    auto_plan = first.get('recommended_auto_gains') or {}
    has_auto = bool(auto_plan.get('auto_gain_regions'))
    template = {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'measurement_sha256': meas.get('sha256', '<INITIAL_MEASUREMENT_SHA256>'),
        'level_decision': 'locally_adjusted_and_remeasured' if has_auto else 'natural_dynamics_accepted',
        'use_recommended_auto_gains': has_auto,
        'gains_db': {},
        'gain_regions': [],
        'observed': {
            'uneven_regions_auditioned': None,
        },
        'evidence': '<FILL_OVERALL_A1_AUDITION_SUMMARY>',
    }
    if zones:
        template['zone_decisions'] = [
            {
                'zone_id': z['zone_id'],
                'result': '<adjust|keep>',
                'evidence': '<FILL_ZONE_AUDITION_EVIDENCE>',
            }
            for z in zones
        ]
    elif local_cands:
        template['local_decisions'] = [
            {
                'id': c['id'],
                'result': '<adjust|keep>',
                'evidence': '<FILL_LOCAL_AUDITION_EVIDENCE>',
            }
            for c in local_cands
        ]
    return template


def _protection_template(handoff_id, fp, items):
    first = (items or [{}])[0] if items else {}
    scan = first.get('speech_scan') or {'path': '<A1_SPEECH_SCAN_PATH>', 'sha256': '<A1_SPEECH_SCAN_SHA256>'}
    known = first.get('known_green_events') or []
    protected = []
    for ev in known:
        protected.append({
            'frames': ev.get('frames', [0, 0]),
            'event_id': ev.get('event_id', '<EVENT_ID>'),
            'reason': ev.get('reason', 'applause'),
            'evidence': ev.get('evidence', '<EVENT_EVIDENCE>'),
            'boundary_evidence': '<FILL_BOUNDARY_EVIDENCE_MUST_DIFFER_FROM_EVENT_EVIDENCE>',
        })
    template = {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'policy': first.get('policy', 'headless-rough-cue-audio-v8'),
        'a1_speech_scan': {'path': scan.get('path'), 'sha256': scan.get('sha256')},
        'protection_scan_complete': None,
        'green_boundaries_checked': None,
        'protection_evidence': '<FILL_PROTECTION_SCAN_EVIDENCE>',
        'protected': protected,
        'pending_sounds': [],
    }
    if first.get('tail_candidates'):
        template['tail'] = {
            'target_content_complete': None,
            'evidence': '<FILL_TAIL_COMPLETENESS_EVIDENCE>',
        }
    return template


def _restore_template(handoff_id, fp, items):
    boundaries = {}
    for row in items or []:
        if not isinstance(row, dict) or not row.get('event_id'):
            continue
        comps = list(row.get('restore_components') or row.get('components') or ['video', 'audio'])
        entry = {
            'range': [0, 0],
            'restore_components': comps,
            'evidence': '<FILL_RESTORE_EVIDENCE>',
            'speech_boundaries_verified': None,
            'picture_boundaries_verified': None,
        }
        if 'audio' in comps:
            entry.update({
                'audio_source_frames': row.get('source_frames', [0, 0]),
                'source_audio_content_checked': None,
                'unrelated_source_speech_excluded': None,
                'original_av_verified': None,
                'audio_boundary_evidence': '<FILL_AUDIO_BOUNDARY_EVIDENCE>',
            })
        boundaries[row['event_id']] = entry
    return {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'boundaries': boundaries,
    }


def _cuts_template(handoff_id, fp, items):
    decisions = {}
    for row in items or []:
        if isinstance(row, dict) and row.get('id'):
            decisions[row['id']] = {
                'decision': '<keep|yellow|pink|sky>',
                'evidence': '<FILL_VISUAL_CUT_EVIDENCE>',
            }
    return {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'decisions': decisions,
    }


def _finishing_template(handoff_id, fp, items):
    first = (items or [{}])[0] if items else {}
    restored_audio = first.get('restored_audio') or {}
    fades = {}
    if isinstance(restored_audio, dict):
        for eid in restored_audio:
            fades[eid] = {
                'safe_in': '<INT_SAFE_IN_FRAME>',
                'safe_out': '<INT_SAFE_OUT_FRAME>',
                'evidence': '<FILL_8_FRAME_FADE_EVIDENCE>',
            }
    elif isinstance(restored_audio, list):
        for row in restored_audio:
            eid = row.get('event_id') if isinstance(row, dict) else str(row)
            fades[eid] = {
                'safe_in': '<INT_SAFE_IN_FRAME>',
                'safe_out': '<INT_SAFE_OUT_FRAME>',
                'evidence': '<FILL_8_FRAME_FADE_EVIDENCE>',
            }
    pinks = first.get('uncovered_pink_markers') or []
    yellows = first.get('uncovered_yellow_markers') or []
    skies = first.get('uncovered_sky_markers') or []
    return {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'fades': fades,
        'continuous_native_audio': [],
        'host_speech': [],
        'marker_review': {
            str(marker.get('frame', marker['frames'][0])): {
                'decision': '<minor-motion|applause|audience-question|host-speech|cover|keep>',
                'evidence': '<FILL_CUT_PLAYBACK_EVIDENCE>',
            } for marker in [*pinks, *yellows, *skies]
        },
        'cutaways': [],
        'evidence': '<FILL_FINISHING_EVIDENCE>',
    }


def _short_shots_template(handoff_id, fp, items):
    resolutions = []
    for row in items or []:
        if isinstance(row, dict) and row.get('frames'):
            resolutions.append({
                'frames': row['frames'],
                'resolution': '<covered|meaningful-native-shot|retained-cut-exception>',
                'actual_playback_checked': None,
                'required_picture_verified': None,
                'reason': '<FILL_REASON>',
                'evidence': '<FILL_PLAYBACK_EVIDENCE>',
            })
    return {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'short_shot_resolutions': resolutions,
    }


def _subtitles_template(handoff_id, fp, items):
    decisions = {}
    for row in items or []:
        if isinstance(row, dict) and row.get('id'):
            decisions[row['id']] = {
                'decision': '<keep|sand|move>',
                'evidence': '<FILL_SUBTITLE_EDGE_EVIDENCE>',
            }
    return {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'decisions': decisions,
    }


def closing_applause(snapshot):
    """Use a typed applause marker. Mixed or untyped tail events need actual review."""
    last_end = max((row['end'] for row in snapshot['tracks']['subtitle']), default=0)
    tail = max(0, last_end - 6)
    applause = {'applause', '掌声', '鼓掌'}
    other_events = {'laughter', 'interaction', 'chanting', 'insert', 'music',
                    '笑声', '互动', '现场互动', '念诵', '中插', '音乐'}
    markers = snapshot.get('markers') or {}
    main_end = snapshot.get('main_frames')
    for frame, marker in sorted(markers.items(), key=lambda pair: int(pair[0])):
        start = int(frame)
        if marker.get('color') != 'Green' or start < tail or (main_end is not None and start >= main_end):
            continue
        kinds = {kind.strip().casefold()
                 for kind in str(marker.get('note') or '').replace(';', '；').split('；') if kind.strip()}
        if kinds and kinds <= applause:
            return {'status': 'applause', 'frame': start, 'evidence': f'同版片尾掌声绿标起于第 {start} 帧'}
        if not kinds or not kinds <= other_events:
            return None
    return {'status': 'no-applause', 'evidence': '同版片尾现场事件标记无掌声'}


def _titles_template(handoff_id, fp, items, snapshot=None):
    first = (items or [{}])[0] if items else {}
    route = first.get('content_route') or {}
    category = route.get('category', 'lecture')
    ending = {
        'status': '<applause|no-applause>',
        'frame': '<INT_FRAME_IF_APPLAUSE>',
        'evidence': '<FILL_ENDING_EVIDENCE>',
    }
    if isinstance(snapshot, dict):
        ending = closing_applause(snapshot) or ending
    return {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'content_category': category,
        'caption_timing_verified': None,
        'ending': ending,
        'text': {
            'target_course': {
                'topic': '<TARGET_VENUE_SHORT_NAME>' if category == 'qa' else '<TARGET_COURSE_TOPIC>',
                'venue': '<APPROVED_QA_LABEL>' if category == 'qa' else '<TARGET_VENUE>',
                'date': '<TARGET_DATE>',
            },
            'speaker': {
                'target_name': '<TARGET_SPEAKER_LINE>',
                'chinese_name': '<CHINESE_SPEAKER_LINE>',
            },
            'chinese_course': {
                'topic': '<CHINESE_VENUE_SHORT_NAME>' if category == 'qa' else '<CHINESE_COURSE_TOPIC>',
                'venue': '现场互动' if category == 'qa' else '<CHINESE_VENUE>',
                'date': '<YYYY/MM/DD>',
            },
        },
        'copy_fit': {},
        'translation_source': {
            'schema': 1,
            'status': 'approved-title-row',
            'language': '<LANGUAGE_NAME>',
            'course': {
                'chinese_title': '<COURSE_CHINESE_TITLE_IN_BRACKETS>',
                'content': category,
            },
            'workbook': {'path': '<EXCEL_PATH>', 'sha256': '<EXCEL_SHA256>'},
            'sheet': '<SHEET_NAME>',
            'row': '<INT_EXCEL_ROW>',
        },
        'text_evidence': '<FILL_APPROVED_TITLE_TABLE_EVIDENCE>',
    }


def _export_approval_template(handoff_id, items):
    first = (items or [{}])[0] if items else {}
    packet = first.get('edit_index') or {}
    template = {
        'handoff_id': handoff_id,
        'purpose': 'fine-pre-render',
        'review_packet_sha256': packet.get('sha256', '<REVIEW_PACKET_SHA256>'),
        'approved': None,
        'review_choice': '<resolve-reviewed|render-without-resolve-review>',
        'profile': 'Main',
        'evidence': '<FILL_EXPLICIT_USER_RENDER_AUTHORIZATION>',
    }
    if first.get('a1_audition'):
        template['a1_reviewed'] = None
    return template


def _delivery_playback_template(handoff_id, fp, items):
    first = (items or [{}])[0] if items else {}
    delivery = first.get('delivery') or {}
    return {
        'handoff_id': handoff_id,
        'candidate_fingerprint': fp,
        'delivery_sha256': delivery.get('sha256', '<DELIVERY_JSON_SHA256>'),
        'hd_video_opened': None,
        'hd_has_titles_and_captions': None,
        'external_srt_sync': None,
        'evidence': '<FILL_HD_PLAYBACK_AND_SRT_SYNC_EVIDENCE>',
    }


def build_review_template(stage, target_path, items, *, state=None):
    """Build a pre-bound review JSON template for the given stage, or None if not applicable."""
    binding = (state or {}).get('binding') or {}
    handoff_id = binding.get('handoff_id', '<HANDOFF_ID>')
    handoff = _load_existing(binding['handoff']) if binding.get('handoff') else None

    if stage == '5.1_alignment' and Path(target_path).name == 'alignment-review.json':
        return _alignment_template(handoff_id, items)
    if stage == '5.2_source_reference' and Path(target_path).name == 'field-audio.json':
        request, = items
        return {'handoff_id': request['handoff_id'], 'marker_axes': request['marker_axes'],
                'scans': {row['id']: {'media': row['media'], 'frames': row['frames'],
                                     'method': '', 'evidence': '', 'includes_overlapping_speech': False,
                                     'candidates': []} for row in request['scans']}}
    if stage == '5.2_source_reference' and Path(target_path).name == 'source-reference.json':
        if any(row['id'] == 'source-audio-markers' for row in items):
            return None
        return _source_reference_template(handoff_id, items, handoff=handoff)
    if stage == '5.2_assembly' and Path(target_path).name == 'review.json':
        return _scene_review_template(target_path, items)
    if stage in ('5.10_a1_volume','5.3_volume') and Path(target_path).name == 'volume.json':
        fp, _ = _latest_stage_snapshot_fingerprint(state, (('5.9_final_caption_gaps',) if stage=='5.10_a1_volume' else ('5.2_assembly',)))
        return _volume_template(handoff_id, fp, target_path, items)
    if stage == '5.7_restore':
        fp, _ = _latest_stage_snapshot_fingerprint(state, ('5.2_assembly',))
        return _restore_template(handoff_id, fp, items)
    if stage == '5.5_5.6_silence':
        if Path(target_path).name == 'silence-approval.json':
            return None
        fp, _ = _latest_stage_snapshot_fingerprint(state, ('5.7_restore', '5.2_assembly'))
        return _protection_template(handoff_id, fp, items)
    if stage == '5.8_cuts':
        fp, _ = _latest_stage_snapshot_fingerprint(state, ('5.5_5.6_silence', '5.7_restore'))
        return _cuts_template(handoff_id, fp, items)
    if stage == '5.8_finishing':
        fp, _ = _latest_stage_snapshot_fingerprint(state, ('5.8_cuts',))
        return _finishing_template(handoff_id, fp, items)
    if stage == '5.8_final_short_scan':
        fp, _ = _latest_stage_snapshot_fingerprint(state, ('5.8_finishing',))
        return _short_shots_template(handoff_id, fp, items)
    if stage == '5.9_subtitle_timing':
        fp, _ = _latest_stage_snapshot_fingerprint(state, ('5.8_finishing',))
        return _subtitles_template(handoff_id, fp, items)
    if stage == '5.11_5.12_overlays':
        fp, snap = _latest_stage_snapshot_fingerprint(state, ('5.10_a1_volume', '5.9_final_caption_gaps', '5.9_subtitle_timing'))
        return _titles_template(handoff_id, fp, items, snapshot=snap)
    if stage == 'pre_render_approval' and Path(target_path).name == 'export-approval.json':
        return _export_approval_template(handoff_id, items)
    if stage == '6.3_acceptance':
        fp, _ = _latest_stage_snapshot_fingerprint(state, ('5.11_5.12_overlays', '5.9_final_caption_gaps'))
        return _delivery_playback_template(handoff_id, fp, items)
    return None
