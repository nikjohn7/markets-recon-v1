"""Run extraction units, digests and firm pages in worker processes with fake transports.

The fake runners here are picklable, so each worker process receives its own
copy. They coordinate through marker files in the test's temporary directory:
each model call leaves a marker, and a call can wait at a barrier until
enough calls are in flight at once.
"""

import json
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from marketsrecon import batch, batch_workers, llm_watchdog, results
from marketsrecon.batch_dispatch import DispatchError, read_calls
from marketsrecon.batch_store import JobStore
from marketsrecon.recording import RecordingContext
from tests.summary_support import (
    DEFAULT_SOURCES,
    RICH_SOURCES,
    ExtractionRunner,
    SummaryRunner,
    SyntheticSource,
    complete_batch,
    summary_authorization,
    write_sources,
)


def _wait(condition, what, timeout=60.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise RuntimeError(f"timed out waiting for {what}")
        time.sleep(0.05)


def _arrived(directory):
    return {path.name for path in Path(directory).iterdir()}


class _ConcurrentExtraction(ExtractionRunner):
    """Leave a marker per call, then wait until `barrier` calls have arrived.

    A source in `hold` waits until the worker is interrupted. The `interrupt`
    source waits until every source in `hold` is in flight, then raises
    `KeyboardInterrupt` inside its worker.
    """

    def __init__(self, sources, arrivals, *, barrier=0, hold=(), interrupt=None):
        super().__init__(sources)
        self.arrivals = str(arrivals)
        self.barrier = barrier
        self.hold = frozenset(hold)
        self.interrupt = interrupt

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "clusters" in inputs:
            return super().__call__(command, prompt)
        source_id = inputs["source_id"]
        stage = "analyze" if "chunk_id" in inputs else "check"
        (Path(self.arrivals) / f"{stage}-{source_id}").touch()
        _wait(lambda: len(_arrived(self.arrivals)) >= self.barrier, f"{self.barrier} concurrent calls")
        if source_id in self.hold:
            _wait(lambda: False, "the coordinator's interrupt")
        if source_id == self.interrupt:
            _wait(lambda: {f"analyze-{held}" for held in self.hold} <= _arrived(self.arrivals), "held calls")
            raise KeyboardInterrupt
        return super().__call__(command, prompt)


class _ConcurrentSummary(SummaryRunner):
    """Leave a marker per digest call and wait until `barrier` digests are in flight."""

    def __init__(self, arrivals, *, barrier):
        super().__init__()
        self.arrivals = str(arrivals)
        self.barrier = barrier

    def __call__(self, command, prompt):
        if prompt.startswith(self._digest_heading + "\n"):
            source_id = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])["source_id"]
            (Path(self.arrivals) / source_id).touch()
            _wait(lambda: len(_arrived(self.arrivals)) >= self.barrier, f"{self.barrier} concurrent digests")
        return super().__call__(command, prompt)


def _approval(plan, limit=None):
    return batch.BatchAuthorization(plan.job_id, plan.sha256, plan.proposed_call_limit if limit is None else limit)


def _unit_attempts(progress, unit_id):
    return [attempt for attempt in progress.attempts if attempt.stage == "unit" and attempt.unit_id == unit_id]


def test_parallel_units_publish_the_same_results_as_one_at_a_time(tmp_path):
    manifest = write_sources(tmp_path / "inputs", RICH_SOURCES)
    published = {}
    for workers in (1, 3):
        job = tmp_path / f"job-{workers}"
        frozen = batch.plan(manifest, job)
        arrivals = tmp_path / f"arrivals-{workers}"
        arrivals.mkdir()
        # Three units start together, and each first call waits for the other two.
        runner = _ConcurrentExtraction(RICH_SOURCES, arrivals, barrier=3 if workers == 3 else 0)
        done = batch.start(job, _approval(frozen), runner=runner, workers=workers)
        assert done.state.status == "partially_failed" and done.state.outputs_ready
        assert done.workers == workers
        assert {attempt.workers for attempt in done.attempts if attempt.stage == "unit"} == {workers}
        assert batch.status(job).workers == workers
        data = results.load_results((job / "reconciled/results.json").read_text(encoding="utf-8"))
        exports = {path.name: path.read_bytes() for path in sorted((job / "exports").glob("*-client.csv"))}
        published[workers] = (frozen.manifest, data, exports, len(_arrived(arrivals)))

    (manifest_one, one, exports_one, calls_one), (manifest_three, three, exports_three, calls_three) = (
        published[1], published[3],
    )
    assert manifest_one == manifest_three and calls_one == calls_three
    assert [document.source_id for document in three.documents] == [
        document.source_id for document in one.documents
    ]
    assert [(row.firm, row.sub_asset_class, row.view, row.confidence, row.review_status) for row in three.results] == [
        (row.firm, row.sub_asset_class, row.view, row.confidence, row.review_status) for row in one.results
    ]
    assert three.content_sha256 == one.content_sha256
    assert exports_three == exports_one and exports_one


def test_call_limit_holds_when_workers_reserve_at_once(tmp_path):
    manifest = write_sources(tmp_path / "inputs", DEFAULT_SOURCES)
    job = tmp_path / "job"
    frozen = batch.plan(manifest, job)
    arrivals = tmp_path / "arrivals"
    arrivals.mkdir()
    # Three workers ask for their first call together; the approval covers two calls.
    runner = _ConcurrentExtraction(DEFAULT_SOURCES, arrivals, barrier=2)
    with pytest.raises(DispatchError, match="call limit exhausted"):
        batch.start(job, _approval(frozen, limit=2), runner=runner, workers=3)

    calls = read_calls(JobStore(job))
    assert [call.status for call in calls] == ["success", "success"]
    assert len(_arrived(arrivals)) == 2
    progress = batch.status(job)
    assert progress.state.status == "failed" and not progress.state.outputs_ready
    assert (progress.calls_used, progress.call_limit, progress.calls_remaining) == (2, 2, 0)
    assert [source.status for source in progress.sources] == ["failed"] * 3
    assert not list(job.glob("checkpoints/units/*.json"))


