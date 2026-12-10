"""Summary plans, summary records and batch/summary exclusion, with synthetic batches only."""

import fcntl
import hashlib
import json
from dataclasses import replace

import pytest

from marketsrecon import batch, llm, summarize, summary_store
from marketsrecon import results as rc
from marketsrecon.batch_dispatch import DispatchError
from marketsrecon.batch_plan import BatchError, ModelSettings, engine_hashes
from marketsrecon.batch_store import JobBusy, JobStore
from marketsrecon.summary_dispatch import SummaryAuthorization, read_summary_authorization
from marketsrecon.summary_plan import SUMMARY_STAGES, SummaryPlan, proposed_call_limit
from marketsrecon.summary_store import (
    SummaryStore, SummaryWriter, _running_summaries, batch_exclusive_guard, summary_run_guard,
    verify_batch_binding, verify_source_run,
)
from tests.summary_support import SyntheticSource, complete_batch


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    def reject(*args):
        pytest.fail("unexpected attempt to dispatch without the injected runner")

    monkeypatch.setattr(llm, "_default_runner", reject)


@pytest.fixture
def completed(tmp_path):
    return complete_batch(tmp_path)


def _job_files(job_dir):
    return {
        path.relative_to(job_dir).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(job_dir.rglob("*"))
        if path.is_file() and path.relative_to(job_dir).parts[0] != "summaries"
    }


def test_plan_binds_batch_records_and_freezes_defaults(completed, monkeypatch):
    before = _job_files(completed.job_dir)
    extraction_calls = list(completed.runner.calls)

    plan = batch.plan_summary(completed.job_dir, "first")

    store = JobStore(completed.job_dir)
    reconcile = store.read_receipt("checkpoints/reconcile.json", kind="reconcile", binding_sha256=completed.plan.sha256)
    results_path = completed.job_dir / "reconciled/results.json"
    data = rc.load_results(results_path.read_text(encoding="utf-8"))
    assert plan.job_id == completed.plan.job_id
    assert plan.batch.batch_plan_sha256 == completed.plan.sha256
    assert plan.batch.reconcile_receipt_sha256 == reconcile.sha256
    assert plan.batch.results_sha256 == hashlib.sha256(results_path.read_bytes()).hexdigest()
    assert plan.batch.results_content_sha256 == data.content_sha256
    assert plan.stages == SUMMARY_STAGES
    assert [source.source_id for source in plan.sources] == [source.source_id for source in completed.sources]
    assert [source.document_version_id for source in plan.sources] == [
        document.document_version_id for document in data.documents
    ]
    assert [(firm.firm, firm.page) for firm in plan.firms] == [
        ("Example Alpha Partners", "example-alpha-partners"), ("Example Beta Advisers", "example-beta-advisers"),
    ]
    assert plan.settings.digest == ModelSettings(
        summarize.DIGEST_ENGINE, summarize.DIGEST_MODEL, summarize.DIGEST_EFFORT,
    )
    assert plan.settings.firm_page == ModelSettings(
        summarize.FIRMPAGE_ENGINE, summarize.FIRMPAGE_MODEL, summarize.FIRMPAGE_EFFORT,
    )
    assert (plan.settings.binder_title, plan.settings.format_markdown) == (None, True)
    assert plan.implementation == engine_hashes()
    assert plan.proposed_call_limit == 2 * 3 * (3 + 2) == proposed_call_limit(3, 2)
    assert completed.runner.calls == extraction_calls
    assert _job_files(completed.job_dir) == before

    monkeypatch.setattr(summarize, "DIGEST_EFFORT", "high")
    monkeypatch.setattr(summarize, "FIRMPAGE_EFFORT", "low")
    plan.verify()
    stored = batch.summary_status(completed.job_dir, "first").plan
    assert stored == plan and stored.settings.digest.effort == "medium" and stored.settings.firm_page.effort == "high"
    with pytest.raises(BatchError, match="different content"):
        batch.plan_summary(completed.job_dir, "first")
    later = batch.plan_summary(completed.job_dir, "later")
    assert (later.settings.digest.effort, later.settings.firm_page.effort) == ("high", "low")
    assert SummaryPlan.from_payload(json.loads(
        (completed.job_dir / "summaries/first/plan.json").read_text(encoding="utf-8"),
    )["payload"]) == plan


