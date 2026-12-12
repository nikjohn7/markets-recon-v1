import json
import subprocess
from dataclasses import replace

import pytest

from marketsrecon import batch, batch_plan, llm, run
from marketsrecon.batch_dispatch import (
    BatchAuthorization,
    BatchDispatch,
    DispatchError,
    GroupingAuthorization,
    read_batch_authorization,
    read_calls,
    verify_call_record,
)
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobStore
from marketsrecon.recording import RecordingContext, index_entry
from marketsrecon.status_records import dashboard_active, dashboard_status, read_status_file
from marketsrecon.usage import UsageReport
from marketsrecon.usage_report import build_usage_report
from marketsrecon.usage_tokens import normalize_usage


@pytest.fixture
def job(tmp_path):
    markdown = tmp_path / "report.md"
    markdown.write_text("Example research note.", encoding="utf-8")
    sources = tmp_path / "sources.csv"
    sources.write_text("firm,source,url,local_file\nExample Firm,Research Note,,report.md\n", encoding="utf-8")
    return JobStore(tmp_path / "job"), batch_plan.freeze_manifest(sources)


def _freeze(writer, manifest, *, grouping_calls=0):
    state = writer.initialize()
    return writer.freeze_plan(batch_plan.build_plan(state.job_id, manifest, grouping_calls=grouping_calls))


def _context(writer, dispatch, attempt, stage="analyze"):
    context = RecordingContext(attempt.attempt_id, writer.path(f"models/{attempt.attempt_id}"), stage)
    return dispatch.bind(attempt, context)


def _unit(writer, plan):
    return writer.begin_attempt("unit", plan.sha256, unit_id=plan.units[0].unit_id)


def _submit(context, options, runner, *, prompt=run.QUALIFIER_REVISED_ANALYZE_PROMPT, repairs=2):
    return llm.call_parsed(
        prompt, {}, engine=options.engine, model=options.model, effort=options.effort, runner=runner,
        context=context, parser=json.loads, max_repair_attempts=repairs,
    )


def _never_launch(command, prompt):
    pytest.fail("A model was dispatched without prior approval and available allowance")


def test_batch_authorization_binds_job_and_plan(job):
    store, manifest = job
    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        approval = BatchAuthorization(plan.job_id, plan.sha256, 2)
        for bad in (None, replace(approval, job_id="0" * 32), replace(approval, plan_sha256="1" * 64)):
            with pytest.raises(DispatchError, match="authorization"):
                BatchDispatch.for_batch(writer, plan, bad)
        with pytest.raises(DispatchError, match="non-negative integer"):
            BatchDispatch.for_batch(writer, plan, replace(approval, call_limit=True))
        assert read_batch_authorization(store) is None
        assert read_calls(store) == ()
        BatchDispatch.for_batch(writer, plan, approval)
        assert read_batch_authorization(store) == approval


def test_parser_repair_reserves_again_and_resume_counts_the_failed_attempt(job):
    store, manifest = job

    def invalid_response(command, prompt):
        before = read_calls(store)
        assert len(before) == 1 and before[0].status == "reserved"
        return subprocess.CompletedProcess(command, 0, "not JSON", "")

    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        approval = BatchAuthorization(plan.job_id, plan.sha256, 1)
        dispatch = BatchDispatch.for_batch(writer, plan, approval)
        attempt = _unit(writer, plan)
        with pytest.raises(DispatchError, match="limit exhausted"):
            _submit(_context(writer, dispatch, attempt), plan.settings.analyze, invalid_response)
        writer.finish_attempt(attempt.attempt_id, "failed")

    consumed, = read_calls(store)
    assert consumed.status == "parse_error"
    assert consumed.usage is None and consumed.provider_reported_cost_usd is None
    assert store.path(consumed.record_path).is_file()

    with store.writer() as writer:
        dispatch = BatchDispatch.for_batch(writer, plan, approval)
        resumed = _unit(writer, plan)
        with pytest.raises(DispatchError, match="limit exhausted"):
            _submit(_context(writer, dispatch, resumed), plan.settings.analyze, _never_launch)
        dispatch = BatchDispatch.for_batch(writer, plan, replace(approval, call_limit=2))

        def with_usage(command, prompt):
            reserved = read_calls(store)
            assert len(reserved) == 2 and reserved[-1].status == "reserved"
            response = {"type": "result", "result": '{"accepted":true}',
                        "usage": {"input_tokens": 12, "output_tokens": 4}, "total_cost_usd": 0.02}
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")

        result = _submit(
            _context(writer, dispatch, resumed, "checker"), plan.settings.checker, with_usage,
            prompt=run.CHECK_PROMPT,
        )
        assert result.payload == {"accepted": True}

    first, second = read_calls(store)
    assert first.attempt_id != second.attempt_id and second.sequence == 2
    assert second.usage == {"source": "provider_reported", "input_tokens": 12, "output_tokens": 4}
    assert second.provider_reported_cost_usd == 0.02


