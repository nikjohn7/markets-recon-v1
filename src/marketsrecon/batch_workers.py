"""Run independent processing items concurrently under one coordinating writer.

Extraction units, summary digests and firm pages each run as an item. The
coordinating process holds the job's writer: it begins each item's attempt,
reserves and finishes every model call in the call ledger, verifies the
item's outputs, and seals its receipt. Only the engine work runs elsewhere.

With one worker the engine work runs in the coordinating process, one item
at a time. With more, up to that many items run at once, each in its own
worker process, because the engine keeps per-run state that is not safe to
share between threads. A worker writes only inside its item's attempt
directory. Before each model call it asks the coordinator to reserve the
call, and after the call is recorded it asks the coordinator to finish the
reservation, so the cumulative call limit is checked and charged by one
writer and no call starts once the limit is exhausted.

When an item fails, no new item starts. Items already running finish and
seal, and then the first failure is raised. When a provider refuses model
access (``AccessStop``), the job stops at once instead, as for an interrupt:
that attempt and every running one are marked interrupted, so resume redoes
them once access is fixed. An interrupt in the coordinator or in any worker
stops every worker: each is interrupted once, keeps
recording its interrupted model call for a grace period, and is then killed.
Its attempt is marked interrupted, so resume restarts it in a new attempt.
Each worker reports the process group of every model CLI it starts, so when
a worker is killed or exits without stopping its CLI, the coordinator kills
that CLI's whole process group and no call continues outside the job's call
accounting. A worker whose coordinator exits stops its model call and exits
too.
"""
from __future__ import annotations

import itertools
import multiprocessing
import os
import pickle
import signal
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any, Protocol

from marketsrecon import llm_watchdog
from marketsrecon.batch_dispatch import DispatchError
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import AttemptRecord, JobWriter
from marketsrecon.llm import Runner
from marketsrecon.recording import AttemptCompletion, AttemptReservation, RecordingContext
from marketsrecon.transport_inputs import AccessStop


DEFAULT_WORKERS = 3
# Time a stopped worker has to record its interrupted call and exit. The
# model transport needs a few seconds to stop its CLI process group.
_STOP_GRACE_SECONDS = 30.0
_PARENT_POLL_SECONDS = 0.5
# Model CLI process groups one worker can report as running at once.
_CLI_GROUP_SLOTS = 64


def validate_workers(workers: object) -> int:
    """Return a valid worker count or fail before any job record changes."""
    if type(workers) is not int or workers < 1:
        raise BatchError("Workers must be a positive integer")
    return workers


def latest_workers(attempts: Iterable[AttemptRecord]) -> int | None:
    """The worker count recorded by the most recent attempt that records one."""
    return next((attempt.workers for attempt in reversed(tuple(attempts)) if attempt.workers is not None), None)


@dataclass(frozen=True, slots=True)
class EngineCall:
    """One attempt's engine work: a module-level function and its arguments.

    The function runs as `target(runner=..., context=..., **arguments)` and
    returns the result the coordinator verifies. In a worker process the
    target, arguments, context, runner and result cross a process boundary,
    so each must be picklable.
    """

    target: Callable[..., Any]
    arguments: dict[str, Any]
    context: RecordingContext

    def run(self, runner: Runner | None, reserve: AttemptReservation) -> Any:
        return self.target(runner=runner, context=replace(self.context, reserve_attempt=reserve), **self.arguments)


@dataclass(frozen=True, slots=True)
class PreparedItem:
    """Engine work and the coordinator's reservation hook for the same attempt."""

    call: EngineCall
    reserve: AttemptReservation


class WorkItem(Protocol):
    """One restartable item. The coordinator calls every method in its own process.

    `begin` starts the attempt. A failure in `prepare` or `check` marks the
    attempt failed, and an interrupt marks it interrupted. `seal` publishes
    the receipt and completes the attempt outside those handlers: a stop
    during or after sealing leaves the attempt running, and the next run's
    recovery completes a sealed attempt.
    """

    def begin(self) -> AttemptRecord: ...

    def prepare(self, attempt: AttemptRecord) -> PreparedItem: ...

    def check(self, attempt: AttemptRecord, result: Any) -> Any: ...

    def seal(self, attempt: AttemptRecord, checked: Any) -> None: ...