@pytest.mark.parametrize(
    ("stages", "firm_count"),
    [(("digests",), 0), (("digests", "firm_pages"), 2), (("digests", "firm_pages", "binder"), 2)],
)
def test_each_stage_selection(completed, stages, firm_count):
    options = {"title": "Synthetic binder", "format_markdown": True} if "binder" in stages else {}
    plan = batch.plan_summary(completed.job_dir, "selected", stages=stages, **options)
    assert plan.stages == stages
    assert len(plan.firms) == firm_count
    assert (plan.settings.firm_page is not None) == ("firm_pages" in stages)
    assert plan.proposed_call_limit == 2 * 3 * (3 + firm_count)
    progress = batch.summary_status(completed.job_dir, "selected")
    assert [stage.stage for stage in progress.stages] == list(stages)


@pytest.mark.parametrize(
    ("stages", "options", "formatted"),
    [(SUMMARY_STAGES, {}, True), (SUMMARY_STAGES, {"format_markdown": False}, False),
     (("digests", "firm_pages"), {}, False), (("digests",), {}, False),
     (("digests", "firm_pages"), {"format_markdown": False}, False)],
)
def test_binder_formatting_defaults_on_with_the_binder_stage(completed, stages, options, formatted):
    plan = batch.plan_summary(completed.job_dir, "formatting", stages=stages, **options)
    assert plan.settings.format_markdown is formatted
    stored = json.loads((completed.job_dir / "summaries/formatting/plan.json").read_text(encoding="utf-8"))
    assert stored["payload"]["settings"]["format_markdown"] is formatted


@pytest.mark.parametrize(
    "stages",
    [(), ("firm_pages",), ("binder",), ("digests", "binder"), ("firm_pages", "digests"),
     ("digests", "digests"), (*SUMMARY_STAGES, "extra")],
)
def test_invalid_stage_selection_is_refused(completed, stages):
    with pytest.raises(BatchError, match="Summary stages must be"):
        batch.plan_summary(completed.job_dir, "invalid", stages=stages)
    assert not (completed.job_dir / "summaries").exists()


@pytest.mark.parametrize(
    "options",
    [{"title": "Synthetic binder"}, {"format_markdown": True},
     {"firm_page": ModelSettings("claude", "claude-sonnet-5-5", "high")}],
)
def test_options_for_unselected_stages_are_refused(completed, options):
    with pytest.raises(BatchError, match="require"):
        batch.plan_summary(completed.job_dir, "digests-only", stages=("digests",), **options)


@pytest.mark.parametrize("summary_id", ["", "Upper", "-lead", "a/b", "a.b", "x" * 64, "../escape"])
def test_invalid_summary_id_is_refused(completed, summary_id):
    with pytest.raises(BatchError, match="Summary ID"):
        batch.plan_summary(completed.job_dir, summary_id)


def test_explicit_settings_are_verified(completed):
    plan = batch.plan_summary(
        completed.job_dir, "explicit", digest=ModelSettings("claude", "claude-sonnet-5-5", "low"),
    )
    assert plan.settings.digest.effort == "low"
    with pytest.raises(BatchError, match="cannot be honored"):
        batch.plan_summary(completed.job_dir, "unknown", digest=ModelSettings("claude", "sonnet", "extreme"))


def test_replan_is_idempotent_and_several_plans_stay_independent(completed):
    first = batch.plan_summary(completed.job_dir, "first")
    assert batch.plan_summary(completed.job_dir, "first") == first
    with pytest.raises(BatchError, match="different content"):
        batch.plan_summary(completed.job_dir, "first", stages=("digests",))
    second = batch.plan_summary(completed.job_dir, "second", stages=("digests",))

    assert first.sha256 != second.sha256 and first.batch == second.batch
    assert batch.summary_status(completed.job_dir, "first").plan == first
    assert batch.summary_status(completed.job_dir, "second").plan == second
    assert sorted(path.name for path in (completed.job_dir / "summaries").iterdir()) == ["first", "second"]


