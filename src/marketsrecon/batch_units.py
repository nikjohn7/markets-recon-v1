"""Execute and verify the smallest restartable source processing unit."""
from __future__ import annotations

import csv
import json
import os
import shutil
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from marketsrecon import assemble, ingest, run
from marketsrecon.batch_dispatch import BatchDispatch, CallRecord, read_calls, verify_call_record
from marketsrecon.batch_plan import (
    BatchError,
    BatchPlan,
    BatchUnit,
    FrozenFile,
    FrozenSource,
    engine_hashes,
    file_sha256,
)
from marketsrecon.batch_store import AttemptRecord, JobStore, JobWriter, Receipt
from marketsrecon.batch_workers import EngineCall, PreparedItem
from marketsrecon.csvio import read_csv
from marketsrecon.llm import Runner
from marketsrecon.model_access import request_settings
from marketsrecon.recording import RecordingContext, attempt_index, content_hash, index_entry
from marketsrecon.results import ModelRecordRef
from marketsrecon.source_records import SourceRecords, parse_source_records


UNIT_STAGE = "unit"
_SOURCE_FAILURES = frozenset({"ingest_error", "engine_error", "json_parse_error", "checker_error"})
_RUN_ARTIFACTS = (
    "output.csv", "source_records.json", "failures.csv", "manifest.md",
    "output-client.csv", "output-client.xlsx", "failures-client.csv", "failures-client.xlsx",
)


@dataclass(frozen=True, slots=True)
class UnitCheckpoint:
    unit: BatchUnit
    receipt: Receipt
    output_csv: Path
    failed_source_ids: tuple[str, ...]

    @property
    def attempt_id(self) -> str:
        return self.receipt.details["attempt_id"]

    @property
    def run_dir(self) -> Path:
        """The sealed engine run directory that holds the unit's outputs."""
        return self.output_csv.parent


def _checkpoint_path(unit: BatchUnit) -> Path:
    return Path("checkpoints/units") / f"{unit.unit_id}.json"


def _attempt_root(unit: BatchUnit, attempt_id: str) -> Path:
    return Path("work/units") / unit.unit_id / attempt_id


def _engine_paths(root: Path) -> tuple[Path, Path]:
    return root / "engine" / root.name, root / "engine/work" / root.name


def _artifacts(store: JobStore, root: Path) -> set[Path]:
    files = set()
    for directory, folders, names in os.walk(store.path(root)):
        location = Path(directory).relative_to(store.root)
        for name in folders:
            store.path(location / name)
        for name in names:
            relative = location / name
            path = store.path(relative)
            if not path.is_file():
                raise BatchError(f"Unit artifact is not a regular file: {relative}")
            if name != ".index.lock":
                files.add(relative)
    return files


def _read_checkpoint(
    store: JobStore, plan: BatchPlan, unit: BatchUnit, sources: tuple[FrozenSource, ...], completed: set[str],
    calls: dict[str, list[CallRecord]],
) -> UnitCheckpoint | None:
    receipt = store.read_receipt(
        _checkpoint_path(unit), kind="unit", binding_sha256=plan.sha256, missing_ok=True,
    )
    if receipt is None:
        if completed:
            raise BatchError(f"Missing receipt for completed unit: {unit.unit_id}")
        return None

    details = receipt.details
    try:
        if set(details) != {"attempt_id", "unit_id", "source_ids", "failed_source_ids"}:
            raise ValueError
        if (not isinstance(details["attempt_id"], str) or not isinstance(details["source_ids"], list)
                or not isinstance(details["failed_source_ids"], list)):
            raise ValueError
        attempt = store.read_attempt(details["attempt_id"])
        failed = tuple(details["failed_source_ids"])
        if (details["unit_id"] != unit.unit_id or tuple(details["source_ids"]) != unit.source_ids
                or failed != tuple(source_id for source_id in unit.source_ids if source_id in failed)
                or attempt.stage != UNIT_STAGE or attempt.unit_id != unit.unit_id
                or attempt.binding_sha256 != plan.sha256 or attempt.status not in {"running", "completed"}
                or completed - {attempt.attempt_id}):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise BatchError(f"Invalid checkpoint details for unit: {unit.unit_id}") from exc

    root = _attempt_root(unit, attempt.attempt_id)
    artifacts = _artifacts(store, root)
    if artifacts != {Path(item.path) for item in receipt.artifacts}:
        raise BatchError(f"Checkpoint artifact set differs for unit: {unit.unit_id}")
    if failed != _validate_checkpoint(store, root, unit, sources, calls.get(attempt.attempt_id, ()), artifacts):
        raise BatchError(f"Checkpoint failure accounting differs for unit: {unit.unit_id}")
    run_dir, _ = _engine_paths(root)
    return UnitCheckpoint(unit, receipt, store.path(run_dir / "output.csv"), failed)