class WorkerError(RuntimeError):
    """A worker process failed with an error that is not a batch error."""


def run_items(writer: JobWriter, items: Iterable[WorkItem], *, workers: int, runner: Runner | None) -> None:
    """Run every item, with up to `workers` running at once.

    Items begin in the order given. Each item's outputs depend only on the
    item, so the order in which items finish changes no result.
    """
    validate_workers(workers)
    if workers == 1:
        for item in items:
            _run_inline(writer, item, runner)
    else:
        _Coordinator(writer, runner, workers).run(items)


def _run_inline(writer: JobWriter, item: WorkItem, runner: Runner | None) -> None:
    attempt = item.begin()
    try:
        prepared = item.prepare(attempt)
        checked = item.check(attempt, prepared.call.run(runner, prepared.reserve))
    except (KeyboardInterrupt, SystemExit):
        writer.finish_attempt(attempt.attempt_id, "interrupted")
        raise
    except AccessStop as exc:
        writer.finish_attempt(attempt.attempt_id, "interrupted", error=str(exc))
        raise
    except Exception as exc:
        writer.finish_attempt(attempt.attempt_id, "failed", error=str(exc))
        raise
    item.seal(attempt, checked)


# --------------------------------------------------------------------------- #
# Coordinating process
# --------------------------------------------------------------------------- #


@dataclass(slots=True, eq=False)
class _Worker:
    item: WorkItem
    attempt: AttemptRecord
    reserve: AttemptReservation
    process: BaseProcess
    connection: Connection
    cli_groups: Any
    completions: dict[int, AttemptCompletion] = field(default_factory=dict)


