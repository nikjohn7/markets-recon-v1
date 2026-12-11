"""Rounds: a subscription batch pauses after each round, continues to the end and reconciles once."""
from __future__ import annotations

from marketsrecon import batch
from marketsrecon.app.storage import DataDir
from marketsrecon.batch_cli import build_parser
from tests.app_support import make_client, page_token, seed_planned_batch, wait_until
from tests.summary_support import RICH_SOURCES, ExtractionRunner


def _progress(client, bid):
    response = client.get(f"/batches/{bid}/progress.json")
    return response.json() if response.status_code == 200 else None


def _settled(client, bid, state, line=None):
    def check():
        data = _progress(client, bid)
        return data if data and data["state"] == state and (line is None or line in (data["line"] or "")) else None
    return wait_until(check, timeout=90)


def test_rounds_pause_after_each_round_then_reconcile_once(tmp_path):
    # Six documents in five units (one pair read together); two documents per round gives three rounds.
    client, data_dir = make_client(tmp_path, ExtractionRunner(RICH_SOURCES))
    bid, frozen = seed_planned_batch(data_dir, RICH_SOURCES)
    assert batch.unit_rounds(frozen, 2) == tuple(
        tuple(unit.unit_id for unit in frozen.units[start:end]) for start, end in ((0, 2), (2, 3), (3, 5)))
    assert frozen.model_access is None  # subscription access for both model families
    job = DataDir(data_dir).job_dir(bid)
    try:
        page = client.get(f"/batches/{bid}")
        assert "Run in rounds" in page.text
        token = page_token(page.text)
        started = client.post(f"/batches/{bid}/approve", data={
            "csrf_token": token, "plan_sha256": frozen.sha256, "workers": "1", "rounds": "on", "round_size": "2",
        }, follow_redirects=False)
        assert started.status_code == 303, started.text

        paused = _settled(client, bid, "paused", "Round 1 of 3 finished")
        assert paused["label"] == "Paused"
        status = batch.status(job)
        assert status.state.status == "interrupted" and status.state.error.startswith(batch.ROUND_PAUSED)
        assert status.call_limit == frozen.proposed_call_limit
        assert {source.unit_id for source in status.sources if source.status in {"completed", "failed"}} == {
            unit.unit_id for unit in frozen.units[:2]}
        assert not status.state.outputs_ready and not [item for item in status.attempts if item.stage == "reconcile"]
        overview = client.get(f"/batches/{bid}").text
        assert "Round 1 of 3 finished" in overview and "Continue" in overview

        for number in (1, 2):
            resumed = client.post(f"/batches/{bid}/resume", data={"csrf_token": token, "workers": "1"},
                                  follow_redirects=False)
            assert resumed.status_code == 303, resumed.text
            if number == 1:
                _settled(client, bid, "paused", "Round 2 of 3 finished")
                assert not batch.status(job).state.outputs_ready
        finished = _settled(client, bid, "finished")
        assert finished["documents_done"] == finished["documents_total"] == len(RICH_SOURCES)

        status = batch.status(job)
        assert status.state.outputs_ready and status.state.status == "partially_failed"
        assert len([item for item in status.attempts if item.stage == "reconcile"]) == 1
        assert len([item for item in status.attempts if item.stage == "unit"]) == len(frozen.units)
        assert DataDir(data_dir).batch(bid)["round_size"] == 2
    finally:
        client.app.state.data.launcher.join()

    # The terminal command takes the same setting for start and resume.
    for command in ("start", "resume"):
        args = build_parser().parse_args([command, "--job-dir", str(job), "--documents-per-round", "2"])
        assert args.documents_per_round == 2
