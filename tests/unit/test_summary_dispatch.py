"""Summary owner approvals and the cumulative summary call ledger, with synthetic batches only."""

import itertools
import json
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import replace

import pytest

from marketsrecon import batch, llm, summarize, summary_dispatch
from marketsrecon.batch_dispatch import DispatchError, read_calls
from marketsrecon.batch_plan import BatchError, ModelSettings
from marketsrecon.batch_store import JobStore
from marketsrecon.recording import RecordingContext, content_hash
from marketsrecon.summary_dispatch import (
    SummaryAuthorization,
    SummaryDispatch,
    read_summary_authorization,
    read_summary_calls,
    verify_attempt_calls,
)
from marketsrecon.summary_store import (
    SummaryStore,
    digest_attempt_root,
    firm_page_attempt_root,
    verify_batch_binding,
    verify_source_run,
)
from tests.summary_support import complete_batch


_SUMMARY_IDS = itertools.count(1)


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    def reject(*args):
        pytest.fail("unexpected attempt to dispatch without the injected runner")

    monkeypatch.setattr(llm, "_default_runner", reject)


@pytest.fixture(scope="module")
def completed(tmp_path_factory):
    return complete_batch(tmp_path_factory.mktemp("summary-dispatch"))


class SummaryRunner:
    """Fake transport answering digest and firm page prompts; the first `invalid` replies fail parsing."""

    def __init__(self, invalid: int = 0, before=None):
        self.invalid = invalid
        self.before = before
        self.calls: list[str] = []

    def __call__(self, command, prompt):
        kind = "digest" if '"native_source_path"' in prompt else "firm_page"
        self.calls.append(kind)
        if self.before is not None:
            self.before(kind)
        if len(self.calls) <= self.invalid:
            reply = "This reply is not in the requested format."
        elif kind == "digest":
            reply = json.dumps({
                "firm": "Example Firm", "document_title": "Synthetic note", "url": "", "date": "",
                "themes": [{"label": "Illustrative theme", "summary": "An invented summary.", "points": []}],
                "stances": [],
            })
        else:
            reply = "# Example Firm\n\nAn invented overview.\n\n## Sources\n- Synthetic note\n"
        return subprocess.CompletedProcess(command, 0, stdout=reply, stderr="")


def _plan(completed, **options):
    return batch.plan_summary(completed.job_dir, f"dispatch-{next(_SUMMARY_IDS)}", **options)


def _approval(plan, limit=None, **changes):
    values = {"job_id": plan.job_id, "summary_id": plan.summary_id, "plan_sha256": plan.sha256,
              "call_limit": plan.proposed_call_limit if limit is None else limit, **changes}
    return SummaryAuthorization(**values)


@contextmanager
def _dispatch(completed, plan, approval):
    with SummaryStore(completed.job_dir, plan.summary_id).writer() as writer:
        yield writer, SummaryDispatch.for_summary(writer, plan, approval)


def _store_files(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file() and path.name != ".writer.lock"}


def _begin(writer, plan, stage="digest", unit_id=None):
    if unit_id is None:
        unit_id = plan.sources[0].source_id if stage == "digest" else plan.firms[0].page
    return writer.begin_attempt(stage, plan.sha256, unit_id=unit_id)


def _root(writer, attempt):
    relative = (digest_attempt_root if attempt.stage == "digest" else firm_page_attempt_root)(
        attempt.unit_id, attempt.attempt_id,
    )
    return writer.path(relative)


def _bind(writer, dispatch, attempt):
    context = RecordingContext(attempt.attempt_id, _root(writer, attempt) / "model-records", attempt.stage)
    return dispatch.bind(attempt, context)


def _run_digest(completed, plan, writer, dispatch, attempt, runner):
    """Run the engine's digest stage for one source exactly as the summary digest stage does."""
    verified = verify_batch_binding(completed.job_dir, plan)
    run_dir = verify_source_run(verified, plan, attempt.unit_id)
    settings = plan.settings.digest
    return summarize.run_digests(
        run_dir, verified.results_path, _root(writer, attempt) / "output", only={attempt.unit_id},
        engine=settings.engine, model=settings.model, effort=settings.effort, runner=runner,
        context=_bind(writer, dispatch, attempt),
    )


