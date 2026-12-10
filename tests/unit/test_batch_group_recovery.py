import json
import subprocess

import pytest

from marketsrecon import batch
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_plan import BatchError, proposed_call_limit
from marketsrecon.batch_store import JobStore, JobWriter


@pytest.fixture
def grouping(tmp_path):
    source_csv = tmp_path / "sources.csv"
    source_csv.write_text(
        "firm,source,url,local_file\nExample Research,Report,,report.md\nExample Research,Appendix,,appendix.md\n",
        encoding="utf-8",
    )
    (tmp_path / "report.md").write_text("Synthetic report for the request.", encoding="utf-8")
    (tmp_path / "appendix.md").write_text("Synthetic table commentary.", encoding="utf-8")
    note = "Read the report alongside its appendix."
    notes = tmp_path / "notes.txt"
    notes.write_text(note + "\n", encoding="utf-8")
    store = JobStore(tmp_path / "job")
    request = batch.preview_grouping(store.root, source_csv, notes)
    approved = batch.GroupingAuthorization(request.job_id, request.sha256)
    calls = []

    def runner(command, prompt):
        calls.append(prompt)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "groups": [{"source_ids": ["example-research-appendix", "example-research-report"], "note": note}],
            "unmatched_notes": [],
        }), stderr="")

    return store, source_csv, notes, request, approved, calls, runner


@pytest.mark.parametrize(
    ("boundary", "attempt_status"),
    [("ledger", "running"), ("attempt", "running"), ("receipt", "completed"), ("finalization", "completed")],
)
def test_authorized_recovery_finishes_a_saved_group_response(grouping, monkeypatch, boundary, attempt_status):
    store, source_csv, notes, request, approved, dispatched, runner = grouping
    original_write = JobWriter.write_record
    original_finish = JobWriter.finish_attempt
    original_seal_receipt = JobWriter.seal_receipt
    original_seal = JobWriter.seal_record

    def interrupt_ledger(writer, path, value):
        if path.startswith("calls/") and value.status == "success":
            raise KeyboardInterrupt
        return original_write(writer, path, value)

    def interrupt_attempt(writer, attempt_id, status, **kwargs):
        if status == "completed":
            raise KeyboardInterrupt
        return original_finish(writer, attempt_id, status, **kwargs)

    def interrupt_receipt(writer, path, *, kind, **kwargs):
        if kind == "grouping":
            raise KeyboardInterrupt
        return original_seal_receipt(writer, path, kind=kind, **kwargs)

    def interrupt_finalization(writer, path, value):
        if path.startswith("grouping/finalized/"):
            raise KeyboardInterrupt
        return original_seal(writer, path, value)

    with monkeypatch.context() as patch:
        name, hook = {
            "ledger": ("write_record", interrupt_ledger), "attempt": ("finish_attempt", interrupt_attempt),
            "receipt": ("seal_receipt", interrupt_receipt), "finalization": ("seal_record", interrupt_finalization),
        }[boundary]
        patch.setattr(JobWriter, name, hook)
        with pytest.raises(KeyboardInterrupt):
            batch.resolve_grouping(store.root, request.sha256, approved, runner=runner)

    (attempt,) = store.attempts()
    (call,) = read_calls(store)
    assert attempt.status == attempt_status
    assert call.attempt_id == attempt.attempt_id and call.sequence == 1 and call.status == "success"
    assert len(dispatched) == batch.status(store.root).calls_used == 1
    with pytest.raises(BatchError, match="incomplete or missing its receipt"):
        batch.plan(source_csv, store.root, notes_path=notes)
    with pytest.raises(BatchError, match="authorization"):
        batch.resolve_grouping(store.root, request.sha256, None, runner=runner)

    binding = batch.resolve_grouping(store.root, request.sha256, approved, runner=runner)
    assert binding.groups[0].source_ids == ("example-research-report", "example-research-appendix")
    assert batch.resolve_grouping(store.root, request.sha256, approved, runner=runner) == binding
    frozen = batch.plan(source_csv, store.root, notes_path=notes)
    assert frozen.grouping == binding
    assert frozen.reconcile_call_allowance == 2 * (1 + 2) * 1
    assert frozen.proposed_call_limit == proposed_call_limit(request.manifest, 0, frozen.reconcile_call_allowance) + 1
    (finished,) = store.attempts()
    assert finished.attempt_id == attempt.attempt_id and finished.status == "completed"
    assert read_calls(store) == (call,)
    assert len(dispatched) == batch.status(store.root).calls_used == 1


@pytest.mark.parametrize("damage", ["deleted", "changed"])
def test_incomplete_publication_does_not_replace_damaged_model_evidence(grouping, monkeypatch, damage):
    store, source_csv, notes, request, approved, dispatched, runner = grouping

    def interrupt_receipt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(JobWriter, "seal_receipt", interrupt_receipt)
        with pytest.raises(KeyboardInterrupt):
            batch.resolve_grouping(store.root, request.sha256, approved, runner=runner)

    (saved,) = read_calls(store)
    model_path = store.path(saved.record_path)
    if damage == "deleted":
        model_path.unlink()
        message = "Missing model record"
    else:
        record = json.loads(model_path.read_text(encoding="utf-8"))
        record["raw_stderr"] = "Changed after successful ledger completion."
        model_path.write_text(json.dumps(record), encoding="utf-8")
        message = "Model record differs from reservation"

    with pytest.raises(BatchError, match=message):
        batch.resolve_grouping(store.root, request.sha256, approved, runner=runner)
    with pytest.raises(BatchError, match="incomplete or missing its receipt"):
        batch.plan(source_csv, store.root, notes_path=notes)
    assert read_calls(store) == (saved,)
    assert len(dispatched) == batch.status(store.root).calls_used == 1
    assert not store.path(f"grouping/receipts/{request.sha256}.json").exists()


def test_frozen_plan_blocks_rebuilding_missing_group_finalization(grouping):
    store, source_csv, notes, request, approved, dispatched, runner = grouping
    batch.resolve_grouping(store.root, request.sha256, approved, runner=runner)
    batch.plan(source_csv, store.root, notes_path=notes)
    finalization = store.path(f"grouping/finalized/{request.sha256}.json")
    finalization.unlink()

    with pytest.raises(BatchError, match="Frozen plan is missing its group resolution receipt"):
        batch.resolve_grouping(store.root, request.sha256, approved, runner=runner)
    assert not finalization.exists()
    assert len(dispatched) == batch.status(store.root).calls_used == 1
