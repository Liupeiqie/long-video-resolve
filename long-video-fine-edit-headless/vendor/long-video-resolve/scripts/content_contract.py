"""Authoritative, standalone RC19 content contracts. Pure stdlib; no profile files required.

Formal fields are parsed strictly. Filename inference is deliberately a separate API.
Routes bind policy and source identities, never machine paths or scheduling choices.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

POLICY_VERSION = '20261211-content-contract-v1'
VALID_CATEGORIES = ('speech', 'qa', 'course')
SUBPROFILES_BY_CATEGORY = {
    'speech': ('speech.interpreted', 'speech.hosted_direct', 'speech.solo_direct'),
    'qa': ('qa.interpreted', 'qa.direct_dialogue', 'qa.card_reading'),
    'course': ('course.standard', 'course.ppt_heavy'),
}
ALL_SUBPROFILES = tuple(s for group in SUBPROFILES_BY_CATEGORY.values() for s in group)


def canonical_category(raw):
    """Parse a formal classification token, never a title substring."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().casefold()
    aliases = {'speech': 'speech', 'lecture': 'speech', '演讲': 'speech', '讲座': 'speech',
               '公开演讲': 'speech', '大学演讲': 'speech', '开示演讲': 'speech',
               'qa': 'qa', 'q&a': 'qa', '问答': 'qa', '现场问答': 'qa', '答疑': 'qa', '互动问答': 'qa',
               'course': 'course', 'class': 'course', '课程': 'course', '系统课': 'course',
               '系统课程': 'course', '讲课': 'course', '经堂课': 'course'}
    numbered = re.fullmatch(r'(演讲|问答|课程)[ _-]*(?:第)?\d+[课讲集]?', text)
    if numbered:
        text = numbered[1]
    if re.fullmatch(r'第\d+课', text):
        return 'course'
    return aliases.get(text)


def classify_filename_category(title):
    """A candidate only: explicit mixed titles must be confirmed; unnamed defaults to course."""
    text = str(title or '')
    qa = bool(re.search(r'问答|答疑|\bQ&A\b|\bQA\b', text, re.I))
    speech = bool(re.search(r'演讲|讲座|\bspeech\b|\blecture\b', text, re.I))
    return 'ambiguous_mixed' if qa and speech else 'qa' if qa else 'speech' if speech else 'course'


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


_SCOPES = ('full_interpretation_and_packaging', 'edges_and_unsubtitled_gaps', 'edges_and_long_silence',
           'qa_asymmetric_interpretation_and_mic_gaps', 'edges_and_mic_gaps', 'edges_and_card_pause',
           'edges_and_anomaly_silence_only', 'edges_and_anomaly_silence_only')
_BASE_CUT_PURPOSES = ('empty_intro', 'packaged_intro', 'chapter_card', 'source_fade', 'extract_insert',
                      'subtitle_silent_tail', 'subtitle_silent_head', 'subtitle_gap_cleanup',
                      'nonsemantic_filler', 'automatic_short_shot')
_EXTRA_CUT_PURPOSES = {
    'speech.interpreted': ('repeat_interpretation', 'interpretation_coordination', 'post_lecture_tail', 'long_silence'),
    'qa.interpreted': ('repeat_interpretation', 'interpretation_coordination', 'post_lecture_tail', 'mic_gap'),
    'speech.hosted_direct': (), 'speech.solo_direct': ('long_silence',),
    'qa.direct_dialogue': ('mic_gap',), 'qa.card_reading': ('card_pause',),
    'course.standard': ('anomaly_silence',), 'course.ppt_heavy': ('anomaly_silence',),
}
CONTENT_CONTRACTS = {}
for _sp, _scope in zip(ALL_SUBPROFILES, _SCOPES):
    _interpreted = _sp.endswith('.interpreted')
    _stages = ['intake', 'stage1', 'stage2', *(['stage3'] if _interpreted else []), 'stage4', 'stage5', 'stage6', 'delivery']
    _policy = {
        'video_category': _sp.split('.')[0], 'video_subprofile': _sp,
        'interpretation_policy': 'present' if _interpreted else 'absent',
        'allowed_stages': _stages, 'required_stages': list(_stages),
        'cut_scope': _scope, 'allow_interpretation_cuts': _interpreted,
        'allowed_cut_purposes': list(_BASE_CUT_PURPOSES + _EXTRA_CUT_PURPOSES[_sp]),
        'stage4_sample_interval_s': 10.0 if _sp == 'course.ppt_heavy' else 15.0,
        'qa_section_mode': 'card_reading' if _sp == 'qa.card_reading' else 'dialogue' if _sp.startswith('qa.') else 'disabled',
        'axis03_policy': 'inserts_and_interpretation_audience' if _interpreted else 'inserts_only',
        'policy_version': POLICY_VERSION,
    }
    CONTENT_CONTRACTS[_sp] = {**_policy, 'policy_digest': _digest(_policy)}