def _call(context, runner, settings, *, prompt=summarize.DIGEST_PROMPT, stage=None, source_id=None):
    """One parsed model call through the bound context, with synthetic inputs."""
    stage = stage or context.stage
    return llm.call_parsed(
        prompt, {"source_id": source_id, "native_source_path": "synthetic.md"},
        engine=settings.engine, model=settings.model, effort=settings.effort, runner=runner,
        parser=summarize.parse_digest if stage == "digest" else summarize.parse_firm_page,
        context=context.for_stage(stage, source_id=source_id),
    )


def _rewrite(path, change):
    envelope = json.loads(path.read_text(encoding="utf-8"))
    payload = change(envelope["payload"])
    path.write_text(json.dumps({"schema_version": envelope["schema_version"], "sha256": content_hash(payload),
                                "payload": payload}), encoding="utf-8")


def test_authorization_is_checked_before_any_write_or_call(completed):
    plan = _plan(completed)
    root = completed.job_dir / "summaries" / plan.summary_id
    before = _store_files(root)
    other = _plan(completed, stages=("digests",))
    for approval in (
        None,
        _approval(plan, job_id="0" * 32),
        _approval(plan, summary_id=other.summary_id),
        _approval(plan, plan_sha256=other.sha256),
        _approval(plan, limit=True),
        _approval(plan, limit=-1),
        {"job_id": plan.job_id, "summary_id": plan.summary_id, "plan_sha256": plan.sha256, "call_limit": 3},
    ):
        with SummaryStore(completed.job_dir, plan.summary_id).writer() as writer:
            with pytest.raises(DispatchError):
                SummaryDispatch.for_summary(writer, plan, approval)
    with SummaryStore(completed.job_dir, plan.summary_id).writer() as writer:
        with pytest.raises(DispatchError, match="must match"):
            SummaryDispatch.for_summary(writer, other, _approval(plan))
    assert _store_files(root) == before
    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert (status.calls_used, status.call_limit, status.calls_remaining) == (0, None, None)


def test_digest_reserves_each_call_before_dispatch(completed):
    plan = _plan(completed)
    batch_calls = read_calls(JobStore(completed.job_dir))
    approval = _approval(plan, limit=5)
    with _dispatch(completed, plan, approval) as (writer, dispatch):
        assert dispatch.used == 0
        assert read_summary_authorization(writer) == approval
        status = batch.summary_status(completed.job_dir, plan.summary_id)
        assert (status.calls_used, status.call_limit, status.calls_remaining) == (0, 5, 5)
        seen = []

        def before(kind):
            calls = read_summary_calls(writer, recover_outcomes=False)
            seen.append([(call.sequence, call.status, call.stage) for call in calls])

        runner = SummaryRunner(invalid=1, before=before)
        attempt = _begin(writer, plan)
        [written] = _run_digest(completed, plan, writer, dispatch, attempt, runner)

        assert written == _root(writer, attempt) / "output" / f"{attempt.unit_id}.json"
        assert seen == [[(1, "reserved", "digest")], [(1, "parse_error", "digest"), (2, "reserved", "digest")]]
        assert dispatch.used == 2
        calls = read_summary_calls(writer)
        assert [(call.sequence, call.status, call.scope) for call in calls] == [
            (1, "parse_error", "summary"), (2, "success", "summary"),
        ]
        assert {call.authorization_sha256 for call in calls} == {content_hash(approval)}
        assert dispatch.item_calls(attempt, after_sequence=0) == calls
        assert verify_attempt_calls(writer, attempt) == calls
        writer.finish_attempt(attempt.attempt_id, "interrupted")

    assert read_calls(JobStore(completed.job_dir)) == batch_calls
    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert (status.calls_used, status.call_limit, status.calls_remaining) == (2, 5, 3)


def test_firm_page_call_is_reserved_without_a_source(completed):
    plan = _plan(completed)
    runner = SummaryRunner()
    with _dispatch(completed, plan, _approval(plan, limit=1)) as (writer, dispatch):
        attempt = _begin(writer, plan, "firm_page")
        page = summarize.write_firm_page(
            plan.firms[0].firm, [], [], [], engine=plan.settings.firm_page.engine,
            model=plan.settings.firm_page.model, effort=plan.settings.firm_page.effort, runner=runner,
            context=_bind(writer, dispatch, attempt),
        )
        assert page.startswith("# Example Firm")
        [call] = verify_attempt_calls(writer, attempt)
        assert (call.stage, call.status, call.model_attempt) == ("firm_page", "success", 1)
        assert call.record_dir == (firm_page_attempt_root(attempt.unit_id, attempt.attempt_id) / "model-records").as_posix()


