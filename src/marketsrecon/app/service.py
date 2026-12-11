"""The app's thin layer over `marketsrecon.batch`.

Pages call these functions; none of them reimplements batch logic. Service
exceptions come back as `AppError` (see `errors.classify`). Displayed state
always comes from the service's own status; the registry adds only what the
service does not store (names, frozen/approved/stop times, run records).
"""
from __future__ import annotations

import dataclasses
import os
import re
import secrets
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path

from marketsrecon import batch
from marketsrecon.batch_groups import read_grouping_request
from marketsrecon.batch_plan import (
    ACCESS_REFUSED, BatchError, BatchPlan, ModelSettings, access_in_use, check_model_access,
    default_extraction_settings,
)
from marketsrecon.batch_store import JobBusy, JobStore
from marketsrecon.batch_workers import validate_workers
from marketsrecon.summary_plan import SUMMARY_STAGES, SummaryPlan
from marketsrecon.summary_store import SummaryStore

from marketsrecon.app import model_choice, worker
from marketsrecon.app.errors import AppError, busy, classify, invalid
from marketsrecon.app.formatting import fmt_datetime, fmt_int
from marketsrecon.app.storage import DataDir, now_iso, outputs_for, valid_summary_id, write_json

DEFAULT_WORKERS = batch.DEFAULT_WORKERS
MAX_WORKERS = 32
SEALED = frozenset({"completed", "failed"})
_CALL_LIMIT = re.compile(r"Authorized (?:batch|summary) call limit exhausted \((\d+) used\)")

# Chip colour groups.
RUNNING, NEUTRAL, FAILED, FINISHED, ATTENTION = "running", "neutral", "failed", "finished", "attention"


# --------------------------------------------------------------------------- #
# Input parsing
# --------------------------------------------------------------------------- #


def parse_workers(value: object) -> int:
    """A worker count from form input (1 to 32)."""
    try:
        workers = int(str(value).strip())
        validate_workers(workers)
    except (TypeError, ValueError, BatchError):
        raise invalid("Workers must be a whole number from 1 to 32.") from None
    if workers > MAX_WORKERS:
        raise invalid("Workers must be a whole number from 1 to 32.")
    return workers


def parse_call_limit(value: object) -> int:
    """A positive call limit from form input; thousands separators are accepted."""
    text = str(value if value is not None else "").strip().replace(",", "")
    if not text.isdigit() or int(text) < 1:
        raise invalid("Call limit must be a whole number above 0.")
    return int(text)


def _hex(value: object, digits: int) -> bool:
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{digits}}}", value) is not None


# --------------------------------------------------------------------------- #
# Batch status and its display state
# --------------------------------------------------------------------------- #


def batch_status(data: DataDir, bid: str) -> batch.BatchStatus | None:
    """The service status of the batch; `None` for a draft without a job record."""
    data.batch(bid)
    job_dir = data.job_dir(bid)
    if not (job_dir / "job.json").is_file():
        return None
    try:
        return batch.status(job_dir)
    except Exception as exc:
        raise classify(exc) from exc


def frozen_plan(data: DataDir, bid: str) -> BatchPlan:
    """The batch's frozen plan, read without taking the job lock."""
    data.batch(bid)
    try:
        frozen = JobStore(data.job_dir(bid)).read_plan(missing_ok=True)
    except Exception as exc:
        raise classify(exc) from exc
    if frozen is None:
        raise invalid("This batch has no frozen plan yet.", "No plan.")
    return frozen


@dataclass(frozen=True)
class BatchView:
    """A batch's chip, state line and counts."""

    label: str
    colour: str
    # The line under the header; None when the page composes it (Finished states).
    line: str | None
    # Service status ("draft" before a job exists); "running" also for a live app run.
    state: str
    # For Interrupted: "stopped", "process_ended", "access" (a provider refused model access) or "call_limit".
    cause: str | None = None
    running: bool = False
    error: str | None = None
    units: int = 0
    documents: int = 0
    units_done: int = 0
    failed_documents: int = 0
    calls_used: int | None = None
    call_limit: int | None = None
    calls_remaining: int | None = None
    workers: int | None = None
    outputs: tuple[str, ...] = ()
    outputs_ready: bool = False
    review_status: str | None = None
    model_access: dict = field(default_factory=dict)
    job_id: str | None = None
    plan_sha256: str | None = None
    name: str = ""
    created_at: str | None = None
    frozen_at: str | None = None
    approved_at: str | None = None
    stopped_at: str | None = None
    # The refusal of the latest background run, when it ended in an error.
    refusal: AppError | None = None

    @property
    def results_only(self) -> bool:
        return self.outputs == ("reconcile",)