def validate_content_fields(video_category=None, video_subprofile=None, content=None, interpretation=None, *, course=None):
    declarations = []
    for name, value in (('video_category', video_category), ('content', content)):
        if value is not None and value != '':
            cat = canonical_category(value)
            if cat is None:
                raise ValueError(f'{name} is not an explicit category: {value!r}; 补分类')
            declarations.append(cat)
    # `course` historically holds either a category token or a free-form course title.
    if canonical_category(course):
        declarations.append(canonical_category(course))
    if video_subprofile:
        if video_subprofile not in CONTENT_CONTRACTS:
            raise ValueError(f'Unknown video_subprofile: {video_subprofile!r}')
        declarations.append(video_subprofile.split('.')[0])
    if len(set(declarations)) > 1:
        raise ValueError('Conflicting content/video_category/video_subprofile fields')
    if interpretation not in (None, '', 'unknown', 'present', 'absent'):
        raise ValueError(f'Invalid interpretation: {interpretation!r}')
    cat = declarations[0] if declarations else None
    if cat is None:
        raise ValueError('Missing explicit content classification; 补分类后续跑')
    if not video_subprofile:
        if cat == 'course':
            video_subprofile = 'course.standard'
        else:
            if interpretation in (None, '', 'unknown'):
                raise ValueError('Missing interpretation evidence for legacy speech/qa; 补分类')
            video_subprofile = (f'{cat}.interpreted' if interpretation == 'present' else
                                'qa.direct_dialogue' if cat == 'qa' else 'speech.hosted_direct')
    policy = CONTENT_CONTRACTS[video_subprofile]
    actual = policy['interpretation_policy']
    if interpretation in ('present', 'absent') and interpretation != actual:
        raise ValueError(f'interpretation={interpretation} conflicts with {video_subprofile} ({actual})')
    return {'video_category': cat, 'video_subprofile': video_subprofile, 'interpretation': actual}


def build_content_route(video_category=None, video_subprofile=None, content=None, interpretation=None, *,
                        decision_source='explicit_fields', source_video_sha256=None, srt_sha256=None, course=None):
    for name, value in (('source_video_sha256', source_video_sha256), ('srt_sha256', srt_sha256)):
        if value is not None and (not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value)):
            raise ValueError('Invalid source digest: ' + name)
    fields = validate_content_fields(video_category, video_subprofile, content, interpretation, course=course)
    if not isinstance(decision_source, str) or not decision_source.strip():
        raise ValueError('content_route requires decision_source')
    policy = CONTENT_CONTRACTS[fields['video_subprofile']]
    return {'schema': 'content-route-v1', **fields, 'decision_source': decision_source,
            'source_video_sha256': source_video_sha256, 'srt_sha256': srt_sha256,
            **deepcopy(policy), 'stage_permissions': {s: s in policy['allowed_stages'] for s in
                                                      ('intake', 'stage1', 'stage2', 'stage3', 'stage4', 'stage5', 'stage6', 'delivery')}}


def resolve_content_route(document, *, required=True, **overrides):
    """Validate an immutable route and every redundant field. Legacy reads may stay unclassified.

    Production callers persist the compatibility route only after source hashes are verified.
    `required=False` permits missing legacy classification, never inconsistent declarations.
    """
    if isinstance(document, (str, Path)):
        document = json.loads(Path(document).read_text(encoding='utf-8-sig'))
    doc = dict(document or {})
    locked = doc.get('content_route')
    if locked is not None and not isinstance(locked, dict):
        raise ValueError('Invalid content_route')
    if doc.get('subprofile'):
        if doc.get('video_subprofile') and doc['video_subprofile'] != doc['subprofile']:
            raise ValueError('Conflicting subprofile aliases')
        doc['video_subprofile'] = doc['subprofile']
    base = locked or {}
    args = {k: doc.get(k, base.get(k)) for k in ('video_category', 'video_subprofile', 'content', 'interpretation', 'course')}
    for k, v in overrides.items():
        if v is not None and v != 'unknown':
            if args.get(k) not in (None, '', 'unknown'):
                previous = args[k]
                same = (canonical_category(previous) == canonical_category(v)) if k == 'video_category' else previous == v
                if not same:
                    raise ValueError(f'Classification override conflicts with existing manifest: {k}')
            args[k] = v
    if not locked and not any(args.get(k) for k in ('video_category', 'video_subprofile', 'content')) and not canonical_category(args.get('course')):
        if not required:
            return None
    if not locked and not required and not args.get('video_subprofile') and args.get('interpretation') in (None, '', 'unknown') and canonical_category(args.get('video_category') or args.get('content') or args.get('course')) != 'course':
        validate_content_fields(**{**args, 'interpretation': 'present'})
        return None
    result = build_content_route(**args, decision_source=base.get('decision_source', 'legacy_consistent_fields'),
                                 source_video_sha256=doc.get('source_video_sha256', base.get('source_video_sha256')),
                                 srt_sha256=doc.get('srt_sha256', base.get('srt_sha256')))
    if locked is not None and result != locked:
        raise ValueError('content_route policy/source/field mismatch; reclassification requires fresh evidence')
    return result