def test_exhausted_limit_survives_resume_and_a_raised_limit_allows_more(completed):
    plan = _plan(completed)
    first = _approval(plan, limit=2)
    runner = SummaryRunner(invalid=10)
    with _dispatch(completed, plan, first) as (writer, dispatch):
        attempt = _begin(writer, plan)
        with pytest.raises(DispatchError, match=r"limit exhausted \(2 used\)"):
            _run_digest(completed, plan, writer, dispatch, attempt, runner)
        # Repairs count: the first call and one repair used the whole limit.
        assert len(runner.calls) == 2 and dispatch.used == 2
        writer.finish_attempt(attempt.attempt_id, "failed", error="limit")

    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert (status.calls_used, status.call_limit, status.calls_remaining) == (2, 2, 0)

    with _dispatch(completed, plan, first) as (writer, dispatch):
        assert dispatch.used == 2
        attempt = _begin(writer, plan)
        with pytest.raises(DispatchError, match=r"limit exhausted \(2 used\)"):
            _run_digest(completed, plan, writer, dispatch, attempt, runner)
        assert len(runner.calls) == 2
        writer.finish_attempt(attempt.attempt_id, "failed", error="limit")

    raised = _approval(plan, limit=3)
    runner = SummaryRunner()
    with _dispatch(completed, plan, raised) as (writer, dispatch):
        assert dispatch.used == 2
        attempt = _begin(writer, plan)
        _run_digest(completed, plan, writer, dispatch, attempt, runner)
        assert runner.calls == ["digest"]
        calls = read_summary_calls(writer)
        assert [call.authorization_sha256 for call in calls] == [
            content_hash(first), content_hash(first), content_hash(raised),
        ]
        assert verify_attempt_calls(writer, attempt) == calls[2:]
        writer.finish_attempt(attempt.attempt_id, "interrupted")

    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert (status.calls_used, status.call_limit, status.calls_remaining) == (3, 3, 0)


def test_zero_limit_refuses_the_first_call(completed):
    plan = _plan(completed)
    runner = SummaryRunner()
    with _dispatch(completed, plan, _approval(plan, limit=0)) as (writer, dispatch):
        attempt = _begin(writer, plan)
        with pytest.raises(DispatchError, match=r"exhausted \(0 used\)"):
            _call(_bind(writer, dispatch, attempt), runner, plan.settings.digest, source_id=attempt.unit_id)
    assert runner.calls == []
    assert not list((completed.job_dir / "summaries" / plan.summary_id / "calls").glob("*.json"))


@pytest.mark.parametrize("case", [
    "engine", "model", "effort", "firm_page_prompt", "copied_prompt", "stage", "source", "missing_source",
])
def test_calls_that_differ_from_the_frozen_plan_are_refused(completed, tmp_path, case):
    plan = _plan(completed)
    runner = SummaryRunner()
    settings = plan.settings.digest
    options = {"source_id": plan.sources[0].source_id}
    if case == "engine":
        settings = ModelSettings("codex", None, None)
    elif case == "model":
        settings = replace(settings, model="synthetic-other-model")
    elif case == "effort":
        settings = replace(settings, effort="low")
    elif case == "firm_page_prompt":
        options["prompt"] = summarize.FIRM_PAGE_PROMPT
    elif case == "copied_prompt":
        copy = tmp_path / summarize.DIGEST_PROMPT.name
        shutil.copyfile(summarize.DIGEST_PROMPT, copy)
        options["prompt"] = copy
    elif case == "stage":
        options["stage"] = "firm_page"
    elif case == "source":
        options["source_id"] = plan.sources[1].source_id
    else:
        options["source_id"] = None
    with _dispatch(completed, plan, _approval(plan)) as (writer, dispatch):
        attempt = _begin(writer, plan)
        with pytest.raises(DispatchError):
            _call(_bind(writer, dispatch, attempt), runner, settings, **options)
        assert dispatch.used == 0 and read_summary_calls(writer) == ()
    assert runner.calls == []


