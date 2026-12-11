"""Per-step model choice: the default plan, an all-GPT plan, and a provider refusal.

Every model call goes to an injected fake runner, so no test reaches a model
CLI or a provider. Keys are synthetic values.
"""
from dataclasses import replace

import pytest

from marketsrecon import batch
from marketsrecon.api_transport import ANTHROPIC_KEY_ENV, OPENAI_BASE_URL_ENV, OPENAI_KEY_ENV, ApiStop
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_plan import ACCESS_REFUSED, BatchError, ModelSettings, default_extraction_settings
from marketsrecon.batch_store import JobStore
from marketsrecon.recording import jsonable
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, write_sources

GPT_KEY = "sk-synthetic-gpt-key-0003"
REFUSAL = "Provider refused the request: HTTP 401 invalid synthetic key"
PRODUCTION = {
    "analyze": ("codex", "gpt-6.2-sol", "high"),
    "checker": ("claude", "claude-opus-5-5", "high"),
    "arbiter": ("claude", "claude-sonnet-5-5", "high"),
    "quote_visual": ("claude", "claude-haiku-5-5", "high"),
    "evidence": ("codex", "gpt-6.1-terra", "high"),
    "reconcile": ("codex", "gpt-6.2-sol", "medium"),
}


class _RefusingRunner:
    """Picklable fake transport whose provider refuses every call."""

    def __call__(self, command, prompt):
        raise ApiStop(REFUSAL)


def _approve(frozen):
    return batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)


def test_default_plan_is_unchanged(tmp_path):
    sources = write_sources(tmp_path / "inputs", DEFAULT_SOURCES)
    default = batch.plan(sources, tmp_path / "default")
    stages = {stage: getattr(default.settings, stage) for stage in PRODUCTION}
    assert {stage: (item.engine, item.model, item.effort) for stage, item in stages.items()} == PRODUCTION
    assert default.model_access is None and "model_access" not in jsonable(default)

    explicit = batch.plan(sources, tmp_path / "explicit", settings=default_extraction_settings(),
                          claude_access="subscription", gpt_access="subscription")
    assert {**jsonable(explicit), "job_id": None} == {**jsonable(default), "job_id": None}


def test_all_gpt_plan_runs_with_only_gpt_access(tmp_path, monkeypatch):
    monkeypatch.setenv(OPENAI_KEY_ENV, GPT_KEY)
    monkeypatch.delenv(OPENAI_BASE_URL_ENV, raising=False)
    monkeypatch.delenv(ANTHROPIC_KEY_ENV, raising=False)
    gpt = ModelSettings("codex", "gpt-6.2-sol", "high")
    settings = replace(default_extraction_settings(), checker=gpt, arbiter=gpt, quote_visual=gpt)
    assert {getattr(settings, stage).engine for stage in PRODUCTION} == {"codex"}
    sources = write_sources(tmp_path / "inputs", DEFAULT_SOURCES)
    job = tmp_path / "job"

    frozen = batch.plan(sources, job, settings=settings, gpt_access="api", claude_access="api")
    access = jsonable(frozen.model_access)
    assert (access["claude"], access["gpt"]) == ("subscription", "api")

    status = batch.start(job, _approve(frozen), runner=ExtractionRunner(DEFAULT_SOURCES), workers=1)
    assert status.state.status == "completed" and status.state.outputs_ready
    calls = read_calls(JobStore(job))
    assert calls and len(calls) == status.calls_used
    assert {call.engine for call in calls} == {"codex"}


@pytest.mark.parametrize("workers", [1, 2])
def test_provider_rejection_stops_the_job_at_once(tmp_path, workers):
    sources = write_sources(tmp_path / "inputs", DEFAULT_SOURCES)
    job = tmp_path / "job"
    frozen = batch.plan(sources, job)

    with pytest.raises(BatchError, match=REFUSAL) as raised:
        batch.start(job, _approve(frozen), runner=_RefusingRunner(), workers=workers)
    assert str(raised.value) == f"{ACCESS_REFUSED}: {REFUSAL}"

    stopped = batch.status(job)
    assert stopped.state.status == "interrupted" and REFUSAL in stopped.state.error
    assert "failed" not in {source.status for source in stopped.sources}
    assert "queued" in {source.status for source in stopped.sources}
    units = [attempt for attempt in stopped.attempts if attempt.stage == "unit"]
    assert {attempt.status for attempt in units} == {"interrupted"}
    assert stopped.calls_used in ((1,) if workers == 1 else (1, 2))
    # No unit began after the stop and each made at most its one refused call, so the count is final.
    assert stopped.calls_used <= len(units) <= workers
    assert len(read_calls(JobStore(job))) == stopped.calls_used
    assert batch.status(job).calls_used == stopped.calls_used

    # Once access is fixed, resume redoes the interrupted units in new attempts.
    resumed = batch.resume(job, _approve(frozen), runner=ExtractionRunner(DEFAULT_SOURCES), workers=1)
    assert resumed.state.status == "completed" and resumed.state.outputs_ready
