"""Firm pages and the Word binder for a summary run.

Each expected firm page is written by `summarize.run_firmpages` in its own
attempt under `work/firm-pages/<page>/<attempt_id>/`, with outputs in
`output/` and model records under `model-records/`. Its `digests/` input
directory holds exact copies of every verified digest of the summary run, in
the layout `summarize.run_digests` writes: `<source_id>.json`, or
`document-versions/<document_version_id>.json` for a source with several
document versions. The engine selects a firm's digests from the firm's own
documents and the documents its results cite, so the stage passes the
complete verified set instead of repeating that selection, and the firm
page's provenance report names the digests the engine read. A firm page
receipt at `checkpoints/firm-pages/<page>.json` carries
`receipt_details(plan, attempt_id, page=..., firm_key=...,
digest_receipts=[[source_id, sha256], ...])` with every included source's
digest receipt in plan order.

The binder runs `summarize.bind_pages` under `work/binder/<attempt_id>/` over
a `pages/` directory that holds exact copies of the verified firm pages and
nothing else, writing `output/binder.docx`. The stage seals a binder only
after `summarize.verify_binder_document` confirms its structure against those
pages. Its receipt at
`checkpoints/binder.json` carries `receipt_details(plan, attempt_id,
firm_page_receipts=[[page, sha256], ...])` in plan order.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path

from marketsrecon import results as rc
from marketsrecon import summarize
from marketsrecon.batch_dispatch import CallRecord, DispatchError, verify_call_record
from marketsrecon.batch_plan import BatchError, file_sha256
from marketsrecon.batch_store import AttemptRecord, JobStore, Receipt
from marketsrecon.batch_workers import EngineCall, PreparedItem, run_items
from marketsrecon.llm import Runner
from marketsrecon.model_access import request_settings
from marketsrecon.recording import RecordingContext, attempt_index, content_hash, index_entry
from marketsrecon.summary_digests import DigestCheckpoint, verify_digests
from marketsrecon.summary_dispatch import SummaryDispatch, read_summary_calls, verify_attempt_calls
from marketsrecon.summary_plan import ExpectedFirm, SummaryPlan
from marketsrecon.summary_store import (
    BINDER_STAGE,
    FIRM_PAGE_STAGE,
    STALE_SUMMARY_PLAN,
    SummaryWriter,
    VerifiedBatch,
    attempt_artifacts,
    binder_attempt_root,
    binder_receipt_path,
    digest_attempt_root,
    firm_page_attempt_root,
    firm_page_receipt_path,
    read_item_receipt,
    seal_item_receipt,
)


@dataclass(frozen=True, slots=True)
class FirmPageCheckpoint:
    """A verified firm page receipt and the absolute path of its Markdown page."""

    page: str
    firm_key: str
    receipt: Receipt
    page_path: Path

    @property
    def attempt_id(self) -> str:
        return self.receipt.details["attempt_id"]


@dataclass(frozen=True, slots=True)
class BinderCheckpoint:
    """A verified binder receipt and the absolute path of the Word binder."""

    receipt: Receipt
    binder: Path

    @property
    def attempt_id(self) -> str:
        return self.receipt.details["attempt_id"]


@dataclass(frozen=True, slots=True)
class _Input:
    """A verified file copied into an attempt: its store path, its path in the copy, and its receipted hash."""

    stored: Path
    copy: Path
    sha256: str


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #


def _receipted_hash(receipt: Receipt, relative: Path, what: str) -> str:
    for artifact in receipt.artifacts:
        if artifact.path == relative.as_posix():
            return artifact.sha256
    raise BatchError(f"{what} is not covered by its receipt: {relative.name}")


def _copy_inputs(writer: SummaryWriter, root: Path, inputs: list[_Input], what: str) -> None:
    """Copy each verified input under `root` and prove every copy has its receipted hash."""
    for item in inputs:
        target = writer.path(root / item.copy)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(writer.path(item.stored), target)
    _check_copies(writer, root, inputs, what)


def _check_copies(store: JobStore, root: Path, inputs: list[_Input], what: str) -> None:
    for item in inputs:
        try:
            matches = file_sha256(store.path(root / item.copy)) == item.sha256
        except OSError:
            matches = False
        if not matches:
            raise BatchError(f"Copied {what} differs from its verified receipt: {item.copy.as_posix()}")


def _check_results(plan: SummaryPlan, batch: VerifiedBatch) -> None:
    """Validate the authoritative results file again and require the plan's versions."""
    try:
        if file_sha256(batch.results_path) != plan.batch.results_sha256:
            raise BatchError("Authoritative results file changed")
        data = rc.load_results(batch.results_path.read_text(encoding="utf-8"))
        if data.content_sha256 != plan.batch.results_content_sha256:
            raise BatchError("Authoritative results content version changed")
    except (OSError, ValueError, BatchError) as exc:
        raise BatchError(f"{STALE_SUMMARY_PLAN}: {exc}") from exc


