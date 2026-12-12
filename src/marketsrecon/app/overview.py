"""View models for the batch overview: plan panel, stepper, per-unit progress and the finished line.

Everything here reads the service's own records: the frozen plan, the
service status (`status.sources`, `status.attempts`, calls used and the
approved limit), the call ledger read without the job lock, and the
authoritative results file once outputs are ready. Nothing is estimated:
a value that does not exist yet is `None` and shows as `—`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from marketsrecon import results as rc
from marketsrecon.batch import BatchStatus
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_plan import BatchPlan, ModelSettings
from marketsrecon.batch_store import JobStore

from marketsrecon.app import model_choice, worker
from marketsrecon.app.formatting import (
    DASH, access_label, access_line, elapsed, fmt_date, fmt_datetime, fmt_duration, fmt_int, fmt_time, plural,
)
from marketsrecon.app.service import FAILED, FINISHED, NEUTRAL, RUNNING, SEALED, BatchView
from marketsrecon.app.storage import DataDir

# Call stages -> the Step column's words (the models table's step names).
STEP_LABELS = {
    "analyze": "Find views", "checker": "Check", "arbiter": "Settle conflicts", "visual_verifier": "Check pages",
    "shared_evidence": "Confirm evidence", "evidence": "Confirm evidence",
}
# Unit states, in filter order, with their chip label and colour.
UNIT_STATES = {
    "done": ("Done", FINISHED), "running": ("Running", RUNNING), "queued": ("Waiting", NEUTRAL),
    "interrupted": ("Interrupted", NEUTRAL), "failed": ("Failed", FAILED),
}
FAMILIES = {"claude": "Claude", "codex": "GPT"}
OUTPUT_LABELS = {("reconcile",): "Results only", ("reconcile", "export"): "Results and spreadsheets"}
WORKERS_DEFAULT = 3
RESULTS_FILE = Path("reconciled") / "results.json"
_RUN_STAGES = frozenset({"unit", "reconcile", "export"})


def outputs_label(outputs: tuple[str, ...]) -> str:
    return OUTPUT_LABELS.get(tuple(outputs), ", ".join(outputs) or DASH)


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def source_date(text: str) -> str:
    """A source CSV date as "02 Dec 2026"; other text as written; `—` when empty."""
    if not text:
        return DASH
    try:
        return fmt_date(date.fromisoformat(text))
    except ValueError:
        return text


# --------------------------------------------------------------------------- #
# Plan panel
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class StageRow:
    stage: str
    family: str
    model: str
    effort: str

    @property
    def model_label(self) -> str:
        return model_choice.model_label(self.model)

    @property
    def effort_label(self) -> str:
        return model_choice.effort_label(self.effort)


@dataclass(frozen=True)
class PlanUnit:
    unit_id: str
    firm: str
    documents: str
    date: str
    pdf: str
    count: int = 1


def stage_rows(frozen: BatchPlan, access: dict, grouper: ModelSettings | None = None) -> list[StageRow]:
    """Each model stage of the frozen plan with its family, model and effort.

    `grouper` is the group resolution request's settings when the plan uses
    group notes; group resolution always runs through the subscription CLIs.
    """
    settings = frozen.settings
    api_models = {stage: model for stage, model in access.get("api_models") or ()}

    def row(label: str, stage: str) -> StageRow:
        values = getattr(settings, stage)
        family = FAMILIES.get(values.engine, values.engine)
        mode = access.get("claude" if values.engine == "claude" else "gpt")
        model = api_models.get(stage, values.model) if mode == "api" else values.model
        return StageRow(label, family, model, values.effort)

    rows = [row(model_choice.label(stage), stage) for stage in ("analyze", "checker", "arbiter", "quote_visual")]
    if settings.evidence_gate:
        rows.append(row(model_choice.label("evidence"), "evidence"))
    if settings.reconcile_calls_model and "reconcile" in frozen.outputs:
        rows.append(row(model_choice.label("reconcile"), "reconcile"))
    if grouper is not None:
        rows.append(StageRow(model_choice.label(model_choice.GROUPER), FAMILIES.get(grouper.engine, grouper.engine),
                             grouper.model, grouper.effort))
    return rows


def plan_units(frozen: BatchPlan) -> list[PlanUnit]:
    """The plan's units in Source CSV order, with firm, documents, date and PDF."""
    sources = {source.source_id: source for source in frozen.manifest.sources}
    rows = []
    for unit in frozen.units:
        members = [sources[source_id] for source_id in unit.source_ids]
        first = members[0]
        if len(members) > 1:
            titles = "; ".join(member.source for member in members)
            documents = f"Read together: {titles}"
            pdfs = sum(member.pdf_file is not None or member.pdf_only for member in members)
            pdf = "Yes" if pdfs == len(members) else "No" if pdfs == 0 else f"{pdfs} of {len(members)}"
        else:
            documents = first.source
            pdf = "Yes" if first.pdf_file is not None or first.pdf_only else "No"
        rows.append(PlanUnit(unit.unit_id, first.firm, documents, source_date(first.date), pdf, len(members)))
    return rows


