"""The usage card and polling fragments render only the current job's report."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from marketsrecon.app import service
from marketsrecon.app.errors import AppError
from marketsrecon.app.storage import DataDir
from marketsrecon.usage import UsageGroup, UsageReport, UsageTotals
from tests.app_support import make_client, seed_finished_batch
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner


def test_batch_usage_shows_known_subtotals_and_unknowns(tmp_path, monkeypatch):
    sources = DEFAULT_SOURCES[:1]
    client, data_dir = make_client(tmp_path, ExtractionRunner(sources))
    bid, _ = seed_finished_batch(data_dir, sources, ExtractionRunner(sources))
    data = DataDir(data_dir)
    status = service.batch_status(data, bid)
    # Polling reuses metadata but must still notice a changed model record.
    path = next(data.job_dir(bid).rglob("model-records/attempt-*.json"))
    original_open = Path.open

    def check_open(self, *args, **kwargs):
        assert self != path
        return original_open(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", check_open)
        assert service.batch_status(data, bid).usage == status.usage
    read_status = service.batch_status
    totals = UsageTotals(
        requests=2, unknown_requests=1, pending_reservations=1,
        input_tokens=1600, cache_read_tokens=400, output_tokens=0,
        provider_reported_cost_usd=0.0000001,
        reported_counts={"input_tokens": 1, "cache_read_tokens": 1, "output_tokens": 1,
                         "provider_reported_cost_usd": 1},
    )
    model = UsageGroup("openai_compatible", "api", totals, model="Example GPT <preview>")
    report = UsageReport(totals=totals, by_stage=(replace(model, stage="analyze"),), by_model=(model,),
                         by_provider=(replace(model, model=None),), locally_reused_items=1)
    monkeypatch.setattr(service, "batch_status", lambda *_: replace(status, usage=report))

    base = f"/batches/{bid}"
    page = client.get(base)
    progress = client.get(f"{base}/progress.json")
    assert page.status_code == progress.status_code == 200
    for html in (page.text, progress.json()["usage_html"]):
        assert "Model usage" in html
        assert "1,600 (partial)" in html and "0 (partial)" in html
        assert '<dt class="stat__label">Cache reuse</dt><dd class="text-headline-sm tabular">Unknown</dd>' in html
        assert "<dt>Uncached input tokens</dt><dd>Unknown</dd>" in html
        assert "<dt>Pending request reservations</dt><dd>1</dd>" in html
        assert "<dt>Items reused locally</dt><dd>1</dd>" in html
        assert "Find views" in html and "OpenAI-compatible" in html and "API" in html
        assert "Example GPT &lt;preview&gt;" in html
        assert "Reported cost (USD)" in html and "&lt;$0.000001 (partial)" in html
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(AppError):
        read_status(data, bid)


def test_summary_usage_uses_only_its_own_report(tmp_path, monkeypatch):
    sources = DEFAULT_SOURCES[:1]
    client, data_dir = make_client(tmp_path, ExtractionRunner(sources))
    bid, _ = seed_finished_batch(data_dir, sources, ExtractionRunner(sources))
    data = DataDir(data_dir)
    sid = "summary-1"
    service.plan_summary(data, bid, sid, stages=("digests",))
    batch_status = service.batch_status(data, bid)
    summary_status = service.summary_status(data, bid, sid)
    batch_usage = UsageReport(totals=UsageTotals(input_tokens=98765, requests=1,
                                                reported_counts={"input_tokens": 1}))
    totals = UsageTotals(requests=1, cache_read_tokens=0, input_tokens=1200, output_tokens=20,
                         cache_read_percent=0.0,
                         reported_counts={"input_tokens": 1, "cache_read_tokens": 1, "output_tokens": 1})
    summary_usage = UsageReport(totals=totals, by_stage=(UsageGroup(
        "claude-cli", "subscription", totals, model="Example Claude", stage="digest"),))
    monkeypatch.setattr(service, "batch_status", lambda *_: replace(batch_status, usage=batch_usage))
    monkeypatch.setattr(service, "summary_status", lambda *_: replace(
        summary_status, state=replace(summary_status.state, status="running"), usage=summary_usage))

    base = f"/batches/{bid}"
    summary = f"{base}/summaries/{sid}"
    batch_html = client.get(base).text
    page = client.get(summary)
    progress = client.get(f"{summary}/progress.json")
    assert "98,765" in batch_html and "Example Claude" not in batch_html
    assert page.status_code == progress.status_code == 200
    assert progress.json()["running"] is True
    for html in (page.text, progress.json()["usage_html"]):
        assert "1,200" in html and "0.0%" in html and "98,765" not in html
        assert "Document summaries" in html and "Subscription" in html
        assert "Example Claude" in html and "Reported cost (USD)" not in html