def test_grouping_counts_toward_batch_limits_and_cannot_repeat_a_request(job):
    store, manifest = job
    request = "a" * 64
    options = batch_plan.default_model_settings("grouper")
    with store.writer() as writer:
        state = writer.initialize()
        approval = GroupingAuthorization(state.job_id, request)
        with pytest.raises(DispatchError, match="match this job and request"):
            BatchDispatch.for_grouping(writer, request, options, replace(approval, request_sha256="b" * 64))
        dispatch = BatchDispatch.for_grouping(writer, request, options, approval)
        grouping = writer.begin_attempt("grouping", request)
        context = _context(writer, dispatch, grouping, "group_resolver")
        with pytest.raises(DispatchError, match="repairs to be disabled"):
            _submit(context, options, _never_launch, prompt=run.GROUPS_PROMPT, repairs=1)

        def bad_grouping(command, prompt):
            recorded, = read_calls(store)
            assert recorded.scope == "grouping" and recorded.status == "reserved"
            return subprocess.CompletedProcess(command, 0, "invalid grouping", "")

        with pytest.raises(llm.LLMParseError):
            _submit(context, options, bad_grouping, prompt=run.GROUPS_PROMPT, repairs=0)
        with pytest.raises(DispatchError, match="grouping call limit exhausted"):
            _submit(context, options, _never_launch, prompt=run.GROUPS_PROMPT, repairs=0)
        writer.finish_attempt(grouping.attempt_id, "failed")
        plan = _freeze(writer, manifest, grouping_calls=1)

    for _ in range(2):
        with store.writer() as writer:
            dispatch = BatchDispatch.for_batch(writer, plan, BatchAuthorization(plan.job_id, plan.sha256, 1))
            attempt = _unit(writer, plan)
            with pytest.raises(DispatchError, match="batch call limit exhausted"):
                _submit(_context(writer, dispatch, attempt), plan.settings.analyze, _never_launch)
            writer.finish_attempt(attempt.attempt_id, "failed")
    consumed, = read_calls(store)
    assert consumed.scope == "grouping" and consumed.status == "parse_error"


def test_frozen_dispatch_settings_are_checked_before_reserving(job, monkeypatch):
    store, manifest = job
    with store.writer() as writer:
        plan = _freeze(writer, manifest)
    monkeypatch.setattr(run, "DEFAULT_ANALYZE_CODEX_MODEL", "gpt-6-luna")
    approval = BatchAuthorization(plan.job_id, plan.sha256, 1)

    with store.writer() as writer:
        dispatch = BatchDispatch.for_batch(writer, plan, approval)
        attempt = _unit(writer, plan)
        context = _context(writer, dispatch, attempt)
        with pytest.raises(DispatchError, match="frozen model settings"):
            other = replace(plan.settings.analyze, effort="low")
            _submit(context, other, _never_launch)
        with pytest.raises(DispatchError, match="prompt or taxonomy"):
            _submit(context, plan.settings.analyze, _never_launch, prompt=run.CHECK_PROMPT)
        assert read_calls(store) == ()

        def assert_settings(command, prompt):
            assert command[command.index("-m") + 1] == plan.settings.analyze.model
            assert f'model_reasoning_effort="{plan.settings.analyze.effort}"' in command
            return subprocess.CompletedProcess(command, 0, "{}", "")

        _submit(context, plan.settings.analyze, assert_settings)


