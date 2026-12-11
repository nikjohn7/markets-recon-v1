"""Per-source summary digests over a completed synthetic batch, through the batch service."""

import itertools
import json
import shutil

import pytest

from marketsrecon import batch, llm, summarize
from marketsrecon import results as rc
from marketsrecon import summary_store
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobStore
from marketsrecon.batch_units import verify_unit
from marketsrecon.summary_dispatch import read_summary_calls
from marketsrecon.summary_store import SummaryStore, digest_receipt_path
from tests.summary_support import (
    RICH_COMPANION_IDS,
    RICH_CONFLICT_IDS,
    RICH_FAILED_IDS,
    RICH_INCLUDED_IDS,
    RICH_NO_CALL_ID,
    RICH_SOURCES,
    SummaryRunner,
    batch_snapshot,
    complete_batch,
    summary_authorization,
)


_SUMMARY_IDS = itertools.count(1)
_DIGESTS = ("digests",)


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    def reject(*args):
        pytest.fail("unexpected attempt to dispatch without the injected runner")

    monkeypatch.setattr(llm, "_default_runner", reject)


@pytest.fixture(scope="module")
def completed(tmp_path_factory):
    return complete_batch(tmp_path_factory.mktemp("summary-digests"), RICH_SOURCES)


def _plan(completed):
    return batch.plan_summary(completed.job_dir, f"digests-{next(_SUMMARY_IDS)}", stages=_DIGESTS)


def _start(completed, plan, runner, *, call_limit=None):
    approval = summary_authorization(plan, call_limit=call_limit)
    return batch.start_summary(completed.job_dir, plan.summary_id, approval, runner=runner, workers=1)


def _resume(completed, plan, runner, *, call_limit=None):
    approval = summary_authorization(plan, call_limit=call_limit)
    return batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=runner, workers=1)


def _digest_calls(source_ids):
    return [("digest", source_id) for source_id in source_ids]


def _digest_attempts(status, source_id):
    return [attempt for attempt in status.attempts if attempt.stage == "digest" and attempt.unit_id == source_id]


def _summary_root(completed, plan):
    return completed.job_dir / "summaries" / plan.summary_id


def _batch_ledger(completed):
    return read_calls(JobStore(completed.job_dir), recover_outcomes=False)


def test_digests_each_included_source_once_without_touching_the_batch(completed):
    before = batch_snapshot(completed.job_dir)
    ledger = _batch_ledger(completed)
    extraction_calls = list(completed.runner.calls)
    plan = _plan(completed)
    runner = SummaryRunner()

    status = _start(completed, plan, runner)

    assert runner.calls == _digest_calls(RICH_INCLUDED_IDS)
    assert completed.runner.calls == extraction_calls
    assert _batch_ledger(completed) == ledger
    assert batch_snapshot(completed.job_dir) == before
    batch_status = batch.status(completed.job_dir)
    assert batch_status.state.outputs_ready
    assert "reconcile" in batch_status.completed_outputs
    assert {source.unit_id for source in plan.sources} <= {source.unit_id for source in batch_status.sources}

    assert status.state.status == "completed" and status.state.outputs_ready
    assert status.completed_stages == _DIGESTS
    assert [(stage.status, stage.completed, stage.expected) for stage in status.stages] == [("completed", 5, 5)]
    assert status.calls_used == len(RICH_INCLUDED_IDS)
    data = rc.load_results((completed.job_dir / "reconciled/results.json").read_text(encoding="utf-8"))
    documents = {document.source_id: document for document in data.documents}
    digests = status.outputs["digests"]
    assert len(digests) == len(RICH_INCLUDED_IDS)
    reports = set()
    for source_id, path in zip(RICH_INCLUDED_IDS, digests, strict=True):
        [attempt] = _digest_attempts(status, source_id)
        root = _summary_root(completed, plan) / "work/digests" / source_id / attempt.attempt_id
        assert path == root / "output" / f"{source_id}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["results_content_sha256"] == plan.batch.results_content_sha256 == data.content_sha256
        assert (payload["firm"], payload["document_title"]) == (documents[source_id].firm, documents[source_id].title)
        report = (root / "output/provenance/digest.md").read_text(encoding="utf-8")
        assert str(root / "model-records") in report
        reports.add(report)
        assert {entry.name for entry in (root / "output").iterdir()} == {"provenance", path.name}
    # Companion members, the conflicting pair and the zero-call source each keep their own report.
    assert len(reports) == len(RICH_INCLUDED_IDS)
    assert set(RICH_COMPANION_IDS) | set(RICH_CONFLICT_IDS) | {RICH_NO_CALL_ID} <= set(RICH_INCLUDED_IDS)
    for source_id in RICH_FAILED_IDS:
        assert not (_summary_root(completed, plan) / "work/digests" / source_id).exists()
        assert not (_summary_root(completed, plan) / digest_receipt_path(source_id)).exists()