def units_done(status: batch.BatchStatus) -> int:
    """Units whose every source is sealed (completed or failed)."""
    by_unit: dict[str, list[str]] = {}
    for source in status.sources:
        by_unit.setdefault(source.unit_id, []).append(source.status)
    return sum(all(item in SEALED for item in statuses) for statuses in by_unit.values())


def _refusal(outcome: dict | None, latest: dict | None) -> AppError | None:
    if not outcome or not latest or outcome.get("run_id") != latest.get("run_id") or outcome.get("result") != "error":
        return None
    return classify(BatchError(outcome.get("error") or ""))


def batch_view(
    status: batch.BatchStatus | None, record: dict, live_run: dict | None = None, outcome: dict | None = None,
) -> BatchView:
    """The display state of a batch from its service status, registry record and runs.

    `live_run` is `worker.live_run(...)`; `outcome` is `worker.latest_outcome(...)`.
    """
    runs = [run for run in record.get("runs", [])
            if run.get("summary_id") is None and run.get("operation") in worker.BATCH_OPERATIONS]
    latest = max(runs, key=lambda run: run.get("started_at") or "", default=None)
    common = dict(
        name=record.get("name", ""), created_at=record.get("created_at"), frozen_at=record.get("frozen_at"),
        approved_at=record.get("approved_at"), refusal=_refusal(outcome, latest),
    )
    if status is None or status.plan is None:
        return BatchView("Draft", NEUTRAL, "Plan not built", "draft", **common)

    frozen, state = status.plan, status.state
    failed_documents = sum(source.status == "failed" for source in status.sources)
    done = units_done(status)
    counts = dict(
        units=len(frozen.units), documents=len(frozen.manifest.sources), units_done=done,
        failed_documents=failed_documents, calls_used=status.calls_used, call_limit=status.call_limit,
        calls_remaining=status.calls_remaining, workers=status.workers, outputs=tuple(frozen.outputs),
        outputs_ready=state.outputs_ready, review_status=state.review_status,
        model_access=access_in_use(frozen.model_access), job_id=state.job_id, plan_sha256=frozen.sha256,
        error=state.error, **common,
    )
    live_batch_run = live_run is not None and live_run.get("operation") in worker.BATCH_OPERATIONS
    if state.status == "running" or (live_batch_run and state.status in {"queued", "interrupted", "failed"}):
        line = f"{fmt_int(done)} of {fmt_int(len(frozen.units))} units done"
        if failed_documents:
            line += f" · {fmt_int(failed_documents)} document{'s' if failed_documents != 1 else ''} failed"
        return BatchView("Running", RUNNING, line, "running", running=True, **counts)
    if state.status == "queued":
        if record.get("approved_at"):
            line = f"Plan frozen {fmt_datetime(record.get('frozen_at'))} · approved, not started"
        else:
            line = f"Plan frozen {fmt_datetime(record.get('frozen_at'))} · not yet approved"
        return BatchView("Awaiting approval", NEUTRAL, line, "queued", **counts)
    if state.status == "interrupted":
        stopped = latest.get("stop_requested_at") if latest else None
        if stopped:
            return BatchView("Interrupted", NEUTRAL, f"Stopped {fmt_datetime(stopped)}", "interrupted",
                             cause="stopped", stopped_at=stopped, **counts)
        if state.error and state.error.startswith(ACCESS_REFUSED):
            return BatchView("Interrupted", NEUTRAL, state.error, "interrupted", cause="access", **counts)
        return BatchView("Interrupted", NEUTRAL, f"Process ended {fmt_datetime(state.updated_at)}", "interrupted",
                         cause="process_ended", **counts)
    if state.status == "failed":
        if state.error and _CALL_LIMIT.search(state.error):
            limit = status.call_limit if status.call_limit is not None else status.calls_used
            line = f"Call limit reached ({fmt_int(status.calls_used)} of {fmt_int(limit)} calls used)"
            return BatchView("Interrupted", NEUTRAL, line, "failed", cause="call_limit", **counts)
        return BatchView("Failed", FAILED, state.error or "", "failed", **counts)
    if state.status == "partially_failed":
        label = f"Finished with {fmt_int(failed_documents)} failure{'s' if failed_documents != 1 else ''}"
        return BatchView(label, ATTENTION, None, "partially_failed", **counts)
    return BatchView("Finished", FINISHED, None, state.status, **counts)


