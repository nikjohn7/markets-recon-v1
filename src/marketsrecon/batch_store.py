"""Private batch records, a single writer, and checksummed artifact receipts."""
from __future__ import annotations

import fcntl
import json
import os
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from threading import get_ident
from uuid import uuid4

from marketsrecon.batch_plan import BatchError, BatchPlan
from marketsrecon.recording import atomic_json, content_hash, jsonable
from marketsrecon.resources import PACKAGE_ROOT
from marketsrecon.status_records import artifact_digest


RECORD_VERSION = 1
JOB_STATUSES = frozenset({"queued", "running", "interrupted", "failed", "partially_failed", "completed"})
ATTEMPT_OUTCOMES = frozenset({"completed", "interrupted", "failed"})


class JobBusy(BatchError):
    """Another process or thread holds the job's writer lock."""


def _valid_attempt_workers(workers: object) -> bool:
    return workers is None or (type(workers) is int and workers >= 1)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result


def _job_path(root: str | Path) -> Path:
    requested = Path(root).absolute()
    path = requested.parent.resolve() / requested.name
    if path.name == "..":
        path = path.parent.parent
    if path.is_symlink():
        raise BatchError("Job directory must not be a symbolic link")
    for candidate in {*PACKAGE_ROOT.parents, path, *path.parents}:
        if (candidate / "pyproject.toml").is_file() and (candidate / "src" / "marketsrecon").is_dir():
            if path.is_relative_to(candidate) or candidate.is_relative_to(path):
                raise BatchError("Job directory must be outside the project checkout")
    if path.exists() and not path.is_dir():
        raise BatchError("Job directory must be a directory")
    return path


def _prepare_job_directory(path: Path) -> None:
    owner = os.geteuid()
    try:
        for parent in reversed(path.parents):
            try:
                entry = parent.lstat()
            except FileNotFoundError:
                parent.mkdir(mode=0o700, exist_ok=True)
                entry = parent.lstat()
            if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid not in {0, owner}
                    or (entry.st_mode & 0o022 and not (entry.st_mode & stat.S_ISVTX))):
                raise BatchError("Job directory must be below owner-controlled parent directories")
        path.mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            entry = os.fstat(descriptor)
            if entry.st_uid != owner:
                raise BatchError("Job directory must be owned by the current user")
            if entry.st_mode & 0o077:
                if entry.st_mode & 0o022 or (os.listdir(descriptor) and os.fstat(descriptor).st_mode & 0o077):
                    raise BatchError("Job directory must be private or an empty owner-controlled directory")
                os.fchmod(descriptor, 0o700)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise BatchError("Cannot establish a private job directory") from exc


def _relative_name(path: str | Path) -> str:
    relative = Path(path)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise BatchError("Batch records and artifacts require a path inside the job directory")
    return relative.as_posix()


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class JobState:
    job_id: str
    status: str
    plan_sha256: str | None
    review_status: str | None
    outputs_ready: bool
    updated_at: str
    error: str | None = None


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    attempt_id: str
    stage: str
    binding_sha256: str
    unit_id: str | None
    status: str
    started_at: str
    ended_at: str | None = None
    error: str | None = None
    # Worker processes the run used; an execution setting outside the plan hash.
    workers: int | None = field(default=None, metadata={"record_if_nonempty": True})


@dataclass(frozen=True, slots=True)
class Artifact:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class Receipt:
    kind: str
    binding_sha256: str
    artifacts: tuple[Artifact, ...]
    details: dict

    @property
    def sha256(self) -> str:
        return content_hash(self)


