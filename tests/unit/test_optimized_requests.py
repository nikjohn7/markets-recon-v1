"""Synthetic optimized plans, approvals and Markdown delivery."""

import json
import re
from dataclasses import replace
from hashlib import sha256

import pytest

from marketsrecon import batch, llm, summarize
from marketsrecon.api_transport import AnthropicTransport, OpenAICompatibleTransport
from marketsrecon.app import service
from marketsrecon.app.storage import DataDir
from marketsrecon.batch_cli import main
from marketsrecon.batch_dispatch import DispatchError, check_request_settings
from marketsrecon.batch_plan import BatchError, BatchPlan
from marketsrecon.model_access import OPTIMIZED, ModelAccess, ModelAccessRunner
from marketsrecon.recording import RecordingContext, RecordingError, content_hash, jsonable
from marketsrecon.transport_inputs import MARKDOWN_END, MARKDOWN_HEADER, STDIN_BYTES, CallRejected, TransportStop
from tests.app_support import form_token, make_client, seed_finished_batch
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, SummaryRunner, summary_authorization, write_sources
from tests.unit.test_cli_transport import CLAUDE_MODEL, _transport, claude_success, codex_success
from tests.unit.test_model_access import FakeAnthropic, FakeOpenAI, claude_message, gpt_completion


def test_batch_cli_freezes_policy_and_workers_record_the_approved_prefix(tmp_path, capsys):
    sources = DEFAULT_SOURCES[:2]
    csv = write_sources(tmp_path / "inputs", sources)
    job = tmp_path / "batch"
    assert main(["plan", "--job-dir", str(job), "--sources", str(csv), "--request-mode", "optimized",
                 "--reconcile-only"]) == 0
    shown = json.loads(capsys.readouterr().out)
    frozen = batch.status(job).plan
    assert shown["model_access"]["request_policy"] == jsonable(OPTIMIZED)
    assert frozen.sha256 == shown["plan_sha256"]
    baseline = replace(frozen, model_access=None)
    assert baseline.sha256 != frozen.sha256
    bad = jsonable(frozen)
    bad["model_access"]["request_policy"]["anthropic"] = "extended"
    with pytest.raises(BatchError, match="Invalid frozen batch plan"):
        BatchPlan.from_payload(bad)

    runner = ExtractionRunner(sources)
    approval = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    with pytest.raises(DispatchError, match="authorization"):
        batch.start(job, replace(approval, plan_sha256=baseline.sha256), runner=runner, workers=1)
    assert not runner.calls
    assert batch.start(job, approval, runner=runner, workers=2).state.outputs_ready
    records = [json.loads(path.read_text()) for path in job.rglob("model-records/attempt-*.json")]
    assert records and all(record["configuration"]["request_settings"] == shown["model_access"] for record in records)
    for stage in ("analyze", "checker"):
        pair = [record for record in records if record["stage"] == stage]
        assert len(pair) == 2
        assert pair[0]["reusable_sha256"] == pair[1]["reusable_sha256"]
        for record in pair:
            other = next(source for source in sources if source.source_id != record["source_id"])
            assert other.quote not in record["full_prompt"]
            assert content_hash(record["configuration"]) == record["configuration_hash"]
            with pytest.raises(DispatchError, match="approved plan"):
                check_request_settings(record, None)


def test_summary_controls_repair_and_gpt_delivery_from_completed_baseline(tmp_path, monkeypatch, capsys):
    sources = DEFAULT_SOURCES[:1]
    client, data_dir = make_client(tmp_path, SummaryRunner())
    bid, baseline = seed_finished_batch(data_dir, sources, ExtractionRunner(sources))
    assert baseline.model_access is None
    job = DataDir(data_dir).job_dir(bid)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    assert main(["summary", "plan", "--job-dir", str(job), "--summary", "notes", "--through", "digests",
                 "--request-mode", "optimized", "--digest-gpt", "api"]) == 0
    plan = batch.summary_status(job, "notes").plan
    assert plan.sha256 == json.loads(capsys.readouterr().out)["summary_plan_sha256"]
    assert plan.model_access.request_policy == OPTIMIZED
    model = plan.settings.digest.model
    reply = json.dumps({"firm": "Synthetic", "document_title": "Example", "themes": [], "stances": []})
    sdk = FakeOpenAI([gpt_completion(model, "invalid {{memory}}"), gpt_completion(model, reply)])
    runner = ModelAccessRunner(plan.model_access, gpt_api=OpenAICompatibleTransport(client=sdk))
    status = batch.start_summary(job, "notes", summary_authorization(plan), runner=runner, workers=1)
    assert status.state.outputs_ready and status.calls_used == 2
    records = sorted((json.loads(path.read_text()) for path in (job / "summaries" / "notes").rglob("attempt-*.json")),
                     key=lambda record: record["attempt"])
    assert [record["status"] for record in records] == ["parse_error", "success"]
    assert records[0]["reusable_sha256"] == records[1]["reusable_sha256"]
    for record, request in zip(records, sdk.requests, strict=True):
        assert record["transport"]["route"] == "document_text"
        text = request["messages"][0]["content"]
        assert request["prompt_cache_key"] == record["reusable_sha256"]
        assert sha256(text.encode()[:record["reusable_bytes"]]).hexdigest() == record["reusable_sha256"]
        native = text.split(MARKDOWN_HEADER)[1].removesuffix(MARKDOWN_END)
        assert native == f"\n\n{sources[0].quote}\n"
        assert record["transport"]["document_sha256"] == sha256(native.encode()).hexdigest()
        assert record["inputs"]["native_source_path"] not in text
    assert "invalid {{memory}}" in records[1]["full_prompt"]

    url = f"/batches/{bid}/summaries"
    assert 'name="request_mode"' in client.get(url).text
    monkeypatch.setattr(service, "start_summary_run", lambda *args: None)
    result = client.post(url, data={"csrf_token": form_token(client), "request_mode": "optimized",
                                    "through": "firm-pages"}, follow_redirects=False)
    assert result.status_code == 303, result.text
    sid = result.headers["location"].split("/")[-1]
    pages = batch.summary_status(job, sid).plan
    assert pages.model_access.request_policy == OPTIMIZED
    finished = batch.start_summary(job, sid, summary_authorization(pages), runner=SummaryRunner(), workers=1)
    assert finished.state.outputs_ready
    page = summarize.FIRM_PAGE_PROMPT.read_text()
    assert not re.search(r"\b(?:19|20)\d\d\b", page)
    assert "omit the\nyear when it is unclear" in page and "500–800 words" in page