def _verify_model_records(
    store: JobStore, attempt: AttemptRecord, calls: tuple[CallRecord, ...], record_dir: Path, label: str,
) -> tuple[CallRecord, ...]:
    """Prove a firm page attempt's model records and index equal its reservations, ending in success."""
    try:
        selected = verify_attempt_calls(store, attempt, calls)
    except BatchError as exc:
        raise BatchError(f"Firm page model records do not verify for page {label}: {exc}") from exc
    if not selected or selected[-1].status != "success":
        raise BatchError(f"Firm page attempt did not end in a successful model call: {label}")
    entries = []
    for call in selected:
        raw = verify_call_record(store, call, metadata=True)
        if (raw is None or raw["run_id"] != attempt.attempt_id or raw["stage"] != FIRM_PAGE_STAGE
                or raw["source_id"] is not None or call.record_dir != record_dir.as_posix()):
            raise BatchError(f"Firm page model record does not match its page or attempt: {label}")
        entries.append(index_entry(Path(call.expected_record_path).name, raw))
    try:
        index = json.loads(store.path(record_dir / "index.json").read_text(encoding="utf-8"))
        if content_hash(index) != content_hash(attempt_index(attempt.attempt_id, entries)):
            raise ValueError
    except (OSError, ValueError, TypeError) as exc:
        raise BatchError(f"Firm page model record index differs from its reservations: {label}") from exc
    return selected


# --------------------------------------------------------------------------- #
# Firm pages
# --------------------------------------------------------------------------- #


def _digest_inputs(store: JobStore, plan: SummaryPlan, digests: dict[str, DigestCheckpoint]) -> list[_Input]:
    """Every verified digest in plan order, placed under `digests/` as `run_digests` lays it out."""
    if tuple(digests) != tuple(source.source_id for source in plan.sources):
        raise BatchError("Firm pages require a verified digest for every included source")
    inputs = []
    for source_id, checkpoint in digests.items():
        output = digest_attempt_root(source_id, checkpoint.attempt_id) / "output"
        try:
            layout = Path(checkpoint.digest).relative_to(store.path(output))
        except ValueError as exc:
            raise BatchError(f"Digest lies outside its attempt output: {source_id}") from exc
        sha256 = _receipted_hash(checkpoint.receipt, output / layout, "Digest")
        inputs.append(_Input(output / layout, Path("digests") / layout, sha256))
    return inputs


def _page_item(firm: ExpectedFirm, digests: dict[str, DigestCheckpoint]) -> dict:
    return {
        "page": firm.page, "firm_key": firm.firm_key,
        "digest_receipts": [[source_id, checkpoint.receipt.sha256] for source_id, checkpoint in digests.items()],
    }