def view_batch(data: DataDir, bid: str) -> tuple[dict, batch.BatchStatus | None, BatchView]:
    """Registry record, service status and display state of one batch in one call."""
    record = data.batch(bid)
    status = batch_status(data, bid)
    live = worker.live_run(data, bid)
    outcome = worker.latest_outcome(data, bid, operations=worker.BATCH_OPERATIONS)
    return record, status, batch_view(status, record, live, outcome)


# --------------------------------------------------------------------------- #
# Plan, group notes and approvals
# --------------------------------------------------------------------------- #


def _grouping_request(data: DataDir, bid: str):
    try:
        return read_grouping_request(JobStore(data.job_dir(bid)), missing_ok=True) \
            if (data.job_dir(bid) / "job.json").is_file() else None
    except Exception as exc:
        raise classify(exc) from exc


def grouping_settings(data: DataDir, bid: str) -> ModelSettings | None:
    """The group resolution settings of the job's grouping request; None without one."""
    try:
        request = _grouping_request(data, bid)
    except AppError:
        return None
    return request.settings if request is not None else None


def _custom_options(models: dict, access: dict, title: str, stages) -> dict:
    """Plan options for custom model choices: the chosen settings ("chosen"), access for the
    families in use (unused families keep subscription) and provider model IDs."""
    modes = {"claude": access.get("claude", "subscription"), "gpt": access.get("gpt", "subscription")}
    chosen, api_models = model_choice.chosen_settings(models["steps"], stages, modes, title)
    used = model_choice.plan_families({stage: settings.engine for stage, settings in chosen.items()})
    return {
        "chosen": chosen,
        "claude_access": modes["claude"] if "claude" in used else "subscription",
        "gpt_access": modes["gpt"] if "gpt" in used else "subscription",
        "api_models": api_models or None,
    }


def plan_batch(data: DataDir, bid: str) -> BatchPlan:
    """Freeze the plan from the intake files and the registry choices; record frozen_at.

    Group notes are passed when the job has a grouping request. The
    production profile freezes the default step settings; custom model
    choices freeze each step's family, model and effort, with provider model
    IDs for GPT steps by API. The intake becomes read-only once the plan is
    frozen.
    """
    record = data.batch(bid)
    if record.get("frozen_at"):
        raise invalid("The plan is already frozen.", "Plan exists.")
    csv_path = data.source_csv(bid)
    if not csv_path.is_file():
        raise invalid("Upload the source CSV first.", "Build plan refused.")
    notes = data.group_notes_path(bid)
    access = record.get("model_access") or {}
    models = model_choice.batch_models(record)
    options = {"claude_access": access.get("claude", "subscription"), "gpt_access": access.get("gpt", "subscription")}
    if models["profile"] == model_choice.CUSTOM:
        custom = _custom_options(models, access, "Build plan refused.", model_choice.BATCH_STEPS)
        options = {key: value for key, value in custom.items() if key != "chosen" and value is not None}
        options["settings"] = dataclasses.replace(default_extraction_settings(), **custom["chosen"])
    request = _grouping_request(data, bid)
    if request is not None:
        wanted = model_choice.grouper_settings(record) or model_choice.production_settings(model_choice.GROUPER)
        if request.settings != wanted:
            raise invalid("The group notes were previewed with another group resolution model. "
                          "Open the group notes, preview and approve them again.", "Build plan refused.")
    try:
        frozen = batch.plan(
            csv_path, data.job_dir(bid), outputs=outputs_for(record.get("outputs", "results_and_spreadsheets")),
            notes_path=notes if request is not None else None, **options,
        )
    except Exception as exc:
        raise classify(exc) from exc
    data.update_batch(bid, frozen_at=now_iso())
    data.freeze_intake(bid)
    return frozen


