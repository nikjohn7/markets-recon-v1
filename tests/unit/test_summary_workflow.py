"""End-to-end summary workflow checks through the batch service, with synthetic batches only."""

import itertools
import shutil

import pytest

from marketsrecon import batch, export, llm, reconcile, run, summarize, summary_digests, summary_pages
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
    SyntheticSource,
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

    progress = batch.start_summary(
        completed.job_dir, plan.summary_id, summary_authorization(plan), runner=runner, workers=1,
    )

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
                operation(completed.job_dir, authorization, runner=completed.runner, workers=1)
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
        workers=1,
    )

    assert seen == [("digest", RICH_INCLUDED_IDS[0])]
    assert progress.state.outputs_ready
    assert completed.runner.calls == extraction_calls
    # Once the summary run stops, batch processing is accepted again and has nothing left to do.
    resumed = batch.resume(completed.job_dir, authorization, runner=completed.runner, workers=1)
    assert resumed.state.outputs_ready and completed.runner.calls == extraction_calls


def test_interrupted_summary_resumes_only_after_the_batch_writer_is_released(completed):
    plan = _plan(completed, stages=("digests",))
    approval = summary_authorization(plan)
    with pytest.raises(KeyboardInterrupt):
        batch.start_summary(completed.job_dir, plan.summary_id, approval,
                            runner=SummaryRunner(interrupt_at=("digest", RICH_INCLUDED_IDS[1])), workers=1)
    files = _summary_files(completed, plan)
    runner = SummaryRunner()

    with JobStore(completed.job_dir).writer():
        for operation in (batch.resume_summary, batch.start_summary):
            with pytest.raises(JobBusy, match="Batch job is busy"):
                operation(completed.job_dir, plan.summary_id, approval, runner=runner, workers=1)
    assert runner.calls == []
    assert _summary_files(completed, plan) == files

    resumed = batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=runner, workers=1)
    assert resumed.state.outputs_ready
    assert runner.calls == [("digest", source_id) for source_id in RICH_INCLUDED_IDS[1:]]


def test_missing_or_mismatched_authorization_stops_a_resume(completed):
    plan = _plan(completed)
    other = _plan(completed, stages=("digests",))
    with pytest.raises(KeyboardInterrupt):
        batch.start_summary(completed.job_dir, plan.summary_id, summary_authorization(plan),
                            runner=SummaryRunner(interrupt_at=("firm_page", RICH_FIRMS[0][0])), workers=1)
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
            batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=runner, workers=1)
    assert runner.calls == []
    assert _summary_files(completed, plan) == files

    with pytest.raises(BatchError, match="limit exhausted"):
        batch.resume_summary(completed.job_dir, plan.summary_id,
                             summary_authorization(plan, call_limit=used), runner=runner, workers=1)
    assert runner.calls == []
    progress = batch.summary_status(completed.job_dir, plan.summary_id)
    assert progress.state.status == "failed" and not progress.state.outputs_ready
    assert (progress.calls_used, progress.call_limit, progress.calls_remaining) == (used, used, 0)
    assert progress.completed_stages == ("digests",)

    resumed = batch.resume_summary(completed.job_dir, plan.summary_id, approved, runner=runner, workers=1)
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
                            runner=SummaryRunner(interrupt_at=("firm_page", interrupted_firm)), workers=1)
    started = read_summary_calls(SummaryStore(completed.job_dir, plan.summary_id))
    resumed = batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=SummaryRunner(), workers=1)

    assert resumed.state.outputs_ready
    calls = read_summary_calls(SummaryStore(completed.job_dir, plan.summary_id))
    later = calls[len(started):]
    assert {call.stage for call in started} == {"digest", "firm_page"}
    assert {call.stage for call in later} == {"firm_page"}
    assert len(calls) == len(RICH_INCLUDED_IDS) + len(RICH_FIRMS) + 1
    for call in calls:
        settings = frozen[call.stage]
        assert (call.engine, call.model, call.effort) == (settings.engine, settings.model, settings.effort)


# --------------------------------------------------------------------------- #
# Stops during or after sealing a receipt, and unusual source and page names
# --------------------------------------------------------------------------- #

