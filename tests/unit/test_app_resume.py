"""Dashboard: approve and start a batch, stop it while a unit runs, then resume it to finished."""
from __future__ import annotations

import os
import time
from pathlib import Path

from tests.app_support import make_client, page_token, seed_planned_batch, wait_until
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner


class GatedRunner(ExtractionRunner):
    """The fake extraction transport, holding every model call while the gate file exists."""

    def __init__(self, sources, gate: Path):
        super().__init__(sources)
        self.gate = str(gate)

    def __call__(self, command, prompt):
        while os.path.exists(self.gate):
            time.sleep(0.05)
        return super().__call__(command, prompt)


def _progress(client, bid):
    response = client.get(f"/batches/{bid}/progress.json")
    return response.json() if response.status_code == 200 else None


def test_stop_running_batch_then_resume_to_finished(tmp_path):
    gate = tmp_path / "hold-model-calls"
    gate.touch()
    client, data_dir = make_client(tmp_path, GatedRunner(DEFAULT_SOURCES, gate))
    bid, frozen = seed_planned_batch(data_dir, DEFAULT_SOURCES)
    try:
        page = client.get(f"/batches/{bid}")
        assert page.status_code == 200
        assert "Ready to start" in page.text and "Run in rounds" in page.text
        assert frozen.sha256 in page.text
        token = page_token(page.text)

        approved = client.post(f"/batches/{bid}/approve", data={
            "csrf_token": token, "plan_sha256": frozen.sha256,
            "call_limit": f"{frozen.proposed_call_limit:,}", "workers": "1",
        }, follow_redirects=False)
        assert approved.status_code == 303, approved.text

        def holding_a_call():
            data = _progress(client, bid)
            if data and data["state"] == "running" and data["calls_used"] >= 1 \
                    and any(unit["step"] == "Find views" for unit in data["units"]):
                return data
            return None

        running = wait_until(holding_a_call, timeout=60)
        assert running["call_limit"] == frozen.proposed_call_limit
        assert f"of {running['documents_total']} documents done" in running["live_line"]
        assert "Stop batch" in client.get(f"/batches/{bid}").text

        stopped = client.post(f"/batches/{bid}/stop", data={"csrf_token": token}, follow_redirects=False)
        assert stopped.status_code == 303, stopped.text
        wait_until(lambda: (_progress(client, bid) or {}).get("state") == "interrupted", timeout=60)
        page = client.get(f"/batches/{bid}").text
        assert "Interrupted" in page and "Stopped " in page
        assert "Resume picks up where the batch stopped. Finished documents are kept." in page and "Resume batch" in page

        gate.unlink()
        resumed = client.post(f"/batches/{bid}/resume", data={"csrf_token": token, "workers": "1"},
                              follow_redirects=False)
        assert resumed.status_code == 303, resumed.text
        finished = wait_until(lambda: (lambda data: data if data and data["state"] == "finished" else None)(
            _progress(client, bid)), timeout=90)
        assert finished["counts"]["done"] == finished["units_total"]
        page = client.get(f"/batches/{bid}").text
        assert "Finished" in page and "results from" in page and "Write summaries" in page
        assert "over 2 runs" in page and "; resumed " in page
    finally:
        if gate.exists():
            gate.unlink()
        client.app.state.data.launcher.join()