def preview_group_notes(data: DataDir, bid: str):
    """Freeze the grouping request for the stored notes; returns the service's `GroupingRequest`."""
    record = data.batch(bid)
    if record.get("frozen_at"):
        raise invalid("The plan is frozen. Group notes cannot change.", "Group notes refused.")
    if not data.source_csv(bid).is_file() or not data.group_notes_path(bid).is_file():
        raise invalid("Upload the source CSV and the group notes first.", "Group notes refused.")
    settings = model_choice.grouper_settings(record)
    try:
        request = batch.preview_grouping(data.job_dir(bid), data.source_csv(bid), data.group_notes_path(bid),
                                         settings=settings)
    except Exception as exc:
        raise classify(exc) from exc
    with data.edit_batch(bid) as entry:
        entry["grouping"] = {"request_sha256": request.sha256, "approved_at": None, "approval": None}
    return request


def remove_group_notes(data: DataDir, bid: str) -> Path | None:
    """Set a draft's group notes aside so its plan can be built without them.

    The service keeps a previewed grouping request in the job directory, and
    planning without notes is refused while one exists. Before a plan is
    frozen, that directory holds only the grouping request and any resolution
    records. The notes and that directory move together to
    `discarded/<time>/` in the batch folder, and nothing is deleted: a
    recorded grouping call stays with its records. The next plan starts a new
    job. Returns the folder they moved to, or None when there was nothing to move.
    """
    frozen = invalid("The plan is frozen. Group notes cannot change; create a new batch.", "Removal refused.")
    with data.edit_batch(bid) as entry:
        if entry.get("frozen_at"):
            raise frozen
        if worker.live_run(data, bid) is not None:
            raise busy()
        notes, job = data.group_notes_path(bid), data.job_dir(bid)
        if job.is_symlink():
            raise frozen
        stamp = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
        target = data.batch_dir(bid) / "discarded" / stamp
        if not job.exists():
            entry["grouping"] = None
            if not (notes.exists() or notes.is_symlink()):
                return None
            _set_aside(target, [notes])
            return target
        # The job's own writer lock keeps a plan or preview from writing while the folder moves.
        try:
            with JobStore(job).writer() as writer:
                try:
                    planned = writer.read_plan(missing_ok=True) is not None
                except (BatchError, OSError):
                    planned = True
                if planned:
                    raise frozen
                entry["grouping"] = None
                _set_aside(target, [path for path in (notes, job) if path.exists() or path.is_symlink()])
        except JobBusy:
            raise busy() from None
        return target


def _set_aside(target: Path, paths: list[Path]) -> None:
    """Move each path into `target`, a new private folder; nothing is deleted."""
    target.mkdir(mode=0o700, parents=True)
    os.chmod(target.parent, 0o700)
    for path in paths:
        os.replace(path, target / path.name)


def _approval_file(data: DataDir, bid: str, prefix: str, payload: dict) -> Path:
    path = data.approvals_dir(bid) / f"{prefix}-{secrets.token_hex(6)}.json"
    write_json(path, payload)
    return path


def write_batch_approval(data: DataDir, bid: str, plan_sha256: str, call_limit: object) -> Path:
    """Write the batch authorization from the confirmed plan hash and limit; record approved_at.

    Refuses a hash that differs from the current frozen plan (a stale page)
    or a limit that is not a positive integer.
    """
    limit = parse_call_limit(call_limit)
    frozen = frozen_plan(data, bid)
    if not _hex(plan_sha256, 64) or plan_sha256 != frozen.sha256:
        raise invalid("The plan changed since this page loaded. Reload the page and approve again.", "Approval refused.")
    payload = {"job_id": frozen.job_id, "plan_sha256": frozen.sha256, "call_limit": limit}
    batch.BatchAuthorization.from_payload(payload)
    path = _approval_file(data, bid, "batch", payload)
    with data.edit_batch(bid) as record:
        record["approval"] = path.name
        record["approved_at"] = record.get("approved_at") or now_iso()
    return path


def write_grouping_approval(data: DataDir, bid: str, request_sha256: str) -> Path:
    """Write the one-call grouping authorization for the current grouping request."""
    request = _grouping_request(data, bid)
    if request is None:
        raise invalid("Preview the group notes first.", "Approval refused.")
    if not _hex(request_sha256, 64) or request_sha256 != request.sha256:
        raise invalid("The group notes changed since this page loaded. Reload the page and approve again.",
                      "Approval refused.")
    payload = {"job_id": request.job_id, "request_sha256": request.sha256, "call_limit": 1}
    batch.GroupingAuthorization.from_payload(payload)
    path = _approval_file(data, bid, "grouping", payload)
    with data.edit_batch(bid) as record:
        record["grouping"] = {"request_sha256": request.sha256, "approved_at": now_iso(), "approval": path.name}
    return path


