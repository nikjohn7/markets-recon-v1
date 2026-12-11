"""Private summary records, batch binding checks and batch/summary exclusion.

Each summary plan keeps its own store at `<job>/summaries/<summary_id>`. It
reuses the batch store's checksummed records, sealed records, attempts,
receipts and single-writer lock. Summary stages never write in the batch
job's own areas; the only shared file is `<job>/.summary-runs.lock`, which
coordinates summary runs with batch processing and holds no data.

Layout inside a summary store:

    summary.json                          SummaryState
    plan.json                             sealed SummaryPlan
    attempts/<attempt_id>.json            AttemptRecord; stage is "digest",
                                          "firm_page" or "binder" and unit_id
                                          holds the source ID, the firm page
                                          name, or None for the binder
    work/digests/<source_id>/<attempt_id>/
    work/firm-pages/<page>/<attempt_id>/
    work/binder/<attempt_id>/
    checkpoints/digests/<source_id>.json  digest receipt
    checkpoints/firm-pages/<page>.json    firm page receipt
    checkpoints/binder.json               binder receipt
"""
from __future__ import annotations

import fcntl
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from marketsrecon import results as rc
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_plan import BatchError, BatchPlan, file_sha256
from marketsrecon.batch_publish import verify_publications
from marketsrecon.batch_store import (
    AttemptRecord, JobBusy, JobState, JobStore, JobWriter, Receipt, _job_path, _now, _prepare_job_directory,
)
from marketsrecon.batch_units import UnitCheckpoint, verify_unit, verify_units
from marketsrecon.summary_plan import SummaryPlan, expected_firms, included_sources, validate_summary_id


SUMMARY_RUNS_LOCK = ".summary-runs.lock"
SUMMARY_STATUSES = frozenset({"queued", "running", "interrupted", "failed", "completed"})
DIGEST_STAGE = "digest"
FIRM_PAGE_STAGE = "firm_page"
BINDER_STAGE = "binder"
SUMMARY_ATTEMPT_STAGES = (DIGEST_STAGE, FIRM_PAGE_STAGE, BINDER_STAGE)
# The details every summary stage receipt carries, plus its item key and inputs.
COMMON_RECEIPT_DETAILS = (
    "attempt_id", "batch_plan_sha256", "reconcile_receipt_sha256", "results_content_sha256",
)
_BATCH_BUSY = (
    "Batch job is busy (processing, status, or summary planning); "
    "retry the summary start or resume when it is free"
)
_READY_BATCH = frozenset({"completed", "partially_failed"})
_RECONCILE_RECEIPT = Path("checkpoints/reconcile.json")
_RESULTS = Path("reconciled/results.json")
STALE_SUMMARY_PLAN = "Summary plan is stale or the batch results are invalid; create a new summary plan"


def digest_attempt_root(source_id: str, attempt_id: str) -> Path:
    return Path("work/digests") / source_id / attempt_id


def firm_page_attempt_root(page: str, attempt_id: str) -> Path:
    return Path("work/firm-pages") / page / attempt_id


def binder_attempt_root(attempt_id: str) -> Path:
    return Path("work/binder") / attempt_id


def digest_receipt_path(source_id: str) -> Path:
    return Path("checkpoints/digests") / f"{source_id}.json"


def firm_page_receipt_path(page: str) -> Path:
    return Path("checkpoints/firm-pages") / f"{page}.json"


def binder_receipt_path() -> Path:
    return Path("checkpoints/binder.json")


@dataclass(frozen=True, slots=True)
class SummaryState:
    summary_id: str
    job_id: str
    status: str
    plan_sha256: str
    outputs_ready: bool
    updated_at: str
    error: str | None = None


