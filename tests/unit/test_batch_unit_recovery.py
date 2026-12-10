import csv
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from marketsrecon import batch, batch_plan, results, run
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobBusy, JobStore
from marketsrecon.batch_units import verify_recordings


def _inputs(tmp_path, titles, *, firm="Synthetic Firm"):
    source_csv = tmp_path / "sources.csv"
    with source_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("firm", "source", "url", "local_file", "group"))
        for title, group in titles:
            document = tmp_path / f"{title}.md"
            document.write_text(f"The {title} describes the structure of a synthetic portfolio.\n", encoding="utf-8")
            writer.writerow((firm, title, "", document.name, group))
    return source_csv, tmp_path / "job"


class _Extractor:
    def __init__(self, before_response=None):
        self.calls = []
        self.before_response = before_response

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        source_id = inputs["source_id"]
        self.calls.append((source_id, command))
        if self.before_response is not None:
            self.before_response(source_id)
        payload = {"summary": "No directional view.", "candidates": []}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    @property
    def source_ids(self):
        return [source_id for source_id, _ in self.calls]


def _approval(plan):
    return batch.BatchAuthorization(plan.job_id, plan.sha256, plan.proposed_call_limit)


def _interrupt_on(source_id):
    def interrupt(attempted):
        if attempted == source_id:
            raise KeyboardInterrupt

    return interrupt


def test_resume_restarts_entire_interrupted_group_and_uses_frozen_settings(tmp_path, monkeypatch):
    source_csv, job = _inputs(tmp_path, (("Independent", ""), ("First", "companions"), ("Second", "companions")))
    frozen = batch.plan(source_csv, job)
    independent, first, second = (row.source_id for row in frozen.manifest.sources)

    def unexpected_default():
        pytest.fail("processing re-evaluated extraction defaults")

    monkeypatch.setattr(batch_plan, "default_extraction_settings", unexpected_default)
    monkeypatch.setattr(run, "DEFAULT_ANALYZE_CODEX_MODEL", "a-different-default")
    extractor = _Extractor(_interrupt_on(second))
    with pytest.raises(KeyboardInterrupt):
        batch.start(job, _approval(frozen), runner=extractor, workers=1)

    interrupted = batch.status(job)
    assert interrupted.state.status == "interrupted"
    assert not interrupted.state.outputs_ready
    assert interrupted.calls_used == 3
    assert [item.status for item in interrupted.sources] == ["completed", "interrupted", "interrupted"]
    complete, partial = interrupted.attempts
    assert complete.status == "completed" and partial.status == "interrupted"
    work = job / "work/units" / partial.unit_id / partial.attempt_id
    assert (work / "sources.csv").is_file()
    assert (work / "inputs" / first / "document.md").is_file()

    extractor.before_response = None
    completed = batch.resume(job, _approval(frozen), runner=extractor, workers=1)
    assert completed.state.status == "completed" and completed.state.outputs_ready
    assert completed.calls_used == 5
    assert completed.completed_outputs == ("reconcile", "export")
    assert extractor.source_ids == [independent, first, second, first, second]
    assert all(frozen.settings.analyze.model in command for _, command in extractor.calls)
    assert completed.attempts[:2] == interrupted.attempts
    assert completed.attempts[2].attempt_id != partial.attempt_id
    assert completed.attempts[2].unit_id == partial.unit_id
    parsed = results.load_results((job / "reconciled/results.json").read_text(encoding="utf-8"))
    assert [doc.source_id for doc in parsed.documents] == [independent, first, second]
    assert [doc.group_id for doc in parsed.documents] == [None, "companions", "companions"]


def test_only_one_start_or_resume_writes_and_status_stays_readable(tmp_path):
    source_csv, job = _inputs(tmp_path, (("Independent", ""),))
    frozen = batch.plan(source_csv, job, outputs=("reconcile",))
    entered, release = Event(), Event()

    def hold_dispatch(_):
        entered.set()
        assert release.wait(10), "waiting for the duplicate start and resume timed out"

    extractor = _Extractor(hold_dispatch)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(batch.start, job, _approval(frozen), runner=extractor, workers=1)
        try:
            assert entered.wait(10)
            for operation in (batch.start, batch.resume):
                with pytest.raises(JobBusy, match="active writer"):
                    operation(job, _approval(frozen), runner=extractor, workers=1)
            progress = batch.status(job)
            assert progress.state.status == "running"
            assert not progress.state.outputs_ready
            assert progress.calls_used == 1
            assert [item.status for item in progress.sources] == ["running"]
        finally:
            release.set()
        assert pending.result(timeout=10).state.outputs_ready