def plan_panel(frozen: BatchPlan, view: BatchView, grouper: ModelSettings | None = None) -> dict:
    """Everything the frozen plan panel and the approval dialog show.

    `grouper` is the group resolution settings when the plan uses group notes.
    """
    sources = frozen.manifest.sources
    grouped = [unit for unit in frozen.units if len(unit.source_ids) > 1]
    grouped_documents = sum(len(unit.source_ids) for unit in grouped)
    pdfs = sum(source.pdf_file is not None or source.pdf_only for source in sources)
    firms = len({source.firm for source in sources})
    scope_detail = f"{plural(len(sources), 'document')} from {plural(firms, 'firm')}"
    if grouped:
        scope_detail += f", including {plural(len(grouped), 'group')} of documents read together"
    files_detail = f"{fmt_int(pdfs)} of {fmt_int(len(sources))} with a PDF"
    grouping = None
    if frozen.grouping is not None:
        binding = frozen.grouping
        grouping = {
            "notes": binding.notes.path.name, "request_sha256": binding.request_sha256,
            "groups": len(binding.groups), "warnings": len(binding.warnings),
        }
    elif grouped:
        grouping = {"column": True, "groups": len(grouped)}
    access = view.model_access or {}
    return {
        "job_id": frozen.job_id, "plan_sha256": frozen.sha256, "units": len(frozen.units),
        "documents": len(sources), "units_text": f"{plural(len(frozen.units), 'unit')} ({plural(len(sources), 'document')})",
        "scope_detail": scope_detail, "source_csv": frozen.manifest.source_csv.path.name,
        "rows": len(sources), "files_detail": files_detail, "grouping": grouping, "companion_groups": len(grouped),
        "outputs": outputs_label(frozen.outputs), "proposed_call_limit": frozen.proposed_call_limit,
        "firms": firms,
        "reconcile_call_allowance": frozen.reconcile_call_allowance, "stages": stage_rows(frozen, access, grouper),
        "differs": model_choice.batch_differs(frozen, grouper), "differs_line": model_choice.DIFFERS,
        "families": model_choice.plan_families(frozen.stage_engines),
        "access_line": access_line(access), "plan_units": plan_units(frozen),
        "claude": access_label(access.get("claude")), "gpt": access_label(access.get("gpt")),
    }


def technical_details(data: DataDir, bid: str, record: dict, status: BatchStatus, view: BatchView,
                      panel: dict) -> list[tuple[str, str]]:
    """(label, value) pairs for the collapsed Technical details section: identifiers and run settings."""
    frozen = status.plan
    items = [
        ("Batch ID", bid), ("Job ID", frozen.job_id), ("Plan hash", frozen.sha256),
        ("Settings locked", fmt_datetime(record.get("frozen_at"))), ("Started", fmt_datetime(record.get("approved_at"))),
        ("Documents processed at the same time (workers)", fmt_int(view.workers) if view.workers else DASH),
        ("Documents per round", fmt_int(view.round_size) if view.round_size else "No rounds"),
        ("Safety cap on model requests (call limit)", fmt_int(view.call_limit)),
        ("Recommended safety cap (proposed call limit)", fmt_int(frozen.proposed_call_limit)),
        ("Model requests used (calls)", fmt_int(view.calls_used)),
        ("Groups of documents read together (units)", f"{fmt_int(len(frozen.units))} units"),
    ]
    if frozen.reconcile_call_allowance:
        items.append(("Requests set aside to combine views (reconcile allowance)",
                      fmt_int(frozen.reconcile_call_allowance)))
    if frozen.grouping is not None:
        items.append(("Grouping request hash", frozen.grouping.request_sha256))
    access = view.model_access or {}
    if access.get("gpt") == "api" and access.get("gpt_base_url"):
        items.append(("GPT API address", str(access["gpt_base_url"])))
    return items


