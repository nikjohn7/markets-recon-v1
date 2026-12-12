"""Model access modes: frozen plan settings and the direct API transport, with fake SDK clients.

No test reaches a network: the SDK client constructors are replaced, and
fake clients return provider replies built from the SDKs' own types.
"""

import base64
import hashlib
import json

import anthropic
import httpx2
import openai
import pytest

from marketsrecon import api_transport, batch, llm
from marketsrecon.api_transport import (
    ANTHROPIC_KEY_ENV,
    OPENAI_BASE_URL_ENV,
    OPENAI_KEY_ENV,
    AnthropicTransport,
    ApiCallError,
    ApiStop,
    OpenAICompatibleTransport,
)
from marketsrecon.batch_cli import main as batch_cli
from marketsrecon.batch_plan import BatchError, BatchPlan
from marketsrecon.cli_transport import CliTransport, RateLimited
from marketsrecon.model_access import ModelAccess, ModelAccessRunner
from marketsrecon.recording import RecordingContext, VisualPdfRequest, jsonable
from marketsrecon.transport_inputs import CallRejected
from tests.summary_support import SyntheticSource, complete_batch, write_sources
from tests.unit.test_page_render import MIXED, synthetic_pdf

CLAUDE_KEY = "sk-ant-synthetic-claude-key-0001"
GPT_KEY = "sk-or-synthetic-gpt-key-0002"
GATEWAY = "https://gateway.example.test/api/v1"
ANSWER = '{"judgment": "absent"}'
NOTICE = "The only PDF material available is the attached page images, in order. Physical PDF page numbers are "


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No CLI launch and no real SDK client; each test sets the environment it needs."""
    def reject(*args, **kwargs):
        pytest.fail("unexpected model transport")

    monkeypatch.setattr(llm, "_default_runner", reject)
    monkeypatch.setattr(anthropic, "Anthropic", reject)
    monkeypatch.setattr(openai, "OpenAI", reject)
    for name in (ANTHROPIC_KEY_ENV, OPENAI_KEY_ENV, OPENAI_BASE_URL_ENV):
        monkeypatch.delenv(name, raising=False)


class _Stream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class FakeAnthropic:
    """Replies in order to ``messages.stream``; an exception reply is raised."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.messages = self

    def stream(self, **params):
        self.requests.append(params)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return _Stream(reply)


class FakeOpenAI:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.chat = self.completions = self

    def create(self, **params):
        self.requests.append(params)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _factory(client, built):
    def build(**options):
        with options.pop("http_client") as http_client:
            assert http_client.follow_redirects is False
        built.append(options)
        return client
    return build


def claude_message(model, text=ANSWER):
    return anthropic.types.Message.model_validate({
        "id": "msg_synthetic", "type": "message", "role": "assistant", "model": model,
        "content": [{"type": "thinking", "thinking": "", "signature": "synthetic"}, {"type": "text", "text": text}],
        "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 120, "output_tokens": 15},
    })


def gpt_completion(model, text=ANSWER):
    return openai.types.chat.ChatCompletion.model_validate({
        "id": "chatcmpl-synthetic", "object": "chat.completion", "created": 0, "model": model,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "cost": 0.0021,
                  "prompt_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 8},
                  "completion_tokens_details": {"reasoning_tokens": 12}},
    })


def _response(status, url, headers=None):
    return httpx2.Response(status, headers=headers or {}, request=httpx2.Request("POST", url))


def _sources(tmp_path):
    return write_sources(tmp_path / "inputs", (SyntheticSource(1, "Example Alpha Partners"),))


def _prompt(tmp_path):
    path = tmp_path / "prompt.md"
    path.write_text("Read the synthetic pages and answer in JSON.", encoding="utf-8")
    return path


def _records(directory):
    index = json.loads((directory / "index.json").read_text())
    return [json.loads((directory / item["file"]).read_text()) for item in index["attempts"]]


def _reserve(calls):
    def reserve(context, record):
        calls.append(record["attempt"])
        return lambda path, finished: None
    return reserve