def verify_units(
    store: JobStore, plan: BatchPlan, attempts: tuple[AttemptRecord, ...], calls: tuple[CallRecord, ...], *,
    active: bool = False,
) -> dict[str, UnitCheckpoint]:
    """Verify every published unit and retain manifest order by first member."""
    units = {unit.unit_id: unit for unit in plan.units}
    sources = {source.source_id: source for source in plan.manifest.sources}
    unit_sources = {unit.unit_id: tuple(sources[source_id] for source_id in unit.source_ids) for unit in plan.units}
    unit_attempts = []
    unit_calls = defaultdict(list)
    for call in calls:
        if call.scope == "batch":
            unit_calls[call.attempt_id].append(call)
    completed = {unit_id: set() for unit_id in units}
    for attempt in attempts:
        if attempt.stage != UNIT_STAGE:
            continue
        if attempt.unit_id not in units or attempt.binding_sha256 != plan.sha256:
            raise BatchError("Recorded extraction attempt does not belong to the frozen plan")
        unit_attempts.append(attempt)
        if attempt.status == "completed":
            completed[attempt.unit_id].add(attempt.attempt_id)
    for path in store.path("checkpoints/units").glob("*.json"):
        if path.stem not in units:
            raise BatchError(f"Unexpected unit receipt: {path.name}")
    verified = {}
    for unit in plan.units:
        finished = completed[unit.unit_id]
        if active and not finished:
            # An active writer can publish the receipt after our ledger snapshot.
            continue
        checkpoint = _read_checkpoint(store, plan, unit, unit_sources[unit.unit_id], finished, unit_calls)
        if checkpoint is not None:
            verified[unit.unit_id] = checkpoint
    sealed_attempt_ids = {unit.attempt_id for unit in verified.values()}
    for attempt in unit_attempts:
        if attempt.attempt_id in sealed_attempt_ids or (active and attempt.status == "running"):
            continue
        root = _attempt_root(units[attempt.unit_id], attempt.attempt_id)
        reservations = unit_calls.get(attempt.attempt_id, ())
        if reservations:
            _verify_captures(store, root, unit_sources[attempt.unit_id])
        _verify_recordings(store, root, units[attempt.unit_id], reservations, sealed=False)
    return verified


def verify_unit(store: JobStore, plan: BatchPlan, unit_id: str) -> UnitCheckpoint:
    """Re-verify one sealed unit checkpoint, its captured inputs and model records.

    Readers outside the batch writer use this before consuming a unit's run
    directory. A unit without a verified receipt fails explicitly.
    """
    units = {unit.unit_id: unit for unit in plan.units}
    if unit_id not in units:
        raise BatchError(f"Unit is absent from the frozen batch plan: {unit_id}")
    unit = units[unit_id]
    by_id = {source.source_id: source for source in plan.manifest.sources}
    sources = tuple(by_id[source_id] for source_id in unit.source_ids)
    completed = set()
    for attempt in store.attempts():
        if attempt.stage == UNIT_STAGE and attempt.unit_id == unit_id:
            if attempt.binding_sha256 != plan.sha256:
                raise BatchError("Recorded extraction attempt does not belong to the frozen plan")
            if attempt.status == "completed":
                completed.add(attempt.attempt_id)
    calls = defaultdict(list)
    for call in read_calls(store, recover_outcomes=False):
        if call.scope == "batch":
            calls[call.attempt_id].append(call)
    checkpoint = _read_checkpoint(store, plan, unit, sources, completed, calls)
    if checkpoint is None:
        raise BatchError(f"Missing receipt for unit: {unit_id}")
    return checkpoint