def test_lost_call_receipt_cannot_restore_available_allowance(job):
    store, manifest = job
    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        approval = BatchAuthorization(plan.job_id, plan.sha256, 1)
        dispatch = BatchDispatch.for_batch(writer, plan, approval)
        attempt = _unit(writer, plan)

        def interrupt(command, prompt):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _submit(_context(writer, dispatch, attempt), plan.settings.analyze, interrupt)
        writer.finish_attempt(attempt.attempt_id, "interrupted")

    call, = read_calls(store)
    assert call.status == "interrupted" and call.usage is None
    assert store.path(call.record_path).is_file()
    reservation, = store.path("calls").glob("*.json")
    reservation.unlink()
    with store.writer() as writer, pytest.raises(BatchError, match="previous call reservation is missing"):
        BatchDispatch.for_batch(writer, plan, approval)


def test_reservation_with_no_outcome_is_preserved_on_resume(job, monkeypatch):
    store, manifest = job
    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        approval = BatchAuthorization(plan.job_id, plan.sha256, 1)
        dispatch = BatchDispatch.for_batch(writer, plan, approval)
        attempt = _unit(writer, plan)
        with monkeypatch.context() as patch:
            write_record = writer.write_record

            def fail_update(path, value):
                if path == "call-watermark.json":
                    raise OSError("watermark write was interrupted")
                write_record(path, value)

            patch.setattr(writer, "write_record", fail_update)
            with pytest.raises(DispatchError, match="watermark write was interrupted"):
                _submit(_context(writer, dispatch, attempt), plan.settings.analyze, _never_launch)
        writer.finish_attempt(attempt.attempt_id, "interrupted")

    pending, = read_calls(store)
    assert pending.status == "reserved" and pending.usage is None and pending.record_path is None
    with store.writer() as writer:
        dispatch = BatchDispatch.for_batch(writer, plan, approval)
        resume_attempt = _unit(writer, plan)
        with pytest.raises(DispatchError, match="limit exhausted"):
            _submit(_context(writer, dispatch, resume_attempt), plan.settings.analyze, _never_launch)


def test_offline_status_recovers_an_outcome_saved_before_ledger_completion(job, monkeypatch):
    store, manifest = job
    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        approval = BatchAuthorization(plan.job_id, plan.sha256, 1)
        dispatch = BatchDispatch.for_batch(writer, plan, approval)
        attempt = _unit(writer, plan)
        write_record = writer.write_record

        def interrupt_completion(path, value):
            if path.startswith("calls/") and value.status == "success":
                raise OSError("ledger completion was interrupted")
            write_record(path, value)

        def with_usage(command, prompt):
            events = (
                {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
                {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}},
            )
            return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, events)), "")

        monkeypatch.setattr(writer, "write_record", interrupt_completion)
        with pytest.raises(DispatchError, match="finish the call reservation"):
            _submit(_context(writer, dispatch, attempt), plan.settings.analyze, with_usage)
        writer.finish_attempt(attempt.attempt_id, "interrupted")

    recovered, = read_calls(store)
    assert recovered.status == "success"
    assert recovered.usage == {"source": "provider_reported", "input_tokens": 12, "output_tokens": 4}
    assert recovered.provider_reported_cost_usd is None and store.path(recovered.record_path).is_file()
    pending = read_calls(store, recover_outcomes=False)
    assert pending[0].status == "reserved"
    totals = build_usage_report(store, pending, plan, batch_plan.API_MODEL_STAGES).totals
    assert (totals.requests, totals.pending_reservations, totals.input_tokens) == (1, 0, 12)


def test_active_usage_verifies_saved_cache_writes_and_preserves_omissions(job, monkeypatch):
    store, manifest = job
    tokens = {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10}
    # SDK replies can materialize an omitted cache-write field as null.
    record = {}
    llm._record_usage(record, "codex", tokens, {"prompt_tokens_details": {"cache_write_tokens": None}})
    measured = normalize_usage("codex", record["usage"], None)
    assert (measured.uncached_input_tokens, measured.cache_write_tokens) == (60, None)

    def runner(command, prompt):
        events = (
            {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
            {"type": "turn.completed", "usage": {**tokens, "cache_write_input_tokens": 8}},
        )
        return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, events)), "")

    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        dispatch = BatchDispatch.for_batch(writer, plan, BatchAuthorization(plan.job_id, plan.sha256, 2))
        attempt = _unit(writer, plan)
        context = _context(writer, dispatch, attempt)
        _submit(context, plan.settings.analyze, runner)
        # Simulate a historical call with writes only in raw provider usage.
        with monkeypatch.context() as patch:
            patch.setattr(llm, "with_cache_writes", lambda usage, raw: usage)
            _submit(context, plan.settings.analyze, runner)
        current, older = read_calls(store)
        assert current.usage["cache_write_tokens"] == 8 and "cache_write_tokens" not in older.usage
        with dashboard_status(store.root):
            totals = batch.status(store.root).usage.totals
            assert (totals.requests, totals.uncached_input_tokens, totals.cache_write_tokens) == (2, 104, 16)
            writer.write_record("calls/000000000002.json", replace(older, usage={**older.usage, "input_tokens": 1}))
            with pytest.raises(DispatchError, match="differs from reservation"):
                batch.status(store.root)