def _call(tmp_path, runner, *, engine, model, stage, inputs=None, visual=None, **options):
    pdf_files = (visual.pdf_path,) if visual else ()
    context = RecordingContext("api", tmp_path / "records", stage, input_files=pdf_files, visual_pdf=visual,
                               reserve_attempt=options.pop("reserve_attempt", None))
    return llm.call_parsed(_prompt(tmp_path), inputs or {}, engine=engine, model=model, effort="high",
                           runner=runner, parser=llm.parse_quote_visual_verification, context=context, **options)


def test_plans_freeze_model_access_and_default_plans_are_unchanged(tmp_path, monkeypatch, capsys):
    sources = _sources(tmp_path)
    default = batch.plan(sources, tmp_path / "default")
    explicit = batch.plan(sources, tmp_path / "explicit", claude_access="subscription", gpt_access="subscription")
    assert default.model_access is None and default.model_runner(None) is None
    assert set(jsonable(default)) == {
        "schema_version", "job_id", "manifest", "settings", "implementation", "units", "grouping", "outputs",
        "reconcile_call_allowance", "proposed_call_limit", "export_stem",
    }
    assert {**jsonable(explicit), "job_id": None} == {**jsonable(default), "job_id": None}

    monkeypatch.setenv(OPENAI_KEY_ENV, GPT_KEY)
    monkeypatch.setenv(OPENAI_BASE_URL_ENV, GATEWAY + "/")
    job = tmp_path / "api"
    assert batch_cli(["plan", "--sources", str(sources), "--job-dir", str(job), "--gpt-access", "api",
                      "--api-model", "reconcile=vendor/gpt-6.2-sol", "--api-model", "analyze=vendor/gpt-6.2-sol"]) == 0
    shown = json.loads(capsys.readouterr().out)
    expected = {"claude": "subscription", "gpt": "api", "gpt_base_url": GATEWAY,
                "api_models": [["analyze", "vendor/gpt-6.2-sol"], ["reconcile", "vendor/gpt-6.2-sol"]]}
    assert shown["model_access"] == expected
    frozen = batch.status(job).plan
    assert frozen.sha256 == shown["plan_sha256"] and jsonable(frozen.model_access) == expected
    assert batch_cli(["status", "--job-dir", str(job)]) == 0
    assert json.loads(capsys.readouterr().out)["model_access"] == expected
    runner = frozen.model_runner(None)
    assert isinstance(runner.transports["claude"], CliTransport)
    gpt = runner.transports["codex"]
    assert isinstance(gpt, OpenAICompatibleTransport) and gpt.base_url == GATEWAY
    assert gpt.model_ids == {"analyze": "vendor/gpt-6.2-sol", "reconcile_nearleaf": "vendor/gpt-6.2-sol"}
    with pytest.raises(BatchError, match="needs its model family in API mode"):
        batch.plan(sources, tmp_path / "mixed-up", gpt_access="api", api_models={"checker": "vendor-opus"})


def test_summary_plan_cli_only_offers_claude_access(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ANTHROPIC_KEY_ENV, CLAUDE_KEY)
    completed = complete_batch(tmp_path / "summaries")
    args = ["summary", "plan", "--job-dir", str(completed.job_dir), "--summary", "api-pages"]
    with pytest.raises(SystemExit) as rejected:
        batch_cli([*args, "--gpt-access", "api"])
    assert rejected.value.code == 2 and "unrecognized arguments: --gpt-access" in capsys.readouterr().err
    assert batch_cli([*args, "--claude-access", "api", "--api-model", "firm_page=claude-opus-5-5"]) == 0
    summary = batch.summary_status(completed.job_dir, "api-pages").plan
    assert json.loads(capsys.readouterr().out)["summary_plan_sha256"] == summary.sha256
    assert summary.model_access == ModelAccess(claude="api", api_models=(("firm_page", "claude-opus-5-5"),))
    assert "model_access" not in jsonable(batch.plan_summary(completed.job_dir, "default-pages"))


def test_gpt_api_requires_https_for_new_and_frozen_plans(tmp_path, monkeypatch):
    sources = _sources(tmp_path)
    monkeypatch.setenv(OPENAI_KEY_ENV, GPT_KEY)
    plan = jsonable(batch.plan(sources, tmp_path / "job", gpt_access="api"))
    insecure = "http://gateway.example.test/v1"
    monkeypatch.setenv(OPENAI_BASE_URL_ENV, insecure)
    with pytest.raises(BatchError, match="OPENAI_BASE_URL must be an HTTPS URL"):
        batch.plan(sources, tmp_path / "insecure", gpt_access="api")
    plan["model_access"]["gpt_base_url"] = insecure
    with pytest.raises(BatchError, match="OPENAI_BASE_URL must be an HTTPS URL"):
        BatchPlan.from_payload(plan).verify()