class JobStore:
    """Read atomic job records and obtain exclusive access for mutation."""

    # Names the records in error messages; summary stores say "summary".
    record_label = "batch"
    writer_label = "job"

    def __init__(self, root: str | Path):
        self.root = _job_path(root)

    @cached_property
    def historical_usage(self) -> dict[str, dict]:
        """GPT usage checked against saved records in this inspection, keyed by verified record hash."""
        return {}

    def path(self, relative: str | Path) -> Path:
        name = _relative_name(relative)
        path = self.root / name
        if path.resolve() != path:
            raise BatchError(f"{self.record_label.capitalize()} path traverses a symbolic link: {name}")
        return path

    @contextmanager
    def writer(self) -> Iterator[JobWriter]:
        _prepare_job_directory(self.root)
        with self.path(".writer.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise JobBusy("Job already has an active writer") from exc
            writer = JobWriter(self)
            try:
                yield writer
            finally:
                writer._owner = None

    def read_record(self, relative: str | Path, *, missing_ok: bool = False) -> dict | None:
        path = self.path(relative)
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise BatchError(f"Missing {self.record_label} record: {relative}") from None
        except (OSError, ValueError) as exc:
            raise BatchError(f"Cannot read {self.record_label} record: {relative}") from exc
        try:
            if set(envelope) != {"schema_version", "sha256", "payload"}:
                raise ValueError
            payload = envelope["payload"]
            if (type(envelope["schema_version"]) is not int or envelope["schema_version"] != RECORD_VERSION
                    or not isinstance(payload, dict) or envelope["sha256"] != content_hash(payload)):
                raise ValueError
        except (TypeError, ValueError, KeyError) as exc:
            raise BatchError(f"{self.record_label.capitalize()} record checksum or format is invalid: {relative}") from exc
        return payload

    def read_state(self, *, missing_ok: bool = False) -> JobState | None:
        payload = self.read_record("job.json", missing_ok=missing_ok)
        if payload is None:
            return None
        try:
            state = JobState(**payload)
            if (state.status not in JOB_STATUSES or type(state.outputs_ready) is not bool
                    or (state.outputs_ready and state.status not in {"completed", "partially_failed"})):
                raise ValueError
            return state
        except (TypeError, ValueError) as exc:
            raise BatchError("Invalid job state") from exc

    def read_plan(self, *, missing_ok: bool = False) -> BatchPlan | None:
        payload = self.read_record("plan.json", missing_ok=missing_ok)
        if payload is None:
            return None
        plan = BatchPlan.from_payload(payload)
        state = self.read_state()
        if plan.job_id != state.job_id or state.plan_sha256 not in (None, plan.sha256):
            raise BatchError("Frozen plan does not belong to this job")
        return plan

    def read_attempt(self, attempt_id: str) -> AttemptRecord:
        if len(attempt_id) != 32 or any(char not in "0123456789abcdef" for char in attempt_id):
            raise BatchError(f"Invalid {self.record_label} attempt ID")
        data = self.read_record(f"attempts/{attempt_id}.json")
        try:
            attempt = AttemptRecord(**data)
            if (attempt.attempt_id != attempt_id or attempt.status not in (ATTEMPT_OUTCOMES | {"running"})
                    or not _valid_attempt_workers(attempt.workers)):
                raise ValueError
            return attempt
        except (TypeError, ValueError) as exc:
            raise BatchError(f"Invalid {self.record_label} attempt record") from exc

    def attempts(self) -> tuple[AttemptRecord, ...]:
        records = [self.read_attempt(path.stem) for path in self.path("attempts").glob("*.json")]
        return tuple(sorted(records, key=lambda record: (record.started_at, record.attempt_id)))

    def _artifact(self, relative: str | Path) -> Artifact:
        path = self.path(relative)
        if not path.is_file():
            raise BatchError(f"Missing {self.record_label} artifact: {relative}")
        try:
            return Artifact(_relative_name(relative), artifact_digest(path), path.stat().st_size)
        except OSError as exc:
            raise BatchError(f"Cannot read {self.record_label} artifact: {relative}") from exc

    def read_receipt(
        self, relative: str | Path, *, kind: str, binding_sha256: str,
        required: Iterable[str | Path] = (), missing_ok: bool = False,
    ) -> Receipt | None:
        data = self.read_record(relative, missing_ok=missing_ok)
        if data is None:
            return None
        try:
            receipt = Receipt(**{**data, "artifacts": tuple(Artifact(**item) for item in data["artifacts"])})
            if (receipt.kind != kind or receipt.binding_sha256 != binding_sha256
                    or not isinstance(receipt.details, dict)):
                raise ValueError
            names = {artifact.path for artifact in receipt.artifacts}
            if len(names) != len(receipt.artifacts) or not names.issuperset(map(_relative_name, required)):
                raise ValueError
        except (TypeError, ValueError, KeyError) as exc:
            raise BatchError(f"Invalid receipt kind, binding or artifact set: {relative}") from exc
        for artifact in receipt.artifacts:
            if artifact.path == _relative_name(relative) or self._artifact(artifact.path) != artifact:
                raise BatchError(f"{self.record_label.capitalize()} artifact does not match its receipt: {artifact.path}")
        return receipt


class JobWriter(JobStore):
    """Mutate job records only while the caller holds the job lock."""

    def __init__(self, store: JobStore):
        self.root = store.root
        self._owner: int | None = get_ident()

    def _require_lock(self) -> None:
        if self._owner != get_ident():
            raise BatchError(f"{self.record_label.capitalize()} mutation requires the active {self.writer_label} writer")

    def write_record(self, relative: str | Path, value: object) -> None:
        """Atomically update a mutable, checksummed record."""
        self._require_lock()
        payload = jsonable(value)
        if not isinstance(payload, dict):
            raise BatchError(f"{self.record_label.capitalize()} records need object payloads")
        path = self.path(relative)
        atomic_json(path, {"schema_version": RECORD_VERSION, "sha256": content_hash(payload), "payload": payload})
        _sync_directory(path.parent)

    def seal_record(self, relative: str | Path, value: object) -> None:
        """Publish once, allowing an idempotent retry with identical content."""
        self._require_lock()
        previous = self.read_record(relative, missing_ok=True)
        if previous is None:
            self.write_record(relative, value)
        elif content_hash(previous) != content_hash(value):
            raise BatchError(f"Frozen {self.record_label} record already differs: {relative}")

    def initialize(self) -> JobState:
        self._require_lock()
        existing = self.read_state(missing_ok=True)
        if existing is not None:
            return existing
        initial = JobState(uuid4().hex, "queued", None, None, False, _now())
        self.seal_record("job.json", initial)
        return initial

    def update_state(self, **changes) -> JobState:
        self._require_lock()
        previous = self.read_state()
        new = replace(previous, **changes, updated_at=_now())
        if new.job_id != previous.job_id or previous.plan_sha256 not in (None, new.plan_sha256):
            raise BatchError("Cannot change the job or its frozen plan")
        if new.status not in JOB_STATUSES or (new.outputs_ready and new.status not in {"completed", "partially_failed"}):
            raise BatchError("Invalid job status")
        self.write_record("job.json", new)
        return new

    def freeze_plan(self, plan: BatchPlan) -> BatchPlan:
        self._require_lock()
        plan.verify()
        state = self.initialize()
        if plan.job_id != state.job_id or state.plan_sha256 not in (None, plan.sha256):
            raise BatchError("Cannot replace the job's frozen plan")
        self.seal_record("plan.json", plan)
        if state.plan_sha256 is None:
            self.update_state(plan_sha256=plan.sha256)
        return plan

    def begin_attempt(
        self, stage: str, binding_sha256: str, *, unit_id: str | None = None, workers: int | None = None,
    ) -> AttemptRecord:
        self._require_lock()
        if not _valid_attempt_workers(workers):
            raise BatchError("Workers must be a positive integer")
        self.read_state()
        attempt = AttemptRecord(uuid4().hex, stage, binding_sha256, unit_id, "running", _now(), workers=workers)
        self.seal_record(f"attempts/{attempt.attempt_id}.json", attempt)
        return attempt

    def finish_attempt(self, attempt_id: str, status: str, *, error: str | None = None) -> AttemptRecord:
        self._require_lock()
        attempt = self.read_attempt(attempt_id)
        if status not in ATTEMPT_OUTCOMES or attempt.status != "running":
            raise BatchError(f"Invalid {self.record_label} attempt transition")
        finished = replace(attempt, status=status, ended_at=_now(), error=error)
        self.write_record(f"attempts/{attempt_id}.json", finished)
        return finished

    def seal_receipt(
        self, relative: str | Path, *, kind: str, binding_sha256: str,
        artifacts: Iterable[str | Path], details: dict | None = None,
    ) -> Receipt:
        self._require_lock()
        names = [_relative_name(path) for path in artifacts]
        if (not names or len(names) != len(set(names)) or _relative_name(relative) in names):
            raise BatchError("Receipt requires a nonempty set of distinct artifact paths")
        receipt = Receipt(kind, binding_sha256, tuple(self._artifact(name) for name in sorted(names)), details or {})
        self.seal_record(relative, receipt)
        return receipt