# --------------------------------------------------------------------------- #
# Per-unit progress
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class UnitRow:
    unit_id: str
    firm: str
    documents: str
    titles: str
    status: str
    label: str
    colour: str
    step: str
    calls: int | None
    duration: float | None
    reason: str

    def as_json(self) -> dict:
        return {
            "unit_id": self.unit_id, "status": self.status, "label": self.label, "colour": self.colour,
            "step": self.step, "calls": fmt_int(self.calls), "duration": fmt_duration(self.duration),
            "reason": self.reason,
        }


def _ledger(job_dir: Path):
    """The call ledger, read without taking the job lock; `None` when it cannot be read now."""
    try:
        return read_calls(JobStore(job_dir), recover_outcomes=False)
    except Exception:
        return None


def _failure_messages(results: rc.ResultsFile | None) -> dict[str, str]:
    """The first document-scope failure message per source, else its first chunk-scope one."""
    documents: dict[str, str] = {}
    chunks: dict[str, str] = {}
    if results is not None:
        for failure in results.failures:
            if failure.scope == "document":
                documents.setdefault(failure.source_ref, failure.message)
            elif failure.scope == "chunk":
                chunks.setdefault(failure.source_ref, failure.message)
    return {**chunks, **documents}


def unit_rows(
    job_dir: Path, status: BatchStatus, view: BatchView, results: rc.ResultsFile | None = None,
) -> list[UnitRow]:
    """One row per unit in plan order, from the service status and the call ledger."""
    frozen = status.plan
    sources = {source.source_id: source for source in frozen.manifest.sources}
    by_unit: dict[str, list] = {}
    for source in status.sources:
        by_unit.setdefault(source.unit_id, []).append(source)
    attempts: dict[str, list] = {}
    unit_of_attempt = {}
    for attempt in status.attempts:
        if attempt.stage == "unit" and attempt.unit_id:
            attempts.setdefault(attempt.unit_id, []).append(attempt)
            unit_of_attempt[attempt.attempt_id] = attempt.unit_id
    calls = _ledger(job_dir)
    calls_by_unit: dict[str, list] = {}
    for call in calls or ():
        unit_id = unit_of_attempt.get(call.attempt_id)
        if unit_id is not None:
            calls_by_unit.setdefault(unit_id, []).append(call)
    messages = _failure_messages(results)
    store = JobStore(job_dir)
    now = datetime.now(timezone.utc)
    rows = []
    for unit in frozen.units:
        members = by_unit.get(unit.unit_id, [])
        statuses = [member.status for member in members]
        failed = [member.source_id for member in members if member.status == "failed"]
        if statuses and all(item in SEALED for item in statuses):
            state = "done"
        else:
            unsealed = next((item for item in statuses if item not in SEALED), "queued")
            state = unsealed if unsealed in UNIT_STATES else "queued"
            if state == "running" and not view.running:
                state = "interrupted"
            # A unit stopped by the call limit reruns on resume once a higher limit is approved.
            if state == "failed" and view.cause == "call_limit":
                state = "interrupted"
        unit_attempts = attempts.get(unit.unit_id, [])
        unit_calls = calls_by_unit.get(unit.unit_id, [])
        step = DASH
        if state == "running" and unit_attempts and unit_calls:
            current = max(unit_attempts, key=lambda item: item.started_at)
            last = [call for call in unit_calls if call.attempt_id == current.attempt_id]
            if last and last[-1].status == "reserved" and not store.path(last[-1].expected_record_path).exists():
                step = STEP_LABELS.get(last[-1].stage, DASH)
        duration = None
        for attempt in unit_attempts:
            start, end = _when(attempt.started_at), _when(attempt.ended_at)
            if start is None:
                continue
            if end is None:
                if not (state == "running" and attempt.status == "running"):
                    continue
                end = now
            duration = (duration or 0.0) + max(0.0, (end - start).total_seconds())
        if state == "done" and failed:
            if len(failed) == 1:
                message = messages.get(failed[0])
                reason = f"Document failed: {message}" if message else "Document failed"
            else:
                reason = f"{len(failed)} documents failed"
        elif state == "interrupted":
            reason = "Reruns on resume"
        elif state == "failed":
            latest = max(unit_attempts, key=lambda item: item.started_at, default=None)
            reason = (latest.error if latest is not None and latest.error else DASH)
        else:
            reason = DASH
        first = sources[unit.source_ids[0]]
        if len(unit.source_ids) > 1:
            documents = f"Group: {len(unit.source_ids)} documents"
            titles = "; ".join(sources[source_id].source for source_id in unit.source_ids)
        else:
            documents = titles = first.source
        label, colour = UNIT_STATES[state]
        rows.append(UnitRow(
            unit.unit_id, first.firm, documents, titles, state, label, colour, step,
            len(unit_calls) if (unit_attempts and calls is not None) else None, duration, reason,
        ))
    return rows