def _capture(frozen: FrozenFile, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(frozen.path, destination)
    if destination.stat().st_size != frozen.size or file_sha256(destination) != frozen.sha256:
        raise BatchError(f"Frozen input changed while being captured: {frozen.path}")


def _captured_paths(root: Path, source: FrozenSource) -> tuple[Path, Path | None]:
    directory = root / "inputs" / source.source_id
    return directory / f"document{source.local_file.path.suffix}", (
        directory / "companion.pdf" if source.pdf_file is not None else None
    )


def _capture_sources(store: JobStore, root: Path, sources: tuple[FrozenSource, ...]) -> list[ingest.SourceRecord]:
    rows, expected = [], []
    for source in sources:
        primary_path, pdf_path = _captured_paths(root, source)
        primary = store.path(primary_path)
        _capture(source.local_file, primary)
        row = source.csv_row()
        row["local_file"] = str(primary)
        pdf = None
        if pdf_path is not None:
            pdf = store.path(pdf_path)
            _capture(source.pdf_file, pdf)
            row["pdf_file"] = str(pdf)
        rows.append(row)
        expected.append(replace(source.engine_source(), local_path=primary, pdf_path=pdf))
    manifest = store.path(root / "sources.csv")
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=tuple(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    loaded = ingest.load_sources(manifest)
    if loaded != expected:
        raise BatchError("Captured source manifest cannot be honored by the engine")
    return loaded


def _verify_capture(store: JobStore, path: Path, frozen: FrozenFile) -> Path:
    captured = store.path(path)
    if not captured.is_file():
        raise BatchError(f"Missing captured input: {path}")
    try:
        if captured.stat().st_size == frozen.size and file_sha256(captured) == frozen.sha256:
            return captured
    except OSError as exc:
        raise BatchError(f"Cannot read captured input: {path}") from exc
    raise BatchError(f"Captured input differs from the frozen plan: {path}")


def _verify_captures(store: JobStore, root: Path, sources: tuple[FrozenSource, ...]) -> None:
    expected = []
    files = set()
    for source in sources:
        primary_path, pdf_path = _captured_paths(root, source)
        primary = _verify_capture(store, primary_path, source.local_file)
        files.add(primary_path)
        pdf = None
        if pdf_path is not None:
            pdf = _verify_capture(store, pdf_path, source.pdf_file)
            files.add(pdf_path)
        expected.append(replace(source.engine_source(), local_path=primary, pdf_path=pdf))
    try:
        loaded = ingest.load_sources(store.path(root / "sources.csv"))
    except (OSError, ValueError, csv.Error) as exc:
        raise BatchError(f"Cannot read captured source manifest: {root}") from exc
    if loaded != expected or files != _artifacts(store, root / "inputs"):
        raise BatchError(f"Captured source manifest or files differ from the frozen plan: {root}")


def _verify_model_inputs(store: JobStore, root: Path, record: dict, hashes: dict[Path, str]) -> None:
    for name, digest in record["input_file_hashes"].items():
        relative = Path(name).relative_to(store.root)
        relative.relative_to(root)
        path = store.path(relative)
        if path not in hashes:
            hashes[path] = file_sha256(path)
        if hashes[path] != digest:
            raise BatchError(f"Recorded model input differs from the captured file: {relative}")


def _verify_recordings(
    store: JobStore, root: Path, unit: BatchUnit, reservations: tuple[CallRecord, ...] | list[CallRecord], *,
    sealed: bool,
) -> dict[ModelRecordRef, dict]:
    input_hashes = {}

    def check(record: dict) -> None:
        source_id = record["source_id"]
        if (source_id is not None and source_id not in unit.source_ids
                or any(member not in unit.source_ids for member in record["upstream_lineage"])):
            raise ValueError("model record references a source outside the unit")
        _verify_model_inputs(store, root, record, input_hashes)

    return verify_recordings(store, root, reservations, sealed=sealed, label=f"unit: {unit.unit_id}", check=check)


def verify_recordings(
    store: JobStore, root: Path, reservations: tuple[CallRecord, ...] | list[CallRecord], *,
    sealed: bool, label: str, check: Callable[[dict], None], index_optional_without_calls: bool = False,
) -> dict[ModelRecordRef, dict]:
    """Match an attempt's saved model records and index to its call reservations.

    A sealed attempt may hold no pending, interrupted or unrecorded call.
    ``check`` verifies each saved record's sources and inputs for the attempt.
    A sealed attempt needs its recording index, so a sealed unit always does.
    Only a caller that passes ``index_optional_without_calls`` (a
    reconciliation attempt) may seal with no reservation and no index: it
    made no near-leaf call, so it never opened a recording index.
    """
    record_dir = root / "model-records"
    by_file = {Path(call.expected_record_path).name: call for call in reservations}
    actual_files = {path.name for path in store.path(record_dir).glob("*.json") if path.name != "index.json"}
    if (len(by_file) != len(reservations) or actual_files - by_file.keys()
            or any(call.record_dir != record_dir.as_posix() for call in reservations)):
        raise BatchError(f"Recording artifacts do not match the reservations for {label}")

    entries, records = {}, {}
    completed = set()
    try:
        for name, call in by_file.items():
            record = verify_call_record(store, call, metadata=True)
            if sealed and call.status in {"reserved", "interrupted", "recording_error"}:
                raise BatchError(f"Incomplete model record for reservation {call.sequence} of {label}")
            if record is None:
                continue
            check(record)
            entries[name] = index_entry(name, record)
            records[ModelRecordRef(call.call_id, call.model_attempt)] = entries[name]
            if call.status != "reserved":
                completed.add(name)
        index_path = store.path(record_dir / "index.json")
        unindexed_ok = not sealed or (index_optional_without_calls and not reservations)
        if unindexed_ok and not completed and not index_path.exists():
            return records
        index = json.loads(index_path.read_text(encoding="utf-8"))
        indexed = {entry["file"] for entry in index["attempts"]}
        expected = attempt_index(root.name, [entries[name] for name in indexed])
        if not completed <= indexed or content_hash(index) != content_hash(expected):
            raise ValueError("model recording index differs from the saved attempts")
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise BatchError(f"Cannot verify model recording artifacts for {label}") from exc
    return records


def _verify_sidecar_model_refs(records: SourceRecords, models: dict[ModelRecordRef, dict], unit: BatchUnit) -> None:
    documents = {doc.document_version_id: doc.source_id for doc in records.documents}

    def check(ref: ModelRecordRef | None, stage: str, *, source_id=None, chunk_id=None, success=False) -> None:
        if ref is None and not success:
            return
        model = models.get(ref)
        if (model is None or model["stage"] != stage
                or (stage != "shared_evidence" and model["source_id"] != source_id)
                or model["chunk_id"] != chunk_id or (success and model["status"] != "success")):
            raise BatchError(f"Typed source record has an invalid model attempt reference: {unit.unit_id}")

    for candidate in records.candidates:
        source_id = documents.get(candidate.document_version_id)
        check(candidate.model_record, "analyze", source_id=source_id, chunk_id=candidate.chunk.chunk_id, success=True)
        check(candidate.visual_verifier_record, "visual_verifier", source_id=source_id, chunk_id=candidate.chunk.chunk_id)
    for passage in records.passages:
        check(passage.checker.model_record, "checker", source_id=documents.get(passage.document_version_id),
              success=passage.checker.status in {"confirmed", "unclear"})
    for decision in records.decisions:
        check(decision.model_record, "shared_evidence" if decision.stage == "shared_evidence" else "arbiter")


def _validate_outputs(
    store: JobStore, root: Path, unit: BatchUnit, sources: tuple[FrozenSource, ...],
    models: dict[ModelRecordRef, dict], artifacts: set[Path],
) -> tuple[str, ...]:
    run_dir, work_dir = _engine_paths(root)
    try:
        records = parse_source_records(store.path(run_dir / "source_records.json").read_text(encoding="utf-8"))
        columns, rows = read_csv(store.path(run_dir / "output.csv"))
        failure_columns, failures = read_csv(store.path(run_dir / "failures.csv"), spreadsheet_escaped=True)
    except (OSError, ValueError, csv.Error) as exc:
        raise BatchError(f"Cannot validate artifacts for unit: {unit.unit_id}") from exc
    if (tuple(columns) != assemble.OUTPUT_COLUMNS or tuple(failure_columns) != assemble.FAILURE_COLUMNS
            or any(None in row or None in row.values() for row in (*rows, *failures))):
        raise BatchError(f"Invalid source output CSV for unit: {unit.unit_id}")
    csv_failures = [(row["reason_code"], row["source_id"], row["chunk_id"]) for row in failures]
    typed_failures = [(item.reason_code, item.source_ref, item.chunk_id) for item in records.failures]
    if len(rows) != len(records.rows) or csv_failures != typed_failures:
        raise BatchError(f"CSV and typed source records disagree for unit: {unit.unit_id}")

    documents = {item.source_id: item for item in records.documents}
    ingest_failures = {item.source_ref for item in records.failures if item.reason_code == "ingest_error"}
    if (tuple(documents) != tuple(source_id for source_id in unit.source_ids if source_id not in ingest_failures)
            or len(documents) != len(records.documents)
            or any(item.source_ref not in unit.source_ids for item in records.failures)):
        raise BatchError(f"Source accounting is incomplete for unit: {unit.unit_id}")

    for source in sources:
        record = documents.get(source.source_id)
        # A PDF source's typed record names the PDF itself as its PDF.
        pdf_hash = source.pdf_file.sha256 if source.pdf_file else source.local_file.sha256 if source.pdf_only else None
        if record is not None and (
            record.firm, record.title, record.url, record.source_type,
            record.source_sha256, record.pdf_sha256, record.group_id,
        ) != (source.firm, source.source, source.url, source.engine_source().source_type, source.local_file.sha256,
              pdf_hash, unit.group_id):
            raise BatchError(f"Typed source record differs from frozen source: {source.source_id}")
        if record is not None:
            source_work = work_dir / source.source_id
            primary, pdf = _captured_paths(root, source)
            required = {"snapshot.txt", "chunks.json", "ingest_meta.json", "memory.md"}
            _verify_capture(store, source_work / primary.name, source.local_file)
            if pdf is not None:
                _verify_capture(store, source_work / pdf.name, source.pdf_file)
                required.update(("pdf_snapshot.txt", "pdf_inventory_audit.json"))
            if not {source_work / name for name in required} <= artifacts:
                raise BatchError(f"Source snapshot artifacts are incomplete: {source.source_id}")
    _verify_sidecar_model_refs(records, models, unit)
    failed = {item.source_ref for item in records.failures if item.reason_code in _SOURCE_FAILURES}
    return tuple(source_id for source_id in unit.source_ids if source_id in failed)


def _validate_checkpoint(
    store: JobStore, root: Path, unit: BatchUnit, sources: tuple[FrozenSource, ...],
    calls: tuple[CallRecord, ...] | list[CallRecord], artifacts: set[Path],
) -> tuple[str, ...]:
    run_dir, _ = _engine_paths(root)
    if not {run_dir / name for name in _RUN_ARTIFACTS} <= artifacts:
        raise BatchError(f"Engine output set is incomplete for unit: {unit.unit_id}")
    _verify_captures(store, root, sources)
    models = _verify_recordings(store, root, unit, calls, sealed=True)
    return _validate_outputs(store, root, unit, sources, models, artifacts)


def _run_engine(*, runner: Runner | None, context: RecordingContext, options: dict, **arguments) -> Path:
    """Run one unit's engine pipeline; this may run in a worker process."""
    _, _, run_dir = run.run_pipeline(runner=runner, context=context, **arguments, **options)
    return Path(run_dir)


class UnitItem:
    """Run one unit in a new attempt and seal its verified outputs as a unit checkpoint.

    The coordinating writer captures the unit's inputs, reserves its model
    calls and validates and seals its outputs. The engine pipeline may run in
    a worker process.
    """

    def __init__(self, writer: JobWriter, plan: BatchPlan, unit: BatchUnit, dispatch: BatchDispatch, *, workers: int):
        self.writer = writer
        self.plan = plan
        self.unit = unit
        self.dispatch = dispatch
        self.workers = workers
        by_id = {source.source_id: source for source in plan.manifest.sources}
        self.sources = tuple(by_id[source_id] for source_id in unit.source_ids)

    def begin(self) -> AttemptRecord:
        if engine_hashes() != self.plan.implementation:
            raise BatchError("Frozen engine code, prompts, taxonomy or schema changed")
        return self.writer.begin_attempt(
            UNIT_STAGE, self.plan.sha256, unit_id=self.unit.unit_id, workers=self.workers,
        )

    def prepare(self, attempt: AttemptRecord) -> PreparedItem:
        root = _attempt_root(self.unit, attempt.attempt_id)
        loaded = _capture_sources(self.writer, root, self.sources)
        context = RecordingContext(attempt.attempt_id, self.writer.path(root / "model-records"), "run",
                                   request_settings=request_settings(self.plan.model_access))
        group_map = None if self.unit.group_id is None else dict.fromkeys(self.unit.source_ids, self.unit.group_id)
        call = EngineCall(_run_engine, {
            "sources": loaded, "run_id": attempt.attempt_id, "out_root": self.writer.path(root / "engine"),
            "resolved_group_map": group_map, "options": self.plan.settings.pipeline_options(),
        }, context)
        return PreparedItem(call, self.dispatch.reservation(attempt, context))

    def check(self, attempt: AttemptRecord, run_dir: Path) -> tuple[set[Path], tuple[str, ...]]:
        root = _attempt_root(self.unit, attempt.attempt_id)
        if run_dir != self.writer.path(root / "engine") / attempt.attempt_id:
            raise BatchError(f"Engine output directory differs for unit: {self.unit.unit_id}")
        artifacts = _artifacts(self.writer, root)
        calls = self.dispatch.attempt_calls(attempt)
        return artifacts, _validate_checkpoint(self.writer, root, self.unit, self.sources, calls, artifacts)

    def seal(self, attempt: AttemptRecord, checked: tuple[set[Path], tuple[str, ...]]) -> None:
        artifacts, failed = checked
        self.writer.seal_receipt(
            _checkpoint_path(self.unit), kind="unit", binding_sha256=self.plan.sha256, artifacts=artifacts,
            details={"attempt_id": attempt.attempt_id, "unit_id": self.unit.unit_id,
                     "source_ids": list(self.unit.source_ids), "failed_source_ids": list(failed)},
        )
        self.writer.finish_attempt(attempt.attempt_id, "completed")
