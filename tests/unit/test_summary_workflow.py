"""End-to-end summary workflow checks through the batch service, with synthetic batches only."""

import itertools

import pytest

from marketsrecon import batch, export, llm, reconcile, run, summarize
from marketsrecon import results as rc
from marketsrecon.batch_dispatch import DispatchError, read_calls
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobBusy, JobStore
from marketsrecon.batch_units import verify_unit
from marketsrecon.summary_dispatch import SummaryAuthorization, read_summary_calls
from marketsrecon.summary_store import SummaryStore, read_completed_batch
from tests.summary_support import (
    RICH_FIRMS,
    RICH_INCLUDED_IDS,
    RICH_SOURCES,
    SummaryRunner,
    batch_snapshot,
    complete_batch,
    summary_authorization,
)


_SUMMARY_IDS = itertools.count(1)
_ALL_CALLS = [("digest", source_id) for source_id in RICH_INCLUDED_IDS] + [
    ("firm_page", firm) for firm, _ in RICH_FIRMS
]


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    def reject(*args):
        pytest.fail("unexpected attempt to dispatch without the injected runner")

    monkeypatch.setattr(llm, "_default_runner", reject)


@pytest.fixture(scope="module")
def completed(tmp_path_factory):
    return complete_batch(tmp_path_factory.mktemp("summary-workflow"), RICH_SOURCES)


def _plan(completed, **options):
    return batch.plan_summary(completed.job_dir, f"workflow-{next(_SUMMARY_IDS)}", **options)


def _batch_authorization(completed):
    frozen = completed.plan
    return batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)


def _summary_files(completed, plan):
    root = completed.job_dir / "summaries" / plan.summary_id
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file() and not path.name.endswith(".lock")}


def _assert_batch_verifies(completed):
    store = JobStore(completed.job_dir)
    for unit in completed.plan.units:
        verify_unit(store, completed.plan, unit.unit_id)
    verified = read_completed_batch(store)
    assert set(verified.units) == {unit.unit_id for unit in completed.plan.units}
    progress = batch.status(completed.job_dir)
    assert progress.state.outputs_ready and "reconcile" in progress.completed_outputs
    return verified


def test_summary_run_does_no_extraction_or_reconciliation_work(completed, monkeypatch):
    def forbidden(name):
        def fail(*args, **kwargs):
            pytest.fail(f"summary run called {name}")
        return fail

    monkeypatch.setattr(reconcile, "run_reconcile", forbidden("reconcile.run_reconcile"))
    monkeypatch.setattr(reconcile, "write_outputs", forbidden("reconcile.write_outputs"))
    monkeypatch.setattr(run, "run_pipeline", forbidden("run.run_pipeline"))
    monkeypatch.setattr(export, "export", forbidden("export.export"))
    before = batch_snapshot(completed.job_dir)
    ledger = read_calls(JobStore(completed.job_dir), recover_outcomes=False)
    extraction_calls = list(completed.runner.calls)
    plan = _plan(completed, title="Example outlook binder")
    runner = SummaryRunner()

    progress = batch.start_summary(completed.job_dir, plan.summary_id, summary_authorization(plan), runner=runner)

    assert progress.state.outputs_ready and progress.completed_stages == plan.stages
    assert runner.calls == _ALL_CALLS
    assert completed.runner.calls == extraction_calls
    assert read_calls(JobStore(completed.job_dir), recover_outcomes=False) == ledger
    assert batch_snapshot(completed.job_dir) == before
    verified = _assert_batch_verifies(completed)
    assert verified.results.content_sha256 == plan.batch.results_content_sha256
    # Every included source keeps its own digest provenance report.
    for digest in progress.outputs["digests"]:
        assert (digest.parent / "provenance" / "digest.md").is_file()
    assert len(progress.outputs["digests"]) == len(RICH_INCLUDED_IDS)


def test_batch_processing_is_refused_while_a_summary_run_is_in_progress(completed):
    plan = _plan(completed)
    authorization = _batch_authorization(completed)
    extraction_calls = list(completed.runner.calls)
    seen = []

    def during_run(kind, key):
        if seen:
            return
        before = batch_snapshot(completed.job_dir)
        for operation in (batch.resume, batch.start):
            with pytest.raises(JobBusy, match=rf"summary run for this batch is running \({plan.summary_id}\)"):
                operation(completed.job_dir, authorization, runner=completed.runner)
        assert batch_snapshot(completed.job_dir) == before
        # The reconciled result stays readable and the summary run reports itself as running.
        rc.load_results((completed.job_dir / "reconciled/results.json").read_text(encoding="utf-8"))
        assert batch.status(completed.job_dir).state.outputs_ready
        progress = batch.summary_status(completed.job_dir, plan.summary_id)
        assert progress.state.status == "running" and not progress.state.outputs_ready
        assert progress.stages[0].status == "running"
        with pytest.raises(BatchError, match="batch or summary run is active"):
            batch.plan_summary(completed.job_dir, plan.summary_id)
        seen.append((kind, key))

    progress = batch.start_summary(
        completed.job_dir, plan.summary_id, summary_authorization(plan), runner=SummaryRunner(on_call=during_run),
    )

    assert seen == [("digest", RICH_INCLUDED_IDS[0])]
    assert progress.state.outputs_ready
    assert completed.runner.calls == extraction_calls
    # Once the summary run stops, batch processing is accepted again and has nothing left to do.
    resumed = batch.resume(completed.job_dir, authorization, runner=completed.runner)
    assert resumed.state.outputs_ready and completed.runner.calls == extraction_calls