_SEAL_STOPS = {
    "digest": (summary_digests, ("digest", RICH_INCLUDED_IDS[0]), _ALL_CALLS[1:]),
    "firm_page": (summary_pages, ("firm_page", RICH_FIRMS[0][1]), _ALL_CALLS[len(RICH_INCLUDED_IDS) + 1:]),
    "binder": (summary_pages, ("binder", "binder"), []),
}


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError], ids=["interrupt", "os-error"])
@pytest.mark.parametrize("stage", list(_SEAL_STOPS))
def test_a_stop_after_sealing_a_receipt_is_recovered_on_resume(completed, monkeypatch, stage, error):
    module, (item_stage, key), remaining = _SEAL_STOPS[stage]
    plan = _plan(completed)
    approval = summary_authorization(plan)
    original = module.seal_item_receipt
    sealed = []

    def seal_then_stop(*args, **kwargs):
        receipt = original(*args, **kwargs)
        if kwargs["stage"] == stage and not sealed:
            sealed.append(receipt)
            raise error("synthetic stop after sealing")
        return receipt

    monkeypatch.setattr(module, "seal_item_receipt", seal_then_stop)
    with pytest.raises((KeyboardInterrupt, BatchError)):
        batch.start_summary(completed.job_dir, plan.summary_id, approval, runner=SummaryRunner(), workers=1)
    monkeypatch.setattr(module, "seal_item_receipt", original)
    assert len(sealed) == 1

    # The sealed item's attempt is still running and its receipt verifies.
    progress = batch.summary_status(completed.job_dir, plan.summary_id)
    [stopped] = [attempt for attempt in progress.attempts if attempt.stage == stage]
    assert stopped.status == "running"
    item = next(item for item in progress.items if (item.stage, item.key) == (
        {"digest": "digests", "firm_page": "firm_pages", "binder": "binder"}[item_stage], key))
    assert item.status == "completed" and not progress.state.outputs_ready

    runner = SummaryRunner()
    resumed = batch.resume_summary(completed.job_dir, plan.summary_id, approval, runner=runner, workers=1)
    assert resumed.state.outputs_ready
    assert runner.calls == remaining
    [recovered] = [attempt for attempt in resumed.attempts if attempt.stage == stage
                   and attempt.unit_id == stopped.unit_id]
    assert recovered.attempt_id == stopped.attempt_id and recovered.status == "completed"
    _assert_batch_verifies(completed)


def test_names_starting_with_attempt_run_through_every_stage(tmp_path):
    sources = (SyntheticSource(1, "Attempt Example Partners"), SyntheticSource(2, "Example Beta Advisers"))
    done = complete_batch(tmp_path, sources)
    plan = batch.plan_summary(done.job_dir, "attempt-names")
    assert plan.sources[0].source_id.startswith("attempt-")
    assert plan.firms[0].page.startswith("attempt-")
    runner = SummaryRunner()

    progress = batch.start_summary(done.job_dir, plan.summary_id, summary_authorization(plan), runner=runner, workers=1)

    assert progress.state.outputs_ready and progress.completed_stages == plan.stages
    assert len(runner.calls) == len(plan.sources) + len(plan.firms)
    again = batch.resume_summary(done.job_dir, plan.summary_id, summary_authorization(plan), runner=runner, workers=1)
    assert again.state.outputs_ready and len(runner.calls) == len(plan.sources) + len(plan.firms)


def test_a_work_folder_removed_during_the_digest_call_fails_the_attempt(tmp_path):
    done = complete_batch(tmp_path)
    plan = batch.plan_summary(done.job_dir, "removed-work", stages=("digests",))
    source_id = plan.sources[0].source_id
    verified = read_completed_batch(JobStore(done.job_dir))
    run_dir = verified.units[plan.sources[0].unit_id].run_dir
    work = run_dir.parent / "work" / run_dir.name / source_id

    def remove_work(kind, key):
        if key == source_id and work.exists():
            shutil.rmtree(work)

    with pytest.raises(BatchError, match=f"changed during the digest call for source {source_id}"):
        batch.start_summary(done.job_dir, plan.summary_id, summary_authorization(plan),
                            runner=SummaryRunner(on_call=remove_work), workers=1)
    progress = batch.summary_status(done.job_dir, plan.summary_id)
    [attempt] = progress.attempts
    assert attempt.status == "failed" and "changed during the digest call" in attempt.error
    assert not (done.job_dir / "summaries" / plan.summary_id / "checkpoints/digests" / f"{source_id}.json").exists()
    assert not progress.state.outputs_ready