class _Coordinator:
    def __init__(self, writer: JobWriter, runner: Runner | None, workers: int):
        self.writer = writer
        self.runner = runner
        self.workers = workers
        # Spawned workers share no locks, open files or monkeypatched state with the writer.
        self.processes = multiprocessing.get_context("spawn")
        self.running: dict[Connection, _Worker] = {}
        self.error: BaseException | None = None

    def run(self, items: Iterable[WorkItem]) -> None:
        queue = deque(items)
        try:
            while queue or self.running:
                while queue and self.error is None and len(self.running) < self.workers:
                    self._launch(queue.popleft())
                if not self.running:
                    break
                for connection in wait(list(self.running)):
                    self._receive(self.running[connection])
            if self.error is not None:
                raise self.error
        except BaseException:
            self._stop()
            raise

    def _launch(self, item: WorkItem) -> None:
        try:
            attempt = item.begin()
        except Exception as exc:
            self.error = exc
            return
        process = connection = None
        cli_groups = self.processes.Array("i", _CLI_GROUP_SLOTS)
        try:
            prepared = item.prepare(attempt)
            connection, child = self.processes.Pipe()
            process = self.processes.Process(
                target=_worker_main, args=(child, prepared.call, self.runner, os.getpid(), cli_groups), daemon=True,
                name=f"marketsrecon-worker-{attempt.attempt_id}",
            )
            try:
                process.start()
            except (pickle.PicklingError, AttributeError, TypeError) as exc:
                raise BatchError(
                    f"Worker processes need a runner and engine inputs that can be sent to another process: {exc}",
                ) from exc
            finally:
                child.close()
            self.running[connection] = _Worker(item, attempt, prepared.reserve, process, connection, cli_groups)
        except (KeyboardInterrupt, SystemExit):
            if connection is not None and connection in self.running:
                raise  # Registered: stopping the coordinator stops this worker too.
            _discard(process, connection, cli_groups)
            self.writer.finish_attempt(attempt.attempt_id, "interrupted")
            raise
        except Exception as exc:
            _discard(process, connection, cli_groups)
            self.writer.finish_attempt(attempt.attempt_id, "failed", error=str(exc))
            self.error = exc

    def _receive(self, worker: _Worker) -> None:
        outcome = self._serve(worker, stopping=False)
        if outcome is None:
            return
        del self.running[worker.connection]
        _close(worker)
        attempt_id = worker.attempt.attempt_id
        if outcome[0] == "interrupted":
            self.writer.finish_attempt(attempt_id, "interrupted")
            raise KeyboardInterrupt
        if outcome[0] == "failed":
            error = _worker_error(*outcome[1:])
            if isinstance(error, AccessStop):
                # Every call of that model family would be refused: stop the job now.
                self.writer.finish_attempt(attempt_id, "interrupted", error=str(error))
                raise error
            self.writer.finish_attempt(attempt_id, "failed", error=str(error))
            self.error = self.error or error
            return
        try:
            checked = worker.item.check(worker.attempt, outcome[1])
        except (KeyboardInterrupt, SystemExit):
            self.writer.finish_attempt(attempt_id, "interrupted")
            raise
        except Exception as exc:
            self.writer.finish_attempt(attempt_id, "failed", error=str(exc))
            self.error = self.error or exc
            return
        try:
            worker.item.seal(worker.attempt, checked)
        except Exception as exc:
            # As in one-worker runs, a failed seal leaves the attempt running for
            # recovery; the other running items still finish first.
            self.error = self.error or exc

    def _serve(self, worker: _Worker, *, stopping: bool) -> tuple | None:
        """Answer one worker request; return the worker's final outcome once it reports one."""
        try:
            message = worker.connection.recv()
        except Exception:
            # The worker exited or was stopped part way through a message.
            worker.process.join(timeout=_STOP_GRACE_SECONDS)
            return ("failed", "WorkerExit", f"Worker process stopped with exit code {worker.process.exitcode}", True, False)
        if message[0] == "reserve":
            _, token, record_dir, raw = message
            try:
                if stopping:
                    raise DispatchError("The job is stopping, so no new model call starts")
                context = RecordingContext(worker.attempt.attempt_id, Path(record_dir), "worker")
                worker.completions[token] = worker.reserve(context, raw)
                reply = ("ok",)
            except Exception as exc:
                reply = ("error", str(exc))
        elif message[0] == "complete":
            _, token, path, record = message
            try:
                worker.completions.pop(token)(Path(path), record)
                reply = ("ok",)
            except Exception as exc:
                reply = ("error", str(exc))
        else:
            return message
        try:
            worker.connection.send(reply)
        except OSError:
            pass  # The worker has exited; its connection reports the end next.
        return None

    def _stop(self) -> None:
        """Interrupt every running worker once, record finished calls, then mark the attempts interrupted."""
        active = dict(self.running)
        stopped = list(active.values())
        self.running.clear()
        # A read cut short by an interrupt can leave a worker's message stream
        # out of step, so a later read may block. Killing stragglers at the
        # deadline ends any such read and bounds the grace period.
        deadline_kill = threading.Timer(
            _STOP_GRACE_SECONDS, lambda: [_signal(worker.process, signal.SIGKILL) for worker in list(active.values())],
        )
        deadline_kill.daemon = True
        try:
            for worker in stopped:
                _signal(worker.process, signal.SIGINT)
            deadline_kill.start()
            deadline = time.monotonic() + _STOP_GRACE_SECONDS
            while active and (remaining := deadline - time.monotonic()) > 0:
                for connection in wait(list(active), timeout=remaining):
                    if self._serve(active[connection], stopping=True) is not None:
                        _close(active.pop(connection))
        finally:
            deadline_kill.cancel()
            for worker in active.values():
                _signal(worker.process, signal.SIGKILL)
                _close(worker)
            for worker in stopped:
                if self.writer.read_attempt(worker.attempt.attempt_id).status == "running":
                    self.writer.finish_attempt(worker.attempt.attempt_id, "interrupted")


def _signal(process: BaseProcess, number: int) -> None:
    try:
        if process.pid is not None:
            os.kill(process.pid, number)
    except ProcessLookupError:
        pass


