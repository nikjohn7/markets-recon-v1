"""Reconcile verified extraction units and publish their authoritative exports."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook

from marketsrecon import export, reconcile, result_projection, results
from marketsrecon.batch_dispatch import NEARLEAF_STAGE, BatchDispatch, CallRecord, read_calls
from marketsrecon.batch_plan import RECONCILE_STAGE, BatchError, BatchPlan
from marketsrecon.batch_store import AttemptRecord, JobStore, JobWriter, Receipt, _sync_directory
from marketsrecon.batch_units import UnitCheckpoint, verify_recordings
from marketsrecon.csvio import clean_cell, read_csv
from marketsrecon.llm import Runner
from marketsrecon.recording import RecordingContext
from marketsrecon.transport_inputs import AccessStop


_DIRECTORIES = {"reconcile": Path("reconciled"), "export": Path("exports")}
_RECONCILE_FILES = (
    "results.json", "output.csv", "reconcile-audit.csv", "reconcile-summary.md",
    "reconcile-failures-client.csv", "all-failures.csv", "failures.csv", "pagecheck-audit.csv",
)
# The near-leaf pass adds its row audit and the cross-firm coverage advisory.
_NEARLEAF_FILES = ("reconcile-nearleaf-audit.csv", "taxonomy-coverage-review.csv")
_PREPARED = "publication.json"


@dataclass(frozen=True, slots=True)
class PublicationStatus:
    completed_outputs: tuple[str, ...] = ()
    review_status: str = "none"
    has_failures: bool = False
    attempt_ids: tuple[str, ...] = ()
    prepared_attempt_id: str | None = None


def _receipt_path(stage: str) -> Path:
    return Path("checkpoints") / f"{stage}.json"


def _attempt_directory(attempt: AttemptRecord) -> Path:
    return Path("work/publications") / attempt.stage / attempt.attempt_id


def _files(plan: BatchPlan, stage: str) -> tuple[str, ...]:
    if stage == "reconcile":
        return (*_RECONCILE_FILES, *(_NEARLEAF_FILES if plan.settings.reconcile_near_leaf else ()))
    return (
        f"{plan.export_stem}.csv", f"{plan.export_stem}.xlsx", "failures-client.csv",
        "failures-client.xlsx", "export-report.md",
    )


def _unit_inputs(plan: BatchPlan, units: dict[str, UnitCheckpoint]) -> list[list[str]]:
    if set(units) != {unit.unit_id for unit in plan.units}:
        raise BatchError("Publication requires all frozen unit checkpoints")
    return [[unit.unit_id, units[unit.unit_id].receipt.sha256] for unit in plan.units]


def _inputs(plan: BatchPlan, stage: str, units: dict[str, UnitCheckpoint], upstream: Receipt | None) -> list[list[str]]:
    if stage == "reconcile":
        return _unit_inputs(plan, units)
    if upstream is None:
        raise BatchError("Export requires a verified reconciliation receipt")
    return [["reconcile", upstream.sha256]]


def _prepared_details(
    store: JobStore, plan: BatchPlan, stage: str, directory: Path, inputs: list[list[str]],
) -> dict:
    record = store.read_record(directory / _PREPARED)
    try:
        if set(record) != {"plan_sha256", "stage", "attempt_id", "inputs", "files"}:
            raise ValueError
        if record["plan_sha256"] != plan.sha256 or record["stage"] != stage or record["inputs"] != inputs:
            raise ValueError
        attempt = store.read_attempt(record["attempt_id"])
        if (attempt.stage != stage or attempt.binding_sha256 != plan.sha256 or attempt.unit_id is not None
                or attempt.status not in {"running", "completed"}):
            raise ValueError
        if directory not in (_DIRECTORIES[stage], _attempt_directory(attempt) / "output"):
            raise ValueError
        if record["files"] != _fingerprints(store, plan, stage, directory):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise BatchError(f"Prepared {stage} output does not match its plan, inputs or artifacts") from exc
    return {"attempt_id": attempt.attempt_id, "inputs": inputs}


def _fingerprints(store: JobStore, plan: BatchPlan, stage: str, directory: Path) -> dict:
    files = _files(plan, stage)
    found = {path.name for path in store.path(directory).iterdir()} - {_PREPARED}
    if found != set(files):
        raise BatchError(f"Unexpected or missing files in {stage} output")
    fingerprints = {}
    for name in files:
        artifact = store._artifact(directory / name)
        if artifact.size == 0:
            raise BatchError(f"Empty {stage} artifact: {name}")
        fingerprints[name] = [artifact.sha256, artifact.size]
    return fingerprints


def _authoritative(store: JobStore, directory: Path = _DIRECTORIES["reconcile"]) -> results.ResultsFile:
    try:
        return results.load_results(store.path(directory / "results.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BatchError("Cannot validate published authoritative results") from exc


def _unit_output_hashes(store: JobStore, units: dict[str, UnitCheckpoint]) -> dict[str, str]:
    """The sealed hash of each verified unit's output CSV, keyed as model records name inputs."""
    hashes = {}
    for checkpoint in units.values():
        relative = checkpoint.output_csv.relative_to(store.root).as_posix()
        digests = [item.sha256 for item in checkpoint.receipt.artifacts if item.path == relative]
        if len(digests) != 1:
            raise BatchError(f"Unit receipt does not seal its output CSV: {checkpoint.unit.unit_id}")
        hashes[str(checkpoint.output_csv)] = digests[0]
    return hashes


