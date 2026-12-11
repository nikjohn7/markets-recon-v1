"""Dashboard delete: a finished batch and its summaries leave the disk and the registry; a running batch stays."""
from __future__ import annotations

import os
import time
from pathlib import Path

from marketsrecon.app import service
from marketsrecon.app.storage import DataDir
from tests.app_support import make_client, page_token, seed_finished_batch, seed_planned_batch, wait_until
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


def test_delete_removes_a_finished_batch_and_its_summaries_and_is_refused_while_running(tmp_path):
    gate = tmp_path / "hold-model-calls"
    client, data_dir = make_client(tmp_path, GatedRunner(DEFAULT_SOURCES, gate))
    data = DataDir(data_dir)
    finished, _ = seed_finished_batch(data_dir, DEFAULT_SOURCES, ExtractionRunner(DEFAULT_SOURCES), name="Finished")
    first = service.plan_summary(data, finished)
    second = service.plan_summary(data, finished, stages=("digests",))
    assert (first.summary_id, second.summary_id) == ("summary-1", "summary-2")
    kept, _ = seed_finished_batch(data_dir, DEFAULT_SOURCES, ExtractionRunner(DEFAULT_SOURCES), name="Kept")
    running, frozen = seed_planned_batch(data_dir, DEFAULT_SOURCES, name="Running")
    token = page_token(client.get("/").text)
    kept_files = sorted(path for path in data.batch_dir(kept).rglob("*"))
    try:
        # One summary goes; the batch and its other summary stay.
        removed = client.post(f"/batches/{finished}/summaries/summary-1/delete", data={"csrf_token": token},
                              follow_redirects=False)
        assert removed.status_code == 303 and removed.headers["location"] == f"/batches/{finished}/outputs"
        assert not (data.job_dir(finished) / "summaries" / "summary-1").exists()
        assert (data.job_dir(finished) / "summaries" / "summary-2").is_dir()
        assert set(data.batch(finished)["summaries"]) == {"summary-2"}

        # The batch goes with its remaining summary; the other batches are untouched.
        overview = client.get(f"/batches/{finished}").text
        assert "Delete batch" in overview
        deleted = client.post(f"/batches/{finished}/delete", data={"csrf_token": token}, follow_redirects=False)
        assert deleted.status_code == 303 and deleted.headers["location"] == "/?deleted=1"
        assert not data.batch_dir(finished).exists()
        assert finished not in data.read_registry()["batches"]
        assert not [path for path in (data_dir / "batches").iterdir() if path.name.startswith(".deleting")]
        assert client.get(f"/batches/{finished}").status_code == 404
        assert "Batch deleted." in client.get("/?deleted=1").text
        assert sorted(path for path in data.batch_dir(kept).rglob("*")) == kept_files
        assert set(data.read_registry()["batches"]) == {kept, running}

        # A running batch is refused, keeps its folder and registry entry, and runs on.
        gate.touch()
        started = client.post(f"/batches/{running}/approve", data={
            "csrf_token": token, "plan_sha256": frozen.sha256, "workers": "1",
        }, follow_redirects=False)
        assert started.status_code == 303, started.text
        wait_until(lambda: client.get(f"/batches/{running}/progress.json").json()["state"] == "running")
        refused = client.post(f"/batches/{running}/delete", data={"csrf_token": token}, follow_redirects=False)
        assert refused.status_code == 409
        assert "Stop it first, then delete it." in refused.text
        assert data.batch_dir(running).is_dir() and data.job_dir(running).is_dir()
        assert running in data.read_registry()["batches"]
        gate.unlink()
        wait_until(lambda: client.get(f"/batches/{running}/progress.json").json()["state"] == "finished", timeout=90)
    finally:
        if gate.exists():
            gate.unlink()
        client.app.state.data.launcher.join()
