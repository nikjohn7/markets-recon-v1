"""Operator commands for the shared batch service."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from marketsrecon import batch
from marketsrecon.batch_plan import DEFAULT_OUTPUTS, BatchError
from marketsrecon.llm import Runner
from marketsrecon.recording import jsonable


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m marketsrecon.batch_cli",
        description="Plan, run, inspect, and resume a private batch.",
    )
    job = argparse.ArgumentParser(add_help=False)
    job.add_argument("--job-dir", type=Path, required=True, help="private job directory outside the checkout")
    sources = argparse.ArgumentParser(add_help=False)
    sources.add_argument("--sources", type=Path, required=True, help="source CSV with local Markdown paths")
    approval = argparse.ArgumentParser(add_help=False)
    approval.add_argument("--authorization", type=Path, help="owner authorization JSON file required for dispatch")

    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", parents=[job, sources], help="freeze and preview a batch offline")
    plan.add_argument("--group-notes", type=Path, help="UTF-8 notes with a verified grouping receipt")
    plan.add_argument("--reconcile-only", action="store_true", help="publish results without spreadsheet exports")
    group = commands.add_parser("group", help="preview or resolve companion notes before planning")
    grouping_commands = group.add_subparsers(dest="group_command", required=True)
    preview = grouping_commands.add_parser("preview", parents=[job, sources], help="freeze a grouping request offline")
    preview.add_argument("--group-notes", type=Path, required=True, help="UTF-8 companion group notes")
    resolve = grouping_commands.add_parser("resolve", parents=[job, approval], help="resolve the approved request")
    resolve.add_argument("--request-sha256", required=True, help="exact request hash from the grouping preview")
    commands.add_parser("start", parents=[job, approval], help="run an approved queued batch")
    commands.add_parser("status", parents=[job], help="inspect verified progress offline")
    commands.add_parser("resume", parents=[job, approval], help="continue an approved frozen batch")
    return parser


def _execute(args: argparse.Namespace, runner: Runner | None) -> dict:
    if args.command == "group":
        if args.group_command == "preview":
            request = batch.preview_grouping(args.job_dir, args.sources, args.group_notes)
            return {"request_sha256": request.sha256, **jsonable(request)}
        authorization = batch.GroupingAuthorization.load(args.authorization) if args.authorization else None
        binding = batch.resolve_grouping(args.job_dir, args.request_sha256, authorization, runner=runner)
        return jsonable(binding)

    if args.command == "plan":
        outputs = ("reconcile",) if args.reconcile_only else DEFAULT_OUTPUTS
        plan = batch.plan(args.sources, args.job_dir, notes_path=args.group_notes, outputs=outputs)
        return {"plan_sha256": plan.sha256, **jsonable(plan)}

    if args.command == "status":
        progress = batch.status(args.job_dir)
    else:
        authorization = batch.BatchAuthorization.load(args.authorization) if args.authorization else None
        operation = batch.start if args.command == "start" else batch.resume
        progress = operation(args.job_dir, authorization, runner=runner)

    return {
        "state": progress.state,
        "sources": progress.sources,
        "attempts": progress.attempts,
        "selected_outputs": progress.plan.outputs if progress.plan is not None else (),
        "completed_outputs": progress.completed_outputs,
        "calls_used": progress.calls_used,
        "call_limit": progress.call_limit,
        "calls_remaining": progress.calls_remaining,
    }


def main(argv: list[str] | None = None, *, runner: Runner | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = _execute(args, runner)
    except (BatchError, OSError) as exc:
        print(f"Batch error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Batch operation interrupted.", file=sys.stderr)
        return 130
    print(json.dumps(jsonable(payload), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