def test_interrupted_summary_resumes_only_after_the_batch_writer_is_released(completed):
    plan = _plan(completed, stages=("digests",))
    approval = summary_authorization(plan)
    with pytest.raises(KeyboardInterrupt):
        batch.start_summary(completed.job_dir, plan.summary_id, approval,
                            runner=SummaryRunner(interrupt_at=("digest", RICH_INCLUDED_IDS[1])))
    files = _summary_files(completed, plan)
    runner = SummaryRunner()

    with JobStore(completed.job_dir).writer():
        for operation in (batch.resume_summary, batch.start_summary):
            with pytest.raises(JobBusy, match="Batch job is running"):
                operation(completed.job_dir, plan.summary_id, approval, runner=runner)
    assert runner.calls == []
    assert _summary_files(completed, plan) == files

    resumed = batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=runner)
    assert resumed.state.outputs_ready
    assert runner.calls == [("digest", source_id) for source_id in RICH_INCLUDED_IDS[1:]]


def test_missing_or_mismatched_authorization_stops_a_resume(completed):
    plan = _plan(completed)
    other = _plan(completed, stages=("digests",))
    with pytest.raises(KeyboardInterrupt):
        batch.start_summary(completed.job_dir, plan.summary_id, summary_authorization(plan),
                            runner=SummaryRunner(interrupt_at=("firm_page", RICH_FIRMS[0][0])))
    files = _summary_files(completed, plan)
    used = batch.summary_status(completed.job_dir, plan.summary_id).calls_used
    runner = SummaryRunner()

    approved = summary_authorization(plan)
    for approval in (
        None,
        summary_authorization(other),
        SummaryAuthorization(approved.job_id, plan.summary_id, other.sha256, approved.call_limit),
        SummaryAuthorization("0" * 32, plan.summary_id, plan.sha256, approved.call_limit),
    ):
        with pytest.raises(DispatchError, match="authorization"):
            batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=runner)
    assert runner.calls == []
    assert _summary_files(completed, plan) == files

    with pytest.raises(BatchError, match="limit exhausted"):
        batch.resume_summary(completed.job_dir, plan.summary_id,
                             summary_authorization(plan, call_limit=used), runner=runner)
    assert runner.calls == []
    progress = batch.summary_status(completed.job_dir, plan.summary_id)
    assert progress.state.status == "failed" and not progress.state.outputs_ready
    assert (progress.calls_used, progress.call_limit, progress.calls_remaining) == (used, used, 0)
    assert progress.completed_stages == ("digests",)

    resumed = batch.resume_summary(completed.job_dir, plan.summary_id, approved, runner=runner)
    assert resumed.state.outputs_ready
    assert runner.calls == [("firm_page", firm) for firm, _ in RICH_FIRMS]


def test_start_and_resume_use_the_recorded_model_settings(completed, monkeypatch):
    plan = _plan(completed)
    frozen = {"digest": plan.settings.digest, "firm_page": plan.settings.firm_page}
    monkeypatch.setattr(summarize, "DIGEST_MODEL", "example-other-digest-model")
    monkeypatch.setattr(summarize, "DIGEST_EFFORT", "low" if frozen["digest"].effort != "low" else "high")
    monkeypatch.setattr(summarize, "FIRMPAGE_MODEL", "example-other-page-model")
    monkeypatch.setattr(summarize, "FIRMPAGE_EFFORT", "low" if frozen["firm_page"].effort != "low" else "high")
    # The plan builder now resolves different defaults; the frozen plan keeps its own.
    assert _plan(completed).settings.digest.model == "example-other-digest-model"
    assert batch.summary_status(completed.job_dir, plan.summary_id).plan.settings == plan.settings
    approval = summary_authorization(plan)
    interrupted_firm = RICH_FIRMS[1][0]

    with pytest.raises(KeyboardInterrupt):
        batch.start_summary(completed.job_dir, plan.summary_id, approval,
                            runner=SummaryRunner(interrupt_at=("firm_page", interrupted_firm)))
    started = read_summary_calls(SummaryStore(completed.job_dir, plan.summary_id))
    resumed = batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=SummaryRunner())

    assert resumed.state.outputs_ready
    calls = read_summary_calls(SummaryStore(completed.job_dir, plan.summary_id))
    later = calls[len(started):]
    assert {call.stage for call in started} == {"digest", "firm_page"}
    assert {call.stage for call in later} == {"firm_page"}
    assert len(calls) == len(RICH_INCLUDED_IDS) + len(RICH_FIRMS) + 1
    for call in calls:
        settings = frozen[call.stage]
        assert (call.engine, call.model, call.effort) == (settings.engine, settings.model, settings.effort)
