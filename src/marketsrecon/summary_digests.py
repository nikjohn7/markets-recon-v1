"""Per-source digests for a summary run, one engine call set per included source.

Each included source is digested by `summarize.run_digests` with its unit's
verified run directory, the batch's authoritative `results.json` and `only`
set to that source. Each attempt writes under
`work/digests/<source_id>/<attempt_id>/` in the summary store: the digest at
`output/<source_id>.json`, its provenance at `output/provenance/digest.md`
and its model records under `model-records/`. A digest receipt at
`checkpoints/digests/<source_id>.json` covers every file in the attempt
directory and carries `receipt_details(plan, attempt_id, source_id=...,
unit_receipt_sha256=...)`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from marketsrecon import results as rc
from marketsrecon import summarize
from marketsrecon.batch_dispatch import CallRecord, DispatchError, verify_call_record
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import AttemptRecord, JobStore, Receipt
from marketsrecon.batch_workers import EngineCall, PreparedItem, run_items
from marketsrecon.llm import Runner
from marketsrecon.model_access import request_settings
from marketsrecon.recording import RecordingContext, attempt_index, content_hash, index_entry
from marketsrecon.summary_dispatch import SummaryDispatch, read_summary_calls, verify_attempt_calls
from marketsrecon.summary_plan import IncludedSource, SummaryPlan
from marketsrecon.summary_store import (
    DIGEST_STAGE,
    SummaryWriter,
    VerifiedBatch,
    attempt_artifacts,
    digest_attempt_root,
    digest_receipt_path,
    read_item_receipt,
    seal_item_receipt,
    verify_source_run,
)


_DIGEST_FIELDS = frozenset({"firm", "document_title", "url", "date", "themes", "stances", "results_content_sha256"})


@dataclass(frozen=True, slots=True)
class DigestCheckpoint:
    """A verified digest receipt and the absolute path of its digest JSON."""

    source_id: str
    receipt: Receipt
    digest: Path

    @property
    def attempt_id(self) -> str:
        return self.receipt.details["attempt_id"]


def _item(source: IncludedSource) -> dict:
    return {"source_id": source.source_id, "unit_receipt_sha256": source.unit_receipt_sha256}


def _document(batch: VerifiedBatch, source: IncludedSource) -> tuple[rc.DocumentVersion, bool]:
    """The source's document in the results and whether the engine writes a versioned digest path."""
    versions = [document for document in batch.results.documents if document.source_id == source.source_id]
    matches = [document for document in versions if document.document_version_id == source.document_version_id]
    if len(matches) != 1:
        raise BatchError(f"Results hold no planned document for source: {source.source_id}")
    return matches[0], len(versions) > 1


def _digest_path(root: Path, document: rc.DocumentVersion, versioned: bool) -> Path:
    """The digest path `summarize.run_digests` writes for one document under `root`."""
    if versioned:
        return root / "output" / "document-versions" / f"{document.document_version_id}.json"
    return root / "output" / f"{document.source_id}.json"


def _check_unit(batch: VerifiedBatch, source: IncludedSource) -> None:
    unit = batch.units.get(source.unit_id)
    if unit is None or unit.receipt.sha256 != source.unit_receipt_sha256:
        raise BatchError(f"Unit receipt changed for summary source: {source.source_id}")