def _verify_reconcile_recordings(
    store: JobStore, attempt: AttemptRecord, calls: tuple[CallRecord, ...] | list[CallRecord],
    units: dict[str, UnitCheckpoint], *, sealed: bool,
) -> None:
    """Check a reconciliation attempt's near-leaf records against its reservations.

    Its model inputs are the unit output CSVs, so each recorded input hash must
    equal the hash sealed in the verified unit receipts.
    """
    expected = _unit_output_hashes(store, units)

    def check(record: dict) -> None:
        if record["stage"] != NEARLEAF_STAGE or record["source_id"] is not None or record["chunk_id"] is not None:
            raise ValueError("reconciliation records only near-leaf judgments")
        if record["input_file_hashes"] != expected:
            raise BatchError(f"Recorded reconciliation inputs differ from the verified unit outputs: {attempt.attempt_id}")

    verify_recordings(
        store, _attempt_directory(attempt), calls, sealed=sealed,
        label=f"reconciliation attempt: {attempt.attempt_id}", check=check,
        # A reconciliation with no near-leaf cluster makes no model call and
        # writes no recording index; a unit's verification stays strict.
        index_optional_without_calls=True,
    )


def verify_publications(
    store: JobStore, plan: BatchPlan, units: dict[str, UnitCheckpoint],
    calls: tuple[CallRecord, ...] | None = None,
) -> PublicationStatus:
    """Check every public receipt and reconciliation record, and identify an interrupted promotion."""
    attempts = {stage: [] for stage in _DIRECTORIES}
    for attempt in store.attempts():
        if attempt.stage not in attempts:
            continue
        if (attempt.stage not in plan.outputs or attempt.binding_sha256 != plan.sha256
                or attempt.unit_id is not None):
            raise BatchError("Recorded publication attempt does not belong to the frozen plan")
        attempts[attempt.stage].append(attempt)

    completed = []
    prepared = None
    upstream = None
    review = "none"
    for stage, directory in _DIRECTORIES.items():
        required = {directory / name for name in (*_files(plan, stage), _PREPARED)}
        receipt = store.read_receipt(
            _receipt_path(stage), kind=stage, binding_sha256=plan.sha256, required=required, missing_ok=True,
        )
        final_exists = store.path(directory).exists()
        if stage not in plan.outputs and (receipt is not None or final_exists):
            raise BatchError(f"Unselected output stage has published artifacts: {stage}")
        finished = {attempt.attempt_id for attempt in attempts[stage] if attempt.status == "completed"}
        if receipt is not None or final_exists:
            inputs = _inputs(plan, stage, units, upstream)
            details = _prepared_details(store, plan, stage, directory, inputs)
            if receipt is not None:
                if (receipt.details != details or {Path(item.path) for item in receipt.artifacts} != required
                        or finished - {details["attempt_id"]}):
                    raise BatchError(f"Invalid {stage} publication receipt")
                completed.append((stage, details["attempt_id"]))
                upstream = receipt
                if stage == "reconcile":
                    data = _authoritative(store)
                    review = results.derive_review_status(reason for row in data.results for reason in row.review_reasons)
                continue
            prepared = details["attempt_id"]
        elif isinstance(store, JobWriter):
            # An active writer may rename its staging directory at any time.
            # Inspect pre-rename artifacts only while holding the same lock.
            for attempt in attempts[stage]:
                output = _attempt_directory(attempt) / "output"
                if attempt.status == "running" and store.path(output / _PREPARED).exists():
                    inputs = _inputs(plan, stage, units, upstream)
                    details = _prepared_details(store, plan, stage, output, inputs)
                    if prepared is not None:
                        raise BatchError(f"Multiple prepared publication attempts include {stage}")
                    prepared = details["attempt_id"]
        if finished:
            raise BatchError(f"Missing receipt for completed {stage} publication")

    if calls is None:
        calls = read_calls(store, recover_outcomes=False)
    reserved = {}
    for call in calls:
        if call.scope == "batch":
            reserved.setdefault(call.attempt_id, []).append(call)
    sealed = {attempt_id for _, attempt_id in completed} | ({prepared} if prepared is not None else set())
    for attempt in attempts[RECONCILE_STAGE]:
        if attempt.status == "running" and not isinstance(store, JobWriter):
            # An active writer may still be saving this attempt's records.
            continue
        if attempt.attempt_id in sealed or attempt.attempt_id in reserved:
            _verify_reconcile_recordings(
                store, attempt, reserved.get(attempt.attempt_id, ()), units, sealed=attempt.attempt_id in sealed,
            )
    return PublicationStatus(
        tuple(stage for stage, _ in completed), review, any(unit.failed_source_ids for unit in units.values()),
        tuple(attempt for _, attempt in completed), prepared,
    )


