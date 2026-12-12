"""Operator and worker entry points for summary runs over a completed batch.

A summary run is a separate, separately authorized run bound to one
completed batch. It reads the batch's verified records and writes only in
its own summary store, so the batch's reconciled result stays readable and
every sealed batch checkpoint keeps verifying.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from marketsrecon.batch_plan import ACCESS_REFUSED, BatchError, ModelSettings, choose_model_access, engine_hashes
from marketsrecon.batch_store import AttemptRecord, JobBusy, JobStore
from marketsrecon.batch_workers import DEFAULT_WORKERS, latest_workers, validate_workers
from marketsrecon.llm import Runner
from marketsrecon.model_access import SUBSCRIPTION
from marketsrecon.summary_digests import DigestCheckpoint, run_digest_stage, verify_digests
from marketsrecon.summary_dispatch import (
    SummaryAuthorization,
    SummaryDispatch,
    read_summary_authorization,
    read_summary_calls,
)
from marketsrecon.summary_pages import (
    BinderCheckpoint,
    FirmPageCheckpoint,
    run_binder_stage,
    run_firm_page_stage,
    verify_binder,
    verify_firm_pages,
)
from marketsrecon.summary_plan import API_MODEL_STAGES, SUMMARY_STAGES, SummaryPlan, build_summary_plan, validate_stages
from marketsrecon.summary_store import (
    BINDER_STAGE,
    DIGEST_STAGE,
    FIRM_PAGE_STAGE,
    SummaryState,
    SummaryStore,
    SummaryWriter,
    VerifiedBatch,
    read_completed_batch,
    summary_run_guard,
    verify_batch_binding,
)
from marketsrecon.transport_inputs import AccessStop
from marketsrecon.usage import UsageReport
from marketsrecon.usage_report import build_usage_report


__all__ = (
    "SummaryAuthorization", "SummaryItemStatus", "SummaryStageStatus", "SummaryStatus",
    "plan_summary", "resume_summary", "start_summary", "summary_status",
)

# Plan stage name -> attempt stage name.
_ATTEMPT_STAGES = {"digests": DIGEST_STAGE, "firm_pages": FIRM_PAGE_STAGE, "binder": BINDER_STAGE}
_BINDER_KEY = "binder"


@dataclass(frozen=True, slots=True)
class SummaryItemStatus:
    """One digest (key: source ID), firm page (key: page name) or the binder (key: "binder")."""

    stage: str
    key: str
    status: str


@dataclass(frozen=True, slots=True)
class SummaryStageStatus:
    """A selected stage: queued, running, interrupted, failed or completed."""

    stage: str
    status: str
    completed: int
    expected: int


@dataclass(frozen=True, slots=True)
class SummaryStatus:
    state: SummaryState
    plan: SummaryPlan
    attempts: tuple[AttemptRecord, ...]
    stages: tuple[SummaryStageStatus, ...]
    items: tuple[SummaryItemStatus, ...]
    completed_stages: tuple[str, ...]
    outputs: dict[str, tuple[Path, ...]]
    binding_error: str | None
    calls_used: int
    call_limit: int | None
    calls_remaining: int | None
    # Worker processes recorded by the latest digest or firm page attempt.
    workers: int | None = None
    usage: UsageReport = field(default_factory=UsageReport)


@dataclass(frozen=True, slots=True)
class _Verified:
    digests: dict[str, DigestCheckpoint]
    pages: dict[str, FirmPageCheckpoint]
    binder: BinderCheckpoint | None

    @property
    def attempt_ids(self) -> set[str]:
        checkpoints = (*self.digests.values(), *self.pages.values(), *((self.binder,) if self.binder else ()))
        return {checkpoint.attempt_id for checkpoint in checkpoints}


def plan_summary(
    job_dir: str | Path, summary_id: str, *, stages: tuple[str, ...] = SUMMARY_STAGES,
    title: str | None = None, format_markdown: bool | None = None,
    digest: ModelSettings | None = None, firm_page: ModelSettings | None = None,
    claude_access: str = SUBSCRIPTION, gpt_access: str = SUBSCRIPTION, api_models: Mapping[str, str] | None = None,
    request_mode: str = "baseline",
) -> SummaryPlan:
    """Freeze an offline summary plan for a completed batch; makes no model calls.

    Omitted Markdown formatting is on exactly when the binder stage is selected.
    Model access works as for the batch plan and is chosen for this summary
    plan alone; API mode needs its key in the environment now.

    Re-planning the same summary ID with identical content returns the
    existing plan; different content fails.
    """
    store = SummaryStore(job_dir, summary_id)
    stages = validate_stages(stages)
    access = choose_model_access(claude_access, gpt_access, api_models, request_mode)
    batch_store = store.batch_store()
    batch_store.read_state()
    try:
        with batch_store.writer() as batch_writer:
            batch = read_completed_batch(batch_writer)
            frozen = build_summary_plan(
                summary_id, batch.plan,
                {unit_id: checkpoint.receipt.sha256 for unit_id, checkpoint in batch.units.items()},
                batch.results, reconcile_receipt_sha256=batch.reconcile_receipt.sha256,
                results_sha256=batch.results_sha256, stages=stages, title=title,
                format_markdown=format_markdown, digest=digest, firm_page=firm_page, access=access,
            )
            with store.writer() as writer:
                return writer.create(frozen)
    except JobBusy as exc:
        raise BatchError(f"Cannot plan the summary while the batch or summary run is active: {exc}") from exc


def _items(
    plan: SummaryPlan, attempts: tuple[AttemptRecord, ...], verified: _Verified | None, *, active: bool,
) -> tuple[SummaryItemStatus, ...]:
    latest = {(attempt.stage, attempt.unit_id): attempt.status for attempt in attempts}
    keys = {
        "digests": [source.source_id for source in plan.sources],
        "firm_pages": [firm.page for firm in plan.firms],
        "binder": [_BINDER_KEY],
    }
    done = {
        "digests": set(verified.digests) if verified else set(),
        "firm_pages": set(verified.pages) if verified else set(),
        "binder": {_BINDER_KEY} if verified and verified.binder is not None else set(),
    }
    items = []
    for stage in plan.stages:
        attempt_stage = _ATTEMPT_STAGES[stage]
        for key in keys[stage]:
            status = latest.get((attempt_stage, None if stage == "binder" else key), "queued")
            if key in done[stage]:
                status = "completed"
            elif status == "completed":
                # A finished attempt counts only through its verified receipt.
                status = "queued"
            elif status == "running" and not active:
                status = "interrupted"
            items.append(SummaryItemStatus(stage, key, status))
    return tuple(items)


def _stage_statuses(plan: SummaryPlan, items: tuple[SummaryItemStatus, ...]) -> tuple[SummaryStageStatus, ...]:
    stages = []
    for stage in plan.stages:
        statuses = [item.status for item in items if item.stage == stage]
        completed = statuses.count("completed")
        for candidate in ("running", "failed", "interrupted"):
            if candidate in statuses:
                status = candidate
                break
        else:
            status = "completed" if completed == len(statuses) else "queued"
        stages.append(SummaryStageStatus(stage, status, completed, len(statuses)))
    return tuple(stages)


def _verify_stages(store: JobStore, plan: SummaryPlan, batch: VerifiedBatch, *, active: bool) -> _Verified:
    digests = verify_digests(store, plan, batch, active=active)
    pages = verify_firm_pages(store, plan, digests, active=active) if "firm_pages" in plan.stages else {}
    binder = verify_binder(store, plan, pages) if "binder" in plan.stages else None
    return _Verified(digests, pages, binder)


def _inspect(store: SummaryStore, *, active: bool, usage: bool = True) -> SummaryStatus:
    state = store.read_state()
    plan = store.read_plan()
    attempts = store.attempts()
    calls = read_summary_calls(store)
    authorization = read_summary_authorization(store)
    limit = authorization.call_limit if authorization is not None else None
    remaining = max(0, limit - len(calls)) if limit is not None else None

    binding_error = None
    verified = None
    try:
        batch = verify_batch_binding(store.job_root, plan)
    except BatchError as exc:
        binding_error = str(exc)
    else:
        verified = _verify_stages(store, plan, batch, active=active)

    items = _items(plan, attempts, verified, active=active)
    stages = _stage_statuses(plan, items)
    completed = tuple(stage.stage for stage in stages if stage.status == "completed")
    outputs = {}
    if verified is not None:
        paths = {
            "digests": tuple(checkpoint.digest for checkpoint in verified.digests.values()),
            "firm_pages": tuple(checkpoint.page_path for checkpoint in verified.pages.values()),
            "binder": (verified.binder.binder,) if verified.binder is not None else (),
        }
        outputs = {stage: paths[stage] for stage in completed}
    if state.outputs_ready and binding_error is None and completed != plan.stages:
        raise BatchError("Ready summary run is missing verified stage receipts")
    if state.outputs_ready and binding_error is not None:
        state = replace(state, outputs_ready=False)
    if state.status == "running" and not active:
        state = replace(state, status="interrupted", error="Summary run stopped before completion")
    return SummaryStatus(
        state, plan, attempts, stages, items, completed, outputs, binding_error, len(calls), limit, remaining,
        latest_workers(attempts),
        build_usage_report(store, calls, plan, API_MODEL_STAGES) if usage else UsageReport(),
    )


def summary_status(job_dir: str | Path, summary_id: str, *, usage: bool = True) -> SummaryStatus:
    """Inspect verified summary progress and call accounting offline, without dispatching.

    While another process holds the summary writer, status reads a snapshot
    without recovering anything. A run whose process crashed while it still
    held the writer reports as running until a writer can inspect it.
    With `usage=False`, the status leaves its usage report empty.
    """
    store = SummaryStore(job_dir, summary_id)
    store.read_state()
    try:
        with store.writer() as writer:
            return _inspect(writer, active=False, usage=usage)
    except JobBusy:
        return _inspect(store, active=True, usage=usage)


def _recover_attempts(writer: SummaryWriter, sealed: set[str]) -> None:
    """Finish attempts a stopped run left running.

    A digest, firm page or binder attempt whose receipt verified (it stopped
    during or after sealing) is completed; any other is interrupted.
    """
    for attempt in writer.attempts():
        if attempt.status == "running":
            if attempt.attempt_id in sealed:
                writer.finish_attempt(attempt.attempt_id, "completed")
            else:
                writer.finish_attempt(attempt.attempt_id, "interrupted", error="Summary run stopped before checkpoint")


def _check_implementation(plan: SummaryPlan) -> None:
    if engine_hashes() != plan.implementation:
        raise BatchError("Frozen engine code, prompts, taxonomy or schema changed")


def _process(
    job_dir: str | Path, summary_id: str, authorization: SummaryAuthorization | None, *,
    runner: Runner | None, restarting: bool, workers: int,
) -> SummaryStatus:
    validate_workers(workers)
    store = SummaryStore(job_dir, summary_id)
    store.read_state()
    with store.writer() as writer, summary_run_guard(store.job_root):
        state = writer.read_state()
        plan = writer.read_plan()
        if not restarting and state.status != "queued":
            raise BatchError("Summary run already started. Use resume to continue it.")
        plan.verify()
        if not state.outputs_ready:
            # API-mode keys must be set before dispatch, so a missing key makes no call and starts no attempt.
            runner = plan.model_runner(runner)
        batch = verify_batch_binding(store.job_root, plan)
        dispatch = SummaryDispatch.for_summary(writer, plan, authorization)
        verified = _verify_stages(writer, plan, batch, active=False)
        if state.outputs_ready:
            return _inspect(writer, active=False)

        _recover_attempts(writer, verified.attempt_ids)
        writer.update_state(status="running", outputs_ready=False, error=None)
        try:
            digests = pages = None
            for stage in plan.stages:
                # Each stage, including the binder, starts from a fresh batch binding check.
                _check_implementation(plan)
                batch = verify_batch_binding(store.job_root, plan)
                if stage == "digests":
                    digests = run_digest_stage(writer, plan, batch, dispatch, runner=runner, workers=workers)
                elif stage == "firm_pages":
                    pages = run_firm_page_stage(
                        writer, plan, batch, digests, dispatch, runner=runner, workers=workers,
                    )
                else:
                    run_binder_stage(writer, plan, batch, pages)
            batch = verify_batch_binding(store.job_root, plan)
            verified = _verify_stages(writer, plan, batch, active=False)
            items = _items(plan, writer.attempts(), verified, active=False)
            if any(item.status != "completed" for item in items):
                raise BatchError("Summary run did not publish every selected stage")
        except (KeyboardInterrupt, SystemExit):
            writer.update_state(status="interrupted", error="Summary run stopped before completion")
            raise
        except AccessStop as exc:
            # A refused key, account or model fails every call alike, so the run stops for resume.
            writer.update_state(status="interrupted", error=f"{ACCESS_REFUSED}: {exc}")
            raise BatchError(f"{ACCESS_REFUSED}: {exc}") from None
        except Exception as exc:
            writer.update_state(status="failed", error=str(exc))
            if isinstance(exc, BatchError):
                raise
            raise BatchError(f"Summary run failed: {exc}") from exc

        writer.update_state(status="completed", outputs_ready=True, error=None)
        return _inspect(writer, active=False)


def start_summary(
    job_dir: str | Path, summary_id: str, authorization: SummaryAuthorization | None = None, *,
    runner: Runner | None = None, workers: int = DEFAULT_WORKERS,
) -> SummaryStatus:
    """Run a queued summary plan with owner authorization and one exclusive writer.

    Run up to `workers` digests at once, then up to `workers` firm pages at a time
    if selected. One worker runs in this process. Higher counts use separate
    processes. Each digest and firm page attempt records the worker count
    outside the summary plan. The binder runs once if selected.
    """
    return _process(job_dir, summary_id, authorization, runner=runner, restarting=False, workers=workers)


def resume_summary(
    job_dir: str | Path, summary_id: str, authorization: SummaryAuthorization | None = None, *,
    runner: Runner | None = None, workers: int = DEFAULT_WORKERS,
) -> SummaryStatus:
    """Verify durable summary work and continue the frozen summary plan with owner authorization."""
    return _process(job_dir, summary_id, authorization, runner=runner, restarting=True, workers=workers)
