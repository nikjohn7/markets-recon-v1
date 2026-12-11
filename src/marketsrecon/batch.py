"""Operator and worker entry points for persisted batches."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from marketsrecon.batch_dispatch import BatchAuthorization, BatchDispatch, read_batch_authorization, read_calls
from marketsrecon.batch_groups import (
    GroupingAuthorization,
    GroupingRequest,
    preview_grouping,
    read_grouping_request,
    resolve_grouping,
    verify_grouping,
)
from marketsrecon.batch_plan import (
    ACCESS_REFUSED,
    DEFAULT_OUTPUTS,
    BatchError,
    BatchPlan,
    ExtractionSettings,
    FrozenFile,
    build_plan,
    choose_model_access,
    freeze_manifest,
)
from marketsrecon.batch_publish import PublicationStatus, publish, verify_publications
from marketsrecon.batch_store import AttemptRecord, JobBusy, JobState, JobStore, JobWriter
from marketsrecon.batch_units import UNIT_STAGE, UnitCheckpoint, UnitItem, verify_units
from marketsrecon.batch_summary import SummaryStatus, plan_summary, resume_summary, start_summary, summary_status
from marketsrecon.batch_workers import DEFAULT_WORKERS, latest_workers, run_items, validate_workers
from marketsrecon.llm import Runner
from marketsrecon.model_access import SUBSCRIPTION
from marketsrecon.summary_dispatch import SummaryAuthorization
from marketsrecon.summary_store import batch_exclusive_guard
from marketsrecon.transport_inputs import AccessStop


__all__ = (
    "DEFAULT_WORKERS", "BatchAuthorization", "BatchStatus", "GroupingAuthorization", "GroupingRequest", "SourceStatus",
    "SummaryAuthorization", "SummaryStatus",
    "plan", "plan_summary", "preview_grouping", "resolve_grouping", "resume", "resume_summary", "start",
    "start_summary", "status", "summary_status",
)


@dataclass(frozen=True, slots=True)
class SourceStatus:
    source_id: str
    unit_id: str
    status: str


@dataclass(frozen=True, slots=True)
class BatchStatus:
    state: JobState
    plan: BatchPlan | None
    attempts: tuple[AttemptRecord, ...]
    sources: tuple[SourceStatus, ...]
    completed_outputs: tuple[str, ...]
    calls_used: int
    calls_remaining: int | None
    call_limit: int | None
    # Worker processes recorded by the latest extraction attempt.
    workers: int | None = None


def plan(
    source_csv: str | Path, job_dir: str | Path, *,
    settings: ExtractionSettings | None = None, outputs: tuple[str, ...] = DEFAULT_OUTPUTS,
    notes_path: str | Path | None = None, claude_access: str = SUBSCRIPTION, gpt_access: str = SUBSCRIPTION,
    api_models: Mapping[str, str] | None = None,
) -> BatchPlan:
    """Validate the inputs and persist an offline plan for the job.

    ``claude_access`` and ``gpt_access`` choose subscription or API access for
    each model family, and ``api_models`` maps plan stages to provider model
    IDs in API mode. API mode needs its key in the environment now.
    """
    access = choose_model_access(claude_access, gpt_access, api_models)
    store = JobStore(job_dir)
    with store.writer() as writer:
        manifest = freeze_manifest(source_csv)
        request = read_grouping_request(writer, missing_ok=True)
        if notes_path is None and request is not None:
            raise BatchError("Supply the notes for the job's grouping request when freezing the plan")
        grouping = None
        if notes_path is not None:
            grouping = verify_grouping(writer, manifest, FrozenFile.capture(notes_path))
        state = writer.initialize()
        frozen = build_plan(
            state.job_id, manifest, settings=settings, outputs=outputs,
            grouping=grouping, grouping_calls=sum(item.scope == "grouping" for item in read_calls(writer)),
            access=access,
        )
        return writer.freeze_plan(frozen)


def _source_statuses(
    frozen: BatchPlan, attempts: tuple[AttemptRecord, ...], verified: dict[str, UnitCheckpoint], *, active: bool,
) -> tuple[SourceStatus, ...]:
    latest = {item.unit_id: item for item in attempts if item.stage == UNIT_STAGE}
    source_statuses = {}
    for unit in frozen.units:
        checkpoint = verified.get(unit.unit_id)
        last_attempt = latest.get(unit.unit_id)
        unsealed = last_attempt.status if last_attempt is not None else "queued"
        if unsealed == "running" and not active:
            unsealed = "interrupted"
        for source_id in unit.source_ids:
            stage = unsealed
            if checkpoint is not None:
                stage = "failed" if source_id in checkpoint.failed_source_ids else "completed"
            source_statuses[source_id] = SourceStatus(source_id, unit.unit_id, stage)
    return tuple(source_statuses[source.source_id] for source in frozen.manifest.sources)


def _status(
    store: JobStore, state: JobState, frozen: BatchPlan | None, attempts: tuple[AttemptRecord, ...],
    verified: dict[str, UnitCheckpoint], publications: PublicationStatus | None, *, active: bool, calls_used: int,
) -> BatchStatus:
    authorization = read_batch_authorization(store)
    limit = authorization.call_limit if authorization is not None else None
    remaining = max(0, limit - calls_used) if limit is not None else None
    sources = () if frozen is None else _source_statuses(frozen, attempts, verified, active=active)
    outputs = publications.completed_outputs if publications is not None else ()
    if state.outputs_ready and (frozen is None or outputs != frozen.outputs or len(verified) != len(frozen.units)):
        raise BatchError("Ready job is missing verified source or publication checkpoints")
    if "reconcile" in outputs:
        state = replace(state, review_status=publications.review_status)
    if state.status == "running" and not active:
        state = replace(state, status="interrupted", error="Job stopped before completion")
    return BatchStatus(state, frozen, attempts, sources, outputs, calls_used, remaining, limit, latest_workers(attempts))


def _inspect(store: JobStore, *, active: bool) -> BatchStatus:
    state = store.read_state()
    frozen = store.read_plan(missing_ok=True)
    attempts = store.attempts()
    calls = read_calls(store, recover_outcomes=False)
    if frozen is None:
        if state.plan_sha256 is not None:
            raise BatchError("Job is missing its frozen plan")
        return _status(store, state, None, attempts, {}, None, active=active, calls_used=len(calls))
    verified = verify_units(store, frozen, attempts, calls, active=active)
    publications = None
    if not active or len(verified) == len(frozen.units):
        publications = verify_publications(store, frozen, verified, calls)
    return _status(store, state, frozen, attempts, verified, publications, active=active, calls_used=len(calls))


def status(job_dir: str | Path) -> BatchStatus:
    """Inspect verified progress and call accounting without dispatching calls."""
    store = JobStore(job_dir)
    store.read_state()
    try:
        with store.writer() as writer:
            return _inspect(writer, active=False)
    except JobBusy:
        return _inspect(store, active=True)


def _verify_plan(store: JobStore, frozen: BatchPlan) -> None:
    frozen.verify()
    if frozen.grouping is not None:
        verify_grouping(store, frozen.manifest, frozen.grouping.notes, expected=frozen.grouping)
    elif read_grouping_request(store, missing_ok=True) is not None:
        raise BatchError("Frozen plan is missing the job's grouping resolution")


def _recover_attempts(
    writer: JobWriter, attempts: tuple[AttemptRecord, ...], sealed: set[str], prepared_attempt_id: str | None,
) -> None:
    for attempt in attempts:
        if (attempt.status == "running" and attempt.stage in {UNIT_STAGE, *DEFAULT_OUTPUTS}
                and attempt.attempt_id != prepared_attempt_id):
            if attempt.attempt_id in sealed:
                writer.finish_attempt(attempt.attempt_id, "completed")
            else:
                writer.finish_attempt(attempt.attempt_id, "interrupted", error="Job stopped before checkpoint")


def _process(
    job_dir: str | Path, authorization: BatchAuthorization | None, *, runner: Runner | None, restarting: bool,
    workers: int,
) -> BatchStatus:
    validate_workers(workers)
    store = JobStore(job_dir)
    # Summary runs read the batch's sealed records, so processing waits until none is running.
    with store.writer() as writer, batch_exclusive_guard(writer):
        state = writer.read_state()
        frozen = writer.read_plan()
        if not restarting and state.status != "queued":
            raise BatchError("Job processing already started. Use resume to continue it.")
        _verify_plan(writer, frozen)
        if not state.outputs_ready:
            # API-mode keys must be set before dispatch, so a missing key makes no call and starts no attempt.
            runner = frozen.model_runner(runner)
        attempts = writer.attempts()
        calls = read_calls(writer, recover_outcomes=False)
        verified = verify_units(writer, frozen, attempts, calls)
        publications = verify_publications(writer, frozen, verified, calls)
        dispatch = BatchDispatch.for_batch(writer, frozen, authorization)
        if state.outputs_ready:
            return _status(writer, state, frozen, attempts, verified, publications, active=False, calls_used=len(calls))

        sealed = {item.attempt_id for item in verified.values()} | set(publications.attempt_ids)
        _recover_attempts(writer, attempts, sealed, publications.prepared_attempt_id)
        writer.update_state(plan_sha256=frozen.sha256, status="running", outputs_ready=False, error=None)
        try:
            # Units run in manifest order, up to `workers` at once. Reconciliation
            # below reads every sealed unit in manifest order, whatever order they finished in.
            pending = [
                UnitItem(writer, frozen, unit, dispatch, workers=workers)
                for unit in frozen.units if unit.unit_id not in verified
            ]
            run_items(writer, pending, workers=workers, runner=runner)
            _verify_plan(writer, frozen)
            calls = read_calls(writer, recover_outcomes=False)
            verified = verify_units(writer, frozen, writer.attempts(), calls)
            publications = publish(writer, frozen, verified, publications, dispatch=dispatch, runner=runner)
            if publications.completed_outputs != frozen.outputs:
                raise BatchError("Publication did not complete every selected output")
            # Reconciliation may have reserved near-leaf calls since the last read.
            calls = read_calls(writer, recover_outcomes=False)
        except (KeyboardInterrupt, SystemExit):
            writer.update_state(status="interrupted", error="Job stopped before completion")
            raise
        except AccessStop as exc:
            # A refused key, account or model fails every call alike, so the job stops for resume.
            writer.update_state(status="interrupted", error=f"{ACCESS_REFUSED}: {exc}")
            raise BatchError(f"{ACCESS_REFUSED}: {exc}") from None
        except Exception as exc:
            writer.update_state(status="failed", error=str(exc))
            if isinstance(exc, BatchError):
                raise
            raise BatchError(f"Batch processing failed: {exc}") from exc

        failed = publications.has_failures or any(item.failed_source_ids for item in verified.values())
        state = writer.update_state(
            status="partially_failed" if failed else "completed",
            review_status=publications.review_status, outputs_ready=True,
        )
        return _status(writer, state, frozen, writer.attempts(), verified, publications, active=False, calls_used=len(calls))


def start(
    job_dir: str | Path, authorization: BatchAuthorization | None = None, *, runner: Runner | None = None,
    workers: int = DEFAULT_WORKERS,
) -> BatchStatus:
    """Run the queued plan with owner authorization and one exclusive writer.

    Up to `workers` units run at once in separate worker processes; one
    worker runs each unit in this process. The value is an execution
    setting recorded in each unit attempt, not part of the plan.
    """
    return _process(job_dir, authorization, runner=runner, restarting=False, workers=workers)


def resume(
    job_dir: str | Path, authorization: BatchAuthorization | None = None, *, runner: Runner | None = None,
    workers: int = DEFAULT_WORKERS,
) -> BatchStatus:
    """Verify durable work and continue the frozen plan with owner authorization.

    `workers` works as for `start` and may differ from the earlier run.
    """
    return _process(job_dir, authorization, runner=runner, restarting=True, workers=workers)
