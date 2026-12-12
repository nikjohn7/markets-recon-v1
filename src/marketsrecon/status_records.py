"""Process-local model record metadata for repeated dashboard status reads.

Only status opts in. Dispatch and recovery still read files directly.
Retain compact metadata and digests, never prompts or responses.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

from marketsrecon.batch_plan import file_sha256

_T = TypeVar("_T")
_dashboard = ContextVar("dashboard_records", default=None)


@lru_cache(maxsize=8)
def _records(job_dir: Path) -> dict:
    # Evict whole batches. A sequential scan of a large ledger would otherwise
    # evict its own entries on every poll. Summaries share the parent cache.
    return {}


@contextmanager
def dashboard_status(job_dir: Path):
    token = _dashboard.set(_records(job_dir))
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