def unit_counts(rows: list[UnitRow]) -> dict[str, int]:
    counts = {state: 0 for state in UNIT_STATES}
    for row in rows:
        counts[row.status] += 1
    return counts


# --------------------------------------------------------------------------- #
# Stepper, run time and lines
# --------------------------------------------------------------------------- #


def _stage_state(status: BatchStatus, view: BatchView, stage: str) -> str:
    if stage in status.completed_outputs:
        return "done"
    stage_attempts = [item for item in status.attempts if item.stage == stage]
    latest = max(stage_attempts, key=lambda item: item.started_at, default=None)
    if latest is None:
        return "queued"
    if latest.status == "running":
        return "running" if view.running else "interrupted"
    if latest.status == "failed":
        return "interrupted" if view.cause == "call_limit" else "failed"
    if latest.status == "interrupted":
        return "interrupted"
    return "queued"


def stepper(status: BatchStatus, view: BatchView, counts: dict[str, int]) -> list[tuple]:
    """(name, chip label, chip colour) for reading the documents, combining results and the spreadsheets."""
    if counts["done"] == view.units and view.units:
        units = "done"
    elif view.running:
        units = "running" if counts["running"] or counts["done"] else "queued"
    elif view.cause == "round":
        units = "queued"
    elif view.cause == "call_limit" or view.state == "interrupted":
        units = "interrupted"
    elif view.state == "failed":
        units = "failed" if counts["failed"] else "interrupted"
    else:
        units = "queued"
    stages = [("Read documents", *UNIT_STATES[units])]
    for name, stage in (("Combine results", "reconcile"), ("Make spreadsheets", "export")):
        if stage not in view.outputs:
            stages.append((name, None, None))
            continue
        state = _stage_state(status, view, stage)
        if state == "interrupted" and units != "done":
            state = "queued"
        stages.append((name, *UNIT_STATES[state]))
    return stages