def _write_reconciliation(
    store: JobWriter, plan: BatchPlan, units: dict[str, UnitCheckpoint], directory: Path, attempt: AttemptRecord,
    dispatch: BatchDispatch, runner: Runner | None,
) -> None:
    paths = [units[unit.unit_id].output_csv for unit in plan.units]
    # Each near-leaf call is reserved against the batch authorization and its
    # cumulative call limit before it starts. Its records stay in this attempt.
    context = dispatch.bind(attempt, RecordingContext(
        attempt.attempt_id, store.path(_attempt_directory(attempt) / "model-records"), RECONCILE_STAGE,
    ))
    source_order = tuple(source.source_id for source in plan.manifest.sources)
    settings = plan.settings
    result = reconcile.run_reconcile(
        paths, engine=settings.reconcile.engine, model=settings.reconcile.model, effort=settings.reconcile.effort,
        runner=runner, context=context, use_llm=settings.reconcile_use_model, near_leaf=settings.reconcile_near_leaf,
        qualifier_experiment=settings.reconcile_qualifier_mode, source_order=source_order,
    )
    calls = dispatch.attempt_calls(attempt)
    _verify_reconcile_recordings(store, attempt, calls, units, sealed=True)
    # The job id labels the results, so their batch id stays the same across
    # reconciliation attempts and resumes. Analyst decisions key on it.
    reconcile.write_outputs(
        result, store.path(directory), paths, include_client_export=False, results_label=plan.job_id,
    )
    data = _authoritative(store, directory)
    document_ids = {document.source_id for document in data.documents}
    ingest_failures = {failure.source_ref for failure in data.failures if failure.reason_code == "ingest_error"}
    if (tuple(document.source_id for document in data.documents) != tuple(
            source_id for source_id in source_order if source_id not in ingest_failures)
            or document_ids & ingest_failures or document_ids | ingest_failures != set(source_order)):
        raise BatchError("Authoritative results do not account for the frozen sources in manifest order")