def _approval_path(data: DataDir, bid: str, name: str | None) -> Path:
    if not name:
        raise invalid("Approve the plan first.", "Not approved.")
    return data.approvals_dir(bid) / Path(name).name


# --------------------------------------------------------------------------- #
# Background batch runs
# --------------------------------------------------------------------------- #


def _require_idle(data: DataDir, bid: str) -> None:
    """Refuse while a batch-level run or any summary run of the batch is live."""
    if worker.live_run(data, bid) is not None:
        raise AppError("busy", "Another process is using this batch.", "Try again when it finishes.", 409)
    for sid in data.batch(bid).get("summaries", {}):
        if worker.live_run(data, bid, sid) is not None:
            raise AppError("summary_running", "A summary run is in progress.",
                           "The batch cannot resume until it ends.", 409)


def _check_keys(frozen) -> None:
    try:
        check_model_access(frozen.model_access, frozen.stage_engines, environment=True)
    except Exception as exc:
        raise classify(exc) from exc


def start_batch(data: DataDir, bid: str, workers: object = DEFAULT_WORKERS) -> str:
    """Start the approved batch in the background; returns the run ID."""
    count = parse_workers(workers)
    record = data.batch(bid)
    _require_idle(data, bid)
    status = batch_status(data, bid)
    if status is None or status.plan is None:
        raise invalid("Build the plan first.", "Start refused.")
    if status.state.status != "queued":
        raise invalid("This batch has already started. Use Resume batch.", "Start refused.")
    _check_keys(status.plan)
    approval = _approval_path(data, bid, record.get("approval"))
    return worker.start_run(data, bid, "start", authorization=approval, workers=count)


def resume_batch(data: DataDir, bid: str, workers: object = DEFAULT_WORKERS, call_limit: object = None) -> str:
    """Resume an interrupted or failed batch; with `call_limit`, approve that higher limit first."""
    count = parse_workers(workers)
    _require_idle(data, bid)
    status = batch_status(data, bid)
    if status is None or status.plan is None:
        raise invalid("Build the plan first.", "Resume refused.")
    if status.state.status == "running":
        raise AppError("busy", "Another process is using this batch.", "Try again when it finishes.", 409)
    if status.state.status == "queued":
        raise invalid("This batch has not started. Use Approve and start.", "Resume refused.")
    if status.state.outputs_ready:
        raise invalid("This batch has finished.", "Resume refused.")
    _check_keys(status.plan)
    if call_limit not in (None, ""):
        limit = parse_call_limit(call_limit)
        if status.call_limit is not None and limit <= status.call_limit:
            raise invalid(f"Enter a call limit above {fmt_int(status.call_limit)}.", "Approval refused.")
        write_batch_approval(data, bid, status.plan.sha256, limit)
    approval = _approval_path(data, bid, data.batch(bid).get("approval"))
    return worker.start_run(data, bid, "resume", authorization=approval, workers=count)


def stop_batch(data: DataDir, bid: str) -> None:
    """Record the stop and interrupt the live start or resume run."""
    run = worker.live_run(data, bid, operations=worker.BATCH_OPERATIONS)
    if run is None:
        raise invalid("The batch is not running.", "Stop refused.")
    worker.stop_run(data, bid, run)


def resolve_group_notes(data: DataDir, bid: str, request_sha256: str) -> str:
    """Approve the one-call grouping request and resolve it in the background; returns the run ID."""
    _require_idle(data, bid)
    approval = write_grouping_approval(data, bid, request_sha256)
    return worker.start_run(data, bid, "group_resolve", authorization=approval, request_sha256=request_sha256)


# --------------------------------------------------------------------------- #
# Summaries
# --------------------------------------------------------------------------- #


def summary_status(data: DataDir, bid: str, sid: str) -> batch.SummaryStatus:
    """The service status of one summary plan."""
    data.summary_record(bid, sid)
    try:
        return batch.summary_status(data.job_dir(bid), sid)
    except Exception as exc:
        raise classify(exc) from exc


def summary_plan(data: DataDir, bid: str, sid: str) -> SummaryPlan:
    """A frozen summary plan, read without taking its lock."""
    data.summary_record(bid, sid)
    try:
        return SummaryStore(data.job_dir(bid), sid).read_plan()
    except Exception as exc:
        raise classify(exc) from exc