def test_interrupted_digests_resume_only_unfinished_sources(completed):
    plan = _plan(completed)
    middle = RICH_COMPANION_IDS[0]
    runner = SummaryRunner(interrupt_at=("digest", middle))

    with pytest.raises(KeyboardInterrupt):
        _start(completed, plan, runner)

    assert runner.calls == _digest_calls(RICH_INCLUDED_IDS[:3])
    rc.load_results((completed.job_dir / "reconciled/results.json").read_text(encoding="utf-8"))
    assert batch.status(completed.job_dir).state.outputs_ready
    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert status.state.status == "interrupted" and not status.state.outputs_ready
    assert [(stage.status, stage.completed, stage.expected) for stage in status.stages] == [("interrupted", 2, 5)]
    assert status.outputs == {} and status.completed_stages == ()
    items = {item.key: item.status for item in status.items}
    assert items == {
        **dict.fromkeys(RICH_INCLUDED_IDS[:2], "completed"), middle: "interrupted",
        **dict.fromkeys(RICH_INCLUDED_IDS[3:], "queued"),
    }
    finished = {source_id: _digest_attempts(status, source_id)[0].attempt_id for source_id in RICH_INCLUDED_IDS[:2]}
    [interrupted] = _digest_attempts(status, middle)
    assert interrupted.status == "interrupted"
    interrupted_records = sorted(
        (_summary_root(completed, plan) / "work/digests" / middle / interrupted.attempt_id / "model-records")
        .glob("attempt-*.json"),
    )
    assert len(interrupted_records) == 1

    resumed_runner = SummaryRunner()
    resumed = _resume(completed, plan, resumed_runner)

    assert resumed_runner.calls == _digest_calls(RICH_INCLUDED_IDS[2:])
    assert resumed.state.status == "completed" and resumed.state.outputs_ready
    for source_id, attempt_id in finished.items():
        assert [attempt.attempt_id for attempt in _digest_attempts(resumed, source_id)] == [attempt_id]
    attempts = _digest_attempts(resumed, middle)
    assert [attempt.status for attempt in attempts] == ["interrupted", "completed"]
    assert attempts[0] == interrupted
    assert all(path.is_file() for path in interrupted_records)
    calls = read_summary_calls(SummaryStore(completed.job_dir, plan.summary_id))
    assert resumed.calls_used == len(calls) == len(RICH_INCLUDED_IDS) + 1
    assert [call.status for call in calls if call.attempt_id == interrupted.attempt_id] == ["interrupted"]


def _decoy(tmp_path, run_dir, source_id):
    """A working directory holding a decoy copy of a source's work folder under the run's name."""
    root = tmp_path / "decoy"
    folder = root / "work" / run_dir.name / source_id
    shutil.copytree(run_dir.parent / "work" / run_dir.name / source_id, folder)
    (folder / "memory.md").write_text("Decoy memory that must never reach a digest.\n", encoding="utf-8")
    return root


def _spy_loads(monkeypatch):
    loaded = []
    original = summarize.load_run_sources

    def spy(run_dir, data, *, only=None):
        loaded.append(set(only or ()))
        return original(run_dir, data, only=only)

    monkeypatch.setattr(summarize, "load_run_sources", spy)
    return loaded


def test_missing_unit_work_folder_fails_before_any_digest_call(tmp_path, monkeypatch):
    completed = complete_batch(tmp_path, RICH_SOURCES)
    plan = _plan(completed)
    source = next(item for item in plan.sources if item.source_id == RICH_NO_CALL_ID)
    run_dir = verify_unit(JobStore(completed.job_dir), completed.plan, source.unit_id).run_dir
    monkeypatch.chdir(_decoy(tmp_path, run_dir, RICH_NO_CALL_ID))
    shutil.rmtree(run_dir.parent / "work" / run_dir.name / RICH_NO_CALL_ID)
    loaded = _spy_loads(monkeypatch)
    runner = SummaryRunner()

    with pytest.raises(BatchError, match="stale"):
        _start(completed, plan, runner)

    assert runner.calls == [] and loaded == []
    assert not (_summary_root(completed, plan) / "work/digests" / RICH_NO_CALL_ID).exists()


def test_work_folder_removed_after_the_binding_check_fails_explicitly(tmp_path, monkeypatch):
    completed = complete_batch(tmp_path, RICH_SOURCES)
    plan = _plan(completed)
    source = next(item for item in plan.sources if item.source_id == RICH_NO_CALL_ID)
    checkpoint = verify_unit(JobStore(completed.job_dir), completed.plan, source.unit_id)
    run_dir = checkpoint.run_dir
    work_folder = run_dir.parent / "work" / run_dir.name / RICH_NO_CALL_ID
    monkeypatch.chdir(_decoy(tmp_path, run_dir, RICH_NO_CALL_ID))
    original = summary_store.verify_unit

    def unit_passes(store, batch_plan, unit_id):
        # Let the unit's own checkpoint pass so the work folder check is what fires.
        return checkpoint if unit_id == source.unit_id else original(store, batch_plan, unit_id)

    monkeypatch.setattr(summary_store, "verify_unit", unit_passes)
    loaded = _spy_loads(monkeypatch)

    def remove_once(kind, key):
        if work_folder.exists():
            shutil.rmtree(work_folder)

    runner = SummaryRunner(on_call=remove_once)

    with pytest.raises(BatchError, match="Unit work folder is missing for source"):
        _start(completed, plan, runner)

    index = RICH_INCLUDED_IDS.index(RICH_NO_CALL_ID)
    assert runner.calls == _digest_calls(RICH_INCLUDED_IDS[:index])
    assert {RICH_NO_CALL_ID} not in loaded
    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert status.state.status == "failed" and "Unit work folder is missing" in status.state.error
    [attempt] = _digest_attempts(status, RICH_NO_CALL_ID)
    assert attempt.status == "failed"
    assert not (_summary_root(completed, plan) / "work/digests" / RICH_NO_CALL_ID).exists()


