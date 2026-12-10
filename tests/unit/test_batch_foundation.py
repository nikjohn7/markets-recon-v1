import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from marketsrecon import batch, batch_plan, ingest, run
from marketsrecon.batch_plan import BatchError, FrozenFile, GroupBinding, ResolvedGroup
from marketsrecon.batch_store import JobBusy, JobStore


def _source_csv(tmp_path: Path, rows: str = "") -> Path:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "text").mkdir()
    (inputs / "pdf").mkdir()
    (inputs / "text" / "report.md").write_text("A synthetic research note.", encoding="utf-8")
    (inputs / "pdf" / "report.pdf").write_bytes(b"synthetic paired file bytes")
    source_csv = inputs / "sources.csv"
    source_csv.write_text(
        "Entity Name,Published At,Title,External Link,Local File,pdf_file,group\n"
        + (rows or "Example Firm,,First Note,https://example.test/note,text/report.md,pdf/report.pdf,\n"),
        encoding="utf-8",
    )
    return source_csv


def test_plan_freezes_relative_inputs_and_effective_engine_settings(tmp_path, monkeypatch):
    source_csv = _source_csv(tmp_path)
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)

    plan = batch.plan(source_csv, tmp_path / "job")

    assert Path.cwd() == other_dir.resolve()
    assert plan.manifest.sources[0].local_file.path == source_csv.parent.resolve() / "text/report.md"
    assert plan.manifest.sources[0].pdf_file.path == source_csv.parent.resolve() / "pdf/report.pdf"
    assert plan.manifest.sources[0].url == "https://example.test/note"
    assert plan.settings.analyze.model == run.DEFAULT_ANALYZE_CODEX_MODEL
    assert plan.settings.text_layout == ingest.DEFAULT_TEXT_LAYOUT
    assert plan.settings.pipeline_options()["analyze_prompt"] == run.ANALYZE_PROMPT
    assert plan == batch.status(tmp_path / "job").plan

    monkeypatch.setattr(run, "DEFAULT_ANALYZE_CODEX_MODEL", "different-model")
    monkeypatch.setattr(ingest, "DEFAULT_TEXT_LAYOUT", ingest.PARAGRAPH_TEXT_LAYOUT)
    plan.verify()
    assert plan.settings.pipeline_options()["model"] != run.DEFAULT_ANALYZE_CODEX_MODEL
    assert plan.settings.pipeline_options()["text_layout"] != ingest.DEFAULT_TEXT_LAYOUT


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ("Example Firm,,First Note,https://example.test/note,,,\n", "local_file requires"),
        ("Example Firm,,First Note,,text/report.md,pdf/missing.pdf,\n", "Cannot capture input file"),
        ("Example Firm,,,,text/report.md,,\n", "valid firm and source title"),
        (
            "Example Firm,,First Note,,text/report.md,,\n"
            "example-firm,,first-note,,text/report.md,,\n",
            "Duplicate source identity",
        ),
    ],
)
def test_manifest_rejects_invalid_local_source_rows(tmp_path, rows, message):
    with pytest.raises(BatchError, match=message):
        batch_plan.freeze_manifest(_source_csv(tmp_path, rows))


def test_units_keep_manifest_order_and_require_agreement_with_notes(tmp_path):
    manifest = batch_plan.freeze_manifest(_source_csv(
        tmp_path,
        "Example Firm,,First Note,,text/report.md,,outlook\n"
        "Example Firm,,Second Note,,text/report.md,,\n"
        "Example Firm,,Third Note,,text/report.md,,outlook\n",
    ))
    first, second, third = (source.source_id for source in manifest.sources)
    assert [unit.source_ids for unit in batch_plan.build_units(manifest)] == [(first, third), (second,)]

    notes = tmp_path / "notes.txt"
    notes.write_text("Read the first and third notes together.", encoding="utf-8")
    binding = GroupBinding(
        FrozenFile.capture(notes), "1" * 64, "2" * 64,
        (ResolvedGroup("group-1", (third, first)),),
    )
    assert [unit.source_ids for unit in batch_plan.build_units(manifest, binding)] == [(first, third), (second,)]
    disagreement = replace(binding, groups=(ResolvedGroup("group-1", (second, first)),))
    with pytest.raises(BatchError, match="memberships disagree"):
        batch_plan.build_units(manifest, disagreement)


def test_frozen_plan_detects_changes_to_inputs_settings_and_receipt(tmp_path):
    store = JobStore(tmp_path / "job")
    plan = batch.plan(_source_csv(tmp_path), store.root)

    bad = replace(plan, settings=replace(plan.settings, text_layout="unsupported"))
    with pytest.raises(BatchError, match="text layout"):
        bad.verify()
    bad = replace(plan, implementation=())
    with pytest.raises(BatchError, match="code, prompts, taxonomy or schema changed"):
        bad.verify()

    plan.manifest.sources[0].local_file.path.write_text("Changed input.", encoding="utf-8")
    with pytest.raises(BatchError, match="Frozen input changed"):
        store.read_plan().verify()

    frozen = store.path("plan.json")
    envelope = json.loads(frozen.read_text(encoding="utf-8"))
    envelope["payload"]["proposed_call_limit"] += 1
    frozen.write_text(json.dumps(envelope), encoding="utf-8")
    with pytest.raises(BatchError, match="checksum"):
        store.read_plan()


def test_one_writer_and_durable_attempts_and_artifacts(tmp_path):
    store = JobStore(tmp_path / "job")

    def try_write():
        with store.writer():
            pytest.fail("second writer obtained the job lock")

    with store.writer() as writer:
        state = writer.initialize()
        with ThreadPoolExecutor() as pool:
            with pytest.raises(JobBusy):
                pool.submit(try_write).result()
        attempt = writer.begin_attempt("unit", "1" * 64, unit_id="unit-0001")
        assert store.attempts() == (attempt,)
        assert state == store.read_state()
        writer.finish_attempt(attempt.attempt_id, "completed")
        writer.path("artifact.csv").write_text("column\nvalue\n", encoding="utf-8")
        receipt = writer.seal_receipt(
            "receipt.json", kind="unit", binding_sha256=attempt.binding_sha256,
            artifacts=("artifact.csv",), details={"attempt_id": attempt.attempt_id},
        )

    assert store.read_attempt(attempt.attempt_id).status == "completed"
    with pytest.raises(BatchError, match="active job writer"):
        writer.begin_attempt("unit", "1" * 64)
    with pytest.raises(BatchError, match="binding"):
        store.read_receipt("receipt.json", kind="unit", binding_sha256="2" * 64)
    assert receipt == store.read_receipt(
        "receipt.json", kind="unit", binding_sha256=attempt.binding_sha256, required=("artifact.csv",),
    )
    store.path("artifact.csv").write_text("changed artifact", encoding="utf-8")
    with pytest.raises(BatchError, match="does not match"):
        store.read_receipt("receipt.json", kind="unit", binding_sha256=attempt.binding_sha256)
    with store.writer() as next_writer:
        assert next_writer.initialize() == state


def test_rejects_job_paths_inside_checkout_and_artifacts_outside_job(tmp_path):
    with pytest.raises(BatchError, match="outside the project checkout"):
        JobStore(Path(__file__).resolve().parents[2] / "job")

    store = JobStore(tmp_path / "job")
    with store.writer() as writer:
        with pytest.raises(BatchError, match="inside the job directory"):
            writer.path("../outside")
        writer.path("redirect").symlink_to(tmp_path)
        with pytest.raises(BatchError, match="symbolic link"):
            writer.path("redirect/other.json")
