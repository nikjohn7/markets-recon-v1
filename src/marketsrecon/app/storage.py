"""The dashboard's data directory: uploads, approvals, run records and the batch registry.

Layout under the data directory (directories 0o700, files 0o600):

    registry.json                 batch registry (JSON, no database)
    registry.lock                 lock file for registry updates; holds no data
    app-token                     per-installation form token
    batches/<bid>/intake/         the source CSV as uploaded (uploaded.csv), the CSV the
                                  plan freezes (sources.csv) and the files it names,
                                  stored at the CSV's relative paths (see validation.py)
    batches/<bid>/group-notes.txt
    batches/<bid>/approvals/      authorization JSON files written by the app
    batches/<bid>/job/            the batch service job directory
    batches/<bid>/runs/<run_id>/  background run request, outcome record and log
    batches/<bid>/cache/          rendered page images

Registry record per batch (ISO 8601 UTC timestamps, `None` until set):

    name, created_at, frozen_at, approved_at,
    name_auto         True while the name is the generated default (CSV name and date)
    round_size        documents per round chosen at Start, or None to run straight through
    outputs           "results_and_spreadsheets" or "results_only"
    model_access      {"claude": "subscription"|"api", "gpt": "subscription"|"api"}
    approval          file name in approvals/ of the current batch approval
    grouping          {"request_sha256", "approved_at", "approval"} or None
    runs              [{run_id, operation, summary_id, pid, started_at, stop_requested_at}]
    summaries         {summary_id: {created_at, frozen_at, approved_at, approval}}
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import IO, Any

from marketsrecon.batch_plan import BatchError
from marketsrecon.summary_plan import validate_summary_id

from marketsrecon.app.errors import AppError, invalid, not_found


REGISTRY_VERSION = 1
BATCH_ID = re.compile(r"[0-9a-f]{12}")
RUN_ID = re.compile(r"[0-9a-f]{16}")
SOURCE_CSV = "sources.csv"
GROUP_NOTES = "group-notes.txt"
UPLOAD_SUFFIXES = frozenset({".csv", ".md", ".markdown", ".txt", ".pdf", ".html", ".htm"})
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
OUTPUT_CHOICES = {
    "results_and_spreadsheets": ("reconcile", "export"),
    "results_only": ("reconcile",),
}
DEFAULT_OUTPUT_CHOICE = "results_and_spreadsheets"
ACCESS_CHOICES = ("subscription", "api")
_CHUNK = 1024 * 1024


def now_iso() -> str:
    """The current time as an ISO 8601 UTC timestamp."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def outputs_for(choice: str) -> tuple[str, ...]:
    """The service output names for an outputs choice."""
    try:
        return OUTPUT_CHOICES[choice]
    except KeyError:
        raise invalid("Choose Results and spreadsheets or Results only.") from None


def output_choice(outputs: tuple[str, ...] | list[str]) -> str:
    """The outputs choice for a plan's output names."""
    for choice, names in OUTPUT_CHOICES.items():
        if tuple(outputs) == names:
            return choice
    raise invalid("Unknown outputs selection.")


def check_name(name: object) -> str:
    """A batch name of 1 to 200 printable characters, trimmed."""
    text = name.strip() if isinstance(name, str) else ""
    if not text or len(text) > 200 or any(ord(char) < 32 for char in text):
        raise invalid("Enter a batch name of up to 200 characters.")
    return text


def default_name(csv_name: str | None, moment: datetime | None = None) -> str:
    """"sources · 12 Dec 2026" from the CSV's file name and today's date."""
    day = (moment or datetime.now()).strftime("%d %b %Y")
    stem = PurePosixPath(csv_name or "").stem.replace("_", " ").strip()
    return f"{stem[:150]} · {day}" if stem else f"Batch · {day}"


def valid_batch_id(bid: object) -> str:
    """Return `bid` if it is a well-formed batch ID; otherwise a 404 `AppError`."""
    if not isinstance(bid, str) or BATCH_ID.fullmatch(bid) is None:
        raise not_found("No batch has this ID.")
    return bid


def valid_summary_id(sid: object) -> str:
    """Return `sid` if the service accepts it as a summary ID; otherwise a 404 `AppError`."""
    try:
        return validate_summary_id(sid)
    except BatchError:
        raise not_found("No summary has this ID.") from None


