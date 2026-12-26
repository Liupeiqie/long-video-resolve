#!/usr/bin/env python3
"""Lightweight v2 stage router for course_runner.py (replaces legacy v1 review_compiler routing)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from course_plan import load, require

STAGE_ROUTING = {
    'scenes': {
        'v2_stage': 'stage1',
        'packager_stage': 'scenes',
        'compiler_stage': 'scenes',
        'prompt': 'references/headless-commands.md',
        'prompt_version': 'scenes-v2.1',
        'packet': 'packets/scenes-packet.json',
        'native_output': 'reviews/scenes.json',
    },
    'languages': {
        'v2_stage': 'intake',
        'packager_stage': 'probe-intake',
        'compiler_stage': 'languages',
        'prompt': 'references/headless-commands.md',
        'prompt_version': 'languages-v2.1',
        'packet': 'intake-probe.json',
        'native_output': 'reviews/languages.json',
    },
    'decisions': {
        'v2_stage': 'stage2',
        'packager_stage': 'stage2',
        'compiler_stage': 'decisions',
        'prompt': 'references/headless-commands.md',
        'prompt_version': 'decisions-v2.1',
        'packet': 'evidence/perception/plan.json',
        'native_output': 'reviews/decisions.json',
    },
    'residual_review': {
        'v2_stage': 'stage3',
        'packager_stage': 'stage3',
        'compiler_stage': 'residual',
        'prompt': 'references/headless-commands.md',
        'prompt_version': 'residual-v2.1',
        'packet': 'evidence/residual/residual-plan.json',
        'native_output': 'reviews/residual.json',
    },
    'anchor_plan': {
        'v2_stage': 'stage4',
        'packager_stage': 'stage4',
        'compiler_stage': 'anchors',
        'prompt': 'references/headless-commands.md',
        'prompt_version': 'anchors-v2.1',
        'packet': 'evidence/anchors/visual-browse-plan.json',
        'native_output': 'reviews/anchors.json',
    },
    'picture_plan': {
        'v2_stage': 'stage5',
        'packager_stage': 'picture',
        'compiler_stage': 'picture',
        'prompt': 'references/headless-commands.md',
        'prompt_version': 'picture-v2.1',
        'packet': 'short-picture-pending.json',
        'native_output': 'reviews/picture.json',
    },
    'finish_check': {
        'v2_stage': 'stage6',
        'packager_stage': 'stage6',
        'compiler_stage': 'finish',
        'prompt': 'references/headless-commands.md',
        'prompt_version': 'finish-v2.1',
        'packet': 'evidence/join-review/manifest.json',
        'native_output': 'reviews/finish.json',
    },
}

PENDING_REPORTS = {
    'decisions': 'gap-pending.json',
    'residual_review': 'residual-report.json',
    'picture_plan': 'short-picture-pending.json',
    'anchor_plan': 'anchor-insert-pending.json',
}


def _build_route_step(target_stage, *, course=None, run=None, note='', python_executable=None, no_interpretation=False):
    require(target_stage in STAGE_ROUTING, f'Unknown review stage: {target_stage!r}')
    if course and target_stage == 'residual_review':
        from content_contract import resolve_content_route, require_stage_allowed
        route = resolve_content_route(load(course), required=False)
        if route:
            require_stage_allowed(route, 'stage3')
    info = dict(STAGE_ROUTING[target_stage])
    skill_root = Path(__file__).resolve().parent.parent
    scripts_dir = Path(__file__).resolve().parent
    py_exe = str(python_executable or sys.executable)
    info['stage'] = target_stage
    info['python'] = py_exe
    info['prompt_path'] = str((skill_root / info['prompt']).resolve())
    if note:
        info['note'] = note
    if course and run:
        c_str = str(Path(course).resolve())
        r_str = str(Path(run).resolve())
        info['packet_path'] = str(Path(run).resolve() / info['packet'])
        info['native_output_path'] = str(Path(run).resolve() / info['native_output'])
        if target_stage == 'scenes':
            info['packager_argv'] = [py_exe, str(scripts_dir / 'scene_packager.py'), '--course', c_str, '--run', r_str]
            info['subscription_plan_argv'] = [py_exe, str(scripts_dir / 'subscription_runner.py'), 'plan', '--stage', 'stage1', '--course', c_str, '--run', r_str]
            info['compiler_argv'] = [py_exe, str(scripts_dir / 'deterministic_compiler.py'), 'scenes', '--course', c_str, '--run', r_str]
        elif target_stage == 'decisions':
            info['packager_argv'] = [py_exe, str(scripts_dir / 'boundary_adjudicator.py'), 'plan-perception', '--course', c_str, '--run', r_str]
            info['adjudicate_argv'] = [py_exe, str(scripts_dir / 'boundary_adjudicator.py'), 'adjudicate', '--course', c_str, '--run', r_str]
            info['subscription_plan_argv'] = [py_exe, str(scripts_dir / 'subscription_runner.py'), 'plan', '--stage', 'stage2', '--course', c_str, '--run', r_str]
            # deterministic_compiler.py reads no_interpretation from course.json, not a CLI flag
            info['compiler_argv'] = [py_exe, str(scripts_dir / 'deterministic_compiler.py'), 'decisions', '--course', c_str, '--run', r_str]
        elif target_stage == 'residual_review':
            info['subscription_plan_argv'] = [py_exe, str(scripts_dir / 'subscription_runner.py'), 'plan', '--stage', 'stage3', '--course', c_str, '--run', r_str]
            info['compiler_argv'] = [py_exe, str(scripts_dir / 'deterministic_compiler.py'), 'residual', '--course', c_str, '--run', r_str]
        elif target_stage == 'anchor_plan':
            info['packager_argv'] = [py_exe, str(scripts_dir / 'stage4_visual_coverage.py'), 'browse', '--course', c_str, '--run', r_str]
            info['subscription_plan_argv'] = [py_exe, str(scripts_dir / 'subscription_runner.py'), 'plan', '--stage', 'stage4', '--course', c_str, '--run', r_str]
            info['compiler_argv'] = [py_exe, str(scripts_dir / 'deterministic_compiler.py'), 'anchors', '--course', c_str, '--run', r_str]
        elif target_stage == 'picture_plan':
            info['compiler_argv'] = [py_exe, str(scripts_dir / 'deterministic_compiler.py'), 'picture', '--course', c_str, '--run', r_str]
        elif target_stage == 'finish_check':
            info['packager_argv'] = [py_exe, str(scripts_dir / 'joins_evidence.py'), '--course', c_str, '--run', r_str]
            info['subscription_plan_argv'] = [py_exe, str(scripts_dir / 'subscription_runner.py'), 'plan', '--stage', 'stage6', '--course', c_str, '--run', r_str]
            info['compiler_argv'] = [py_exe, str(scripts_dir / 'deterministic_compiler.py'), 'finish', '--course', c_str, '--run', r_str]
    if info.get('subscription_plan_argv'):
        info['subscription_plan_argv'].extend(['--batch-size', '3'])
        info['perception_dispatch'] = {
            'mode': 'parallel_batches', 'max_concurrency': 4,
            'coordinator_reads_media': False,
            'compact_stdout_default': True,
            'instruction': 'Use audio-capable host workers for independent plan batches (read batches[].job from plan_path/batches_dir; stdout is compact by default, pass --full if full JSON is needed), return task_id/payload JSON only, central record/verify. Never serially load all WAVs into the coordinator. Configured REST API is the fallback; no new credentials or paid provider may be assumed.',
        }
        info['api_batch_argv'] = [py_exe, str(scripts_dir / 'api_batch_runner.py'),
                                  '--max-workers', '4', info['v2_stage'],
                                  '--course', c_str, '--run', r_str]
    return info


def route_request(stage=None, request_path=None, *, pending_report=None, outputs=None,
                  course=None, run=None, python_executable=None, no_interpretation=False):
    """Route strictly on the (stage, pending_report, outputs_needed_from_agent) triple."""
    if course:
        from content_contract import resolve_content_route, require_stage_allowed
        route = resolve_content_route(load(course), required=False)
        if route and stage == 'residual_review':
            require_stage_allowed(route, 'stage3')
        if route:
            no_interpretation = not route['allow_interpretation_cuts']
    out_list = list(outputs or [])
    ev_list = []
    if request_path is not None:
        req = load(Path(request_path).resolve(strict=True))
        stage = stage or req.get('stage')
        out_list = out_list or list(req.get('outputs_needed_from_agent') or [])
        ev_list = list(req.get('evidence') or [])
        if python_executable is None and isinstance(req.get('resume_argv'), list) and req['resume_argv']:
            python_executable = req['resume_argv'][0]
        if pending_report is None and stage in PENDING_REPORTS:
            expected_name = PENDING_REPORTS[stage]
            for ep in ev_list:
                if Path(ep).name == expected_name and Path(ep).is_file():
                    pending_report = Path(ep)
                    break
            if pending_report is None:
                for loc in req.get('frame_locations') or []:
                    rp = loc.get('report')
                    if rp and Path(rp).name == expected_name and Path(rp).is_file():
                        pending_report = Path(rp)
                        break

    if pending_report is None and run and stage in PENDING_REPORTS:
        cand_rep = Path(run).resolve() / PENDING_REPORTS[stage]
        if cand_rep.is_file():
            rep_data = load(cand_rep)
            if any(rep_data.get(k) for k in ('candidates', 'repeat', 'gap_cleanup', 'uncertain', 'initial_pending', 'errors')):
                pending_report = cand_rep

    report_data = load(Path(pending_report)) if pending_report and Path(pending_report).is_file() else None
    out_names = {Path(p).name for p in out_list}
    steps = []
    kw = dict(course=course, run=run, python_executable=python_executable, no_interpretation=no_interpretation)

    if stage == 'decisions':
        lang_needed = (not no_interpretation) and ('languages.json' in out_names)
        if not no_interpretation and not lang_needed and report_data:
            lang_needed = any(c.get('kind') in ('source_language', 'language_conflict', 'language_evidence')
                              for c in report_data.get('candidates', []))
        if not no_interpretation and not lang_needed and run and (Path(run) / 'source-languages.json').is_file():
            lang_needed = bool(load(Path(run) / 'source-languages.json').get('pending'))
        if lang_needed:
            steps.append(_build_route_step('languages', note='Resolve pending source languages before decisions', **kw))
        steps.append(_build_route_step('decisions', note='Resolve gap-pending.json and compile reviews/decisions.json via v2 pipeline' if report_data else '', **kw))
    elif stage == 'residual_review':
        if report_data is not None:
            needs_decisions = ('decisions.json' in out_names
                               or bool(report_data.get('repeat'))
                               or bool(report_data.get('gap_cleanup'))
                               or bool(report_data.get('initial_pending')))
            needs_residual = ('residual.json' in out_names or bool(report_data.get('uncertain')))
            if needs_decisions:
                steps.append(_build_route_step('decisions', note='residual-report.json requires recut -> update reviews/decisions.json', **kw))
            if needs_residual or not needs_decisions:
                steps.append(_build_route_step('residual_review', note='Resolve uncertain residual windows in reviews/residual.json', **kw))
        else:
            steps.append(_build_route_step('residual_review', **kw))
    elif stage == 'picture_plan':
        steps.append(_build_route_step('picture_plan', note='Compile reviews/picture.json via deterministic_compiler.py picture' if report_data else '', **kw))
    elif stage == 'anchor_plan':
        steps.append(_build_route_step('anchor_plan', note='Resolve anchor-insert-pending.json via Stage 4 v2 pipeline' if report_data else '', **kw))
    else:
        steps.append(_build_route_step(stage, **kw))

    primary = dict(steps[0])
    primary['runner_stage'] = stage
    primary['pending_report'] = str(Path(pending_report).resolve()) if pending_report else None
    primary['outputs_requested'] = out_list
    primary['auto_continue'] = True
    primary['requires_user_input'] = False
    primary['recovery_instruction'] = '按 steps 执行局部取证/修复与确定性编译后，直接重跑 resume_argv 续跑，禁止在可修检查失败时停下反问用户“是否继续”。'
    primary['steps'] = steps
    return primary


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--stage')
    p.add_argument('--request', type=Path)
    p.add_argument('--pending-report', type=Path)
    p.add_argument('--course', type=Path)
    p.add_argument('--run', type=Path)
    p.add_argument('--no-interpretation', action='store_true')
    a = p.parse_args(argv)
    res = route_request(
        a.stage, a.request, pending_report=a.pending_report,
        course=a.course, run=a.run, no_interpretation=a.no_interpretation,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'stage_router.py')