def test_status_before_any_stage_is_pending_and_offline(completed):
    calls = list(completed.runner.calls)
    plan = batch.plan_summary(completed.job_dir, "first", title="Synthetic binder")
    progress = batch.summary_status(completed.job_dir, "first")

    assert progress.plan == plan
    assert progress.state.status == "queued" and not progress.state.outputs_ready
    assert progress.attempts == () and progress.completed_stages == () and progress.outputs == {}
    assert [(stage.stage, stage.status, stage.completed, stage.expected) for stage in progress.stages] == [
        ("digests", "queued", 0, 3), ("firm_pages", "queued", 0, 2), ("binder", "queued", 0, 1),
    ]
    assert {item.status for item in progress.items} == {"queued"}
    assert [item.key for item in progress.items if item.stage == "digests"] == [
        source.source_id for source in completed.sources
    ]
    assert progress.binding_error is None
    assert (progress.calls_used, progress.call_limit, progress.calls_remaining) == (0, None, None)
    assert read_summary_authorization(SummaryStore(completed.job_dir, "first")) is None
    assert completed.runner.calls == calls
    assert batch.status(completed.job_dir).state.outputs_ready


def test_unknown_summary_reports_missing_records(completed):
    with pytest.raises(BatchError, match="No summary plan exists for summary ID absent; run summary plan first"):
        batch.summary_status(completed.job_dir, "absent")



@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError], ids=["interrupt", "os-error"])
def test_replanning_completes_a_creation_stopped_before_the_summary_state(completed, monkeypatch, error):
    original = SummaryWriter.seal_record

    def stop_at_state(self, relative, value):
        if str(relative) == "summary.json":
            raise error("synthetic stop before the summary state")
        return original(self, relative, value)

    monkeypatch.setattr(SummaryWriter, "seal_record", stop_at_state)
    with pytest.raises(error):
        batch.plan_summary(completed.job_dir, "first")
    monkeypatch.setattr(SummaryWriter, "seal_record", original)
    root = completed.job_dir / "summaries/first"
    assert (root / "plan.json").is_file() and not (root / "summary.json").exists()

    missing = "No summary plan exists for summary ID first; run summary plan first"
    with pytest.raises(BatchError, match=missing):
        batch.summary_status(completed.job_dir, "first")
    with pytest.raises(BatchError, match="different content"):
        batch.plan_summary(completed.job_dir, "first", stages=("digests",))
    assert not (root / "summary.json").exists()

    plan = batch.plan_summary(completed.job_dir, "first")
    progress = batch.summary_status(completed.job_dir, "first")
    assert progress.plan == plan and progress.state.status == "queued"

def _results_edit(job_dir, *, keep_content_hash):
    path = job_dir / "reconciled/results.json"
    data = rc.load_results(path.read_text(encoding="utf-8"))
    document = replace(data.documents[0], url="https://example.test/replaced")
    edited = replace(data, documents=(document, *data.documents[1:]))
    if not keep_content_hash:
        edited = replace(edited, content_sha256=rc.content_sha256(edited))
        assert rc.load_results(rc.dumps(edited)).content_sha256 != data.content_sha256
    path.write_text(rc.dumps(edited), encoding="utf-8")


@pytest.mark.parametrize("keep_content_hash", [True, False], ids=["invalid-same-hash", "valid-new-version"])
def test_batch_binding_fails_for_changed_results(completed, keep_content_hash):
    plan = batch.plan_summary(completed.job_dir, "first")
    verified = verify_batch_binding(completed.job_dir, plan)
    assert verified.results.content_sha256 == plan.batch.results_content_sha256
    assert set(verified.units) == {unit.unit_id for unit in completed.plan.units}
    run_dir = verify_source_run(verified, plan, plan.sources[0].source_id)
    assert (run_dir.parent / "work" / run_dir.name / plan.sources[0].source_id).is_dir()

    _results_edit(completed.job_dir, keep_content_hash=keep_content_hash)

    with pytest.raises(BatchError, match="new summary plan"):
        verify_batch_binding(completed.job_dir, plan)
    progress = batch.summary_status(completed.job_dir, "first")
    assert "new summary plan" in progress.binding_error
    assert not progress.state.outputs_ready and progress.completed_stages == () and progress.outputs == {}
    with pytest.raises(BatchError):
        batch.plan_summary(completed.job_dir, "second")


def test_source_run_requires_the_unit_work_folder(completed):
    plan = batch.plan_summary(completed.job_dir, "first", stages=("digests",))
    verified = verify_batch_binding(completed.job_dir, plan)
    source_id = plan.sources[0].source_id
    run_dir = verify_source_run(verified, plan, source_id)
    (run_dir.parent / "work" / run_dir.name / source_id).rename(completed.job_dir / "moved")
    with pytest.raises(BatchError):
        verify_source_run(verified, plan, source_id)
    with pytest.raises(BatchError, match="not included"):
        verify_source_run(verified, plan, "unknown-source")


