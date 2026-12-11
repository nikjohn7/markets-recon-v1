"""Dashboard summaries: plan, approve, run to Done and download the binder."""
from __future__ import annotations

from marketsrecon.app import service
from marketsrecon.app.storage import DataDir
from tests.app_support import form_token, make_client, seed_finished_batch, wait_until
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, SummaryRunner


def test_summary_runs_to_a_binder_download(tmp_path):
    client, data_dir = make_client(tmp_path, SummaryRunner())
    bid, _ = seed_finished_batch(data_dir, DEFAULT_SOURCES, ExtractionRunner(DEFAULT_SOURCES))
    token = form_token(client)
    base = f"/batches/{bid}"
    try:
        outputs = client.get(f"{base}/outputs")
        assert outputs.status_code == 200
        assert "Spreadsheets were not selected for this batch." in outputs.text
        assert "No summary runs." in outputs.text

        created = client.post(f"{base}/summaries", data={
            "csrf_token": token, "summary_id": "synthetic-binder", "through": "binder",
            "title": "Synthetic binder", "claude_access": "subscription",
        }, follow_redirects=False)
        assert created.status_code == 303
        page = client.get(created.headers["location"])
        assert page.status_code == 200
        assert "Awaiting approval" in page.text
        plan = service.summary_plan(DataDir(data_dir), bid, "synthetic-binder")
        assert plan.sha256 in page.text

        approved = client.post(f"{base}/summaries/synthetic-binder/approve", data={
            "csrf_token": token, "plan_sha256": plan.sha256, "call_limit": str(plan.proposed_call_limit),
            "workers": "1",
        }, follow_redirects=False)
        assert approved.status_code == 303

        def settled():
            progress = client.get(f"{base}/summaries/synthetic-binder/progress.json").json()
            return progress if progress["label"] not in {"Running", "Awaiting approval"} else None

        progress = wait_until(settled, timeout=90)
        assert progress["label"] == "Done", progress
        assert all(stage["completed"] == stage["expected"] for stage in progress["stages"])
        page = client.get(f"{base}/summaries/synthetic-binder")
        assert "binder.docx" in page.text and "Download (ZIP)" in page.text

        binder = client.get(f"{base}/summaries/synthetic-binder/downloads/binder.docx")
        assert binder.status_code == 200
        assert binder.content[:2] == b"PK"
        assert binder.headers["content-disposition"].startswith("attachment")
        assert "binder.docx" in binder.headers["content-disposition"]
        assert binder.headers["x-content-type-options"] == "nosniff"

        refused = (
            f"{base}/summaries/synthetic-binder/downloads/plan.json",
            f"{base}/summaries/unknown-summary/downloads/binder.docx",
            f"{base}/summaries/Not_Valid/downloads/binder.docx",
            f"{base}/downloads/results.xlsx",
        )
        for url in refused:
            assert client.get(url).status_code == 404, url
        assert client.get(f"{base}/downloads/results.json").status_code == 200
    finally:
        client.app.state.launcher.join()
