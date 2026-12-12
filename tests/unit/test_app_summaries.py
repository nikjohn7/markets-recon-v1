"""Dashboard summaries: start from the form, run to Done and download the Word report."""
from __future__ import annotations

from marketsrecon.app.storage import DataDir
from tests.app_support import form_token, make_client, seed_finished_batch, wait_until
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, SummaryRunner


def test_summary_runs_to_a_binder_download(tmp_path):
    client, data_dir = make_client(tmp_path, SummaryRunner())
    bid, _ = seed_finished_batch(data_dir, DEFAULT_SOURCES, ExtractionRunner(DEFAULT_SOURCES))
    token = form_token(client)
    base = f"/batches/{bid}"
    summary = f"{base}/summaries/summary-1"
    try:
        outputs = client.get(f"{base}/outputs")
        assert outputs.status_code == 200
        assert "Spreadsheets were not selected for this batch." in outputs.text
        assert "No summaries yet." in outputs.text
        assert f'href="{base}/summaries"' in outputs.text
        form = client.get(f"{base}/summaries")
        assert form.status_code == 200 and 'name="through"' in form.text and 'name="summary_id"' not in form.text

        created = client.post(f"{base}/summaries", data={
            "csrf_token": token, "through": "binder", "title": "Synthetic binder",
            "claude_access": "subscription", "workers": "1",
        }, follow_redirects=False)
        assert created.status_code == 303, created.text
        assert created.headers["location"] == summary
        entry = DataDir(data_dir).batch(bid)["summaries"]["summary-1"]
        assert entry["approved_at"] and entry["approval"]
        assert f'data-href="{summary}"' in client.get(f"{base}/outputs").text

        def settled():
            progress = client.get(f"{summary}/progress.json").json()
            return progress if progress["label"] not in {"Running", "Ready to start"} else None

        progress = wait_until(settled, timeout=90)
        assert progress["label"] == "Done", progress
        assert all(stage["completed"] == stage["expected"] for stage in progress["stages"])
        page = client.get(summary)
        assert "binder.docx" in page.text and "Download (ZIP)" in page.text
        assert "summary-1" not in page.text.replace(summary, "")

        binder = client.get(f"{summary}/downloads/binder.docx")
        assert binder.status_code == 200
        assert binder.content[:2] == b"PK"
        assert binder.headers["content-disposition"].startswith("attachment")
        assert "binder.docx" in binder.headers["content-disposition"]
        assert binder.headers["x-content-type-options"] == "nosniff"

        refused = (
            f"{summary}/downloads/plan.json",
            f"{base}/summaries/unknown-summary/downloads/binder.docx",
            f"{base}/summaries/Not_Valid/downloads/binder.docx",
            f"{base}/downloads/results.xlsx",
        )
        for url in refused:
            assert client.get(url).status_code == 404, url
        assert client.get(f"{base}/downloads/results.json").status_code == 200
    finally:
        client.app.state.launcher.join()