def test_plan_requires_a_completed_batch(tmp_path):
    sources = (SyntheticSource(1, "Example Alpha Partners"), SyntheticSource(2, "Example Beta Advisers"))
    from tests.summary_support import ExtractionRunner, write_sources

    manifest = write_sources(tmp_path / "inputs", sources)
    job = tmp_path / "job"
    frozen = batch.plan(manifest, job, outputs=("reconcile",))
    with pytest.raises(BatchError, match=r"completed or partially failed.*queued"):
        batch.plan_summary(job, "first")

    runner = ExtractionRunner(sources)

    def interrupt(command, prompt):
        raise KeyboardInterrupt

    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    with pytest.raises(KeyboardInterrupt):
        batch.start(job, authorization, runner=interrupt, workers=1)
    with pytest.raises(BatchError, match=r"completed or partially failed.*interrupted"):
        batch.plan_summary(job, "first")

    batch.resume(job, authorization, runner=runner, workers=1)
    with JobStore(job).writer() as writer:
        state = writer.update_state(status="running", outputs_ready=False)
        with pytest.raises(BatchError, match="batch or summary run is active"):
            batch.plan_summary(job, "first")
    with pytest.raises(BatchError, match=r"completed or partially failed.*running"):
        batch.plan_summary(job, "first")
    assert state.status == "running"
    assert not (job / "summaries" / "first").exists()


def test_duplicate_firm_page_names_fail_plan_creation(tmp_path):
    done = complete_batch(tmp_path, (SyntheticSource(1, "Example Gamma"), SyntheticSource(2, "Example-Gamma")))
    with pytest.raises(BatchError, match="share the firm page name"):
        batch.plan_summary(done.job_dir, "first")
    digests_only = batch.plan_summary(done.job_dir, "digests-only", stages=("digests",))
    assert digests_only.firms == () and len(digests_only.sources) == 2


def test_summary_run_refuses_while_the_batch_writer_is_held(completed):
    plan = batch.plan_summary(completed.job_dir, "first")
    approval = SummaryAuthorization(plan.job_id, plan.summary_id, plan.sha256, plan.proposed_call_limit)
    summary_state = (completed.job_dir / "summaries/first/summary.json").read_bytes()
    with JobStore(completed.job_dir).writer():
        for operation in (batch.start_summary, batch.resume_summary):
            with pytest.raises(JobBusy, match="Batch job is busy"):
                operation(completed.job_dir, "first", approval, workers=1)
        with pytest.raises(JobBusy, match="Batch job is busy"):
            with summary_run_guard(completed.job_dir):
                pass
    assert (completed.job_dir / "summaries/first/summary.json").read_bytes() == summary_state
    assert batch.summary_status(completed.job_dir, "first").state.status == "queued"


def test_batch_processing_refuses_while_a_summary_run_holds_the_guard(completed):
    plan = batch.plan_summary(completed.job_dir, "first")
    frozen = completed.plan
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    before = _job_files(completed.job_dir)
    calls = list(completed.runner.calls)

    with SummaryStore(completed.job_dir, plan.summary_id).writer(), summary_run_guard(completed.job_dir):
        for operation in (batch.start, batch.resume):
            with pytest.raises(JobBusy, match=r"summary run for this batch is running \(first\)"):
                operation(completed.job_dir, authorization, runner=completed.runner, workers=1)
        with summary_run_guard(completed.job_dir):
            pass  # Several summary runs may share the guard.
    assert _job_files(completed.job_dir) == before
    assert completed.runner.calls == calls

    resumed = batch.resume(completed.job_dir, authorization, runner=completed.runner, workers=1)
    assert resumed.state.outputs_ready and completed.runner.calls == calls


def test_summary_authorization_is_strict(tmp_path):
    job_id, plan_sha256 = "a" * 32, "b" * 64
    approval = SummaryAuthorization(job_id, "first", plan_sha256, 4)
    path = tmp_path / "approval.json"
    path.write_text(json.dumps({"job_id": job_id, "summary_id": "first", "plan_sha256": plan_sha256,
                                "call_limit": 4}), encoding="utf-8")
    assert SummaryAuthorization.load(path) == approval
    for payload in (
        {"job_id": job_id, "summary_id": "first", "plan_sha256": plan_sha256},
        {"job_id": job_id, "summary_id": "first", "plan_sha256": plan_sha256, "call_limit": 4, "extra": 1},
        {"job_id": job_id, "summary_id": "First", "plan_sha256": plan_sha256, "call_limit": 4},
        {"job_id": job_id, "summary_id": "first", "plan_sha256": "B" * 64, "call_limit": 4},
        {"job_id": job_id, "summary_id": "first", "plan_sha256": plan_sha256, "call_limit": True},
        {"job_id": job_id, "summary_id": "first", "plan_sha256": plan_sha256, "call_limit": -1},
    ):
        with pytest.raises(DispatchError):
            SummaryAuthorization.from_payload(payload)
    path.write_text('{"job_id": "%s", "job_id": "%s", "summary_id": "first", "plan_sha256": "%s", "call_limit": 1}'
                    % (job_id, job_id, plan_sha256), encoding="utf-8")
    with pytest.raises(DispatchError, match="Cannot read"):
        SummaryAuthorization.load(path)