def test_resume_recovers_running_attempt_after_writer_has_exited(tmp_path):
    source_csv, job = _inputs(tmp_path, (("Independent", ""),))
    frozen = batch.plan(source_csv, job, outputs=("reconcile",))
    with JobStore(job).writer() as writer:
        writer.update_state(status="running")
        abandoned = writer.begin_attempt("unit", frozen.sha256, unit_id=frozen.units[0].unit_id)

    progress = batch.status(job)
    assert progress.state.status == "interrupted"
    assert [item.status for item in progress.sources] == ["interrupted"]
    assert not progress.state.outputs_ready
    completed = batch.resume(job, _approval(frozen), runner=_Extractor(), workers=1)
    assert completed.state.outputs_ready
    assert completed.attempts[0].attempt_id == abandoned.attempt_id
    assert completed.attempts[0].status == "interrupted"
    assert completed.attempts[1].attempt_id != abandoned.attempt_id


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        ("plan", "checksum"),
        ("source", "Frozen input changed"),
        ("artifact", "artifact does not match"),
        ("receipt", "Missing receipt for completed unit"),
        ("settings", "Frozen model settings cannot be honored"),
    ],
)
def test_resume_fails_before_dispatch_on_invalid_frozen_work(tmp_path, monkeypatch, tamper, message):
    source_csv, job = _inputs(tmp_path, (("Independent", ""), ("Pending", "")))
    frozen = batch.plan(source_csv, job)
    extractor = _Extractor(_interrupt_on(frozen.manifest.sources[1].source_id))
    with pytest.raises(KeyboardInterrupt):
        batch.start(job, _approval(frozen), runner=extractor, workers=1)
    assert not batch.status(job).state.outputs_ready

    if tamper == "plan":
        path = job / "plan.json"
        envelope = json.loads(path.read_text(encoding="utf-8"))
        envelope["payload"]["settings"]["analyze"]["model"] = "different-model"
        path.write_text(json.dumps(envelope), encoding="utf-8")
    elif tamper == "source":
        frozen.manifest.sources[0].local_file.path.write_text("Changed source.", encoding="utf-8")
    elif tamper == "artifact":
        checkpoint = JobStore(job).read_record("checkpoints/units/unit-0001.json")
        output = next(Path(row["path"]) for row in checkpoint["artifacts"] if row["path"].endswith("/output.csv"))
        (job / output).write_text("Changed artifact.", encoding="utf-8")
    elif tamper == "receipt":
        (job / "checkpoints/units/unit-0001.json").unlink()
    else:
        monkeypatch.delitem(batch_plan.ENGINE_CONFIGS, frozen.settings.analyze.engine)

    resumed = _Extractor()
    with pytest.raises(BatchError, match=message):
        batch.resume(job, _approval(frozen), runner=resumed, workers=1)
    assert not resumed.calls
    assert not JobStore(job).read_state().outputs_ready


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        ("missing_model_record", "Missing model record"),
        ("changed_model_record", "Model record differs from reservation"),
        ("changed_index", "Cannot verify model recording artifacts"),
        ("missing_capture", "Missing captured input"),
    ],
)
def test_unit_does_not_seal_incomplete_attempt_data(tmp_path, tamper, message):
    source_csv, job = _inputs(tmp_path, (("Independent", ""),))
    quote = "We are overweight US large-cap equities in this model portfolio."
    (tmp_path / "Independent.md").write_text(quote + "\n", encoding="utf-8")
    frozen = batch.plan(source_csv, job, outputs=("reconcile",))
    approval = _approval(frozen)
    stages = []

    def runner(command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "chunk_id" in inputs:
            stages.append("analyze")
            payload = {"summary": "Illustrative positioning.", "candidates": [{
                "source_id": inputs["source_id"], "chunk_id": inputs["chunk_id"], "view": "O",
                "sub_asset_raw": "US Large Cap", "sub_asset_class": "US Large Cap", "taxonomy_match": "exact",
                "call_language": "explicit_stance", "evidence_kind": "prose", "evidence_quote": quote,
                "locator": inputs["chunk_id"], "reasoning": "The note names the allocation.",
            }]}
        else:
            stages.append("checker")
            [analyze] = job.glob("work/units/*/*/model-records/attempt-*.json")
            if tamper == "missing_model_record":
                analyze.unlink()
            elif tamper == "changed_model_record":
                record = json.loads(analyze.read_text(encoding="utf-8"))
                record["raw_stdout"] = "Damaged response."
                analyze.write_text(json.dumps(record), encoding="utf-8")
            elif tamper == "changed_index":
                index = analyze.with_name("index.json")
                data = json.loads(index.read_text(encoding="utf-8"))
                data["attempts"][0]["status"] = "parse_error"
                index.write_text(json.dumps(data), encoding="utf-8")
            else:
                [capture] = job.glob("work/units/*/*/inputs/*/document.md")
                capture.unlink()
            [candidate] = inputs["candidates"]
            payload = {"verdicts": [{"index": candidate["index"], "supports_view": "pass",
                                      "forward_looking": "pass", "asset_match": "pass",
                                      "evidence_strength": "decisive"}]}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    with pytest.raises(BatchError, match=message):
        batch.start(job, approval, runner=runner, workers=1)
    store = JobStore(job)
    assert stages == ["analyze", "checker"]
    assert [call.status for call in read_calls(store)] == ["success", "success"]
    assert not list(job.glob("checkpoints/units/*.json"))
    assert not (job / "reconciled/results.json").exists()
    assert store.read_state().status == "failed" and not store.read_state().outputs_ready
    with pytest.raises(BatchError, match=message):
        batch.status(job)
    resumed = _Extractor()
    with pytest.raises(BatchError, match=message):
        batch.resume(job, approval, runner=resumed, workers=1)
    assert not resumed.calls
    assert not store.read_state().outputs_ready


def test_unit_seals_zero_calls_repairs_and_recorded_source_failure(tmp_path, monkeypatch):
    source_csv, job = _inputs(tmp_path, (("Blank", ""), ("Repaired", ""), ("Failed", "")))
    (tmp_path / "Blank.md").write_text("\n", encoding="utf-8")
    frozen = batch.plan(source_csv, job, outputs=("reconcile",))
    blank, repaired, failed = (source.source_id for source in frozen.manifest.sources)
    create_snapshot = run.create_snapshot

    def snapshot(source, work_dir, **settings):
        captured = create_snapshot(source, work_dir, **settings)
        if source.source_id == blank:
            (captured.snapshot_text_path.parent / "chunks.json").write_text("[]", encoding="utf-8")
            return replace(captured, chunks=[])
        return captured

    monkeypatch.setattr(run, "create_snapshot", snapshot)
    dispatched = []

    def runner(command, prompt):
        if "## Machine-readable inputs\n" in prompt:
            inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        else:
            inputs = json.loads(prompt.rsplit("\n\n", 1)[1])["original_inputs"]
        source_id = inputs["source_id"]
        dispatched.append(source_id)
        if source_id == failed:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="synthetic engine failure")
        assert source_id == repaired
        output = "unparseable response" if dispatched.count(repaired) == 1 else '{"summary": "", "candidates": []}'
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    completed = batch.start(job, _approval(frozen), runner=runner, workers=1)
    assert completed == batch.status(job)
    assert completed.state.status == "partially_failed" and completed.state.outputs_ready
    assert [(item.source_id, item.status) for item in completed.sources] == [
        (blank, "completed"), (repaired, "completed"), (failed, "failed"),
    ]
    assert dispatched == [repaired, repaired, failed]
    assert [item.status for item in read_calls(JobStore(job))] == ["parse_error", "success", "engine_error"]
    blank_attempt = completed.attempts[0]
    work = job / "work/units" / blank_attempt.unit_id / blank_attempt.attempt_id
    index_path = work / "model-records/index.json"
    assert json.loads(index_path.read_text(encoding="utf-8"))["attempts"] == []