def plan_summary(
    data: DataDir, bid: str, sid: str, *, stages: tuple[str, ...] = SUMMARY_STAGES, title: str | None = None,
    claude_access: str = "subscription", gpt_access: str = "subscription", steps: dict | None = None,
) -> SummaryPlan:
    """Freeze a summary plan for the finished batch and record it in the registry.

    `steps` holds custom model choices for `digest` and `firm_page`; None keeps
    the production profile. Firm page settings are passed only when firm pages
    are planned.
    """
    valid_summary_id(sid)
    if sid in data.batch(bid).get("summaries", {}):
        raise invalid("A summary with this ID exists. Choose another ID.", "Summary plan refused.")
    options: dict = {"claude_access": claude_access}
    if steps is not None:
        planned = ("digest", "firm_page") if "firm_pages" in stages else ("digest",)
        custom = _custom_options({"steps": steps}, {"claude": claude_access, "gpt": gpt_access},
                                 "Summary plan refused.", planned)
        options = {key: value for key, value in custom.items() if key != "chosen" and value is not None}
        options.update(custom["chosen"])
    try:
        frozen = batch.plan_summary(data.job_dir(bid), sid, stages=tuple(stages), title=title or None, **options)
    except Exception as exc:
        raise classify(exc) from exc
    with data.edit_batch(bid) as record:
        moment = now_iso()
        record.setdefault("summaries", {})[sid] = {
            "created_at": moment, "frozen_at": moment, "approved_at": None, "approval": None,
        }
    return frozen


@dataclass(frozen=True)
class SummaryView:
    """A summary run's chip and line."""

    label: str
    colour: str
    line: str | None
    state: str
    cause: str | None = None
    running: bool = False
    stale: bool = False
    error: str | None = None
    calls_used: int | None = None
    call_limit: int | None = None
    calls_remaining: int | None = None
    workers: int | None = None
    plan_sha256: str | None = None
    stages: tuple = ()
    stopped_at: str | None = None
    refusal: AppError | None = None


def summary_view(
    status: batch.SummaryStatus, record: dict, sid: str, live_run: dict | None = None, outcome: dict | None = None,
) -> SummaryView:
    """The display state of a summary run; `record` is the batch's registry record."""
    summary = record.get("summaries", {}).get(sid, {})
    runs = [run for run in record.get("runs", []) if run.get("summary_id") == sid]
    latest = max(runs, key=lambda run: run.get("started_at") or "", default=None)
    state = status.state
    common = dict(
        error=state.error, calls_used=status.calls_used, call_limit=status.call_limit,
        calls_remaining=status.calls_remaining, workers=status.workers, plan_sha256=status.plan.sha256,
        stages=status.stages, refusal=_refusal(outcome, latest),
    )
    if state.status == "running" or (live_run is not None and state.status in {"queued", "interrupted", "failed"}):
        return SummaryView("Running", RUNNING, None, "running", running=True, **common)
    if status.binding_error is not None:
        return SummaryView("Stale", ATTENTION, "Batch results changed; plan a new summary.", state.status,
                           stale=True, **common)
    if state.status == "queued":
        line = None if summary.get("approved_at") else f"Plan frozen {fmt_datetime(summary.get('frozen_at'))} · not yet approved"
        return SummaryView("Awaiting approval", NEUTRAL, line, "queued", **common)
    if state.status == "interrupted":
        stopped = latest.get("stop_requested_at") if latest else None
        if stopped:
            return SummaryView("Interrupted", NEUTRAL, f"Stopped {fmt_datetime(stopped)}", "interrupted",
                               cause="stopped", stopped_at=stopped, **common)
        if state.error and state.error.startswith(ACCESS_REFUSED):
            return SummaryView("Interrupted", NEUTRAL, state.error, "interrupted", cause="access", **common)
        return SummaryView("Interrupted", NEUTRAL, f"Process ended {fmt_datetime(state.updated_at)}", "interrupted",
                           cause="process_ended", **common)
    if state.status == "failed":
        if state.error and _CALL_LIMIT.search(state.error):
            limit = status.call_limit if status.call_limit is not None else status.calls_used
            line = f"Call limit reached ({fmt_int(status.calls_used)} of {fmt_int(limit)} calls used)"
            return SummaryView("Interrupted", NEUTRAL, line, "failed", cause="call_limit", **common)
        return SummaryView("Failed", FAILED, state.error or "", "failed", **common)
    return SummaryView("Done", FINISHED, None, state.status, **common)


