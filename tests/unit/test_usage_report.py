import json
import subprocess

import pytest

from marketsrecon import batch
from marketsrecon.api_transport import ANTHROPIC_KEY_ENV, OPENAI_BASE_URL_ENV, OPENAI_KEY_ENV
from marketsrecon.batch_cli import main
from marketsrecon.batch_dispatch import CallRecord, read_calls
from marketsrecon.batch_plan import API_MODEL_STAGES, default_model_settings
from marketsrecon.batch_store import JobStore
from marketsrecon.cli_transport import TransportResult
from marketsrecon.recording import jsonable
from marketsrecon.usage_report import build_usage_report
from tests.summary_support import DEFAULT_SOURCES, SummaryRunner, SyntheticSource, complete_batch, write_sources


def _call(sequence, stage, settings, *, usage=None, cost=None, status="success", scope="batch"):
    return CallRecord(
        sequence, "a" * 32, scope, "b" * 64, "c" * 64, stage, settings.engine, settings.model,
        settings.effort, f"{sequence:032x}", 1, "models", "2026-01-01T00:00:00+00:00",
        status=status, usage=usage, provider_reported_cost_usd=cost,
    )


def test_usage_aggregates_reported_values_by_stage_route_and_model(tmp_path, monkeypatch):
    monkeypatch.setenv(ANTHROPIC_KEY_ENV, "synthetic-key")
    monkeypatch.setenv(OPENAI_KEY_ENV, "synthetic-key")
    monkeypatch.delenv(OPENAI_BASE_URL_ENV, raising=False)
    manifest = write_sources(tmp_path / "inputs", DEFAULT_SOURCES[:1])
    store = JobStore(tmp_path / "job")
    plan = batch.plan(manifest, store.root, claude_access="api", gpt_access="api",
                      api_models={"analyze": "example/analysis-model"})
    analyze = plan.settings.analyze
    checker = plan.settings.checker
    calls = (
        _call(1, "analyze", analyze, status="parse_error", cost=0, usage={
            "input_tokens": 10, "cached_input_tokens": 10, "cache_write_tokens": 0,
            "output_tokens": 2, "reasoning_output_tokens": 1,
        }),
        _call(2, "analyze", analyze, cost=0.06, usage={
            "input_tokens": 100, "cached_input_tokens": 10, "cache_write_tokens": 5,
            "output_tokens": 10, "reasoning_output_tokens": 2,
        }),
        _call(3, "group_resolver", default_model_settings("grouper"), scope="grouping", usage={
            "input_tokens": 60, "cached_input_tokens": 30, "output_tokens": 4,
        }),
        _call(4, "checker", checker, cost=0, usage={
            "input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 0,
        }),
        _call(5, "analyze", analyze, status="reserved"),
    )

    report = build_usage_report(store, calls, plan, API_MODEL_STAGES, locally_reused_items=2)
    totals = report.totals
    assert (totals.requests, totals.pending_reservations, report.locally_reused_items) == (4, 1, 2)
    assert (totals.input_tokens, totals.uncached_input_tokens) == (170, 115)
    assert (totals.cache_read_tokens, totals.cache_write_tokens) == (50, 5)
    assert (totals.output_tokens, totals.reasoning_tokens) == (16, 3)
    assert totals.provider_reported_cost_usd == pytest.approx(0.06)
    assert totals.reported_counts == {
        "input_tokens": 4, "uncached_input_tokens": 4, "cache_read_tokens": 4, "cache_write_tokens": 3,
        "output_tokens": 4, "reasoning_tokens": 2, "provider_reported_cost_usd": 3,
    }
    assert totals.cache_read_percent == pytest.approx(100 * 50 / 170)
    stages = {group.stage: group for group in report.by_stage}
    analysis = stages["analyze"]
    assert (analysis.provider, analysis.access_mode, analysis.model) == ("openai_compatible", "api", "example/analysis-model")
    assert analysis.totals.cache_read_percent == pytest.approx(100 * 20 / 110)
    grouping = stages["group_resolver"]
    assert (grouping.provider, grouping.access_mode, grouping.model) == ("codex-cli", "subscription", calls[2].model)
    assert grouping.totals.provider_reported_cost_usd is None
    assert stages["checker"].totals.provider_reported_cost_usd == 0
    assert stages["checker"].totals.cache_read_percent is None
    assert {group.provider: group.totals.requests for group in report.by_provider} == {
        "anthropic": 1, "codex-cli": 1, "openai_compatible": 2,
    }
    assert {group.model: group.totals for group in report.by_model}[analysis.model] == analysis.totals

    incomplete = build_usage_report(store, (*calls,
        _call(6, "analyze", analyze, status="engine_error", cost=0),
        _call(7, "checker", checker, usage={
            "input_tokens": 3, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
        }),
    ), plan, API_MODEL_STAGES).totals
    assert (incomplete.requests, incomplete.pending_reservations) == (6, 1)
    assert (incomplete.unknown_requests, incomplete.partial_requests) == (1, 1)
    assert (incomplete.input_tokens, incomplete.output_tokens) == (173, 16)
    assert incomplete.cache_read_percent is None


