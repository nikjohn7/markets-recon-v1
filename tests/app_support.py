"""Test support for the dashboard: a spawn launcher, a test client and seeded batches.

Everything here is synthetic. `SpawnLauncher` runs each background request
in a spawned process with its own session, like the app's process launcher,
so a test can stop it with SIGINT. The runner it passes to `worker.run`
must be picklable, such as `tests.summary_support.ExtractionRunner` or
`SummaryRunner`.
"""
from __future__ import annotations

import multiprocessing
import os
import re
import signal
import time
from collections.abc import Callable
from pathlib import Path

from fastapi.testclient import TestClient

from marketsrecon import batch
from marketsrecon.batch_plan import BatchPlan

from marketsrecon.app import service, worker
from marketsrecon.app.server import create_app
from marketsrecon.app.storage import DataDir
from tests.summary_support import SyntheticSource, write_sources


def _child(request: worker.RunRequest, runner) -> None:
    os.setsid()
    raise SystemExit(worker.run(request, runner))


class SpawnLauncher:
    """The `worker.Launcher` protocol for tests: one spawned process per request."""

    def __init__(self, runner):
        self.runner = runner
        self._context = multiprocessing.get_context("spawn")
        self._processes: dict[int, multiprocessing.process.BaseProcess] = {}

    def launch(self, request: worker.RunRequest) -> int:
        process = self._context.Process(target=_child, args=(request, self.runner), daemon=False)
        process.start()
        self._processes[process.pid] = process
        return process.pid

    def alive(self, pid: int) -> bool:
        process = self._processes.get(pid)
        return process is not None and process.is_alive()

    def stop(self, pid: int) -> None:
        try:
            os.killpg(pid, signal.SIGINT)
        except ProcessLookupError:
            pass

    def join(self, timeout: float = 60) -> None:
        """Wait for every launched process to end."""
        for process in self._processes.values():
            process.join(timeout)


def make_client(tmp_path: Path, runner, **options) -> tuple[TestClient, Path]:
    """A test client over a fresh data directory under `tmp_path`, with a `SpawnLauncher(runner)`."""
    data_dir = tmp_path / "app-data"
    app = create_app(data_dir, launcher=SpawnLauncher(runner), **options)
    return TestClient(app), data_dir


def form_token(client: TestClient) -> str:
    """The installation's form token, as the pages embed it."""
    return client.app.state.form_token


def page_token(html: str) -> str:
    """The form token from a rendered page's csrf-token meta tag."""
    match = re.search(r'<meta name="csrf-token" content="([^"]+)">', html)
    assert match, "page has no csrf-token meta tag"
    return match.group(1)


def wait_until(predicate: Callable[[], object], timeout: float = 60, interval: float = 0.2):
    """Poll `predicate` until it returns a truthy value, and return that value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition not met within {timeout} s")
        time.sleep(interval)


def seed_planned_batch(
    data_dir: Path, sources: tuple[SyntheticSource, ...], *, outputs: str = "results_only",
    name: str = "Synthetic batch",
) -> tuple[str, BatchPlan]:
    """Register a batch, write the synthetic sources into its intake and freeze the plan."""
    data = DataDir(data_dir)
    bid = data.create_batch(name, outputs=outputs)
    write_sources(data.intake_dir(bid), sources)
    frozen = service.plan_batch(data, bid)
    return bid, frozen


def seed_finished_batch(
    data_dir: Path, sources: tuple[SyntheticSource, ...], runner, *, outputs: str = "results_only",
    name: str = "Synthetic batch",
) -> tuple[str, BatchPlan]:
    """Plan, approve with the proposed limit and run a synthetic batch to its outputs, in-process."""
    bid, frozen = seed_planned_batch(data_dir, sources, outputs=outputs, name=name)
    data = DataDir(data_dir)
    approval = service.write_batch_approval(data, bid, frozen.sha256, frozen.proposed_call_limit)
    status = batch.start(data.job_dir(bid), batch.BatchAuthorization.load(approval), runner=runner, workers=1)
    assert status.state.outputs_ready, status.state
    return bid, frozen