def test_malformed_digest_answer_gets_one_counted_repair(completed):
    plan = _plan(completed)
    target = RICH_CONFLICT_IDS[1]
    runner = SummaryRunner(malformed={("digest", target)})

    status = _start(completed, plan, runner)

    assert status.state.outputs_ready
    assert runner.calls.count(("digest", target)) == 2
    assert status.calls_used == len(RICH_INCLUDED_IDS) + 1
    [attempt] = _digest_attempts(status, target)
    calls = [call for call in read_summary_calls(SummaryStore(completed.job_dir, plan.summary_id))
             if call.attempt_id == attempt.attempt_id]
    assert len(calls) == 2 and calls[0].status != "success" and calls[1].status == "success"


def test_exhausted_limit_stops_the_stage_until_the_owner_raises_it(completed):
    plan = _plan(completed)
    runner = SummaryRunner()

    with pytest.raises(BatchError, match="limit exhausted"):
        _start(completed, plan, runner, call_limit=3)

    assert runner.calls == _digest_calls(RICH_INCLUDED_IDS[:3])
    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert status.state.status == "failed" and not status.state.outputs_ready
    assert (status.calls_used, status.call_limit, status.calls_remaining) == (3, 3, 0)
    assert status.stages[0].completed == 3
    finished = {source_id: _digest_attempts(status, source_id)[0].attempt_id for source_id in RICH_INCLUDED_IDS[:3]}

    with pytest.raises(BatchError, match="limit exhausted"):
        _resume(completed, plan, runner, call_limit=3)
    assert runner.calls == _digest_calls(RICH_INCLUDED_IDS[:3])

    raised = SummaryRunner()
    resumed = _resume(completed, plan, raised)

    assert raised.calls == _digest_calls(RICH_INCLUDED_IDS[3:])
    assert resumed.state.status == "completed" and resumed.state.outputs_ready
    assert resumed.calls_used == len(RICH_INCLUDED_IDS)
    for source_id, attempt_id in finished.items():
        assert [attempt.attempt_id for attempt in _digest_attempts(resumed, source_id)] == [attempt_id]


def test_digest_calls_use_the_frozen_settings(completed, monkeypatch):
    plan = _plan(completed)
    frozen = plan.settings.digest
    monkeypatch.setattr(summarize, "DIGEST_MODEL", "example-other-model")
    monkeypatch.setattr(summarize, "DIGEST_EFFORT", "low" if frozen.effort != "low" else "high")

    status = _start(completed, plan, SummaryRunner())

    assert status.state.outputs_ready
    calls = read_summary_calls(SummaryStore(completed.job_dir, plan.summary_id))
    assert len(calls) == len(RICH_INCLUDED_IDS)
    assert {(call.engine, call.model, call.effort) for call in calls} == {(frozen.engine, frozen.model, frozen.effort)}


def _completed_summary(completed):
    plan = _plan(completed)
    status = _start(completed, plan, SummaryRunner())
    assert status.state.outputs_ready
    return plan, status


def _assert_rejected(completed, plan, match):
    with pytest.raises(BatchError, match=match):
        batch.summary_status(completed.job_dir, plan.summary_id)
    runner = SummaryRunner()
    with pytest.raises(BatchError, match=match):
        _resume(completed, plan, runner)
    assert runner.calls == []


def test_tampered_digest_fails_explicitly(completed):
    plan, status = _completed_summary(completed)
    path = status.outputs["digests"][1]
    payload = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**payload, "document_title": "Altered title"}), encoding="utf-8")

    _assert_rejected(completed, plan, "does not match its receipt")


def test_removed_digest_receipt_after_completed_attempt_fails(completed):
    plan, _ = _completed_summary(completed)
    (_summary_root(completed, plan) / digest_receipt_path(RICH_INCLUDED_IDS[0])).unlink()

    _assert_rejected(completed, plan, "Missing digest receipt for a completed digest attempt")


def test_receipt_for_an_unplanned_source_fails(completed):
    plan, _ = _completed_summary(completed)
    root = _summary_root(completed, plan)
    shutil.copyfile(root / digest_receipt_path(RICH_INCLUDED_IDS[0]), root / digest_receipt_path("example-unplanned-note"))

    _assert_rejected(completed, plan, "source outside the summary plan")