def test_summary_start_requires_authorization_before_any_change(completed):
    plan = batch.plan_summary(completed.job_dir, "first")
    summary = completed.job_dir / "summaries/first"
    before = {path.name: path.read_bytes() for path in summary.iterdir() if path.is_file()}
    for approval in (None, SummaryAuthorization(plan.job_id, "first", "0" * 64, 10),
                     SummaryAuthorization(plan.job_id, "other", plan.sha256, 10)):
        with pytest.raises(DispatchError, match="authorization"):
            batch.start_summary(completed.job_dir, "first", approval, workers=1)
    assert {path.name: path.read_bytes() for path in summary.iterdir() if path.is_file()} == before
    assert batch.summary_status(completed.job_dir, "first").state.status == "queued"


def _hold_batch_side(job_dir):
    """Lock the summary runs lock exclusively so the batch-side guard refuses; return the open file."""
    lock = (job_dir / ".summary-runs.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lock


def _refusal(completed):
    with JobStore(completed.job_dir).writer() as writer:
        with pytest.raises(JobBusy) as raised:
            with batch_exclusive_guard(writer):
                pass
    return str(raised.value)


def test_running_summaries_ignores_a_lock_linked_outside_the_job(completed, tmp_path):
    outside = tmp_path / "outside-lock"
    outside.write_text("keep")
    summary_dir = completed.job_dir / "summaries" / "linked"
    summary_dir.mkdir(parents=True)
    (summary_dir / ".writer.lock").symlink_to(outside)
    held = _hold_batch_side(completed.job_dir)
    try:
        assert _running_summaries(completed.job_dir) == []
        assert "(unknown)" in _refusal(completed)
    finally:
        held.close()
    assert outside.read_text() == "keep"


def test_running_summaries_ignores_unsafe_entries_without_creating_files(completed, tmp_path):
    summaries = completed.job_dir / "summaries"
    (summaries / "dir-lock").mkdir(parents=True)
    (summaries / "dir-lock" / ".writer.lock").symlink_to(tmp_path)
    (summaries / "no-lock").mkdir()
    (summaries / "Bad Name").mkdir()
    (summaries / "Bad Name" / ".writer.lock").write_text("")
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "far").mkdir(parents=True)
    (elsewhere / "far" / ".writer.lock").write_text("")
    (summaries / "linked-dir").symlink_to(elsewhere / "far", target_is_directory=True)
    held = _hold_batch_side(completed.job_dir)
    try:
        assert _running_summaries(completed.job_dir) == []
        assert "(unknown)" in _refusal(completed)
    finally:
        held.close()
    assert not (summaries / "no-lock" / ".writer.lock").exists()


def test_running_summaries_handles_a_linked_or_missing_summaries_directory(completed, tmp_path, monkeypatch):
    assert _running_summaries(completed.job_dir) == []
    real = tmp_path / "real-summaries"
    (real / "first").mkdir(parents=True)
    (real / "first" / ".writer.lock").write_text("")
    (completed.job_dir / "summaries").symlink_to(real, target_is_directory=True)

    def store(job_root, name):
        raise AssertionError(f"entry listed through a linked summaries folder: {name}")

    monkeypatch.setattr(summary_store, "SummaryStore", store)
    with (real / "first" / ".writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _running_summaries(completed.job_dir) == []


def test_running_summaries_names_a_running_summary(completed):
    plan = batch.plan_summary(completed.job_dir, "first")
    with SummaryStore(completed.job_dir, plan.summary_id).writer(), summary_run_guard(completed.job_dir):
        assert _running_summaries(completed.job_dir) == ["first"]
        assert "(first)" in _refusal(completed)