def test_firm_page_call_with_digest_settings_is_refused(completed):
    plan = _plan(completed, firm_page=ModelSettings("claude", summarize.FIRMPAGE_MODEL, "low"))
    runner = SummaryRunner()
    with _dispatch(completed, plan, _approval(plan)) as (writer, dispatch):
        attempt = _begin(writer, plan, "firm_page")
        with pytest.raises(DispatchError, match="frozen summary model settings"):
            _call(_bind(writer, dispatch, attempt), runner, plan.settings.digest,
                  prompt=summarize.FIRM_PAGE_PROMPT)
    assert runner.calls == []


def test_bind_refuses_attempts_and_record_directories_outside_the_plan(completed, tmp_path):
    plan = _plan(completed)
    digests_only = _plan(completed, stages=("digests",))
    with _dispatch(completed, plan, _approval(plan)) as (writer, dispatch):
        attempt = _begin(writer, plan)
        root = _root(writer, attempt)
        sibling = _begin(writer, plan, unit_id=plan.sources[1].source_id)
        for record_dir in (
            writer.root / "model-records",
            root,
            writer.path(digest_attempt_root(attempt.unit_id, sibling.attempt_id)) / "model-records",
            _root(writer, sibling) / "model-records",
            completed.job_dir / "work" / "model-records",
            tmp_path / "model-records",
        ):
            with pytest.raises(DispatchError, match="directory"):
                dispatch.bind(attempt, RecordingContext(attempt.attempt_id, record_dir, "digest"))
        with pytest.raises(DispatchError, match="name the summary attempt"):
            dispatch.bind(attempt, RecordingContext(sibling.attempt_id, root / "model-records", "digest"))
        with pytest.raises(DispatchError, match="name the summary attempt"):
            dispatch.bind(attempt, RecordingContext(attempt.attempt_id, root / "model-records", "firm_page"))
        bound = _bind(writer, dispatch, attempt)
        with pytest.raises(DispatchError, match="already reserves"):
            dispatch.bind(attempt, bound)

        for unplanned in (
            _begin(writer, plan, unit_id="synthetic-absent-source"),
            _begin(writer, plan, "firm_page", unit_id="synthetic-absent-page"),
            _begin(writer, plan, "binder", unit_id=None),
        ):
            with pytest.raises(DispatchError):
                dispatch.bind(unplanned, RecordingContext(unplanned.attempt_id, root / "model-records", "digest"))

        finished = writer.finish_attempt(sibling.attempt_id, "failed", error="synthetic stop")
        with pytest.raises(DispatchError, match="running"):
            _bind(writer, dispatch, finished)
        # A context bound while running is refused once the attempt stops.
        stopped = _begin(writer, plan, unit_id=plan.sources[2].source_id)
        context = _bind(writer, dispatch, stopped)
        writer.finish_attempt(stopped.attempt_id, "interrupted", error="synthetic stop")
        runner = SummaryRunner()
        with pytest.raises(DispatchError, match="running"):
            _call(context, runner, plan.settings.digest, source_id=stopped.unit_id)
        assert runner.calls == [] and read_summary_calls(writer) == ()

    with _dispatch(completed, digests_only, _approval(digests_only)) as (writer, dispatch):
        attempt = writer.begin_attempt("firm_page", digests_only.sha256, unit_id=plan.firms[0].page)
        with pytest.raises(DispatchError, match="absent from the summary plan"):
            _bind(writer, dispatch, attempt)


def test_changed_authorization_stops_the_next_reservation(completed):
    plan = _plan(completed)
    runner = SummaryRunner()
    with _dispatch(completed, plan, _approval(plan)) as (writer, dispatch):
        attempt = _begin(writer, plan)
        context = _bind(writer, dispatch, attempt)
        writer.write_record("authorization.json", _approval(plan, limit=99))
        with pytest.raises(DispatchError, match="Active summary authorization changed"):
            _call(context, runner, plan.settings.digest, source_id=attempt.unit_id)
    assert runner.calls == []