def run_time(status: BatchStatus, view: BatchView) -> float | None:
    """Seconds covered by the unit, reconcile and export attempts (overlaps counted once)."""
    now = datetime.now(timezone.utc)
    spans = []
    for attempt in status.attempts:
        if attempt.stage not in _RUN_STAGES:
            continue
        start, end = _when(attempt.started_at), _when(attempt.ended_at)
        if start is None:
            continue
        if end is None:
            if not (view.running and attempt.status == "running"):
                continue
            end = now
        spans.append((start, max(start, end)))
    if not spans:
        return None
    spans.sort()
    total = 0.0
    current_start, current_end = spans[0]
    for start, end in spans[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
        else:
            total += (current_end - current_start).total_seconds()
            current_start, current_end = start, end
    total += (current_end - current_start).total_seconds()
    return total


def run_spans(data: DataDir, bid: str, record: dict, status: BatchStatus, view: BatchView,
              ) -> list[tuple[datetime, datetime]]:
    """(start, end) of each start or resume run that did work, oldest first.

    A run's window runs from its recorded start to the next run's start. It
    counts only if a unit, reconcile or export attempt started in that window,
    so a run refused before any work is left out. It ends when its worker
    recorded the end; a run without that record ends at its last attempt, or
    now while it is still running.
    """
    runs = sorted(
        (run for run in record.get("runs", []) if run.get("summary_id") is None
         and run.get("operation") in worker.BATCH_OPERATIONS and _when(run.get("started_at"))),
        key=lambda run: _when(run["started_at"]),
    )
    attempts = [(_when(attempt.started_at), _when(attempt.ended_at)) for attempt in status.attempts
                if attempt.stage in _RUN_STAGES and _when(attempt.started_at)]
    spans = []
    for index, run in enumerate(runs):
        start = _when(run["started_at"])
        following = _when(runs[index + 1]["started_at"]) if index + 1 < len(runs) else None
        inside = [(begun, ended) for begun, ended in attempts
                  if begun >= start and (following is None or begun < following)]
        if not inside:
            continue
        outcome = worker.run_outcome(data, bid, run["run_id"])
        end = _when(outcome.get("ended_at")) if outcome else None
        if end is None:
            ends = [ended for _, ended in inside if ended is not None]
            if view.running and following is None:
                end = datetime.now(timezone.utc)
            elif ends:
                end = max(ends)
            else:
                continue
        spans.append((start, max(start, end)))
    return spans


def run_time_line(spans: list[tuple[datetime, datetime]], fallback: float | None) -> str:
    """"Run time 5 h 03 min over 2 runs (09:12–11:04, 1 h 52 min; resumed 11:20–14:31, 3 h 11 min)".

    Without recorded runs (a batch run from the terminal), the time covered
    by its attempts is shown instead.
    """
    if not spans:
        if fallback is None:
            return f"Run time {DASH}"
        return f"Run time {fmt_duration(fallback)}"
    total = sum(((end - start).total_seconds() for start, end in spans), 0.0)
    days = {moment.astimezone().date() for span in spans for moment in span}
    clock = fmt_time if len(days) == 1 else fmt_datetime
    parts = []
    for index, (start, end) in enumerate(spans):
        part = f"{clock(start)}–{clock(end)}"
        if len(spans) > 1:
            part += f", {fmt_duration(end - start)}"
        parts.append(part if index == 0 else f"resumed {part}")
    runs = f" over {len(spans)} runs" if len(spans) > 1 else ""
    return f"Run time {fmt_duration(total)}{runs} ({'; '.join(parts)})"


def calls_line(view: BatchView) -> str:
    """"1,412 of 6,000 model requests used" (Technical details and the stop dialog's support line)."""
    return f"{fmt_int(view.calls_used)} of {fmt_int(view.call_limit)} model requests used"


def bar_label(view: BatchView) -> str:
    return f"{fmt_int(view.documents_done)} of {fmt_int(view.documents)} documents"


def live_line(view: BatchView) -> str:
    """"Round 2 of 3 · 61 of 98 documents done · 3 documents failed" """
    line = f"{fmt_int(view.documents_done)} of {fmt_int(view.documents)} documents done"
    if view.round_line and view.cause != "round":
        line = f"{view.round_line} · {line}"
    if view.failed_documents:
        line += f" · {plural(view.failed_documents, 'document')} failed"
    return line


def running_meta(data: DataDir, bid: str, view: BatchView) -> str:
    """"Elapsed 1 h 52 min (started 09:12)" from the live run's start time."""
    run = worker.live_run(data, bid, operations=worker.BATCH_OPERATIONS)
    started = run.get("started_at") if run else None
    return f"Elapsed {fmt_duration(elapsed(started))} (started {fmt_time(started)})" if started else ""


def stopped_meta(data: DataDir, bid: str, record: dict, status: BatchStatus, view: BatchView) -> str:
    """"Ran 3 h 11 min over 2 runs" for Interrupted, Paused and Failed."""
    spans = run_spans(data, bid, record, status, view)
    parts = []
    if view.state == "failed" and view.cause != "call_limit":
        parts.append(f"Ended {fmt_datetime(status.state.updated_at)}")
    if spans:
        total = sum(((end - start).total_seconds() for start, end in spans), 0.0)
        runs = f" over {len(spans)} runs" if len(spans) > 1 else ""
        parts.append(f"Ran {fmt_duration(total)}{runs}")
    else:
        seconds = run_time(status, view)
        parts.append(f"Ran {fmt_duration(seconds)}" if seconds is not None else f"Ran {DASH}")
    return " · ".join(parts)


# --------------------------------------------------------------------------- #
# Finished
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FinishedSummary:
    results: int | None
    need_review: int | None
    documents_in_results: int | None
    documents: int
    failed_documents: int
    line: str


def load_results(job_dir: Path) -> rc.ResultsFile | None:
    """The batch's authoritative results, validated as the service loads them; `None` if unreadable."""
    try:
        return rc.load_results((job_dir / RESULTS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def finished_summary(view: BatchView, results: rc.ResultsFile | None, failed_sources: set[str]) -> FinishedSummary:
    """"1,712 results from 96 of 96 documents · 189 need review" (· "3 documents failed")."""
    if results is None:
        count = review = in_results = None
    else:
        count = len(results.results)
        review = sum(result.review_status != "none" for result in results.results)
        in_results = len({document.source_id for document in results.documents} - failed_sources)
    line = (f"{fmt_int(count)} results from {fmt_int(in_results)} of {fmt_int(view.documents)} documents"
            f" · {fmt_int(review)} need review")
    if view.failed_documents:
        line += f" · {plural(view.failed_documents, 'document')} failed"
    return FinishedSummary(count, review, in_results, view.documents, view.failed_documents, line)


# --------------------------------------------------------------------------- #
# Page and polling models
# --------------------------------------------------------------------------- #


def page_state(view: BatchView) -> str:
    """awaiting | running | paused | interrupted | failed | finished."""
    if view.running:
        return "running"
    if view.state == "queued":
        return "awaiting"
    if view.outputs_ready or view.state in {"completed", "partially_failed"}:
        return "finished"
    if view.cause == "round":
        return "paused"
    if view.state == "interrupted" or view.cause == "call_limit":
        return "interrupted"
    return "failed"


def interrupted_detail(view: BatchView, counts: dict[str, int]) -> str:
    """"61 of 98 documents are done and kept. The other 37 run when you resume." """
    text = f"{fmt_int(view.documents_done)} of {fmt_int(view.documents)} documents are done and kept."
    rest = view.documents - view.documents_done
    if rest:
        text += f" The other {fmt_int(rest)} run when you resume."
    return text


def progress_json(data: DataDir, bid: str, status: BatchStatus | None, view: BatchView) -> dict:
    """The polling payload of the running overview."""
    state = page_state(view) if status is not None and status.plan is not None else view.state
    payload = {
        "state": state, "label": view.label, "colour": view.colour, "running": view.running,
        "line": view.line, "units_done": view.units_done, "units_total": view.units,
        "documents_done": view.documents_done, "documents_total": view.documents,
        "failed_documents": view.failed_documents, "calls_used": view.calls_used, "call_limit": view.call_limit,
        "calls_remaining": view.calls_remaining, "workers": view.workers,
    }
    if status is None or status.plan is None:
        return payload
    rows = unit_rows(data.job_dir(bid), status, view)
    counts = unit_counts(rows)
    payload.update({
        "live_line": live_line(view),
        "bar_label": bar_label(view),
        "percent": round(100.0 * view.documents_done / view.documents, 1) if view.documents else 0.0,
        "meta": running_meta(data, bid, view) if view.running else None,
        "counts": counts,
        "stages": [{"name": name, "label": label, "colour": colour} for name, label, colour in stepper(status, view, counts)],
        "units": [row.as_json() for row in rows],
    })
    return payload