def _digest(path, runner, *, engine="claude", expected=None, markdown=True, reserve=None):
    context = RecordingContext(
        "digest", path.parent / "records", "digest", input_files=(path,), document_read=path,
        native_markdown=markdown, document_sha256=expected or sha256(path.read_bytes()).hexdigest(),
        request_settings=jsonable(ModelAccess(request_policy=OPTIMIZED)), reserve_attempt=reserve,
    )
    result = llm.call_parsed(
        summarize.DIGEST_PROMPT, {"native_source_path": str(path.resolve())},
        template_vars={"memory": "Synthetic notes"}, engine=engine, parser=json.loads, runner=runner,
        model=CLAUDE_MODEL if engine == "claude" else llm.DEFAULT_CODEX_MODEL, context=context,
    )
    return json.loads(result.record_paths[0].read_text())


def test_exact_markdown_in_both_clis_and_messages_without_a_read_turn(tmp_path):
    path = tmp_path / "note.md"
    data = f"\ufeff# Café\r\n{{{{memory}}}}\r\n{path.resolve()}\n\n".encode()
    path.write_bytes(data)
    transport, launcher, _ = _transport(tmp_path, tmp_path, [(claude_success(), "", 0), (codex_success(), "", 0)])
    for index, engine in enumerate(("claude", "codex")):
        record = _digest(path, transport, engine=engine)
        launch = launcher.launches[index]
        assert not launch["read_pages"] and not launch["cwd_files"]
        assert launch["stdin_path"].read_bytes().endswith(MARKDOWN_HEADER.encode() + data + MARKDOWN_END.encode())
        assert record["transport"]["document_sha256"] == sha256(data).hexdigest()
        if engine == "claude":
            assert launch["argv"][launch["argv"].index("--max-turns") + 1] == "1"
            assert record["transport"]["output_token_limit"] == 32_000
    api = FakeAnthropic([claude_message(CLAUDE_MODEL)])
    _digest(path, AnthropicTransport(client=api))
    [params] = api.requests
    [block] = params["messages"][0]["content"]
    assert block["type"] == "text" and data in block["text"].encode()
    assert params["max_tokens"] == 32_000
    assert "Café" not in params["system"][0]["text"]


def test_digest_refuses_changed_or_unsupported_inputs_and_uses_bounded_read(tmp_path):
    path = tmp_path / "note.md"
    path.write_bytes(b"example")
    transport, launcher, _ = _transport(tmp_path, tmp_path, [(claude_success(turns=2), "", 0)])
    with pytest.raises(RecordingError, match="authoritative"):
        _digest(path, transport, expected="0" * 64)
    with pytest.raises(TransportStop, match="whole-document"):
        _digest(path, transport, engine="codex", markdown=False)

    def swap(context, record):
        path.write_bytes(b"replacement")
        return lambda *args: None

    with pytest.raises(TransportStop, match="changed"):
        _digest(path, transport, reserve=swap)
    path.write_bytes(b"x" * STDIN_BYTES)
    with pytest.raises(CallRejected, match="size limit"):
        _digest(path, transport, engine="codex")
    assert not launcher.launches
    assert _digest(path, transport)["transport"]["route"] == "document_read"
    assert launcher.launches[0]["read_pages"]["bytes"] == path.read_bytes()
    path.write_bytes(b"x" * 980_000)
    with pytest.raises(CallRejected, match="context screen"):
        _digest(path, transport)
    assert len(launcher.launches) == 1


def test_batch_dashboard_previews_the_frozen_mode(tmp_path):
    sources = DEFAULT_SOURCES[:1]
    client, data_dir = make_client(tmp_path, ExtractionRunner(sources))
    manifest = write_sources(tmp_path / "inputs", sources)
    token = form_token(client)
    document = next((manifest.parent / "markdown").glob("*.md"))
    created = client.post("/batches", data={"csrf_token": token, "name": "Synthetic requests"},
                          files=[("files", ("sources.csv", manifest.read_bytes(), "text/csv")),
                                 ("files", (document.name, document.read_bytes(), "text/markdown"))],
                          follow_redirects=False)
    setup = created.headers["location"]
    assert 'name="request_mode" form="plan-form"' in client.get(setup).text
    base = setup.removesuffix("/setup")
    page = client.post(base + "/plan", data={"csrf_token": token, "request_mode": "optimized"})
    assert page.status_code == 200 and "<dd>Optimized</dd>" in page.text
    frozen = batch.status(DataDir(data_dir).job_dir(base.split("/")[-1])).plan
    assert frozen.model_access.request_policy == OPTIMIZED