def _validate_attempt(
    store: JobStore, plan: SummaryPlan, batch: VerifiedBatch, source: IncludedSource, attempt: AttemptRecord,
    calls: tuple[CallRecord, ...],
) -> Path:
    """Validate a digest attempt's records and outputs; return its store-relative digest path.

    The attempt's reservations must verify against its saved model records and
    end in a successful call for this source and document; the record index
    must list exactly those records; the attempt directory must hold exactly
    the digest, its provenance report and the model records; and the digest
    must parse, name the source's document and carry the plan's results version.
    """
    source_id = source.source_id
    root = digest_attempt_root(source_id, attempt.attempt_id)
    document, versioned = _document(batch, source)
    try:
        selected = verify_attempt_calls(store, attempt, calls)
    except BatchError as exc:
        raise BatchError(f"Digest model records do not verify for source {source_id}: {exc}") from exc
    if not selected or selected[-1].status != "success":
        raise BatchError(f"Digest attempt did not end in a successful model call: {source_id}")

    record_dir = root / "model-records"
    entries = []
    for call in selected:
        raw = verify_call_record(store, call, metadata=True)
        if (raw is None or raw["run_id"] != attempt.attempt_id or raw["stage"] != DIGEST_STAGE
                or raw["source_id"] != source_id or list(raw["upstream_lineage"]) != [document.document_version_id]
                or call.record_dir != record_dir.as_posix()):
            raise BatchError(f"Digest model record does not match its source or attempt: {source_id}")
        entries.append(index_entry(Path(call.expected_record_path).name, raw))
    try:
        index = json.loads(store.path(record_dir / "index.json").read_text(encoding="utf-8"))
        if content_hash(index) != content_hash(attempt_index(attempt.attempt_id, entries)):
            raise ValueError
    except (OSError, ValueError, TypeError) as exc:
        raise BatchError(f"Digest model record index differs from its reservations: {source_id}") from exc

    digest = _digest_path(root, document, versioned)
    expected = {
        digest, root / "output" / "provenance" / "digest.md", record_dir / "index.json",
        *(Path(call.expected_record_path) for call in selected),
    }
    if attempt_artifacts(store, root) != expected:
        raise BatchError(f"Digest attempt holds missing or unexpected files: {source_id}")

    try:
        text = store.path(digest).read_text(encoding="utf-8")
        payload = summarize.parse_digest(text)
        if json.loads(text) != payload:
            raise ValueError("digest is not a plain JSON object")
    except (OSError, ValueError) as exc:
        raise BatchError(f"Digest does not parse for source {source_id}: {exc}") from exc
    fields = _DIGEST_FIELDS | ({"document_version_id"} if versioned else set())
    identity = (document.firm, document.title, document.url, document.date_iso or "")
    if (set(payload) != fields
            or (payload["firm"], payload["document_title"], payload["url"], payload["date"]) != identity
            or payload["results_content_sha256"] != plan.batch.results_content_sha256
            or (versioned and payload["document_version_id"] != document.document_version_id)):
        raise BatchError(f"Digest does not match its source document or results version: {source_id}")
    return digest


def verify_digests(
    store: JobStore, plan: SummaryPlan, batch: VerifiedBatch, *, active: bool = False,
) -> dict[str, DigestCheckpoint]:
    """Verify every published digest receipt, keyed by source ID in plan order.

    Each receipt must match the plan, the current batch inputs and its
    artifact hashes. A completed digest attempt without a receipt fails.
    With `active`, receipts another writer may still publish are skipped.
    """
    sources = {source.source_id: source for source in plan.sources}
    for path in store.path("checkpoints/digests").glob("*.json"):
        if path.stem not in sources:
            raise BatchError(f"Unexpected digest receipt for a source outside the summary plan: {path.name}")
    completed: dict[str, set[str]] = {source_id: set() for source_id in sources}
    for attempt in store.attempts():
        if attempt.stage != DIGEST_STAGE:
            continue
        if attempt.unit_id not in sources or attempt.binding_sha256 != plan.sha256:
            raise BatchError("Recorded digest attempt does not belong to the summary plan")
        if attempt.status == "completed":
            completed[attempt.unit_id].add(attempt.attempt_id)

    ledger = None
    verified = {}
    for source in plan.sources:
        source_id = source.source_id
        finished = completed[source_id]
        if active and not finished:
            # An active writer can publish the receipt after this snapshot.
            continue
        found = read_item_receipt(
            store, plan, digest_receipt_path(source_id), stage=DIGEST_STAGE, item_key=source_id,
            item=_item(source), attempt_root=lambda attempt_id, key=source_id: digest_attempt_root(key, attempt_id),
        )
        if found is None:
            if finished:
                raise BatchError(f"Missing digest receipt for a completed digest attempt: {source_id}")
            continue
        receipt, attempt = found
        if finished - {attempt.attempt_id}:
            raise BatchError(f"Digest receipt does not name the completed digest attempt: {source_id}")
        _check_unit(batch, source)
        if ledger is None:
            ledger = read_summary_calls(store, recover_outcomes=False)
        digest = _validate_attempt(store, plan, batch, source, attempt, ledger)
        verified[source_id] = DigestCheckpoint(source_id, receipt, store.path(digest))
    return verified


