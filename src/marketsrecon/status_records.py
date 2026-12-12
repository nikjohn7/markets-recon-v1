"""Process-local model record metadata for repeated dashboard status reads.

Only status opts in. Dispatch and recovery still read files directly.
Retain compact metadata and digests, never prompts or responses.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from typing import TypeVar

from marketsrecon.batch_plan import file_sha256

_T = TypeVar("_T")
_dashboard = ContextVar("dashboard_records", default=None)
_RETAINED_BATCHES = 8
_retained: OrderedDict[Path, dict] = OrderedDict()
_retained_lock = Lock()


def _records(job_dir: Path, *, retain: bool) -> dict | None:
    # Evict whole batches. A sequential scan of a large ledger would otherwise
    # evict its own entries on every poll. Summaries share the parent cache.
    with _retained_lock:
        records = _retained.get(job_dir)
        if not retain:
            # A listing reuses a polled batch without promoting it, and
            # never displaces another batch's records.
            return records
        if records is None:
            records = _retained[job_dir] = {}
        _retained.move_to_end(job_dir)
        while len(_retained) > _RETAINED_BATCHES:
            _retained.popitem(last=False)
        return records


@contextmanager
def dashboard_status(job_dir: Path, *, retain: bool = True):
    """Reuse record metadata for this batch.

    With `retain=False`, an unretained batch reads its files directly.
    """
    records = _records(Path(job_dir), retain=retain)
    if records is None:
        yield
        return
    token = _dashboard.set(records)
    try:
        yield
    finally:
        _dashboard.reset(token)


def read_status_file(path: Path, reader: Callable[[Path], _T]) -> _T:
    """Reuse a projection only while the file identity and version still match."""
    records = _dashboard.get()
    if records is None:
        return reader(path)
    info = path.stat()
    version = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    key = (path, reader)
    cached = records.get(key)
    if cached is not None and cached[0] == version:
        return cached[1]
    value = reader(path)
    records[key] = (version, value)
    return value


def artifact_digest(path: Path) -> str:
    if path.name.startswith("attempt-") and path.parent.name == "model-records":
        return read_status_file(path, file_sha256)
    return file_sha256(path)


def dashboard_active() -> bool:
    return _dashboard.get() is not None