def test_source_id_model_records_has_separate_recording_and_snapshot_directories(tmp_path):
    source_csv, job = _inputs(tmp_path, (("Records", ""),), firm="Model")
    frozen = batch.plan(source_csv, job, outputs=("reconcile",))
    runner = _Extractor()

    completed = batch.start(job, _approval(frozen), runner=runner, workers=1)

    assert completed.state.outputs_ready and completed == batch.status(job)
    assert runner.source_ids == ["model-records"]
    attempt = completed.attempts[0]
    root = Path("work/units") / attempt.unit_id / attempt.attempt_id
    [call] = read_calls(JobStore(job))
    assert Path(call.record_path).parent == root / "model-records"
    engine_source = root / "engine/work" / attempt.attempt_id / "model-records"
    assert (job / engine_source / "chunks.json").is_file()
    assert (job / engine_source / "ingest_meta.json").is_file()
    assert (job / call.record_path).is_file()


@pytest.mark.parametrize("sealed, index_optional, accepted", [
    (False, False, True),  # an unsealed attempt may stop before its first call
    (True, False, False),  # a sealed unit needs its recording index
    (True, True, True),  # a reconciliation that made no near-leaf call opens no index
])
def test_sealed_attempt_without_calls_needs_an_index_unless_reconciliation_allows_it(
    tmp_path, sealed, index_optional, accepted,
):
    store = JobStore(tmp_path / "job")
    root = Path("work/attempt")
    store.path(root / "model-records").mkdir(parents=True)

    def verify():
        return verify_recordings(store, root, (), sealed=sealed, label="synthetic attempt",
                                 check=lambda record: None, index_optional_without_calls=index_optional)

    if accepted:
        assert verify() == {}
    else:
        with pytest.raises(BatchError, match="Cannot verify model recording artifacts for synthetic attempt"):
            verify()