class _DigestItem:
    """Digest one included source in a new attempt; the digest call may run in a worker process."""

    def __init__(
        self, writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, dispatch: SummaryDispatch,
        source: IncludedSource, *, workers: int,
    ):
        self.writer = writer
        self.plan = plan
        self.batch = batch
        self.dispatch = dispatch
        self.source = source
        self.workers = workers
        self.run_dir: Path | None = None

    def begin(self) -> AttemptRecord:
        if self.dispatch.used >= self.dispatch.approval.call_limit:
            raise DispatchError(f"Authorized summary call limit exhausted ({self.dispatch.used} used)")
        return self.writer.begin_attempt(
            DIGEST_STAGE, self.plan.sha256, unit_id=self.source.source_id, workers=self.workers,
        )

    def prepare(self, attempt: AttemptRecord) -> PreparedItem:
        source_id = self.source.source_id
        root = digest_attempt_root(source_id, attempt.attempt_id)
        _check_unit(self.batch, self.source)
        self.run_dir = verify_source_run(self.batch, self.plan, source_id)
        context = RecordingContext(attempt.attempt_id, self.writer.path(root / "model-records"), DIGEST_STAGE,
                                   request_settings=request_settings(self.plan.model_access))
        settings = self.plan.settings.digest
        call = EngineCall(summarize.run_digests, {
            "run_dir": self.run_dir, "results_path": self.batch.results_path,
            "out_dir": self.writer.path(root / "output"), "only": {source_id},
            "engine": settings.engine, "model": settings.model, "effort": settings.effort,
        }, context)
        return PreparedItem(call, self.dispatch.reservation(attempt, context))

    def check(self, attempt: AttemptRecord, written: list[Path]) -> None:
        source_id = self.source.source_id
        # The engine resolves the work folder again during the call; a folder or
        # unit that changed meanwhile fails the attempt instead of being trusted.
        try:
            if verify_source_run(self.batch, self.plan, source_id) != self.run_dir:
                raise BatchError("unit run directory changed")
        except BatchError as exc:
            raise BatchError(f"Unit work folder or checkpoint changed during the digest call for source "
                             f"{source_id}: {exc}") from exc
        calls = self.dispatch.attempt_calls(attempt)
        digest = _validate_attempt(self.writer, self.plan, self.batch, self.source, attempt, calls)
        if [Path(path).absolute() for path in written] != [self.writer.path(digest)]:
            raise BatchError(f"Digest engine wrote an unexpected digest set for source: {source_id}")

    def seal(self, attempt: AttemptRecord, checked: None) -> None:
        source_id = self.source.source_id
        seal_item_receipt(
            self.writer, self.plan, digest_receipt_path(source_id), stage=DIGEST_STAGE, attempt=attempt,
            root=digest_attempt_root(source_id, attempt.attempt_id), item=_item(self.source),
        )
        self.writer.finish_attempt(attempt.attempt_id, "completed")


def run_digest_stage(
    writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, dispatch: SummaryDispatch, *,
    runner: Runner | None, workers: int,
) -> dict[str, DigestCheckpoint]:
    """Reuse verified digests and digest every other included source in a new attempt.

    Up to `workers` digests run at once. Calls `verify_source_run` before
    and after each digest call and passes an explicit recording context
    inside the attempt directory, bound through `dispatch`. Returns every
    included source's verified checkpoint in plan order.
    """
    existing = verify_digests(writer, plan, batch)
    pending = [
        _DigestItem(writer, plan, batch, dispatch, source, workers=workers)
        for source in plan.sources if source.source_id not in existing
    ]
    run_items(writer, pending, workers=workers, runner=runner)
    verified = verify_digests(writer, plan, batch)
    if tuple(verified) != tuple(source.source_id for source in plan.sources):
        raise BatchError("Digest stage did not publish a verified digest for every included source")
    return verified
