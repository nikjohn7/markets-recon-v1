import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from marketsrecon import batch, batch_publish, results
from marketsrecon.batch_dispatch import BatchAuthorization
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobStore, JobWriter


_QUOTE = "We prefer to overweight US large-cap equities this quarter."


def _runner(command, prompt):
    request = json.loads(prompt.split("## Machine-readable inputs\n", 1)[1])
    if "chunk_id" in request:
        payload = {
            "summary": "One stated stance.",
            "candidates": [{
                "source_id": request["source_id"], "chunk_id": request["chunk_id"], "view": "O",
                "sub_asset_raw": "US Large Cap", "sub_asset_class": "US Large Cap", "taxonomy_match": "exact",
                "call_language": "explicit_stance", "evidence_kind": "prose", "evidence_quote": _QUOTE,
                "locator": request["chunk_id"], "reasoning": "An explicit allocation preference.",
            }],
        }
    else:
        [candidate] = request["candidates"]
        payload = {"verdicts": [{
            "index": candidate["index"], "supports_view": "pass", "forward_looking": "pass",
            "asset_match": "pass", "evidence_strength": "decisive",
        }]}
    return CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")


def _no_calls(*_):
    pytest.fail("Publication retry dispatched a model call")


def _job(tmp_path, *, outputs=("reconcile", "export")):
    (tmp_path / "note.md").write_text(_QUOTE + "\n", encoding="utf-8")
    manifest = tmp_path / "sources.csv"
    manifest.write_text("firm,source,url,local_file\nExample Firm,Quarterly Note,,note.md\n", encoding="utf-8")
    store = JobStore(tmp_path / "job")
    plan = batch.plan(manifest, store.root, outputs=outputs)
    return store, BatchAuthorization(plan.job_id, plan.sha256, 2)


@pytest.mark.parametrize("boundary", ["before_rename", "before_receipt", "after_receipt"])
def test_interrupted_export_reuses_prepared_files_and_authoritative_results(tmp_path, monkeypatch, boundary):
    store, approval = _job(tmp_path)
    with monkeypatch.context() as patch:
        if boundary == "before_rename":
            original = batch_publish.os.rename

            def rename(source, destination):
                if destination == store.path("exports"):
                    raise KeyboardInterrupt
                original(source, destination)

            patch.setattr(batch_publish.os, "rename", rename)
        elif boundary == "before_receipt":
            original = JobWriter.seal_receipt

            def seal_receipt(self, relative, **options):
                if Path(relative) == Path("checkpoints/export.json"):
                    raise KeyboardInterrupt
                return original(self, relative, **options)

            patch.setattr(JobWriter, "seal_receipt", seal_receipt)
        else:
            original = JobWriter.finish_attempt

            def finish_attempt(self, attempt_id, status, **options):
                if self.read_attempt(attempt_id).stage == "export" and status == "completed":
                    raise KeyboardInterrupt
                return original(self, attempt_id, status, **options)

            patch.setattr(JobWriter, "finish_attempt", finish_attempt)

        with pytest.raises(KeyboardInterrupt):
            batch.start(store.root, approval, runner=_runner, workers=1)

    waiting = batch.status(store.root)
    assert waiting.state.status == "interrupted"
    assert waiting.state.outputs_ready is False
    assert waiting.completed_outputs == (("reconcile", "export") if boundary == "after_receipt" else ("reconcile",))
    finalized = store.path("reconciled/results.json")
    original_results = finalized.read_bytes()
    [row] = results.load_results(original_results.decode("utf-8")).results
    assert row.view == "O"
    attempt_ids = [attempt.attempt_id for attempt in waiting.attempts]
    assert [attempt.stage for attempt in waiting.attempts] == ["unit", "reconcile", "export"]
    assert waiting.calls_used == 2

    monkeypatch.setattr(batch_publish, "_write_exports", _no_calls)
    resumed = batch.resume(store.root, approval, runner=_no_calls, workers=1)
    assert resumed.state.outputs_ready and resumed.state.status == "completed"
    assert resumed.completed_outputs == ("reconcile", "export")
    assert resumed.calls_used == waiting.calls_used
    assert [attempt.attempt_id for attempt in resumed.attempts] == attempt_ids
    assert all(attempt.status == "completed" for attempt in resumed.attempts)
    assert finalized.read_bytes() == original_results
    assert (store.path("exports/output-client.csv")).is_file()
    assert (store.path("exports/output-client.xlsx")).is_file()
    assert str(store.path("exports/output-client.csv")) in store.path("exports/export-report.md").read_text()


def test_reconcile_only_publishes_audits_without_client_twins(tmp_path):
    store, approval = _job(tmp_path, outputs=("reconcile",))
    status = batch.start(store.root, approval, runner=_runner, workers=1)

    assert status.state.outputs_ready and status.completed_outputs == ("reconcile",)
    assert store.path("reconciled/reconcile-audit.csv").is_file()
    assert store.path("reconciled/pagecheck-audit.csv").is_file()
    assert store.path("reconciled/all-failures.csv").is_file()
    assert not store.path("reconciled/output-client.csv").exists()
    assert not store.path("exports").exists()


def test_incomplete_export_retries_in_a_new_attempt_without_source_dispatch(tmp_path, monkeypatch):
    store, approval = _job(tmp_path)
    original = batch_publish._write_exports

    def interrupt(store, plan, directory):
        original(store, plan, directory)
        store.path(directory / "output-client.xlsx").unlink()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(batch_publish, "_write_exports", interrupt)
        with pytest.raises(KeyboardInterrupt):
            batch.start(store.root, approval, runner=_runner, workers=1)

    waiting = batch.status(store.root)
    interrupted = waiting.attempts[-1]
    abandoned_export = store.path(f"work/publications/export/{interrupted.attempt_id}/output")
    assert interrupted.status == "interrupted" and interrupted.stage == "export"
    assert (abandoned_export / "output-client.csv").is_file()
    assert not store.path("exports").exists()
    assert waiting.completed_outputs == ("reconcile",)

    resumed = batch.resume(store.root, approval, runner=_no_calls, workers=1)
    assert resumed.state.outputs_ready and resumed.calls_used == waiting.calls_used
    assert resumed.attempts[:-1] == waiting.attempts
    assert resumed.attempts[-1].stage == "export" and resumed.attempts[-1].status == "completed"
    assert resumed.attempts[-1].attempt_id != interrupted.attempt_id
    assert (abandoned_export / "output-client.csv").is_file()


def test_published_export_requires_unchanged_artifacts_and_reconciliation(tmp_path):
    store, approval = _job(tmp_path)
    batch.start(store.root, approval, runner=_runner, workers=1)

    export_csv = store.path("exports/output-client.csv")
    saved = export_csv.read_bytes()
    export_csv.write_bytes(b"tampered export")
    with pytest.raises(BatchError, match="artifact does not match"):
        batch.status(store.root)
    with pytest.raises(BatchError, match="artifact does not match"):
        batch.resume(store.root, approval, runner=_no_calls, workers=1)

    export_csv.write_bytes(saved)
    store.path("checkpoints/reconcile.json").unlink()
    with pytest.raises(BatchError, match="Missing receipt for completed reconcile"):
        batch.resume(store.root, approval, runner=_no_calls, workers=1)
