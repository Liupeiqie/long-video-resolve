#!/usr/bin/env python3
"""Thin compatibility shim for active review_packager entrypoints (probe-intake, scenes, route).

Legacy v1 single-card packager/compiler commands (decisions, residual, anchors, picture,
finish, languages, register-clip) were archived to legacy/v1-adapter/ and replaced by the
v2 deterministic pipeline (local_acoustics.py, boundary_adjudicator.py, subscription_runner.py,
api_batch_runner.py, deterministic_compiler.py, joins_evidence.py).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from intake_probe import probe_intake
from scene_packager import package_scenes, render_contact_sheet, _update_registry, _write_compact_json
from stage_router import PENDING_REPORTS, STAGE_ROUTING, route_request

RETIRED_V1_SUBCOMMANDS = ('decisions', 'residual', 'anchors', 'picture', 'finish', 'languages', 'register-clip')


def _reject_v1(cmd: str) -> int:
    msg = (
        f"Legacy v1 subcommand 'review_packager.py {cmd}' has been retired and archived to "
        "legacy/v1-adapter/. Use the v2 deterministic pipeline instead "
        "(see references/headless-commands.md and prompts/stage-map.json)."
    )
    print(msg, file=sys.stderr)
    return 2


def main(argv=None):
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] in RETIRED_V1_SUBCOMMANDS:
        raise SystemExit(_reject_v1(args_list[0]))

    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)

    a = sub.add_parser('scenes', help='Delegate to scene_packager.py')
    a.add_argument('--course', type=Path, required=True)
    a.add_argument('--run', type=Path, required=True)
    a.add_argument('--shots-per-sheet', type=int, default=16)
    a.add_argument('--cuts-per-sheet', type=int, default=4)

    pi = sub.add_parser('probe-intake', help='Delegate to intake_probe.py')
    pi.add_argument('--video', type=Path, required=True)
    pi.add_argument('--srt', type=Path, required=True)
    pi.add_argument('--out-dir', type=Path, required=True)
    pi.add_argument('--asr-model', default='auto')
    pi.add_argument('--sample-seconds', type=float, default=12.0)

    rt = sub.add_parser('route', help='Delegate to stage_router.py')
    rt.add_argument('--stage')
    rt.add_argument('--request', type=Path)
    rt.add_argument('--pending-report', type=Path)
    rt.add_argument('--course', type=Path)
    rt.add_argument('--run', type=Path)
    rt.add_argument('--no-interpretation', action='store_true')

    ns = p.parse_args(args_list)
    if ns.cmd == 'scenes':
        res = package_scenes(ns.course, ns.run, shots_per_sheet=ns.shots_per_sheet, cuts_per_sheet=ns.cuts_per_sheet)
    elif ns.cmd == 'probe-intake':
        res = probe_intake(ns.video, ns.srt, ns.out_dir, asr_model=ns.asr_model, sample_seconds=ns.sample_seconds)
    elif ns.cmd == 'route':
        res = route_request(
            ns.stage, ns.request, pending_report=ns.pending_report,
            course=ns.course, run=ns.run, no_interpretation=ns.no_interpretation,
        )
    else:
        raise SystemExit(_reject_v1(str(ns.cmd)))
    print(json.dumps(res, ensure_ascii=False, indent=2))


__all__ = [
    'PENDING_REPORTS',
    'RETIRED_V1_SUBCOMMANDS',
    'STAGE_ROUTING',
    '_update_registry',
    '_write_compact_json',
    'main',
    'package_scenes',
    'probe_intake',
    'render_contact_sheet',
    'route_request',
]


if __name__ == '__main__':
    from observability import traced_cli
    traced_cli(main, 'review_packager.py')