def test_batch_usage_counts_rate_limit_retry_and_repair(tmp_path, capsys):
    manifest = write_sources(tmp_path / "inputs", (SyntheticSource(1, "Example Firm", view=None),))
    store = JobStore(tmp_path / "job")
    plan = batch.plan(manifest, store.root, outputs=("reconcile",))

    class Runner:
        def __init__(self):
            self.requests = []
            self.delays = []

        def sleep(self, delay):
            self.delays.append(delay)

        def run_request(self, request):
            self.requests.append(request)
            assert request.stage == "analyze" and request.engine == "codex"
            number = len(self.requests)
            if number == 1:
                running = batch.status(store.root)
                assert running.state.status == "running"
                assert (running.usage.totals.requests, running.usage.totals.pending_reservations) == (0, 1)
                result = subprocess.CompletedProcess(request.command, 1, "", "HTTP 429; retry-after: 7")
            else:
                assert number in (2, 3)
                answer = "invalid response" if number == 2 else '{"summary":"Example note.","candidates":[]}'
                stdout = "\n".join(map(json.dumps, (
                    {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                    {"type": "turn.completed", "usage": {
                        "input_tokens": 5 * number, "cached_input_tokens": 0, "output_tokens": number,
                    }},
                )))
                result = subprocess.CompletedProcess(request.command, 0, stdout, "")
            return TransportResult(result, {})

    runner = Runner()
    approval = batch.BatchAuthorization(plan.job_id, plan.sha256, 3)
    progress = batch.start(store.root, approval, runner=runner, workers=1)
    assert progress.state.outputs_ready and progress.calls_used == 3 and progress.calls_remaining == 0
    assert runner.delays == [7]
    assert runner.requests[0].prompt == runner.requests[1].prompt
    assert runner.requests[2].repair is not None
    assert [call.status for call in read_calls(store)] == ["rate_limited", "parse_error", "success"]
    totals = progress.usage.totals
    assert (totals.requests, totals.unknown_requests, totals.partial_requests) == (3, 1, 0)
    assert (totals.input_tokens, totals.cache_read_tokens, totals.output_tokens) == (25, 0, 5)
    assert totals.reported_counts["input_tokens"] == 2 and totals.cache_read_percent is None
    assert main(["status", "--job-dir", str(store.root)]) == 0
    assert json.loads(capsys.readouterr().out)["usage"] == jsonable(progress.usage)


def test_summary_resume_reports_its_own_usage_in_service_and_cli(tmp_path, capsys):
    completed = complete_batch(tmp_path, DEFAULT_SOURCES[:2])
    job = completed.job_dir
    summary_id = "example-summary"
    plan = batch.plan_summary(job, summary_id, stages=("digests", "firm_pages"))
    approval = batch.SummaryAuthorization(plan.job_id, summary_id, plan.sha256, plan.proposed_call_limit)
    first, second = (source.source_id for source in plan.sources)
    answers = SummaryRunner(interrupt_at=("digest", second))

    def runner(command, prompt):
        assert command[0] == "claude"
        result = answers(command, prompt)
        stdout = json.dumps({"type": "result", "result": result.stdout, "total_cost_usd": 0, "usage": {
            "input_tokens": 5, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 1, "output_tokens": 2,
        }})
        return subprocess.CompletedProcess(command, result.returncode, stdout, result.stderr)

    with pytest.raises(KeyboardInterrupt):
        batch.start_summary(job, summary_id, approval, runner=runner, workers=1)
    stopped = batch.summary_status(job, summary_id)
    assert stopped.calls_used == 2
    assert (stopped.usage.totals.requests, stopped.usage.totals.unknown_requests) == (2, 1)
    assert stopped.usage.totals.input_tokens == 10

    authorization = tmp_path / "approved-summary.json"
    authorization.write_text(json.dumps(jsonable(approval)), encoding="utf-8")
    args = ["--job-dir", str(job), "--summary", summary_id]
    assert main(["summary", "resume", *args, "--authorization", str(authorization), "--workers", "1"], runner=runner) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert answers.calls == [
        ("digest", first), ("digest", second), ("digest", second), ("firm_page", DEFAULT_SOURCES[0].firm),
    ]
    assert resumed["state"]["outputs_ready"] and resumed["calls_used"] == 4
    usage = resumed["usage"]
    totals = usage["totals"]
    assert (totals["requests"], totals["unknown_requests"], totals["input_tokens"]) == (4, 1, 30)
    assert totals["cache_read_tokens"] == 12 and totals["cache_write_tokens"] == 3
    assert totals["provider_reported_cost_usd"] == 0 and totals["cache_read_percent"] is None
    assert [(group["stage"], group["provider"], group["model"]) for group in usage["by_stage"]] == [
        ("digest", "claude-cli", plan.settings.digest.model),
        ("firm_page", "claude-cli", plan.settings.firm_page.model),
    ]
    assert main(["summary", "status", *args]) == 0
    assert json.loads(capsys.readouterr().out)["usage"] == usage
    assert batch.status(job).usage == completed.status.usage
    batch.plan_summary(job, "other-summary", stages=("digests",))
    assert batch.summary_status(job, "other-summary").usage.totals.requests == 0