def test_frozen_api_models_require_two_string_entries(tmp_path, monkeypatch):
    monkeypatch.setenv(OPENAI_KEY_ENV, GPT_KEY)
    plan = jsonable(batch.plan(_sources(tmp_path), tmp_path / "job", gpt_access="api"))
    for entry in (None, "ab", ["analyze"], [["analyze"], "vendor-model"], ["analyze", 1]):
        plan["model_access"]["api_models"] = [entry]
        with pytest.raises(BatchError, match="Invalid frozen batch plan"):
            BatchPlan.from_payload(plan)


def test_claude_rejects_21_page_images_before_reservation_or_sdk_request(tmp_path):
    client, reserved = FakeAnthropic([]), []
    pdf = synthetic_pdf(tmp_path / "source.pdf", [MIXED[0]] * 21)
    with pytest.raises(CallRejected, match="Claude page images exceed 20 pages"):
        _call(tmp_path, AnthropicTransport(client=client), engine="claude", model="claude-opus-5-5",
              stage="checker", inputs={"native_source_path": str(pdf)},
              visual=VisualPdfRequest(pdf, tuple(range(1, 22)), True), reserve_attempt=_reserve(reserved))
    assert reserved == [] and client.requests == []


def test_anthropic_request_attaches_page_images_and_maps_effort(tmp_path, monkeypatch):
    monkeypatch.setenv(ANTHROPIC_KEY_ENV, CLAUDE_KEY)
    frozen = batch.plan(_sources(tmp_path), tmp_path / "job", claude_access="api",
                        api_models={"quote_visual": "claude-opus-5-5"})
    client, built = FakeAnthropic([claude_message("claude-opus-5-5")]), []
    monkeypatch.setattr(anthropic, "Anthropic", _factory(client, built))
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    result = _call(tmp_path, frozen.model_runner(None), engine="claude", model="claude-haiku-5-5",
                   stage="visual_verifier", inputs={"native_source_path": str(pdf), "page": 3},
                   visual=VisualPdfRequest(pdf, (3, 1, 3), True))

    assert result.payload == "absent"
    assert built == [{"api_key": CLAUDE_KEY, "base_url": "https://api.anthropic.com", "max_retries": 0,
                      "timeout": api_transport.REQUEST_TIMEOUT_SECONDS}]
    [params] = client.requests
    *images, text = params["messages"][0]["content"]
    assert {key: value for key, value in params.items() if key != "messages"} == {
        "model": "claude-opus-5-5", "max_tokens": 32_000, "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }
    assert text["type"] == "text" and text["text"].startswith(NOTICE + "1, 3.")
    assert str(tmp_path) not in json.dumps(params)
    [record] = _records(tmp_path / "records")
    facts = record["transport"]
    assert (facts["mode"], facts["provider"], facts["route"], facts["model_id"]) == (
        "api", "anthropic", "page_images", "claude-opus-5-5")
    assert record["model"] == "claude-haiku-5-5" and facts["attached_pages"] == [1, 3]
    assert [image["source"]["media_type"] for image in images] == ["image/png", "image/png"]
    assert [hashlib.sha256(base64.b64decode(image["source"]["data"])).hexdigest() for image in images] == [
        image["sha256"] for image in facts["images"]]
    assert record["visual_pdf"]["transport"] == "page_images"
    assert record["usage"] == {"source": "provider_reported", "input_tokens": 120, "output_tokens": 15}
    assert record["provider_reported_cost_usd"] is None


def test_openai_compatible_request_uses_the_frozen_base_url_images_and_effort(tmp_path, monkeypatch):
    monkeypatch.setenv(OPENAI_KEY_ENV, GPT_KEY)
    monkeypatch.setenv(OPENAI_BASE_URL_ENV, GATEWAY)
    frozen = batch.plan(_sources(tmp_path), tmp_path / "job", gpt_access="api",
                        api_models={"analyze": "vendor/gpt-6.2-sol"})
    client, built = FakeOpenAI([gpt_completion("vendor/gpt-6.2-sol")]), []
    monkeypatch.setattr(openai, "OpenAI", _factory(client, built))
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    _call(tmp_path, frozen.model_runner(None), engine="codex", model="gpt-6.2-sol", stage="analyze",
          inputs={"native_source_path": str(pdf)}, visual=VisualPdfRequest(pdf, (2, 4), True))

    assert built == [{"api_key": GPT_KEY, "base_url": GATEWAY, "max_retries": 0,
                      "timeout": api_transport.REQUEST_TIMEOUT_SECONDS}]
    [params] = client.requests
    assert params["model"] == "vendor/gpt-6.2-sol" and params["reasoning_effort"] == "high"
    text, *images = params["messages"][0]["content"]
    assert text["type"] == "text" and text["text"].startswith(NOTICE + "2, 4.")
    assert [(image["type"], image["image_url"]["detail"], image["image_url"]["url"][:22]) for image in images] == [
        ("image_url", "high", "data:image/png;base64,")] * 2
    assert str(tmp_path) not in json.dumps(params)
    [record] = _records(tmp_path / "records")
    facts = record["transport"]
    assert (facts["mode"], facts["provider"], facts["base_url"], facts["model_id"], facts["attached_pages"]) == (
        "api", "openai_compatible", GATEWAY, "vendor/gpt-6.2-sol", [2, 4])
    assert record["usage"] == {"source": "provider_reported", "input_tokens": 100, "output_tokens": 20,
                               "cached_input_tokens": 40, "cache_write_tokens": 8,
                               "reasoning_output_tokens": 12, "total_tokens": 120}
    assert record["provider_reported_cost_usd"] == 0.0021


def test_keys_stay_out_of_plans_records_and_errors_and_a_missing_key_stops_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv(ANTHROPIC_KEY_ENV, CLAUDE_KEY)
    monkeypatch.setenv(OPENAI_KEY_ENV, GPT_KEY)
    sources = _sources(tmp_path)
    job = tmp_path / "job"
    frozen = batch.plan(sources, job, claude_access="api", gpt_access="api")
    rejected = anthropic.AuthenticationError(
        f"invalid x-api-key {CLAUDE_KEY}", response=_response(401, "https://api.anthropic.com/v1/messages"),
        body={"type": "error", "error": {"type": "authentication_error", "message": f"key {CLAUDE_KEY} rejected"}})
    monkeypatch.setattr(anthropic, "Anthropic", _factory(FakeAnthropic([rejected]), []))
    masked = "Incorrect API key provided: sk-or-synth****0002"
    monkeypatch.setattr(openai, "OpenAI", _factory(FakeOpenAI([openai.AuthenticationError(
        masked, response=_response(401, "https://api.openai.com/v1/chat/completions"),
        body={"error": {"message": masked}})]), []))
    runner = frozen.model_runner(None)
    errors = []
    for engine, model in (("claude", "claude-opus-5-5"), ("codex", "gpt-6.2-sol")):
        with pytest.raises(ApiStop) as raised:
            _call(tmp_path, runner, engine=engine, model=model, stage="checker")
        errors.append(str(raised.value))
    assert "HTTP 401" in errors[0] and "[redacted]" in errors[0] and "sk-or-synth" not in errors[1]
    records = _records(tmp_path / "records")
    assert [record["status"] for record in records] == ["runner_error", "runner_error"]
    for text in (*errors, *(path.read_text(errors="replace") for path in tmp_path.rglob("*") if path.is_file())):
        assert CLAUDE_KEY not in text and GPT_KEY not in text and "synth****" not in text

    monkeypatch.delenv(ANTHROPIC_KEY_ENV)
    with pytest.raises(BatchError, match=ANTHROPIC_KEY_ENV):
        batch.plan(sources, tmp_path / "unplanned", claude_access="api")
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    with pytest.raises(BatchError, match=f"needs {ANTHROPIC_KEY_ENV} in the environment"):
        batch.start(job, authorization, runner=lambda *args: pytest.fail("dispatched"), workers=1)
    stopped = batch.status(job)
    assert stopped.state.status == "queued" and stopped.attempts == () and stopped.calls_used == 0


@pytest.mark.parametrize("status, body, failure", [
    (307, None, ApiCallError),
    (408, {"message": "Request timeout"}, ApiCallError),
    (409, {"message": "Conflict"}, ApiCallError),
    (400, {"code": "model_not_found", "type": "invalid_request_error"}, ApiStop),
    (400, {"error": {"type": "model_not_found"}}, ApiStop),
    (400, {"message": "model_not_found"}, ApiCallError),
])
def test_non_retryable_provider_errors_are_classified_and_recorded_once(tmp_path, status, body, failure):
    error = openai.APIStatusError("Request rejected", response=_response(status, GATEWAY), body=body)
    client, reserved, sleeps = FakeOpenAI([error]), [], []
    transport = OpenAICompatibleTransport(base_url=GATEWAY, client=client)
    with pytest.raises(failure, match=f"HTTP {status}"):
        _call(tmp_path, transport, engine="codex", model="gpt-6.2-sol", stage="analyze",
              reserve_attempt=_reserve(reserved), sleep=sleeps.append)
    assert len(client.requests) == 1 and reserved == [1] and sleeps == []
    [record] = _records(tmp_path / "records")
    assert record["status"] == "runner_error" and record["transport"]["http_status"] == status


def test_rate_limit_is_retried_once_after_its_delay_counted_and_usage_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv(ANTHROPIC_KEY_ENV, CLAUDE_KEY)

    def limited():
        return anthropic.RateLimitError(
            "rate limited", response=_response(429, "https://api.anthropic.com/v1/messages", {"retry-after": "7"}),
            body={"type": "error", "error": {"type": "rate_limit_error", "message": "rate limited"}})

    def runner(*replies):
        transport = AnthropicTransport(client=FakeAnthropic(replies), scratch_root=tmp_path)
        return ModelAccessRunner(ModelAccess(claude="api"), claude_api=transport), transport.client

    reserved, sleeps = [], []
    retried, client = runner(limited(), claude_message("claude-sonnet-5-5"))
    result = _call(tmp_path, retried, engine="claude", model="claude-sonnet-5-5", stage="arbiter",
                   reserve_attempt=_reserve(reserved), sleep=sleeps.append)
    assert result.attempts == 2 and len(client.requests) == 2
    assert sleeps == [7] and reserved == [1, 2]
    first, second = _records(tmp_path / "records")
    assert (first["status"], first["rate_limit_wait_seconds"], first["transport"]["http_status"]) == (
        "rate_limited", 7, 429)
    assert second["status"] == "success"
    assert second["usage"] == {"source": "provider_reported", "input_tokens": 120, "output_tokens": 15}
    assert second["raw_provider_usage"]["input_tokens"] == 120 and second["provider_reported_cost_usd"] is None

    reserved.clear()
    (tmp_path / "again").mkdir()
    exhausted, client = runner(limited(), limited(), claude_message("claude-sonnet-5-5"))
    with pytest.raises(RateLimited):
        _call(tmp_path / "again", exhausted, engine="claude", model="claude-sonnet-5-5", stage="arbiter",
              reserve_attempt=_reserve(reserved), sleep=sleeps.append)
    assert len(client.requests) == 2 and reserved == [1, 2] and sleeps == [7, 7]
    assert [record["status"] for record in _records(tmp_path / "again" / "records")] == ["rate_limited", "runner_error"]

    # A stream that fails after HTTP 200 with an overloaded event is retried like HTTP 529.
    (tmp_path / "stream").mkdir()
    overloaded = anthropic.APIStatusError(
        "Overloaded", response=_response(200, "https://api.anthropic.com/v1/messages"),
        body={"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    streamed, client = runner(overloaded, claude_message("claude-sonnet-5-5"))
    assert _call(tmp_path / "stream", streamed, engine="claude", model="claude-sonnet-5-5", stage="arbiter",
                 sleep=sleeps.append).attempts == 2
    first, second = _records(tmp_path / "stream" / "records")
    assert (first["status"], first["transport"]["http_status"], first["transport"]["stream_error_type"]) == (
        "rate_limited", 200, "overloaded_error")
    assert second["status"] == "success" and sleeps[-1] == 60