def _validate_page_attempt(
    store: JobStore, plan: SummaryPlan, firm: ExpectedFirm, attempt: AttemptRecord,
    calls: tuple[CallRecord, ...], inputs: list[_Input],
) -> Path:
    """Validate a firm page attempt's records, inputs and outputs; return its store-relative page path.

    The attempt's reservations must verify against its saved model records and
    end in a successful call; the record index must list exactly those
    records; the attempt directory must hold exactly the copied digests, the
    page, its results sidecar, its provenance report and the model records;
    each copied digest must equal its verified digest; the page must parse as
    a firm page; and the sidecar must name the plan's results version and the
    page's hash.
    """
    page = firm.page
    root = firm_page_attempt_root(page, attempt.attempt_id)
    record_dir = root / "model-records"
    selected = _verify_model_records(store, attempt, calls, record_dir, page)

    page_path = root / "output" / f"{page}.md"
    sidecar = root / "output" / f"{page}.results.json"
    expected = {
        page_path, sidecar, root / "output" / "provenance" / "firm_page.md", record_dir / "index.json",
        *(Path(call.expected_record_path) for call in selected), *(root / item.copy for item in inputs),
    }
    if attempt_artifacts(store, root) != expected:
        raise BatchError(f"Firm page attempt holds missing or unexpected files: {page}")
    _check_copies(store, root, inputs, "digest")

    try:
        content = store.path(page_path).read_bytes()
        summarize.parse_firm_page(content.decode("utf-8"))
        version = json.loads(store.path(sidecar).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BatchError(f"Firm page does not parse: {page}: {exc}") from exc
    if version != {
        "results_content_sha256": plan.batch.results_content_sha256,
        "page_sha256": hashlib.sha256(content).hexdigest(),
    }:
        raise BatchError(f"Firm page does not match its results version or page hash: {page}")
    return page_path


def verify_firm_pages(
    store: JobStore, plan: SummaryPlan, digests: dict[str, DigestCheckpoint], *, active: bool = False,
) -> dict[str, FirmPageCheckpoint]:
    """Verify every published firm page receipt, keyed by page name in plan order.

    Each receipt must match the plan, the current batch inputs, the digest
    receipts it consumed and its artifact hashes. A completed firm page
    attempt without a receipt fails. With `active`, receipts another writer
    may still publish are skipped.
    """
    firms = {firm.page: firm for firm in plan.firms} if "firm_pages" in plan.stages else {}
    for path in store.path("checkpoints/firm-pages").glob("*.json"):
        if path.stem not in firms:
            raise BatchError(f"Unexpected firm page receipt for a page outside the summary plan: {path.name}")
    completed: dict[str, set[str]] = {page: set() for page in firms}
    for attempt in store.attempts():
        if attempt.stage != FIRM_PAGE_STAGE:
            continue
        if attempt.unit_id not in firms or attempt.binding_sha256 != plan.sha256:
            raise BatchError("Recorded firm page attempt does not belong to the summary plan")
        if attempt.status == "completed":
            completed[attempt.unit_id].add(attempt.attempt_id)

    ledger = None
    inputs = None
    verified = {}
    for page, firm in firms.items():
        finished = completed[page]
        if active and not finished:
            # An active writer can publish the receipt after this snapshot.
            continue
        if not store.path(firm_page_receipt_path(page)).exists():
            if finished:
                raise BatchError(f"Missing firm page receipt for a completed firm page attempt: {page}")
            continue
        if inputs is None:
            inputs = _digest_inputs(store, plan, digests)
        found = read_item_receipt(
            store, plan, firm_page_receipt_path(page), stage=FIRM_PAGE_STAGE, item_key=page,
            item=_page_item(firm, digests),
            attempt_root=lambda attempt_id, key=page: firm_page_attempt_root(key, attempt_id),
            missing_ok=False,
        )
        receipt, attempt = found
        if finished - {attempt.attempt_id}:
            raise BatchError(f"Firm page receipt does not name the completed firm page attempt: {page}")
        if ledger is None:
            ledger = read_summary_calls(store, recover_outcomes=False)
        page_path = _validate_page_attempt(store, plan, firm, attempt, ledger, inputs)
        verified[page] = FirmPageCheckpoint(page, firm.firm_key, receipt, store.path(page_path))
    return verified


class _FirmPageItem:
    """Write one firm page in a new attempt; the firm page call may run in a worker process."""

    def __init__(
        self, writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, dispatch: SummaryDispatch,
        firm: ExpectedFirm, digests: dict[str, DigestCheckpoint], inputs: list[_Input], *, workers: int,
    ):
        self.writer = writer
        self.plan = plan
        self.batch = batch
        self.dispatch = dispatch
        self.firm = firm
        self.digests = digests
        self.inputs = inputs
        self.workers = workers

    def begin(self) -> AttemptRecord:
        if self.dispatch.used >= self.dispatch.approval.call_limit:
            raise DispatchError(f"Authorized summary call limit exhausted ({self.dispatch.used} used)")
        return self.writer.begin_attempt(
            FIRM_PAGE_STAGE, self.plan.sha256, unit_id=self.firm.page, workers=self.workers,
        )

    def prepare(self, attempt: AttemptRecord) -> PreparedItem:
        root = firm_page_attempt_root(self.firm.page, attempt.attempt_id)
        _copy_inputs(self.writer, root, self.inputs, "digest")
        context = RecordingContext(attempt.attempt_id, self.writer.path(root / "model-records"), FIRM_PAGE_STAGE,
                                   request_settings=request_settings(self.plan.model_access))
        settings = self.plan.settings.firm_page
        call = EngineCall(summarize.run_firmpages, {
            "digests_dir": self.writer.path(root / "digests"), "results_path": self.batch.results_path,
            "out_dir": self.writer.path(root / "output"), "firms": {self.firm.firm_key},
            "engine": settings.engine, "model": settings.model, "effort": settings.effort,
        }, context)
        return PreparedItem(call, self.dispatch.reservation(attempt, context))

    def check(self, attempt: AttemptRecord, written: list[Path]) -> None:
        calls = self.dispatch.attempt_calls(attempt)
        page_path = _validate_page_attempt(self.writer, self.plan, self.firm, attempt, calls, self.inputs)
        if [Path(path).absolute() for path in written] != [self.writer.path(page_path)]:
            raise BatchError(f"Firm page engine wrote an unexpected page set for page: {self.firm.page}")

    def seal(self, attempt: AttemptRecord, checked: None) -> None:
        seal_item_receipt(
            self.writer, self.plan, firm_page_receipt_path(self.firm.page), stage=FIRM_PAGE_STAGE, attempt=attempt,
            root=firm_page_attempt_root(self.firm.page, attempt.attempt_id), item=_page_item(self.firm, self.digests),
        )
        self.writer.finish_attempt(attempt.attempt_id, "completed")


def _current_digests(
    store: JobStore, plan: SummaryPlan, batch: VerifiedBatch, digests: dict[str, DigestCheckpoint] | None,
) -> dict[str, DigestCheckpoint]:
    """Re-verify the full digest set and require it to equal the caller's verified checkpoints."""
    current = verify_digests(store, plan, batch)
    expected = tuple(source.source_id for source in plan.sources)
    if (digests is None or tuple(current) != expected or tuple(digests) != expected
            or any(current[key].receipt.sha256 != digests[key].receipt.sha256 for key in expected)):
        raise BatchError("Firm pages require the complete verified digest set for every included source")
    return current


def run_firm_page_stage(
    writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, digests: dict[str, DigestCheckpoint],
    dispatch: SummaryDispatch, *, runner: Runner | None, workers: int,
) -> dict[str, FirmPageCheckpoint]:
    """Reuse verified firm pages and write every other expected page in a new attempt.

    Up to `workers` pages run at once. Requires the complete verified digest
    set. Each new attempt copies every
    verified digest into its own `digests/` directory, proves the copies
    match their receipts, and passes an explicit recording context inside the
    attempt directory, bound through `dispatch`. Returns every expected
    page's verified checkpoint in plan order.
    """
    if "firm_pages" not in plan.stages:
        raise BatchError("Summary plan does not select firm pages")
    current = _current_digests(writer, plan, batch, digests)
    inputs = _digest_inputs(writer, plan, current)
    existing = verify_firm_pages(writer, plan, current)
    pending = [
        _FirmPageItem(writer, plan, batch, dispatch, firm, current, inputs, workers=workers)
        for firm in plan.firms if firm.page not in existing
    ]
    run_items(writer, pending, workers=workers, runner=runner)
    verified = verify_firm_pages(writer, plan, current)
    if tuple(verified) != tuple(firm.page for firm in plan.firms):
        raise BatchError("Firm page stage did not publish a verified page for every expected firm")
    return verified


# --------------------------------------------------------------------------- #
# Binder
# --------------------------------------------------------------------------- #


def _page_inputs(store: JobStore, plan: SummaryPlan, pages: dict[str, FirmPageCheckpoint] | None) -> list[_Input]:
    """Every verified firm page in plan order, placed under `pages/<page>.md`."""
    expected = tuple(firm.page for firm in plan.firms)
    if pages is None or not expected or tuple(pages) != expected:
        raise BatchError("Binder requires a verified firm page for every expected firm page")
    inputs = []
    for page, checkpoint in pages.items():
        stored = firm_page_attempt_root(page, checkpoint.attempt_id) / "output" / f"{page}.md"
        if checkpoint.page != page or Path(checkpoint.page_path) != store.path(stored):
            raise BatchError(f"Firm page checkpoint does not name its receipted page: {page}")
        sha256 = _receipted_hash(checkpoint.receipt, stored, "Firm page")
        inputs.append(_Input(stored, Path("pages") / f"{page}.md", sha256))
    return inputs


def _binder_item(pages: dict[str, FirmPageCheckpoint]) -> dict:
    return {"firm_page_receipts": [[page, checkpoint.receipt.sha256] for page, checkpoint in pages.items()]}


def _validate_binder_attempt(store: JobStore, attempt: AttemptRecord, inputs: list[_Input]) -> Path:
    """Require exactly the copied firm pages, the binder and its provenance, and a binder that opens."""
    from docx import Document

    root = binder_attempt_root(attempt.attempt_id)
    binder = root / "output" / "binder.docx"
    expected = {binder, root / "output" / "provenance" / "bind.md", *(root / item.copy for item in inputs)}
    if attempt_artifacts(store, root) != expected:
        raise BatchError("Binder attempt holds missing or unexpected files")
    _check_copies(store, root, inputs, "firm page")
    try:
        Document(str(store.path(binder)))
    except Exception as exc:
        raise BatchError(f"Binder does not open as a Word document: {exc}") from exc
    return binder


def verify_binder(
    store: JobStore, plan: SummaryPlan, pages: dict[str, FirmPageCheckpoint],
) -> BinderCheckpoint | None:
    """Verify the binder receipt against the plan, the firm page receipts and its artifacts.

    Returns None when no binder receipt exists; a completed binder attempt
    without a receipt fails.
    """
    completed = set()
    for attempt in store.attempts():
        if attempt.stage != BINDER_STAGE:
            continue
        if "binder" not in plan.stages or attempt.unit_id is not None or attempt.binding_sha256 != plan.sha256:
            raise BatchError("Recorded binder attempt does not belong to the summary plan")
        if attempt.status == "completed":
            completed.add(attempt.attempt_id)
    if not store.path(binder_receipt_path()).exists():
        if completed:
            raise BatchError("Missing binder receipt for a completed binder attempt")
        return None
    if "binder" not in plan.stages:
        raise BatchError("Unexpected binder receipt for a summary plan without the binder")
    inputs = _page_inputs(store, plan, pages)
    receipt, attempt = read_item_receipt(
        store, plan, binder_receipt_path(), stage=BINDER_STAGE, item_key=None, item=_binder_item(pages),
        attempt_root=binder_attempt_root, missing_ok=False,
    )
    if completed - {attempt.attempt_id}:
        raise BatchError("Binder receipt does not name the completed binder attempt")
    binder = _validate_binder_attempt(store, attempt, inputs)
    return BinderCheckpoint(receipt, store.path(binder))


def run_binder_stage(
    writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, pages: dict[str, FirmPageCheckpoint],
) -> BinderCheckpoint:
    """Reuse a verified binder or bind exactly the verified firm pages in a new attempt.

    Re-verifies the full expected digest and firm page receipt sets first
    and withholds the binder when any check fails.
    """
    if "binder" not in plan.stages:
        raise BatchError("Summary plan does not select the binder")
    expected = tuple(firm.page for firm in plan.firms)
    if pages is None or tuple(pages) != expected:
        raise BatchError("Binder requires a verified firm page for every expected firm page")
    _check_results(plan, batch)
    digests = verify_digests(writer, plan, batch)
    if tuple(digests) != tuple(source.source_id for source in plan.sources):
        raise BatchError("Binder requires a verified digest for every included source")
    current = verify_firm_pages(writer, plan, digests)
    if tuple(current) != expected or any(
            current[page].receipt.sha256 != pages[page].receipt.sha256
            or current[page].page_path != pages[page].page_path for page in expected):
        raise BatchError("Firm page receipts changed or are missing before binding")
    inputs = _page_inputs(writer, plan, current)

    existing = verify_binder(writer, plan, current)
    if existing is not None:
        return existing

    attempt = writer.begin_attempt(BINDER_STAGE, plan.sha256, unit_id=None)
    root = binder_attempt_root(attempt.attempt_id)
    try:
        _copy_inputs(writer, root, inputs, "firm page")
        binder = root / "output" / "binder.docx"
        written = summarize.bind_pages(
            writer.path(root / "pages"), writer.path(binder),
            title=plan.settings.binder_title, format_markdown=plan.settings.format_markdown,
        )
        if Path(written).absolute() != writer.path(binder):
            raise BatchError("Binder engine wrote an unexpected binder path")
        _validate_binder_attempt(writer, attempt, inputs)
        # The binder is sealed only after its structure matches the bound pages.
        try:
            summarize.verify_binder_document(
                writer.path(binder), writer.path(root / "pages"), title=plan.settings.binder_title,
                format_markdown=plan.settings.format_markdown, expected_pages=len(plan.firms),
            )
        except summarize.SummarizeError as exc:
            raise BatchError(f"Binder stage stopped before sealing: {exc}") from exc
    except (KeyboardInterrupt, SystemExit):
        writer.finish_attempt(attempt.attempt_id, "interrupted")
        raise
    except Exception as exc:
        writer.finish_attempt(attempt.attempt_id, "failed", error=str(exc))
        raise
    # Sealed outside the handlers: a stop during or after sealing leaves the
    # attempt running, and the next run's recovery completes a sealed attempt.
    seal_item_receipt(
        writer, plan, binder_receipt_path(), stage=BINDER_STAGE, attempt=attempt, root=root,
        item=_binder_item(current),
    )
    writer.finish_attempt(attempt.attempt_id, "completed")
    checkpoint = verify_binder(writer, plan, current)
    if checkpoint is None:
        raise BatchError("Binder stage did not publish a verified binder")
    return checkpoint