def _validate_twins(directory: Path, stem: str, columns: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    expected = [tuple(columns), *(tuple(clean_cell(row.get(col, "")) for col in columns) for row in rows)]
    read_columns, read_rows = read_csv(directory / f"{stem}.csv", spreadsheet_escaped=True)
    csv_values = [tuple(read_columns), *(tuple(row.get(col) for col in read_columns) for row in read_rows)]
    workbook = load_workbook(directory / f"{stem}.xlsx", read_only=True)
    try:
        xlsx_values = []
        for row in workbook.active.iter_rows():
            if any(cell.data_type == "f" for cell in row):
                raise BatchError(f"Workbook contains a formula: {stem}")
            xlsx_values.append(tuple(cell.value if cell.value is not None else "" for cell in row))
    finally:
        workbook.close()
    if csv_values != expected or xlsx_values != expected:
        raise BatchError(f"Export twins differ from authoritative results: {stem}")


def _write_exports(store: JobStore, plan: BatchPlan, directory: Path) -> None:
    path = store.path(directory)
    export.export(
        store.path(_DIRECTORIES["reconcile"] / "results.json"), path, stem=plan.export_stem,
        published_dir=store.path(_DIRECTORIES["export"]),
    )
    data = _authoritative(store)
    rows, _ = export.client_rows_from_results(data)
    failures, _ = result_projection.failure_client_rows(data)
    _validate_twins(path, plan.export_stem, export.CLIENT_COLUMNS, rows)
    _validate_twins(path, "failures-client", export.CLIENT_FAILURE_COLUMNS, failures)


def _prepare(
    writer: JobWriter, plan: BatchPlan, stage: str, units: dict[str, UnitCheckpoint], inputs: list[list[str]],
    dispatch: BatchDispatch, runner: Runner | None,
) -> AttemptRecord:
    attempt = writer.begin_attempt(stage, plan.sha256)
    directory = _attempt_directory(attempt) / "output"
    try:
        if stage == "reconcile":
            _write_reconciliation(writer, plan, units, directory, attempt, dispatch, runner)
        else:
            _write_exports(writer, plan, directory)
        fingerprints = _fingerprints(writer, plan, stage, directory)
        for name in fingerprints:
            with writer.path(directory / name).open("rb") as handle:
                os.fsync(handle.fileno())
    except (KeyboardInterrupt, SystemExit):
        writer.finish_attempt(attempt.attempt_id, "interrupted")
        raise
    except AccessStop as exc:
        # A refused near-leaf call stops the job; resume redoes this attempt.
        writer.finish_attempt(attempt.attempt_id, "interrupted", error=str(exc))
        raise
    except Exception as exc:
        writer.finish_attempt(attempt.attempt_id, "failed", error=str(exc))
        raise
    writer.seal_record(directory / _PREPARED, {
        "plan_sha256": plan.sha256, "stage": stage, "attempt_id": attempt.attempt_id,
        "inputs": inputs, "files": fingerprints,
    })
    for parent in directory.parents:
        if parent != Path("."):
            _sync_directory(writer.path(parent))
    _sync_directory(writer.root)
    return attempt


def publish(
    writer: JobWriter, plan: BatchPlan, units: dict[str, UnitCheckpoint], previous: PublicationStatus, *,
    dispatch: BatchDispatch, runner: Runner | None,
) -> PublicationStatus:
    """Publish each selected stage once its prerequisites and artifacts verify.

    Reconciliation dispatches its near-leaf calls through the batch's
    ``dispatch``. A prepared publication is promoted without new calls.
    """
    _unit_inputs(plan, units)
    for stage in plan.outputs:
        if stage in previous.completed_outputs:
            continue
        directory = _DIRECTORIES[stage]
        upstream = writer.read_receipt(
            _receipt_path("reconcile"), kind="reconcile", binding_sha256=plan.sha256,
        ) if stage == "export" else None
        inputs = _inputs(plan, stage, units, upstream)
        if previous.prepared_attempt_id is None:
            attempt = _prepare(writer, plan, stage, units, inputs, dispatch, runner)
        else:
            attempt = writer.read_attempt(previous.prepared_attempt_id)
            if attempt.stage != stage:
                raise BatchError(f"Cannot promote {attempt.stage} before {stage}")
        if not writer.path(directory).exists():
            staging = _attempt_directory(attempt) / "output"
            _prepared_details(writer, plan, stage, staging, inputs)
            os.rename(writer.path(staging), writer.path(directory))
        _sync_directory(writer.path(_attempt_directory(attempt)))
        _sync_directory(writer.root)
        details = _prepared_details(writer, plan, stage, directory, inputs)
        writer.seal_receipt(
            _receipt_path(stage), kind=stage, binding_sha256=plan.sha256,
            artifacts=(directory / name for name in (*_files(plan, stage), _PREPARED)),
            details=details,
        )
        writer.finish_attempt(attempt.attempt_id, "completed")
        previous = verify_publications(writer, plan, units)
    return previous