def _cli_writes(command, prompt):
    events = (
        {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10,
                                             "cache_write_input_tokens": 8}},
    )
    return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, events)), "")


def test_dashboard_metadata_is_returned_only_to_callers_that_opt_in(job):
    store, manifest = job
    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        dispatch = BatchDispatch.for_batch(writer, plan, BatchAuthorization(plan.job_id, plan.sha256, 1))
        attempt = _unit(writer, plan)
        _submit(_context(writer, dispatch, attempt), plan.settings.analyze, _cli_writes)
        writer.finish_attempt(attempt.attempt_id, "failed")
    call, = read_calls(store)
    full = verify_call_record(store, call)
    name = call.expected_record_path.rsplit("/", 1)[-1]
    with dashboard_status(store.root):
        projected = verify_call_record(store, call, metadata=True)
        # A caller that reads the response, such as group resolution, still gets the saved record.
        assert verify_call_record(store, call) == full
        assert "response_text" in full and "parsed_payload" in full
    assert "response_text" not in projected and "parsed_payload" not in projected
    assert index_entry(name, projected) == index_entry(name, full)
    assert {key: projected[key] for key in ("input_file_hashes", "usage")} == {
        key: full[key] for key in ("input_file_hashes", "usage")}


def test_usage_recovers_historical_cache_writes_for_calls_status_did_not_verify(job, monkeypatch):
    store, manifest = job
    with store.writer() as writer:
        plan = _freeze(writer, manifest)
        dispatch = BatchDispatch.for_batch(writer, plan, BatchAuthorization(plan.job_id, plan.sha256, 1))
        attempt = _unit(writer, plan)
        # Simulate an older call with writes only in raw provider usage.
        monkeypatch.setattr(llm, "with_cache_writes", lambda usage, raw: usage)
        _submit(_context(writer, dispatch, attempt), plan.settings.analyze, _cli_writes)
    monkeypatch.undo()
    older, = read_calls(store)
    assert older.engine == "codex" and "cache_write_tokens" not in older.usage
    for dashboard in (False, True):
        # A fresh store has verified nothing, as for an interrupted reconciliation.
        fresh = JobStore(store.root)
        with dashboard_status(fresh.root) if dashboard else monkeypatch.context():
            totals = build_usage_report(fresh, read_calls(fresh), plan, batch_plan.API_MODEL_STAGES).totals
        assert (totals.requests, totals.cache_write_tokens, totals.uncached_input_tokens) == (1, 8, 52)
    assert read_calls(store) == (older,)
    with store.writer():
        assert batch.status(store.root, usage=False).usage == UsageReport()


def test_listing_reads_do_not_evict_polled_batch_records(tmp_path):
    record = tmp_path / "polled" / "attempt-1.json"
    record.parent.mkdir()
    record.write_text("{}", encoding="utf-8")
    reads = []

    def reader(path):
        reads.append(path)
        return "metadata"

    with dashboard_status(tmp_path / "polled"):
        read_status_file(record, reader)
    for number in range(12):
        with dashboard_status(tmp_path / f"listed-{number}", retain=False):
            assert not dashboard_active()
    with dashboard_status(tmp_path / "polled", retain=False):
        assert read_status_file(record, reader) == "metadata"
    for number in range(7):
        with dashboard_status(tmp_path / f"polled-{number}"):
            pass
    with dashboard_status(tmp_path / "polled"):
        assert read_status_file(record, reader) == "metadata"
    assert reads == [record]