class SummaryStore(JobStore):
    """Read one summary plan's records inside its batch job directory."""

    record_label = "summary"
    writer_label = "summary"

    def __init__(self, job_dir: str | Path, summary_id: str):
        self.summary_id = validate_summary_id(summary_id)
        self.job_root = _job_path(job_dir)
        self.root = self.job_root / "summaries" / self.summary_id

    def batch_store(self) -> JobStore:
        return JobStore(self.job_root)

    @contextmanager
    def writer(self) -> Iterator[SummaryWriter]:
        if not self.job_root.is_dir():
            raise BatchError("Batch job directory does not exist")
        _prepare_job_directory(self.root)
        with self.path(".writer.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise JobBusy(f"Summary run already has an active writer: {self.summary_id}") from exc
            writer = SummaryWriter(self)
            try:
                yield writer
            finally:
                writer._owner = None

    def read_state(self, *, missing_ok: bool = False) -> SummaryState | None:
        """Read the summary state; without `missing_ok`, a missing state says no summary plan exists."""
        payload = self.read_record("summary.json", missing_ok=True)
        if payload is None:
            if missing_ok:
                return None
            raise BatchError(f"No summary plan exists for summary ID {self.summary_id}; run summary plan first")
        try:
            state = SummaryState(**payload)
            if (state.summary_id != self.summary_id or state.status not in SUMMARY_STATUSES
                    or type(state.outputs_ready) is not bool
                    or (state.outputs_ready and state.status != "completed")):
                raise ValueError
            return state
        except (TypeError, ValueError) as exc:
            raise BatchError("Invalid summary state") from exc

    def read_plan(self, *, missing_ok: bool = False) -> SummaryPlan | None:
        payload = self.read_record("plan.json", missing_ok=missing_ok)
        if payload is None:
            return None
        plan = SummaryPlan.from_payload(payload)
        state = self.read_state()
        if (plan.summary_id != self.summary_id or plan.job_id != state.job_id
                or plan.sha256 != state.plan_sha256):
            raise BatchError("Frozen summary plan does not belong to this summary run")
        return plan

    def read_attempt(self, attempt_id: str) -> AttemptRecord:
        attempt = JobStore.read_attempt(self, attempt_id)
        if attempt.stage not in SUMMARY_ATTEMPT_STAGES:
            raise BatchError("Invalid summary attempt stage")
        return attempt


class SummaryWriter(SummaryStore, JobWriter):
    """Mutate summary records only while the caller holds the summary lock."""

    def __init__(self, store: SummaryStore):
        JobWriter.__init__(self, store)
        self.summary_id = store.summary_id
        self.job_root = store.job_root

    def initialize(self) -> JobState:
        raise BatchError("Summary stores are created from a summary plan")

    def freeze_plan(self, plan: BatchPlan) -> BatchPlan:
        raise BatchError("Summary stores are created from a summary plan")

    def create(self, plan: SummaryPlan) -> SummaryPlan:
        """Seal the plan and its queued state, accepting an identical re-plan."""
        self._require_lock()
        plan.verify()
        if plan.summary_id != self.summary_id:
            raise BatchError("Summary plan does not belong to this summary store")
        state = self.read_state(missing_ok=True)
        if state is not None:
            existing = self.read_plan()
            if existing.sha256 != plan.sha256:
                raise BatchError(f"Summary plan already exists with different content: {self.summary_id}")
            return existing
        # A creation that stopped after sealing plan.json completes here when the
        # content is identical.
        sealed = self.read_record("plan.json", missing_ok=True)
        if sealed is not None and SummaryPlan.from_payload(sealed).sha256 != plan.sha256:
            raise BatchError(f"Summary plan already exists with different content: {self.summary_id}")
        self.seal_record("plan.json", plan)
        self.seal_record("summary.json", SummaryState(
            plan.summary_id, plan.job_id, "queued", plan.sha256, False, _now(),
        ))
        return plan

    def update_state(self, **changes) -> SummaryState:
        self._require_lock()
        previous = self.read_state()
        new = replace(previous, **changes, updated_at=_now())
        if (new.summary_id, new.job_id, new.plan_sha256) != (previous.summary_id, previous.job_id, previous.plan_sha256):
            raise BatchError("Cannot change the summary run or its frozen plan")
        if new.status not in SUMMARY_STATUSES or type(new.outputs_ready) is not bool or (
                new.outputs_ready and new.status != "completed"):
            raise BatchError("Invalid summary status")
        self.write_record("summary.json", new)
        return new

    def begin_attempt(
        self, stage: str, binding_sha256: str, *, unit_id: str | None = None, workers: int | None = None,
    ) -> AttemptRecord:
        self._require_lock()
        if stage not in SUMMARY_ATTEMPT_STAGES or binding_sha256 != self.read_state().plan_sha256:
            raise BatchError("Summary attempts require a summary stage and the frozen summary plan")
        return JobWriter.begin_attempt(self, stage, binding_sha256, unit_id=unit_id, workers=workers)


def attempt_artifacts(store: JobStore, root: str | Path) -> set[Path]:
    """Every regular file under an attempt directory, relative to the store."""
    files = set()
    directory_path = store.path(root)
    if not directory_path.is_dir():
        raise BatchError(f"Missing summary attempt directory: {root}")
    for directory, folders, names in os.walk(directory_path):
        location = Path(directory).relative_to(store.root)
        for name in folders:
            store.path(location / name)
        for name in names:
            relative = location / name
            if not store.path(relative).is_file():
                raise BatchError(f"Summary artifact is not a regular file: {relative}")
            if name != ".index.lock":
                files.add(relative)
    return files


def receipt_details(plan: SummaryPlan, attempt_id: str, **item: object) -> dict:
    """Common receipt binding details plus the stage's item key and input hashes.

    Stage receipts use these item keys: digest `source_id` and
    `unit_receipt_sha256`; firm page `page`, `firm_key` and `digest_receipts`
    (a list of `[source_id, receipt_sha256]` pairs); binder `firm_page_receipts`
    (a list of `[page, receipt_sha256]` pairs in plan order).
    """
    overlap = set(item) & set(COMMON_RECEIPT_DETAILS)
    if overlap:
        raise BatchError(f"Receipt item details repeat a common field: {sorted(overlap)}")
    return {
        "attempt_id": attempt_id,
        "batch_plan_sha256": plan.batch.batch_plan_sha256,
        "reconcile_receipt_sha256": plan.batch.reconcile_receipt_sha256,
        "results_content_sha256": plan.batch.results_content_sha256,
        **item,
    }


def check_receipt_details(
    store: JobStore, receipt: Receipt, plan: SummaryPlan, *, stage: str, item_key: str | None, item: dict,
) -> AttemptRecord:
    """Check a receipt's details against the plan and return its producing attempt.

    The details must equal `receipt_details(plan, attempt_id, **item)` exactly.
    The attempt must belong to the plan, the stage and the item, and must be
    running (sealed before it was finished) or completed.
    """
    try:
        attempt_id = receipt.details["attempt_id"]
        if receipt.details != receipt_details(plan, attempt_id, **item):
            raise ValueError
        attempt = store.read_attempt(attempt_id)
        if (attempt.stage != stage or attempt.binding_sha256 != plan.sha256 or attempt.unit_id != item_key
                or attempt.status not in {"running", "completed"}):
            raise ValueError
    except (BatchError, KeyError, TypeError, ValueError) as exc:
        raise BatchError(f"Summary {stage} receipt does not match the plan or its inputs: {item_key}") from exc
    return attempt


def read_item_receipt(
    store: JobStore, plan: SummaryPlan, relative: str | Path, *, stage: str, item_key: str | None, item: dict,
    attempt_root: Callable[[str], Path], missing_ok: bool = True,
) -> tuple[Receipt, AttemptRecord] | None:
    """Read and fully verify one stage receipt, or return None when it is absent.

    Verifies the receipt kind (the attempt stage name) and its binding to the
    summary plan hash, every artifact hash, the details against the plan and
    `item`, and that the artifact set equals every file under the producing
    attempt's directory, `attempt_root(attempt_id)`.
    """
    receipt = store.read_receipt(relative, kind=stage, binding_sha256=plan.sha256, missing_ok=missing_ok)
    if receipt is None:
        return None
    attempt = check_receipt_details(store, receipt, plan, stage=stage, item_key=item_key, item=item)
    if attempt_artifacts(store, attempt_root(attempt.attempt_id)) != {Path(entry.path) for entry in receipt.artifacts}:
        raise BatchError(f"Summary {stage} artifact set differs from its receipt: {item_key}")
    return receipt, attempt


def seal_item_receipt(
    writer: SummaryWriter, plan: SummaryPlan, relative: str | Path, *, stage: str, attempt: AttemptRecord,
    root: str | Path, item: dict,
) -> Receipt:
    """Seal a stage receipt over every file under the attempt directory."""
    return writer.seal_receipt(
        relative, kind=stage, binding_sha256=plan.sha256, artifacts=attempt_artifacts(writer, root),
        details=receipt_details(plan, attempt.attempt_id, **item),
    )


# --------------------------------------------------------------------------- #
# Verified batch inputs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class VerifiedBatch:
    """A completed batch whose publication and results verified just now."""

    store: JobStore
    state: JobState
    plan: BatchPlan
    units: dict[str, UnitCheckpoint]
    reconcile_receipt: Receipt
    results_path: Path
    results_sha256: str
    results: rc.ResultsFile


def require_ready_batch(state: JobState | None) -> JobState:
    if state is None:
        raise BatchError("Batch job has no state record")
    if state.status not in _READY_BATCH or not state.outputs_ready:
        raise BatchError(
            f"Batch job must be completed or partially failed with outputs ready (status: {state.status})",
        )
    return state


def read_completed_batch(store: JobStore) -> VerifiedBatch:
    """Verify a completed batch's units, publication and authoritative results."""
    state = require_ready_batch(store.read_state())
    plan = store.read_plan()
    units = verify_units(store, plan, store.attempts(), read_calls(store, recover_outcomes=False))
    if set(units) != {unit.unit_id for unit in plan.units}:
        raise BatchError("Batch is missing verified unit checkpoints")
    publications = verify_publications(store, plan, units)
    if "reconcile" not in publications.completed_outputs:
        raise BatchError("Batch has no verified reconciliation publication")
    receipt = store.read_receipt(_RECONCILE_RECEIPT, kind="reconcile", binding_sha256=plan.sha256)
    results_path = store.path(_RESULTS)
    try:
        results_sha256 = file_sha256(results_path)
        data = rc.load_results(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BatchError(f"Cannot validate the batch's authoritative results: {exc}") from exc
    return VerifiedBatch(store, state, plan, units, receipt, results_path, results_sha256, data)


def verify_batch_binding(job_dir: str | Path, plan: SummaryPlan) -> VerifiedBatch:
    """Verify the batch still holds exactly the results the summary plan was built from.

    Checks the batch state, batch plan hash, every unit receipt, the
    publication receipts, the reconciliation receipt hash and its artifact
    hashes, the results file hash and its validated `content_sha256`, and the
    plan's included sources and firm pages. Any failure says a new summary
    plan is needed.
    """
    try:
        batch = read_completed_batch(JobStore(job_dir))
        if batch.state.job_id != plan.job_id or batch.plan.job_id != plan.job_id:
            raise BatchError("Summary plan belongs to a different batch job")
        if batch.plan.sha256 != plan.batch.batch_plan_sha256:
            raise BatchError("Batch plan changed")
        if batch.reconcile_receipt.sha256 != plan.batch.reconcile_receipt_sha256:
            raise BatchError("Reconciliation receipt changed")
        if batch.results_sha256 != plan.batch.results_sha256:
            raise BatchError("Authoritative results file changed")
        if batch.results.content_sha256 != plan.batch.results_content_sha256:
            raise BatchError("Authoritative results content version changed")
        receipts = {unit_id: checkpoint.receipt.sha256 for unit_id, checkpoint in batch.units.items()}
        if included_sources(batch.plan, receipts, batch.results) != plan.sources:
            raise BatchError("Included sources or their unit receipts changed")
        if ("firm_pages" in plan.stages) and expected_firms(batch.results) != plan.firms:
            raise BatchError("Expected firm pages changed")
    except BatchError as exc:
        raise BatchError(f"{STALE_SUMMARY_PLAN}: {exc}") from exc
    return batch


def verify_source_run(batch: VerifiedBatch, plan: SummaryPlan, source_id: str) -> Path:
    """Re-verify the unit checkpoint holding a source and return its engine run directory.

    The digest stage calls this before each digest call. The engine reads
    the source's working files from `<run_dir>/../work/<run_name>/<source_id>`
    and would fall back to the invocation directory when that folder is
    missing, so a missing folder fails here instead.
    """
    source = next((item for item in plan.sources if item.source_id == source_id), None)
    if source is None:
        raise BatchError(f"Source is not included in the summary plan: {source_id}")
    try:
        checkpoint = verify_unit(batch.store, batch.plan, source.unit_id)
    except BatchError as exc:
        raise BatchError(f"Unit checkpoint for source {source_id} does not verify: {exc}") from exc
    if checkpoint.receipt.sha256 != source.unit_receipt_sha256:
        raise BatchError(f"{STALE_SUMMARY_PLAN}: unit receipt changed for source {source_id}")
    run_dir = checkpoint.run_dir
    work_dir = run_dir.parent / "work" / run_dir.name
    if not (work_dir / source_id).is_dir():
        raise BatchError(f"Unit work folder is missing for source {source_id}")
    return run_dir


# --------------------------------------------------------------------------- #
# Batch and summary mutual exclusion
# --------------------------------------------------------------------------- #


def _running_summaries(job_root: Path) -> list[str]:
    """Name the summary runs that hold their writer lock.

    This only reports: it skips unsafe or unreadable entries and never creates
    or follows anything outside the job directory.
    """
    try:
        # O_NOFOLLOW refuses a linked summaries folder before it is listed.
        descriptor = os.open(job_root / "summaries", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return []
    try:
        names = sorted(os.listdir(descriptor))
    except OSError:
        return []
    finally:
        os.close(descriptor)
    running = []
    for name in names:
        try:
            lock_path = SummaryStore(job_root, name).path(".writer.lock")
            if not lock_path.is_file():
                continue
            with lock_path.open("r") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    running.append(name)
                else:
                    fcntl.flock(lock, fcntl.LOCK_UN)
        except (BatchError, OSError):
            continue
    return running


@contextmanager
def batch_exclusive_guard(writer: JobWriter) -> Iterator[None]:
    """Hold the batch side of the exclusion while batch processing runs.

    The caller must hold the batch writer. Refuses while any summary run for
    the batch holds the shared lock.
    """
    with writer.path(SUMMARY_RUNS_LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            names = ", ".join(_running_summaries(writer.root)) or "unknown"
            raise JobBusy(f"A summary run for this batch is running ({names}); wait until it stops") from exc
        yield


@contextmanager
def summary_run_guard(job_dir: str | Path) -> Iterator[None]:
    """Hold the summary side of the exclusion for the whole summary run.

    Takes the batch writer briefly (refusing while batch processing, batch
    status or a summary plan holds it),
    confirms the batch is complete with outputs ready, takes a shared lock on
    `<job>/.summary-runs.lock`, releases the batch writer and keeps the shared
    lock until the context exits. Batch processing refuses while it is held.
    """
    batch = JobStore(job_dir)
    batch.read_state()
    with ExitStack() as held:
        with ExitStack() as briefly:
            try:
                writer = briefly.enter_context(batch.writer())
            except JobBusy as exc:
                raise JobBusy(_BATCH_BUSY) from exc
            require_ready_batch(writer.read_state())
            lock = held.enter_context(writer.path(SUMMARY_RUNS_LOCK).open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise JobBusy(_BATCH_BUSY) from exc
        yield