class _StructuredPageRunner(SummaryRunner):
    """Answers firm pages with subheadings, nested bullets, and code spans."""

    @staticmethod
    def _firm_page(inputs: dict) -> str:
        page = SummaryRunner._firm_page(inputs)
        detail = "\n".join((
            "### Outlook detail", "- Main illustrative point", "  - Nested point on `duration`", "",
        ))
        return page.replace("## Sources", detail + "\n## Sources", 1)


@pytest.mark.parametrize(("options", "formatted"), [({}, True), ({"format_markdown": False}, False)])
def test_the_binder_is_formatted_unless_the_plan_turns_formatting_off(completed, options, formatted):
    from docx import Document

    plan = _plan(completed, **options)
    assert plan.settings.format_markdown is formatted
    progress = batch.start_summary(
        completed.job_dir, plan.summary_id, summary_authorization(plan), runner=_StructuredPageRunner(), workers=1,
    )

    [binder] = progress.outputs["binder"]
    paragraphs = [(paragraph.style.name, paragraph.text) for paragraph in Document(str(binder)).paragraphs]
    expected = (
        [("Heading 3", "Outlook detail"), ("List Bullet", "Main illustrative point"),
         ("List Bullet 2", "Nested point on duration")]
        if formatted else
        [("Normal", "### Outlook detail"), ("List Bullet", "Main illustrative point"),
         ("Normal", "- Nested point on `duration`")]
    )
    for paragraph in expected:
        assert paragraphs.count(paragraph) == len(RICH_FIRMS)


class _PlainMarkdownRunner(SummaryRunner):
    """Answers firm pages whose prose keeps Markdown characters the formatter leaves as text."""

    @staticmethod
    def _firm_page(inputs: dict) -> str:
        page = SummaryRunner._firm_page(inputs)
        prose = ("Names such as `__init__` stay, a lone ` mark stays, an unbalanced **mark stays, "
                 "and a link to [the appendix](https://example.test/appendix) stays.")
        return page.replace("## Sources", prose + "\n\n## Sources", 1)


def test_a_formatted_binder_keeps_plain_markdown_characters_and_seals(completed):
    from docx import Document

    plan = _plan(completed, title="Example outlook binder")
    assert plan.settings.format_markdown
    progress = batch.start_summary(completed.job_dir, plan.summary_id, summary_authorization(plan),
                                   runner=_PlainMarkdownRunner(), workers=1)
    assert progress.state.outputs_ready and "binder" in progress.completed_stages
    [binder] = progress.outputs["binder"]
    paragraphs = [(paragraph.style.name, paragraph.text) for paragraph in Document(str(binder)).paragraphs]
    # The code span is unwrapped; the lone backtick, the unbalanced bold mark, and the prose link stay as text.
    kept = ("Names such as __init__ stay, a lone ` mark stays, an unbalanced **mark stays, "
            "and a link to [the appendix](https://example.test/appendix) stays.")
    assert paragraphs.count(("Normal", kept)) == len(RICH_FIRMS)


class _NonWebSourceRunner(SummaryRunner):
    """Answers firm pages whose Sources list links a non-web address."""

    @staticmethod
    def _firm_page(inputs: dict) -> str:
        page = SummaryRunner._firm_page(inputs)
        return page.replace("## Sources\n", "## Sources\n- [Mirror](ftp://example.test/mirror)\n", 1)


def test_a_binder_that_fails_verification_stops_before_sealing(completed):
    plan = _plan(completed, title="Example outlook binder")
    with pytest.raises(BatchError, match="Binder stage stopped before sealing: .*not http\\(s\\) links"):
        batch.start_summary(completed.job_dir, plan.summary_id, summary_authorization(plan),
                            runner=_NonWebSourceRunner(), workers=1)
    progress = batch.summary_status(completed.job_dir, plan.summary_id)
    [binder_attempt] = [attempt for attempt in progress.attempts if attempt.stage == "binder"]
    assert binder_attempt.status == "failed" and "binder failed verification" in binder_attempt.error
    assert not (completed.job_dir / "summaries" / plan.summary_id / "checkpoints/binder.json").exists()
    assert not progress.state.outputs_ready and "binder" not in progress.completed_stages