def test_interrupt_stops_running_workers_and_resume_reuses_sealed_units(tmp_path):
    sources = tuple(SyntheticSource(number, f"Example Firm {number}", view=None) for number in range(1, 5))
    manifest = write_sources(tmp_path / "inputs", sources)
    job = tmp_path / "job"
    frozen = batch.plan(manifest, job, outputs=("reconcile",))
    first, *later = [source.source_id for source in sources]
    arrivals = tmp_path / "arrivals"
    arrivals.mkdir()
    # The first unit seals. The second and third stay in flight until the
    # fourth unit's worker is interrupted, which stops the whole job.
    runner = _ConcurrentExtraction(sources, arrivals, hold=later[:2], interrupt=later[2])
    with pytest.raises(KeyboardInterrupt):
        batch.start(job, _approval(frozen), runner=runner, workers=3)

    stopped = batch.status(job)
    assert stopped.state.status == "interrupted" and not stopped.state.outputs_ready
    assert [source.status for source in stopped.sources] == ["completed"] + ["interrupted"] * 3
    assert sorted(call.status for call in read_calls(JobStore(job))) == ["interrupted"] * 3 + ["success"]
    assert [attempt.status for attempt in stopped.attempts].count("interrupted") == 3
    first_unit = frozen.units[0].unit_id
    [sealed] = _unit_attempts(stopped, first_unit)

    resumed = batch.resume(job, _approval(frozen), runner=_ConcurrentExtraction(sources, arrivals), workers=3)
    assert resumed.state.status == "completed" and resumed.state.outputs_ready
    assert resumed.calls_used == 7
    assert _unit_attempts(resumed, first_unit) == [sealed]
    assert [call.attempt_id for call in read_calls(JobStore(job))].count(sealed.attempt_id) == 1
    for unit in frozen.units[1:]:
        assert [attempt.status for attempt in _unit_attempts(resumed, unit.unit_id)] == ["interrupted", "completed"]
    data = results.load_results((job / "reconciled/results.json").read_text(encoding="utf-8"))
    assert [document.source_id for document in data.documents] == [first, *later]


def test_parallel_digests_and_firm_pages_match_one_at_a_time(tmp_path):
    completed = complete_batch(tmp_path)
    outputs = {}
    for workers in (1, 3):
        summary_id = f"workers-{workers}"
        plan = batch.plan_summary(completed.job_dir, summary_id, stages=("digests", "firm_pages"))
        arrivals = tmp_path / summary_id
        arrivals.mkdir()
        # All three digests are in flight at once before any of them answers.
        runner = _ConcurrentSummary(arrivals, barrier=3 if workers == 3 else 0)
        progress = batch.start_summary(
            completed.job_dir, summary_id, summary_authorization(plan), runner=runner, workers=workers,
        )
        assert progress.state.outputs_ready and progress.workers == workers
        assert {attempt.workers for attempt in progress.attempts} == {workers}
        assert len(_arrived(arrivals)) == len(completed.included_source_ids)
        outputs[workers] = {
            stage: [path.read_bytes() for path in paths] for stage, paths in progress.outputs.items()
        }

    assert set(outputs[3]) == {"digests", "firm_pages"}
    assert len(outputs[3]["digests"]) == 3 and len(outputs[3]["firm_pages"]) == 2
    assert outputs[3] == outputs[1]


def _stubborn_cli_call(*, runner, context, pid_file):
    """Start a long-running fake model CLI, then ignore the coordinator's interrupt."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    command = [sys.executable, "-c", "import time; time.sleep(300)"]
    llm_watchdog.run_cli(command, engine="codex", on_start=lambda pid: Path(pid_file).write_text(str(pid)))


class _FakeWriter:
    def __init__(self):
        self.finished = []

    def read_attempt(self, attempt_id):
        return SimpleNamespace(status="running")

    def finish_attempt(self, attempt_id, status, error=None):
        self.finished.append((attempt_id, status))


class _StubbornItem:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.pid_file = tmp_path / "cli.pid"

    def begin(self):
        return SimpleNamespace(attempt_id="attempt-1")

    def prepare(self, attempt):
        context = RecordingContext(attempt.attempt_id, self.tmp_path, "worker")
        call = batch_workers.EngineCall(_stubborn_cli_call, {"pid_file": str(self.pid_file)}, context)
        return batch_workers.PreparedItem(call, lambda context, raw: None)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_stop_kills_the_model_cli_group_of_a_worker_killed_after_the_grace_period(tmp_path, monkeypatch):
    monkeypatch.setattr(batch_workers, "_STOP_GRACE_SECONDS", 1.0)
    writer = _FakeWriter()
    coordinator = batch_workers._Coordinator(writer, None, 2)
    item = _StubbornItem(tmp_path)
    coordinator._launch(item)
    assert coordinator.error is None
    _wait(item.pid_file.exists, "the fake model CLI")
    pid = int(item.pid_file.read_text())
    try:
        coordinator._stop()
        _wait(lambda: not _alive(pid), "the orphaned model CLI to stop", timeout=10.0)
        assert writer.finished == [("attempt-1", "interrupted")]
    finally:
        if _alive(pid):
            os.killpg(pid, signal.SIGKILL)
