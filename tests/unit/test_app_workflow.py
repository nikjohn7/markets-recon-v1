"""Dashboard: upload, validate, plan, approve, run, review one result's evidence and download spreadsheets."""
from __future__ import annotations

import csv
import io
import re

from marketsrecon import results as rc
from marketsrecon.app import service
from marketsrecon.app.storage import DataDir
from tests.app_support import make_client, page_token, wait_until
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, write_sources


def _progress(client, bid):
    response = client.get(f"/batches/{bid}/progress.json")
    return response.json() if response.status_code == 200 else None


def test_operator_runs_a_batch_from_upload_to_spreadsheet_download(tmp_path):
    client, data_dir = make_client(tmp_path, ExtractionRunner(DEFAULT_SOURCES))
    manifest = write_sources(tmp_path / "upload", DEFAULT_SOURCES)
    uploads = [("files", ("sources.csv", manifest.read_bytes(), "text/csv"))]
    uploads += [("files", (path.name, path.read_bytes(), "text/markdown"))
                for path in sorted((manifest.parent / "markdown").glob("*.md"))]
    try:
        home = client.get("/")
        assert home.status_code == 200 and "No batches yet." in home.text
        token = page_token(home.text)

        created = client.post("/batches", data={"csrf_token": token, "name": "Synthetic workflow"},
                              files=uploads, follow_redirects=False)
        assert created.status_code == 303, created.text
        bid = re.fullmatch(r"/batches/([0-9a-f]{12})/setup", created.headers["location"]).group(1)

        setup = client.get(f"/batches/{bid}/setup")
        assert setup.status_code == 200
        assert "Must fix:" not in setup.text and "Review and start" in setup.text

        planned = client.post(f"/batches/{bid}/plan", data={
            "csrf_token": token, "outputs": "results_and_spreadsheets",
            "claude_access": "subscription", "gpt_access": "subscription",
        }, follow_redirects=False)
        assert planned.status_code == 303, planned.text
        overview = client.get(f"/batches/{bid}")
        assert "Ready to start" in overview.text and "Review and start" in overview.text
        frozen = service.frozen_plan(DataDir(data_dir), bid)
        assert frozen.sha256 in overview.text

        approved = client.post(f"/batches/{bid}/approve", data={
            "csrf_token": token, "plan_sha256": frozen.sha256,
            "call_limit": str(frozen.proposed_call_limit), "workers": "1",
        }, follow_redirects=False)
        assert approved.status_code == 303, approved.text
        finished = wait_until(
            lambda: (lambda data: data if data and data["state"] == "finished" else None)(_progress(client, bid)),
            timeout=90,
        )
        assert finished["counts"]["done"] == finished["units_total"] == len(DEFAULT_SOURCES)
        assert "Finished" in client.get(f"/batches/{bid}").text

        results_path = DataDir(data_dir).job_dir(bid) / "reconciled" / "results.json"
        published = rc.load_results(results_path.read_text(encoding="utf-8"))
        assert len(published.results) == len(DEFAULT_SOURCES)
        listing = client.get(f"/batches/{bid}/results")
        assert listing.status_code == 200
        for source in DEFAULT_SOURCES:
            assert source.firm in listing.text

        result = published.results[0]
        passage = next(item for item in published.passages if item.passage_id == result.passage_ids[0])
        source = next(item for item in DEFAULT_SOURCES if item.quote in passage.spans)
        panel = client.get(f"/batches/{bid}/results", params={"result": result.result_id})
        assert panel.status_code == 200
        assert source.quote in panel.text and result.result_id in panel.text
        assert "Results are read-only here." in panel.text
        evidence = client.get(f"/batches/{bid}/results/{result.result_id}")
        assert evidence.status_code == 200 and source.quote in evidence.text

        workbook = client.get(f"/batches/{bid}/downloads/results.xlsx")
        assert workbook.status_code == 200 and workbook.content.startswith(b"PK")
        assert "attachment" in workbook.headers["content-disposition"]
        spreadsheet = client.get(f"/batches/{bid}/downloads/results.csv")
        assert spreadsheet.status_code == 200
        rows = list(csv.DictReader(io.StringIO(spreadsheet.content.decode("utf-8-sig"))))
        assert {row["Firm"] for row in rows} == {item.firm for item in DEFAULT_SOURCES}
        failures = client.get(f"/batches/{bid}/downloads/failures.xlsx")
        assert failures.status_code == 200 and failures.content.startswith(b"PK")
    finally:
        client.app.state.data.launcher.join()