@pytest.fixture
def ledger(completed):
    """A summary store with two finished calls in two unsealed digest attempts."""
    plan = _plan(completed)
    runner = SummaryRunner()
    with _dispatch(completed, plan, _approval(plan)) as (writer, dispatch):
        attempts = []
        for source in plan.sources[:2]:
            attempt = _begin(writer, plan, unit_id=source.source_id)
            _run_digest(completed, plan, writer, dispatch, attempt, runner)
            attempts.append(writer.finish_attempt(attempt.attempt_id, "interrupted"))
    store = SummaryStore(completed.job_dir, plan.summary_id)
    assert len(read_summary_calls(store)) == 2
    return store, attempts


def _call_file(store, sequence):
    return store.path(f"calls/{sequence:012d}.json")


@pytest.mark.parametrize("case", [
    "scope", "binding", "usage", "authorization", "attempt", "record_dir", "settings",
    "checksum", "gap", "watermark_high", "watermark_low", "watermark_missing", "model_record", "extra_call",
])
def test_tampered_ledger_fails_verification(ledger, case):
    store, attempts = ledger
    first = _call_file(store, 1)
    if case == "scope":
        _rewrite(first, lambda payload: {**payload, "scope": "batch"})
    elif case == "binding":
        _rewrite(first, lambda payload: {**payload, "binding_sha256": "0" * 64})
    elif case == "usage":
        _rewrite(first, lambda payload: {**payload, "usage": {"input_tokens": 1}})
    elif case == "authorization":
        _rewrite(first, lambda payload: {**payload, "authorization_sha256": "0" * 64})
    elif case == "attempt":
        _rewrite(first, lambda payload: {**payload, "attempt_id": attempts[1].attempt_id})
    elif case == "record_dir":
        _rewrite(first, lambda payload: {**payload, "record_dir": "work/model-records"})
    elif case == "settings":
        _rewrite(first, lambda payload: {**payload, "effort": "low"})
    elif case == "checksum":
        first.write_text(first.read_text(encoding="utf-8").replace('"digest"', '"firm_page"'), encoding="utf-8")
    elif case == "gap":
        first.unlink()
    elif case == "watermark_high":
        _rewrite(store.path("call-watermark.json"), lambda payload: {"reserved": 3})
    elif case == "watermark_low":
        _rewrite(store.path("call-watermark.json"), lambda payload: {"reserved": 0})
    elif case == "watermark_missing":
        store.path("call-watermark.json").unlink()
    elif case == "model_record":
        payload = store.read_record(first.relative_to(store.root))
        record = store.path(payload["record_path"])
        data = json.loads(record.read_text(encoding="utf-8"))
        record.write_text(json.dumps({**data, "status": "parse_error"}), encoding="utf-8")
    else:
        shutil.copyfile(_call_file(store, 2), _call_file(store, 4))
    with pytest.raises(BatchError):
        read_summary_calls(store)



def test_a_reader_tolerates_reservations_made_after_it_read_the_high_water_mark(ledger, monkeypatch):
    store, _ = ledger
    read = summary_dispatch._watermark
    reads = []

    def stale_first(target):
        # The first read sees the mark before another writer reserved both calls.
        reads.append(target)
        return 0 if len(reads) == 1 else read(target)

    monkeypatch.setattr(summary_dispatch, "_watermark", stale_first)
    assert [call.sequence for call in read_summary_calls(store)] == [1, 2]
    assert len(reads) == 2
    monkeypatch.setattr(summary_dispatch, "_watermark", read)
    # A mark that stays below the listed calls still fails.
    _rewrite(store.path("call-watermark.json"), lambda payload: {"reserved": 0})
    with pytest.raises(DispatchError, match="above its high-water mark"):
        read_summary_calls(store)

def test_attempt_records_must_equal_its_reservations(ledger):
    store, attempts = ledger
    [call] = verify_attempt_calls(store, attempts[0])
    record = store.path(call.record_path)
    shutil.copyfile(record, record.with_name("attempt-" + "0" * 32 + "-1.json"))
    with pytest.raises(DispatchError, match="Saved model records differ"):
        verify_attempt_calls(store, attempts[0])
    assert verify_attempt_calls(store, attempts[1])


def test_status_reports_a_nonempty_ledger(ledger):
    store, _ = ledger
    status = batch.summary_status(store.job_root, store.summary_id)
    plan = status.plan
    assert (status.calls_used, status.call_limit, status.calls_remaining) == (
        2, plan.proposed_call_limit, plan.proposed_call_limit - 2,
    )