def require_stage_allowed(route, stage_name):
    route = resolve_content_route({'content_route': route})
    stage = {'stage3-recut': 'stage3', 'stage3_gate': 'stage3', 'residual': 'stage3',
             'residual_review': 'stage3', 'residual_candidates': 'stage3', 'residual_evidence': 'stage3',
             'decisions': 'stage2', 'anchors': 'stage4', 'anchor_plan': 'stage4', 'stage2-followups': 'stage2',
             'rough_delivery': 'delivery'}.get(stage_name, stage_name)
    if not route['stage_permissions'].get(stage, False):
        raise ValueError(f'{route["video_subprofile"]} forbids {stage_name}')
    return route


_INTERPRETATION_PURPOSES = frozenset(('repeat_interpretation', 'interpretation_coordination', 'post_lecture_tail'))


def require_cut_purpose_allowed(route, purpose):
    route = resolve_content_route({'content_route': route})
    if purpose in _INTERPRETATION_PURPOSES and not route['allow_interpretation_cuts']:
        raise ValueError(f'{route["cut_scope"]} forbids {purpose}')
    if purpose not in route['allowed_cut_purposes']:
        raise ValueError(f'{route["cut_scope"]} forbids cut purpose {purpose!r}')
    return route


def validate_edit_contract(route, edit):
    """Called before writing decisions/edit/axis03, including direct compiler entry points."""
    if route is None:
        return
    if edit.get('content_route') and edit['content_route'] != route:
        raise ValueError('Edit content_route conflicts with manifest')
    for row in (edit.get('turns') or edit.get('cuts') or []):
        if row.get('action') in ('delete', 'trim', 'remove') or 'action' not in row:
            require_cut_purpose_allowed(route, row.get('purpose') or row.get('kind'))
    if not route['allow_interpretation_cuts']:
        if edit.get('confirmed_interpretation_ranges'):
            raise ValueError('No-interpretation route forbids confirmed_interpretation_ranges')
        for row in edit.get('turns') or []:
            if row.get('role_confirmed') and ('interpreter' in (row.get('actual_speakers') or []) or row.get('speaker') == 'interpreter'):
                raise ValueError('No-interpretation route contains confirmed interpreter turn')


def semantic_version_key(document, version_key):
    route = resolve_content_route(document, required=False)
    return f'{version_key}:policy:{route["policy_digest"]}' if route else version_key


def require_observation_policy(document, observation):
    """Locked projects reject semantic observations recorded under another classification."""
    if document.get('content_route'):
        route = resolve_content_route(document)
        if f":policy:{route['policy_digest']}" not in str(observation.get('version_key') or ''):
            raise ValueError('Stale semantic observation policy_digest; re-observe current content_route')
    return observation


def require_matching_route(document, artifact):
    if document.get('content_route'):
        route = resolve_content_route(document)
        if artifact.get('content_route') != route:
            raise ValueError('Stale artifact content_route; recompile under current policy_digest')
    return artifact


def scene_source_binding(manifest):
    return {'source': manifest.get('source'), 'source_video_sha256': manifest.get('source_video_sha256'),
            'srt_sha256': manifest.get('srt_sha256')}


def require_production_route(document):
    """Mutation CLIs require a lock; Runner provides source-verified legacy migration."""
    if isinstance(document, (str, Path)):
        document = json.loads(Path(document).read_text(encoding='utf-8-sig'))
    if not document.get('content_route'):
        raise ValueError('Missing locked content_route; run course_runner.py with explicit category/subprofile/interpretation to migrate same-source legacy project')
    route = resolve_content_route(document)
    if not route.get('source_video_sha256') or not route.get('srt_sha256'):
        raise ValueError('Production content_route requires source_video_sha256 and srt_sha256')
    return route
