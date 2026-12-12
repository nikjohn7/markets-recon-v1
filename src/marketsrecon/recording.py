"""Private, atomic model-attempt artifacts; independent of provider transport.

The caller selects a work-directory destination. These files contain source
material and must follow the source documents' access and retention policy.
"""
from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

SCHEMA_VERSION = 1


class RecordingError(RuntimeError):
    """A required artifact could not be persisted; callers must not suppress it."""


AttemptCompletion = Callable[[Path, dict[str, Any]], None]
AttemptReservation = Callable[["RecordingContext", dict[str, Any]], AttemptCompletion]


@dataclass(frozen=True, slots=True)
class VisualPdfRequest:
    """PDF and explicit page references in a model request.

    Page scope is incomplete when any instructed locator has no physical page
    reference. The references record instructions, independently of delivery.
    """

    pdf_path: Path
    requested_pages: tuple[int, ...]
    page_scope_complete: bool


@dataclass(frozen=True, slots=True)
class RecordingContext:
    run_id: str
    record_dir: Path
    stage: str
    source_id: str | None = None
    chunk_id: str | None = None
    upstream_lineage: tuple[str, ...] = ()
    input_files: tuple[Path, ...] = ()
    invocation_id: str = field(default_factory=lambda: uuid4().hex)
    visual_pdf: VisualPdfRequest | None = None
    reserve_attempt: AttemptReservation | None = field(
        default=None, repr=False, compare=False, metadata={"record": False},
    )
    # A whole native document the call may read (summary digests).
    document_read: Path | None = None
    document_sha256: str | None = None
    native_markdown: bool = False
    request_settings: dict | None = None

    def __post_init__(self) -> None:
        if not self.run_id.strip() or not self.stage.strip():
            raise ValueError("recording context requires non-empty run_id and stage")
        object.__setattr__(self, "record_dir", Path(self.record_dir))
        object.__setattr__(self, "input_files", tuple(Path(p) for p in self.input_files))
        object.__setattr__(self, "upstream_lineage", tuple(self.upstream_lineage))
        if self.document_read is not None:
            object.__setattr__(self, "document_read", Path(self.document_read))

    def for_stage(self, stage: str, **changes: Any) -> RecordingContext:
        return replace(self, stage=stage, **changes)


def require_context(context: RecordingContext | None) -> RecordingContext:
    if not isinstance(context, RecordingContext):
        raise ValueError("every model call requires an explicit RecordingContext")
    return context


def model_attempt(paths: tuple[Path, ...]) -> tuple[str, int] | None:
    """Reference the final persisted attempt without reading its content."""
    import re
    if not paths:
        return None
    match = re.fullmatch(r"attempt-([0-9a-f]+)-(\d+)\.json", paths[-1].name)
    return (match[1], int(match[2])) if match else None


def jsonable(value: Any) -> Any:
    """Normalize typed parser output to its exact persisted JSON representation."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: jsonable(getattr(value, field.name)) for field in dataclasses.fields(value)
                if field.metadata.get("record", True)
                and (not field.metadata.get("record_if_nonempty") or getattr(value, field.name))}
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, Enum):
        return jsonable(value.value)
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"cannot record parser payload of type {type(value).__name__}")


def content_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(jsonable(value), ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def atomic_json(path: Path, value: Any) -> None:
    """Publish a complete JSON file, preserving the prior file on write failure."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".record-", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(jsonable(value), handle, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError) as exc:
        raise RecordingError(f"could not write {path}: {exc}") from exc


def index_entry(file: str, record: dict[str, Any]) -> dict[str, Any]:
    return {
        "file": file,
        **{key: record[key] for key in ("call_id", "attempt", "stage", "run_id", "invocation_id", "source_id",
                                       "chunk_id", "status", "started_at", "upstream_lineage")},
    }


def attempt_index(run_id: str, attempts: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(attempts, key=lambda item: (item["started_at"], item["call_id"], item["attempt"]))
    return {"schema_version": SCHEMA_VERSION, "run_id": run_id,
            "record_count": len(ordered), "attempts": ordered}


def _index(context: RecordingContext) -> dict[str, Any]:
    """Update under the writer lock, recovering attempts missing from the index."""
    index_path = context.record_dir / "index.json"
    attempts = []
    if index_path.exists():
        existing = json.loads(index_path.read_text(encoding="utf-8"))
        if existing["run_id"] != context.run_id:
            raise ValueError("record directory already belongs to a different run")
        attempts = existing["attempts"]
    indexed = {item["file"] for item in attempts}
    for path in sorted(context.record_dir.glob("attempt-*.json")):
        if path.name in indexed:
            continue
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["run_id"] != context.run_id:
            raise ValueError("record directory already belongs to a different run")
        attempts.append(index_entry(path.name, record))
    return attempt_index(context.run_id, attempts)


def write_attempt(context: RecordingContext, record: dict[str, Any]) -> Path:
    require_context(context)
    try:
        context.record_dir.mkdir(parents=True, exist_ok=True)
        path = context.record_dir / f"attempt-{record['call_id']}-{record['attempt']}.json"
        # flock works across independent processes and threads using distinct opens.
        with (context.record_dir / ".index.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Validate existing ownership before publishing a new attempt.
            _index(context)
            if path.exists():
                raise FileExistsError(path)
            atomic_json(path, record)
            atomic_json(context.record_dir / "index.json", _index(context))
        return path
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise RecordingError(f"could not persist model-attempt record: {exc}") from exc


def manifest_lines(context: RecordingContext) -> list[str]:
    require_context(context)
    try:
        context.record_dir.mkdir(parents=True, exist_ok=True)
        with (context.record_dir / ".index.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            index = _index(context)
            atomic_json(context.record_dir / "index.json", index)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise RecordingError(f"could not persist model-attempt index: {exc}") from exc
    invocation_count = sum(item["invocation_id"] == context.invocation_id for item in index["attempts"])
    return ["## Model-call records", f"- record directory: {context.record_dir.resolve()}",
            f"- record index: {(context.record_dir / 'index.json').resolve()}",
            f"- invocation id: {context.invocation_id}",
            f"- record count: {invocation_count}", f"- directory total record count: {index['record_count']}", ""]
