"""Operator commands for the shared batch service."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from marketsrecon import batch
from marketsrecon.batch_plan import API_MODEL_STAGES, DEFAULT_OUTPUTS, BatchError, ModelSettings, access_in_use
from marketsrecon.batch_workers import DEFAULT_WORKERS
from marketsrecon.llm import DEFAULT_CODEX_MODEL, Runner
from marketsrecon.model_access import ACCESS_MODES, REQUEST_MODES, SUBSCRIPTION
from marketsrecon.recording import jsonable
from marketsrecon.summary_plan import API_MODEL_STAGES as SUMMARY_API_MODEL_STAGES
from marketsrecon.summary_plan import SUMMARY_STAGES, default_digest_settings


# Last selected summary stage -> the stages the summary plan runs.
SUMMARY_THROUGH = {
    "digests": SUMMARY_STAGES[:1],
    "firm-pages": SUMMARY_STAGES[:2],
    "binder": SUMMARY_STAGES,
}


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _workers_option() -> argparse.ArgumentParser:
    workers = argparse.ArgumentParser(add_help=False)
    workers.add_argument(
        "--workers", type=_positive_int, default=DEFAULT_WORKERS, metavar="N",
        help=f"run up to N items at once in separate worker processes; 1 runs one at a time "
        f"in this process (default: {DEFAULT_WORKERS})",
    )
    return workers


def _api_model(value: str) -> tuple[str, str]:
    stage, separator, model_id = value.partition("=")
    if not separator or not stage.strip() or not model_id.strip():
        raise argparse.ArgumentTypeError("must be STAGE=MODEL_ID")
    return stage.strip(), model_id.strip()


def _access_options(stages: tuple[str, ...], *families: str) -> argparse.ArgumentParser:
    access = argparse.ArgumentParser(add_help=False)
    access.add_argument("--request-mode", choices=REQUEST_MODES, default="baseline",
                        help="freeze baseline (default) or optimized model requests")
    for family in families:
        access.add_argument(
            f"--{family.lower()}-access", choices=ACCESS_MODES, default=SUBSCRIPTION,
            help=f"how {family} steps reach their models: the subscription CLI or the provider API "
            f"(default: {SUBSCRIPTION})",
        )
    access.add_argument(
        "--api-model", type=_api_model, action="append", default=[], metavar="STAGE=MODEL_ID",
        help=f"provider model ID for one API-mode stage; repeat per stage. Stages: {', '.join(stages)}",
    )
    return access


def _api_models(args: argparse.Namespace) -> dict[str, str]:
    models = dict(args.api_model)
    if len(models) != len(args.api_model):
        raise BatchError("Give each stage at most one --api-model")
    return models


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
    workers = _workers_option()
    rounds = argparse.ArgumentParser(add_help=False)
    rounds.add_argument(
        "--documents-per-round", type=_positive_int, default=None, metavar="N",
        help="run one round of at most N documents, then pause; run resume with the same option for the next "
        "round. Results are reconciled once, after the last round (default: no rounds)",
    )

    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser(
        "plan", parents=[job, sources, _access_options(tuple(API_MODEL_STAGES), "Claude", "GPT")],
        help="freeze and preview a batch offline",
    )
    plan.add_argument("--group-notes", type=Path, help="UTF-8 notes with a verified grouping receipt")
    plan.add_argument("--reconcile-only", action="store_true", help="publish results without spreadsheet exports")
    group = commands.add_parser("group", help="preview or resolve companion notes before planning")
    grouping_commands = group.add_subparsers(dest="group_command", required=True)
    preview = grouping_commands.add_parser("preview", parents=[job, sources], help="freeze a grouping request offline")
    preview.add_argument("--group-notes", type=Path, required=True, help="UTF-8 companion group notes")
    resolve = grouping_commands.add_parser("resolve", parents=[job, approval], help="resolve the approved request")
    resolve.add_argument("--request-sha256", required=True, help="exact request hash from the grouping preview")
    commands.add_parser("start", parents=[job, approval, workers, rounds], help="run an approved queued batch")
    commands.add_parser("status", parents=[job], help="inspect verified progress offline")
    commands.add_parser("resume", parents=[job, approval, workers, rounds], help="continue an approved frozen batch")
    _add_summary_commands(commands, job)
    return parser


def _add_summary_commands(commands: argparse._SubParsersAction, job: argparse.ArgumentParser) -> None:
    summary_id = argparse.ArgumentParser(add_help=False)
    summary_id.add_argument("--summary", required=True, help="summary ID: lowercase letters, digits and hyphens")
    approval = argparse.ArgumentParser(add_help=False)
    approval.add_argument("--authorization", type=Path, help="owner authorization JSON file for this summary plan")
    workers = _workers_option()

    summary = commands.add_parser(
        "summary", help="plan, run, inspect, and resume summaries of a completed batch",
        description="Produce digests, firm pages, and the Word binder from a completed batch's results.",
    )
    summary_commands = summary.add_subparsers(dest="summary_command", required=True)
    plan = summary_commands.add_parser(
        "plan", parents=[job, summary_id, _access_options(tuple(SUMMARY_API_MODEL_STAGES), "Claude")],
        help="freeze and preview a summary plan offline",
    )
    plan.add_argument(
        "--through", choices=tuple(SUMMARY_THROUGH), default="binder",
        help="last stage to run: digests, firm pages, or the binder (default: binder)",
    )
    plan.add_argument("--digest-gpt", choices=ACCESS_MODES,
                      help="use GPT for verified Markdown digests in optimized mode, via the selected route")
    plan.add_argument("--title", help="binder title; requires the binder stage")
    plan.add_argument(
        "--format-markdown", action=argparse.BooleanOptionalAction, default=None,
        help="format nested bullets, subheadings, and code spans in the binder "
        "(default: on with the binder stage); requesting it requires the binder stage",
    )
    summary_commands.add_parser(
        "start", parents=[job, summary_id, approval, workers], help="run an approved queued summary plan",
    )
    summary_commands.add_parser("status", parents=[job, summary_id], help="inspect verified summary progress offline")
    summary_commands.add_parser(
        "resume", parents=[job, summary_id, approval, workers], help="continue an approved summary plan",
    )


def _execute_summary(args: argparse.Namespace, runner: Runner | None) -> dict:
    if args.summary_command == "plan":
        digest = None
        if args.digest_gpt:
            if args.request_mode != "optimized":
                raise BatchError("GPT document summaries require --request-mode optimized and native Markdown")
            digest = ModelSettings("codex", DEFAULT_CODEX_MODEL, default_digest_settings().effort)
        plan = batch.plan_summary(
            args.job_dir, args.summary, stages=SUMMARY_THROUGH[args.through],
            title=args.title, format_markdown=args.format_markdown,
            digest=digest, gpt_access=args.digest_gpt or SUBSCRIPTION, request_mode=args.request_mode,
            claude_access=args.claude_access, api_models=_api_models(args),
        )
        return {"summary_plan_sha256": plan.sha256, **jsonable(plan), "model_access": access_in_use(plan.model_access)}

    if args.summary_command == "status":
        progress = batch.summary_status(args.job_dir, args.summary)
    else:
        authorization = batch.SummaryAuthorization.load(args.authorization) if args.authorization else None
        operation = batch.start_summary if args.summary_command == "start" else batch.resume_summary
        progress = operation(args.job_dir, args.summary, authorization, runner=runner, workers=args.workers)

    return {
        "state": progress.state,
        "selected_stages": progress.plan.stages,
        "stages": progress.stages,
        "items": progress.items,
        "attempts": progress.attempts,
        "completed_stages": progress.completed_stages,
        "outputs": progress.outputs,
        "binding_error": progress.binding_error,
        "calls_used": progress.calls_used,
        "call_limit": progress.call_limit,
        "calls_remaining": progress.calls_remaining,
        "workers": progress.workers,
        "model_access": access_in_use(progress.plan.model_access),
        "usage": progress.usage,
    }


def _execute(args: argparse.Namespace, runner: Runner | None) -> dict:
    if args.command == "summary":
        return _execute_summary(args, runner)

    if args.command == "group":
        if args.group_command == "preview":
            request = batch.preview_grouping(args.job_dir, args.sources, args.group_notes)
            return {"request_sha256": request.sha256, **jsonable(request)}
        authorization = batch.GroupingAuthorization.load(args.authorization) if args.authorization else None
        binding = batch.resolve_grouping(args.job_dir, args.request_sha256, authorization, runner=runner)
        return jsonable(binding)

    if args.command == "plan":
        outputs = ("reconcile",) if args.reconcile_only else DEFAULT_OUTPUTS
        plan = batch.plan(args.sources, args.job_dir, notes_path=args.group_notes, outputs=outputs,
                          request_mode=args.request_mode,
                          claude_access=args.claude_access, gpt_access=args.gpt_access, api_models=_api_models(args))
        return {"plan_sha256": plan.sha256, **jsonable(plan), "model_access": access_in_use(plan.model_access)}

    if args.command == "status":
        progress = batch.status(args.job_dir)
    else:
        authorization = batch.BatchAuthorization.load(args.authorization) if args.authorization else None
        operation = batch.start if args.command == "start" else batch.resume
        progress = operation(args.job_dir, authorization, runner=runner, workers=args.workers,
                             round_size=args.documents_per_round)

    return {
        "state": progress.state,
        "sources": progress.sources,
        "attempts": progress.attempts,
        "selected_outputs": progress.plan.outputs if progress.plan is not None else (),
        "completed_outputs": progress.completed_outputs,
        "calls_used": progress.calls_used,
        "call_limit": progress.call_limit,
        "calls_remaining": progress.calls_remaining,
        "workers": progress.workers,
        "model_access": access_in_use(progress.plan.model_access) if progress.plan is not None else None,
        "usage": progress.usage,
    }


def main(argv: list[str] | None = None, *, runner: Runner | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = _execute(args, runner)
    except (BatchError, OSError) as exc:
        label = "Summary" if args.command == "summary" else "Batch"
        print(f"{label} error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        label = "Summary" if args.command == "summary" else "Batch"
        print(f"{label} operation interrupted.", file=sys.stderr)
        return 130
    print(json.dumps(jsonable(payload), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