def valid_run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or RUN_ID.fullmatch(run_id) is None:
        raise not_found("No run has this ID.")
    return run_id


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _write_private(path: Path, data: bytes) -> None:
    """Write `data` atomically to `path` with mode 0o600."""
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_json(path: Path, value: Any) -> None:
    """Write `value` as JSON atomically with mode 0o600."""
    _write_private(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def read_json(path: Path) -> Any | None:
    """Read a JSON file; `None` when it does not exist."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _upload_parts(relative_path: object) -> tuple[str, ...]:
    if not isinstance(relative_path, str) or not relative_path or len(relative_path) > 1024:
        raise invalid("Each file needs a relative path inside the batch.")
    if "\x00" in relative_path or "\\" in relative_path or relative_path.startswith("/") \
            or re.match(r"[A-Za-z]:", relative_path):
        raise invalid(f"File path is not allowed: {relative_path!r}")
    parts = PurePosixPath(relative_path).parts
    if not parts or any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        raise invalid(f"File path is not allowed: {relative_path!r}")
    if PurePosixPath(relative_path).suffix.lower() not in UPLOAD_SUFFIXES:
        raise invalid(f"This type of file cannot be used: {relative_path!r}. Use CSV, Markdown, PDF or HTML files.")
    return parts


class DataDir:
    """The data directory, its batch registry and the launcher for background runs."""

    def __init__(self, root: str | Path, *, launcher: Any = None):
        self.root = Path(root).absolute()
        self.launcher = launcher
        _private_dir(self.root)
        _private_dir(self.root / "batches")

    # ----------------------------------------------------------------- paths

    @property
    def registry_path(self) -> Path:
        return self.root / "registry.json"

    @property
    def token_path(self) -> Path:
        return self.root / "app-token"

    def batch_dir(self, bid: str) -> Path:
        return self.root / "batches" / valid_batch_id(bid)

    def intake_dir(self, bid: str) -> Path:
        return self.batch_dir(bid) / "intake"

    def source_csv(self, bid: str) -> Path:
        return self.intake_dir(bid) / SOURCE_CSV

    def group_notes_path(self, bid: str) -> Path:
        return self.batch_dir(bid) / GROUP_NOTES

    def approvals_dir(self, bid: str) -> Path:
        return _private_dir(self.batch_dir(bid) / "approvals")

    def job_dir(self, bid: str) -> Path:
        """The service job directory; `batch.plan` creates it."""
        return self.batch_dir(bid) / "job"

    def runs_dir(self, bid: str) -> Path:
        return _private_dir(self.batch_dir(bid) / "runs")

    def run_dir(self, bid: str, run_id: str) -> Path:
        return self.runs_dir(bid) / valid_run_id(run_id)

    def cache_dir(self, bid: str) -> Path:
        return _private_dir(self.batch_dir(bid) / "cache")

    # ------------------------------------------------------------ form token

    def form_token(self) -> str:
        """The per-installation form token, created on first use (mode 0o600)."""
        try:
            token = self.token_path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            token = ""
        if len(token) < 32:
            token = secrets.token_urlsafe(32)
            _write_private(self.token_path, token.encode("ascii"))
        return token

    # -------------------------------------------------------------- registry

    def read_registry(self) -> dict:
        data = read_json(self.registry_path)
        if data is None:
            return {"schema_version": REGISTRY_VERSION, "batches": {}}
        if not isinstance(data, dict) or data.get("schema_version") != REGISTRY_VERSION \
                or not isinstance(data.get("batches"), dict):
            raise AppError("service", "Registry cannot be read.", "The batch registry has an unknown format.", 500)
        return data

    @contextmanager
    def update_registry(self) -> Iterator[dict]:
        """Yield the registry under an exclusive lock and write it back atomically."""
        with (self.root / "registry.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                registry = self.read_registry()
                yield registry
                write_json(self.registry_path, registry)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def create_batch(
        self, name: str, *, outputs: str = DEFAULT_OUTPUT_CHOICE,
        claude_access: str = "subscription", gpt_access: str = "subscription", name_auto: bool = False,
    ) -> str:
        """Register a draft batch and create its private folders; returns the batch ID.

        `name_auto` marks a generated name, which the source CSV's name replaces when it arrives.
        """
        name = check_name(name)
        outputs_for(outputs)
        if claude_access not in ACCESS_CHOICES or gpt_access not in ACCESS_CHOICES:
            raise invalid("Model access must be Subscription or API.")
        with self.update_registry() as registry:
            while True:
                bid = secrets.token_hex(6)
                if bid not in registry["batches"]:
                    break
            registry["batches"][bid] = {
                "name": name, "name_auto": name_auto, "created_at": now_iso(), "frozen_at": None, "approved_at": None,
                "outputs": outputs, "model_access": {"claude": claude_access, "gpt": gpt_access},
                "approval": None, "grouping": None, "runs": [], "summaries": {},
            }
            _private_dir(self.intake_dir(bid))
        return bid

    def batch(self, bid: str) -> dict:
        """The registry record for `bid`; a 404 `AppError` if there is none."""
        record = self.read_registry()["batches"].get(valid_batch_id(bid))
        if record is None:
            raise not_found("No batch has this ID.")
        return record

    def batches(self) -> list[tuple[str, dict]]:
        """Every (batch ID, record), newest first."""
        items = self.read_registry()["batches"].items()
        return sorted(items, key=lambda item: (item[1].get("created_at") or "", item[0]), reverse=True)

    @contextmanager
    def edit_batch(self, bid: str) -> Iterator[dict]:
        """Yield the batch's registry record for in-place changes, saved on exit."""
        valid_batch_id(bid)
        with self.update_registry() as registry:
            record = registry["batches"].get(bid)
            if record is None:
                raise not_found("No batch has this ID.")
            yield record

    def update_batch(self, bid: str, **fields: Any) -> dict:
        """Set top-level fields of the batch's record; returns the updated record."""
        with self.edit_batch(bid) as record:
            record.update(fields)
            return dict(record)

    def summary_record(self, bid: str, sid: str) -> dict:
        record = self.batch(bid).get("summaries", {}).get(valid_summary_id(sid))
        if record is None:
            raise not_found("No summary has this ID.")
        return record

    # --------------------------------------------------------------- uploads

    def store_upload(self, bid: str, relative_path: str, fileobj: IO[bytes]) -> Path:
        """Store one uploaded file at `relative_path` inside the batch's intake folder.

        Refuses absolute paths, `..`, hidden names, backslashes, NUL, symbolic
        links, other file types, files over the size cap, and any upload once
        the batch's plan is frozen. Replaces an earlier upload at the same path.
        """
        if self.batch(bid).get("frozen_at"):
            raise invalid("This batch has started, so its files can't change. Start a new batch.", "Upload refused.")
        parts = _upload_parts(relative_path)
        intake = _private_dir(self.intake_dir(bid)).resolve()
        parent = intake
        for part in parts[:-1]:
            parent = parent / part
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise invalid(f"File path is not allowed: {relative_path!r}")
            parent.mkdir(mode=0o700, exist_ok=True)
        destination = parent / parts[-1]
        if destination.resolve().parent != parent.resolve() or not destination.resolve().is_relative_to(intake):
            raise invalid(f"File path is not allowed: {relative_path!r}")
        if destination.is_symlink() or (destination.exists() and not destination.is_file()):
            raise invalid(f"File path is not allowed: {relative_path!r}")
        temp = parent / f".upload-{secrets.token_hex(6)}.tmp"
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            size = 0
            with os.fdopen(descriptor, "wb") as handle:
                while chunk := fileobj.read(_CHUNK):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise invalid(
                            f"{relative_path} is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.", "Upload refused.",
                        )
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, destination)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return destination

    def intake_files(self, bid: str) -> list[str]:
        """Relative POSIX paths of every stored upload, sorted."""
        intake = self.intake_dir(bid)
        if not intake.is_dir():
            return []
        return sorted(
            path.relative_to(intake).as_posix() for path in intake.rglob("*")
            if path.is_file() and not path.is_symlink() and not path.name.startswith(".")
        )

    def freeze_intake(self, bid: str) -> None:
        """Make every stored upload read-only once a plan is frozen."""
        intake = self.intake_dir(bid)
        for path in intake.rglob("*"):
            entry = path.lstat()
            if stat.S_ISREG(entry.st_mode):
                os.chmod(path, 0o400)
        notes = self.group_notes_path(bid)
        if notes.is_file() and not notes.is_symlink():
            os.chmod(notes, 0o400)

    def store_group_notes(self, bid: str, text: str) -> Path:
        """Write the batch's group notes (UTF-8); refused once the plan is frozen."""
        if self.batch(bid).get("frozen_at"):
            raise invalid("This batch has started, so its group notes can't change. Start a new batch.", "Upload refused.")
        path = self.group_notes_path(bid)
        if path.is_symlink():
            raise invalid("Group notes path is not allowed.")
        _write_private(path, text.encode("utf-8"))
        return path