def view_summary(data: DataDir, bid: str, sid: str) -> tuple[dict, batch.SummaryStatus, SummaryView]:
    """Registry record, service status and display state of one summary in one call."""
    record = data.batch(bid)
    status = summary_status(data, bid, sid)
    live = worker.live_run(data, bid, sid)
    outcome = worker.latest_outcome(data, bid, sid)
    return record, status, summary_view(status, record, sid, live, outcome)


def write_summary_approval(data: DataDir, bid: str, sid: str, plan_sha256: str, call_limit: object) -> Path:
    """Write the summary authorization from the confirmed plan hash and limit; record approved_at."""
    limit = parse_call_limit(call_limit)
    frozen = summary_plan(data, bid, sid)
    if not _hex(plan_sha256, 64) or plan_sha256 != frozen.sha256:
        raise invalid("The summary plan changed since this page loaded. Reload the page and approve again.",
                      "Approval refused.")
    payload = {"job_id": frozen.job_id, "summary_id": frozen.summary_id, "plan_sha256": frozen.sha256,
               "call_limit": limit}
    batch.SummaryAuthorization.from_payload(payload)
    path = _approval_file(data, bid, f"summary-{sid}", payload)
    with data.edit_batch(bid) as record:
        entry = record["summaries"][sid]
        entry["approval"] = path.name
        entry["approved_at"] = entry.get("approved_at") or now_iso()
    return path


def _require_summary_idle(data: DataDir, bid: str, sid: str) -> None:
    if worker.live_run(data, bid, sid) is not None:
        raise AppError("busy", "Another process is using this batch.", "Try again when it finishes.", 409)
    if worker.live_run(data, bid, operations=worker.BATCH_OPERATIONS) is not None:
        raise AppError("batch_busy", "The batch is busy.", "Summary plans and runs wait until it is free.", 409)


def start_summary_run(data: DataDir, bid: str, sid: str, workers: object = DEFAULT_WORKERS) -> str:
    """Start the approved summary plan in the background; returns the run ID."""
    count = parse_workers(workers)
    _require_summary_idle(data, bid, sid)
    status = summary_status(data, bid, sid)
    if status.state.status != "queued":
        raise invalid("This summary run has already started. Use Resume summary run.", "Start refused.")
    _check_keys(status.plan)
    approval = _approval_path(data, bid, data.summary_record(bid, sid).get("approval"))
    return worker.start_run(data, bid, "summary_start", authorization=approval, workers=count, summary_id=sid)


def resume_summary_run(
    data: DataDir, bid: str, sid: str, workers: object = DEFAULT_WORKERS, call_limit: object = None,
) -> str:
    """Resume an interrupted or failed summary run; with `call_limit`, approve that higher limit first."""
    count = parse_workers(workers)
    _require_summary_idle(data, bid, sid)
    status = summary_status(data, bid, sid)
    if status.binding_error is not None:
        raise AppError("stale_summary", "Summary plan is stale.", "Batch results changed; plan a new summary.", 409)
    if status.state.status == "queued":
        raise invalid("This summary run has not started. Use Approve and start.", "Resume refused.")
    if status.state.outputs_ready:
        raise invalid("This summary run is done.", "Resume refused.")
    _check_keys(status.plan)
    if call_limit not in (None, ""):
        limit = parse_call_limit(call_limit)
        if status.call_limit is not None and limit <= status.call_limit:
            raise invalid(f"Enter a call limit above {fmt_int(status.call_limit)}.", "Approval refused.")
        write_summary_approval(data, bid, sid, status.plan.sha256, limit)
    approval = _approval_path(data, bid, data.summary_record(bid, sid).get("approval"))
    return worker.start_run(data, bid, "summary_resume", authorization=approval, workers=count, summary_id=sid)


def stop_summary_run(data: DataDir, bid: str, sid: str) -> None:
    """Record the stop and interrupt the live summary run."""
    run = worker.live_run(data, bid, sid, operations=worker.SUMMARY_OPERATIONS)
    if run is None:
        raise invalid("The summary run is not running.", "Stop refused.")
    worker.stop_run(data, bid, run)
