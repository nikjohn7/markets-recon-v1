"""Background runs: one service call per process, started and stopped by the app.

The app writes a `RunRequest` to `runs/<run_id>/request.json` and launches
`python -m marketsrecon.app.worker REQUEST_JSON_FILE` in its own session.
The worker calls the batch service with the authorization file the request
names and writes `outcome.json` when the call ends. While it runs, the worker
holds an exclusive lock on `alive.lock` in the run's folder; the lock ends
with the process however it ends, so a run from before an app restart is live
only while that lock is held, never because its old pid was reused. Stop
sends SIGINT to the
worker's process group, as Ctrl-C does in a terminal; the service then
records the batch or summary run as interrupted. Displayed state always comes
from the service's own status; the outcome only adds the refusal text of a
run that failed before or outside the service's records.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from marketsrecon import batch
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobBusy

from marketsrecon.app.errors import classify
from marketsrecon.app.errors import busy
from marketsrecon.app.storage import DataDir, now_iso, read_json, write_json


OPERATIONS = ("start", "resume", "group_resolve", "summary_start", "summary_resume")
BATCH_OPERATIONS = ("start", "resume")
SUMMARY_OPERATIONS = ("summary_start", "summary_resume")
BUSY_RETRY_SECONDS = 10.0
BUSY_RETRY_INTERVAL = 0.25
ALIVE_LOCK = "alive.lock"


@dataclass(frozen=True)
class RunRequest:
    """One background service call, stored as JSON beside its outcome and log."""

    run_id: str
    batch_id: str
    operation: str
    job_dir: str
    authorization: str
    outcome: str
    workers: int = batch.DEFAULT_WORKERS
    summary_id: str | None = None
    request_sha256: str | None = None
    # Documents per round for a batch start or resume; None runs every remaining unit.
    round_size: int | None = None

    def __post_init__(self):
        if self.operation not in OPERATIONS:
            raise ValueError(f"unknown run operation: {self.operation}")

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, payload: dict) -> RunRequest:
        return cls(**payload)

    @classmethod
    def load(cls, path: str | Path) -> RunRequest:
        return cls.from_json(json.loads(Path(path).read_text(encoding="utf-8")))


def _call(request: RunRequest, runner) -> None:
    job_dir = request.job_dir
    if request.operation in BATCH_OPERATIONS:
        approval = batch.BatchAuthorization.load(request.authorization)
        operation = batch.start if request.operation == "start" else batch.resume
        operation(job_dir, approval, runner=runner, workers=request.workers, round_size=request.round_size)
    elif request.operation == "group_resolve":
        approval = batch.GroupingAuthorization.load(request.authorization)
        batch.resolve_grouping(job_dir, request.request_sha256, approval, runner=runner)
    else:
        approval = batch.SummaryAuthorization.load(request.authorization)
        operation = batch.start_summary if request.operation == "summary_start" else batch.resume_summary
        operation(job_dir, request.summary_id, approval, runner=runner, workers=request.workers)


def _retryable(exc: JobBusy) -> bool:
    # A status read holds the lock briefly; a running summary does not end soon.
    return "A summary run for this batch is running" not in str(exc)


def run(request: RunRequest, runner=None) -> int:
    """Make the request's service call and write its outcome; returns the exit code.

    A busy refusal before work starts (the lock held briefly by a status
    read) is retried for up to ten seconds. Nothing else is retried.
    Exit codes: 0 completed, 130 interrupted, 1 error.
    """
    alive = _hold_alive_lock(run_dir(request))
    try:
        return _run(request, runner)
    finally:
        os.close(alive)


def _hold_alive_lock(folder: Path) -> int:
    """Take the run's liveness lock for the life of this process; returns its descriptor."""
    descriptor = os.open(folder / ALIVE_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    return descriptor


def _lock_held(path: Path) -> bool:
    """Whether a live worker holds the run's liveness lock."""
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def _run(request: RunRequest, runner) -> int:
    started = now_iso()
    result, code, kind, error = "completed", 0, None, None
    try:
        deadline = time.monotonic() + BUSY_RETRY_SECONDS
        while True:
            try:
                _call(request, runner)
                break
            except JobBusy as exc:
                if not _retryable(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(BUSY_RETRY_INTERVAL)
    except KeyboardInterrupt:
        result, code, kind, error = "interrupted", 130, None, None
    except (BatchError, OSError) as exc:
        result, code, kind, error = "error", 1, classify(exc).kind, str(exc)
    except Exception as exc:  # noqa: BLE001 - every failure needs an outcome record
        traceback.print_exc()
        result, code, kind, error = "error", 1, "service", str(exc) or type(exc).__name__
    outcome = {
        "run_id": request.run_id, "operation": request.operation, "summary_id": request.summary_id,
        "started_at": started, "ended_at": now_iso(), "result": result, "error_kind": kind, "error": error,
    }
    # A second interrupt while the outcome is written must not lose it.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN) if _main_thread() else None
    try:
        write_json(Path(request.outcome), outcome)
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)
    return code


def _main_thread() -> bool:
    return threading.current_thread() is threading.main_thread()


def run_dir(request: RunRequest) -> Path:
    """The run's folder: it holds request.json, outcome.json and log.txt."""
    return Path(request.outcome).parent


def request_file(request: RunRequest) -> Path:
    return run_dir(request) / "request.json"


def log_file(request: RunRequest) -> Path:
    return run_dir(request) / "log.txt"


def read_outcome(path: str | Path) -> dict | None:
    """The outcome record of a run, or `None` while it has none."""
    try:
        return read_json(Path(path))
    except (OSError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m marketsrecon.app.worker REQUEST_JSON_FILE", file=sys.stderr)
        return 2
    return run(RunRequest.load(args[0]))


class Launcher(Protocol):
    """Starts, watches and stops background runs."""

    def launch(self, request: RunRequest) -> int:
        """Start the run in a new session and return its pid (also its process group)."""
        ...

    def alive(self, pid: int) -> bool | None:
        """Whether a run this launcher started is still running; `None` for a pid it did not start."""
        ...

    def stop(self, pid: int) -> None: ...


class ProcessLauncher:
    """Run each request in `python -m marketsrecon.app.worker` in its own session."""

    def __init__(self):
        self._processes: dict[int, subprocess.Popen] = {}

    def launch(self, request: RunRequest) -> int:
        request_path, log_path = request_file(request), log_file(request)
        descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", "marketsrecon.app.worker", str(request_path)],
                stdin=subprocess.DEVNULL, stdout=descriptor, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True,
            )
        finally:
            os.close(descriptor)
        self._processes[process.pid] = process
        return process.pid

    def alive(self, pid: int) -> bool | None:
        process = self._processes.get(pid)
        if process is None:
            # A run started before the app restarted is not our child; its lock decides.
            return None
        if process.poll() is None:
            return True
        del self._processes[pid]
        return False

    def stop(self, pid: int) -> None:
        try:
            os.killpg(pid, signal.SIGINT)
        except ProcessLookupError:
            pass


def _outcome_path(data: DataDir, bid: str, run_id: str) -> Path:
    return data.run_dir(bid, run_id) / "outcome.json"


def _alive_without_outcome(data: DataDir, bid: str, run: dict) -> bool:
    if _outcome_path(data, bid, run["run_id"]).exists():
        return False
    if data.launcher is None or not run.get("pid"):
        return False
    known = data.launcher.alive(run["pid"])
    if known is not None:
        return known
    return _lock_held(data.run_dir(bid, run["run_id"]) / ALIVE_LOCK)


def _runs(record: dict, summary_id: str | None, operations: tuple[str, ...] | None) -> list[dict]:
    runs = [run for run in record.get("runs", []) if run.get("summary_id") == summary_id
            and (operations is None or run.get("operation") in operations)]
    return sorted(runs, key=lambda run: (run.get("started_at") or "", run["run_id"]), reverse=True)


def live_run(
    data: DataDir, bid: str, summary_id: str | None = None, *, operations: tuple[str, ...] | None = None,
) -> dict | None:
    """The newest registry run for the batch (or the summary) whose process is alive without an outcome.

    `summary_id=None` looks at batch-level runs (start, resume, group_resolve).
    """
    for run in _runs(data.batch(bid), summary_id, operations):
        if _alive_without_outcome(data, bid, run):
            return run
    return None


def latest_run(
    data: DataDir, bid: str, summary_id: str | None = None, *, operations: tuple[str, ...] | None = None,
) -> dict | None:
    """The newest registry run record for the batch (or the summary), live or not."""
    runs = _runs(data.batch(bid), summary_id, operations)
    return runs[0] if runs else None


def run_outcome(data: DataDir, bid: str, run_id: str) -> dict | None:
    """The outcome record of one run, or `None` while it has none."""
    return read_outcome(_outcome_path(data, bid, run_id))


def latest_outcome(
    data: DataDir, bid: str, summary_id: str | None = None, *, operations: tuple[str, ...] | None = None,
) -> dict | None:
    """The outcome of the newest run that has one, for the batch (or the summary)."""
    for run in _runs(data.batch(bid), summary_id, operations):
        outcome = run_outcome(data, bid, run["run_id"])
        if outcome is not None:
            return outcome
    return None


def start_run(
    data: DataDir, bid: str, operation: str, *, authorization: str | Path,
    workers: int = batch.DEFAULT_WORKERS, summary_id: str | None = None, request_sha256: str | None = None,
    round_size: int | None = None,
) -> str:
    """Write the run request, launch it and record the run in the registry; returns the run ID.

    Refuses with a busy `AppError` while another run for the same batch scope is live.
    """
    if data.launcher is None:
        raise RuntimeError("The app has no launcher for background runs")
    run_id = secrets.token_hex(8)
    folder = data.run_dir(bid, run_id)
    folder.mkdir(mode=0o700, parents=True)
    request = RunRequest(
        run_id=run_id, batch_id=bid, operation=operation, job_dir=str(data.job_dir(bid)),
        authorization=str(authorization), outcome=str(folder / "outcome.json"), workers=workers,
        summary_id=summary_id, request_sha256=request_sha256, round_size=round_size,
    )
    write_json(request_file(request), request.to_json())
    with data.edit_batch(bid) as record:
        for run in _runs(record, summary_id, None):
            if _alive_without_outcome(data, bid, run):
                raise busy()
        # Taken before launch at full precision, so it precedes every attempt the run makes.
        started = datetime.now(timezone.utc).isoformat()
        pid = data.launcher.launch(request)
        record.setdefault("runs", []).append({
            "run_id": run_id, "operation": operation, "summary_id": summary_id, "pid": pid,
            "started_at": started, "stop_requested_at": None,
        })
    return run_id


def stop_run(data: DataDir, bid: str, run: dict[str, Any]) -> None:
    """Record the stop request on a live run, then interrupt its process group."""
    with data.edit_batch(bid) as record:
        for entry in record.get("runs", []):
            if entry["run_id"] == run["run_id"]:
                entry["stop_requested_at"] = now_iso()
    if _alive_without_outcome(data, bid, run):
        data.launcher.stop(run["pid"])


if __name__ == "__main__":
    sys.exit(main())