def _discard(process: BaseProcess | None, connection: Connection | None, cli_groups) -> None:
    """Close a connection and kill a worker that was never registered."""
    if connection is not None:
        connection.close()
    if process is not None and process.pid is not None:
        process.kill()
        process.join()
    _kill_cli_groups(cli_groups)


def _close(worker: _Worker) -> None:
    worker.connection.close()
    worker.process.join(timeout=_STOP_GRACE_SECONDS)
    if worker.process.exitcode is None:
        worker.process.kill()
        worker.process.join()
    # A worker stops its own CLI process groups unless it was killed first.
    _kill_cli_groups(worker.cli_groups)


def _kill_cli_groups(cli_groups) -> None:
    """Kill every CLI process group an exited worker still reports as running."""
    # Read without the lock: a killed worker can have died holding it.
    for group in list(cli_groups.get_obj()):
        if group > 0:
            try:
                os.killpg(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def _worker_error(kind: str, message: str, batch_error: bool, access_stop: bool) -> Exception:
    if access_stop:
        return AccessStop(message)
    if kind == DispatchError.__name__:
        return DispatchError(message)
    return BatchError(message) if batch_error else WorkerError(f"{kind}: {message}")


# --------------------------------------------------------------------------- #
# Worker process
# --------------------------------------------------------------------------- #


class _RemoteReservations:
    """The worker side of the reservation hook: each request waits for the coordinator's answer."""

    def __init__(self, connection: Connection):
        self.connection = connection
        self.lock = threading.Lock()
        self.tokens = itertools.count(1)

    def _request(self, message: tuple) -> None:
        with self.lock:
            try:
                self.connection.send(message)
                reply = self.connection.recv()
            except (EOFError, OSError) as exc:
                raise DispatchError("The batch coordinator stopped") from exc
        if reply[0] != "ok":
            raise DispatchError(reply[1])

    def reserve(self, context: RecordingContext, raw: dict) -> AttemptCompletion:
        token = next(self.tokens)
        self._request(("reserve", token, str(context.record_dir.absolute()), raw))

        def complete(path: Path, record: dict) -> None:
            self._request(("complete", token, str(Path(path).absolute()), record))

        return complete


def _watch_coordinator(parent_pid: int) -> None:
    while os.getppid() == parent_pid:
        time.sleep(_PARENT_POLL_SECONDS)
    # The coordinator is gone. Interrupting the engine makes the transport
    # stop its model CLI process group before this worker exits.
    os.kill(os.getpid(), signal.SIGINT)
    time.sleep(_STOP_GRACE_SECONDS)
    os._exit(1)


class _ReportedGroups:
    """Record each running CLI process group in a slot the coordinator can read."""

    def __init__(self, slots):
        self.slots = slots

    def __call__(self, group: int, running: bool) -> None:
        before, after = (0, group) if running else (group, 0)
        with self.slots.get_lock():
            values = self.slots.get_obj()
            for index, value in enumerate(values):
                if value == before:
                    values[index] = after
                    return


def _worker_main(
    connection: Connection, call: EngineCall, runner: Runner | None, parent_pid: int, cli_groups,
) -> None:
    # A terminal interrupt reaches only the coordinator, which interrupts each worker once.
    os.setpgrp()
    llm_watchdog.observe_process_groups(_ReportedGroups(cli_groups))
    signal.signal(signal.SIGINT, signal.default_int_handler)
    threading.Thread(target=_watch_coordinator, args=(parent_pid,), daemon=True).start()
    try:
        result = call.run(runner, _RemoteReservations(connection).reserve)
    except (KeyboardInterrupt, SystemExit):
        outcome = ("interrupted",)
    except BaseException as exc:
        outcome = ("failed", type(exc).__name__, str(exc), isinstance(exc, BatchError), isinstance(exc, AccessStop))
    else:
        outcome = ("done", result)
    try:
        try:
            connection.send(outcome)
        except (pickle.PicklingError, AttributeError, TypeError) as exc:
            connection.send(("failed", type(exc).__name__, f"Worker result cannot be returned: {exc}", False, False))
    except OSError:
        pass  # The coordinator has exited.
    finally:
        connection.close()
