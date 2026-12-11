import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pypdfium2
import pytest

from marketsrecon import batch, batch_plan, ingest, run
from marketsrecon.batch_cli import main as batch_cli
from marketsrecon.batch_plan import BatchError, FrozenFile, GroupBinding, ModelSettings, ResolvedGroup
from marketsrecon.batch_store import JobBusy, JobStore
from marketsrecon.recording import content_hash, jsonable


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
    assert plan.settings.pipeline_options()["analyze_prompt"] == run.QUALIFIER_REVISED_ANALYZE_PROMPT
    assert plan == batch.status(tmp_path / "job").plan

    monkeypatch.setattr(run, "DEFAULT_ANALYZE_CODEX_MODEL", "different-model")
    monkeypatch.setattr(ingest, "DEFAULT_TEXT_LAYOUT", ingest.PARAGRAPH_TEXT_LAYOUT)
    plan.verify()
    assert plan.settings.pipeline_options()["model"] != run.DEFAULT_ANALYZE_CODEX_MODEL
    assert plan.settings.pipeline_options()["text_layout"] != ingest.DEFAULT_TEXT_LAYOUT


def _sources(tmp_path: Path, count: int) -> Path:
    rows = "".join(
        f"Example Firm,,Note {index},https://example.test/{index},text/report.md,,\n" for index in range(count)
    )
    return _source_csv(tmp_path, rows)


def test_new_plan_without_overrides_freezes_the_production_profile(tmp_path):
    plan = batch.plan(_sources(tmp_path, 9), tmp_path / "job")
    settings = plan.settings

    assert plan.schema_version == batch_plan.PLAN_VERSION == 2
    assert settings.analyze == ModelSettings("codex", "gpt-6.2-sol", "high")
    assert settings.checker == ModelSettings("claude", "claude-opus-5-5", "high")
    assert settings.arbiter == ModelSettings("claude", "claude-sonnet-5-5", "high")
    assert settings.quote_visual == ModelSettings("claude", "claude-haiku-5-5", "high")
    assert settings.evidence == ModelSettings("codex", "gpt-6.1-terra", "high")
    assert settings.checker_context is False
    assert settings.evidence_gate is True
    assert (settings.text_layout, settings.text_target_chars, settings.text_max_chars) == (
        "whole_document", 30_000, 40_000,
    )
    assert settings.analyze_prompt == "prompts/analyze_qualifiers_revised.md"
    assert Path(settings.analyze_prompt).name in run._QUALIFIER_ANALYZE_PROMPT_NAMES
    assert run.QUALIFIER_VISUAL_PAGE_BUDGET == 5
    assert settings.reconcile == ModelSettings("codex", "gpt-6.2-sol", "medium")
    assert (settings.reconcile_use_model, settings.reconcile_near_leaf, settings.reconcile_qualifier_mode) == (
        True, True, True,
    )
    # Two passes of ceil(9 / 4) near-leaf requests, each with up to two repairs.
    assert plan.reconcile_call_allowance == 2 * (1 + 2) * 3 == 18
    # One whole-document chunk per short source, 20 calls each.
    assert plan.proposed_call_limit == 9 * 20 + 18
    assert plan.outputs == ("reconcile", "export") and plan.export_stem == "output-client"
    assert plan.settings.pipeline_options() == {
        "checker_context": False, "evidence_gate": True, "text_layout": "whole_document",
        "analyze_prompt": run.QUALIFIER_REVISED_ANALYZE_PROMPT,
        "engine": "codex", "model": "gpt-6.2-sol", "effort": "high",
        "checker_engine": "claude", "checker_model": "claude-opus-5-5", "checker_effort": "high",
        "arbiter_engine": "claude", "arbiter_model": "claude-sonnet-5-5", "arbiter_effort": "high",
        "quote_visual_engine": "claude", "quote_visual_model": "claude-haiku-5-5", "quote_visual_effort": "high",
        "evidence_engine": "codex", "evidence_model": "gpt-6.1-terra", "evidence_effort": "high",
    }


@pytest.mark.parametrize(("count", "requests"), [(1, 1), (4, 1), (5, 2), (105, 27)])
def test_reconcile_call_allowance_scales_with_sources(tmp_path, count, requests):
    manifest = batch_plan.freeze_manifest(_sources(tmp_path, count))
    settings = batch_plan.default_extraction_settings()
    assert batch_plan.reconcile_call_allowance(manifest, settings) == 6 * requests
    without_model = replace(settings, reconcile_use_model=False)
    assert batch_plan.reconcile_call_allowance(manifest, without_model) == 0
    assert batch_plan.reconcile_call_allowance(manifest, replace(settings, reconcile_near_leaf=False)) == 0


def test_proposed_call_limit_counts_text_chunks_and_keeps_unreadable_pdf(tmp_path):
    source_csv = _source_csv(tmp_path)
    paragraph = "A synthetic paragraph about example markets. " * 50 + "\n\n"
    (source_csv.parent / "text" / "report.md").write_text(paragraph * 25, encoding="utf-8")
    (source,) = batch_plan.freeze_manifest(source_csv).sources

    assert batch_plan.source_chunk_count(source, ingest.WHOLE_DOCUMENT_TEXT_LAYOUT) == 2
    manifest = batch_plan.freeze_manifest(source_csv)
    assert batch_plan.proposed_call_limit(manifest, 1, 6) == 1 + 20 * (2 + 1) + 6


@pytest.mark.parametrize(("pages", "bound"), [(1, 1), (8, 4), (9, 5)])
def test_proposed_call_limit_covers_separate_runs_and_full_pdf_chunks(tmp_path, pages, bound):
    source_csv = _source_csv(tmp_path)
    path = source_csv.parent / "pdf" / "report.pdf"
    with pypdfium2.PdfDocument.new() as document:
        for _ in range(pages):
            document.new_page(612, 792).close()
        document.save(path)

    manifest = batch_plan.freeze_manifest(source_csv)
    proposal = batch_plan.proposed_call_limit(manifest, 1, 6)
    assert proposal == 1 + 20 * (1 + bound) + 6
    alternating = tuple(range(1, pages + 1, 2))
    assert len(ingest._flagged_pdf_chunks(path, alternating)) == bound
    consecutive = tuple(range(1, pages + 1))
    assert len(ingest._flagged_pdf_chunks(path, consecutive)) <= bound


def test_plan_command_shows_every_effective_setting(tmp_path, capsys):
    assert batch_cli(["plan", "--sources", str(_sources(tmp_path, 2)), "--job-dir", str(tmp_path / "job")]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["schema_version"] == 2
    assert shown["reconcile_call_allowance"] == 6
    assert shown["proposed_call_limit"] == 2 * 20 + 6
    assert shown["settings"] == {
        "analyze": {"engine": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        "checker": {"engine": "claude", "model": "claude-opus-5-5", "effort": "high"},
        "arbiter": {"engine": "claude", "model": "claude-sonnet-5-5", "effort": "high"},
        "quote_visual": {"engine": "claude", "model": "claude-haiku-5-5", "effort": "high"},
        "evidence": {"engine": "codex", "model": "gpt-6.1-terra", "effort": "high"},
        "checker_context": False,
        "evidence_gate": True,
        "text_layout": "whole_document",
        "text_target_chars": 30_000,
        "text_max_chars": 40_000,
        "analyze_prompt": "prompts/analyze_qualifiers_revised.md",
        "reconcile": {"engine": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
        "reconcile_use_model": True,
        "reconcile_near_leaf": True,
        "reconcile_qualifier_mode": True,
    }


def test_explicit_reconcile_overrides_are_frozen_and_validated(tmp_path):
    defaults = batch_plan.default_extraction_settings()
    override = replace(
        defaults, reconcile=ModelSettings("claude", "claude-opus-5-5", "high"), reconcile_near_leaf=False,
    )
    plan = batch.plan(_sources(tmp_path, 2), tmp_path / "job", settings=override)
    assert plan.settings.reconcile == ModelSettings("claude", "claude-opus-5-5", "high")
    assert plan.settings.reconcile_near_leaf is False
    assert plan.reconcile_call_allowance == 0
    assert plan == batch.status(tmp_path / "job").plan

    manifest = plan.manifest
    for bad in (
        replace(defaults, reconcile=ModelSettings("codex", "unlisted-model", "medium")),
        replace(defaults, reconcile=ModelSettings("codex", "gpt-6.2-sol", "minimal")),
        replace(defaults, reconcile=ModelSettings("other", "gpt-6.2-sol", "medium")),
    ):
        with pytest.raises(BatchError, match="model settings cannot be honored"):
            batch_plan.build_plan("1" * 32, manifest, settings=bad)
    with pytest.raises(BatchError, match="switches must be boolean"):
        batch_plan.build_plan("1" * 32, manifest, settings=replace(defaults, reconcile_qualifier_mode=1))
    with pytest.raises(BatchError, match="call allowance"):
        replace(plan, reconcile_call_allowance=plan.reconcile_call_allowance + 1).verify()


@pytest.mark.parametrize("sizes", [(60_000, 80_000), (30_000, 30_000), (30_000.0, 40_000)])
def test_plan_refuses_text_sizes_the_engine_cannot_honor(tmp_path, sizes):
    plan = batch.plan(_sources(tmp_path, 1), tmp_path / "job")
    target, maximum = sizes
    bad = replace(plan, settings=replace(plan.settings, text_target_chars=target, text_max_chars=maximum))
    with pytest.raises(BatchError, match="Frozen text sizes cannot be honored"):
        bad.verify()


def test_plans_frozen_by_an_earlier_engine_fail_explicitly(tmp_path):
    store = JobStore(tmp_path / "job")
    plan = batch.plan(_sources(tmp_path, 2), store.root)
    payload = jsonable(plan)
    settings = payload["settings"]
    for field in ("text_target_chars", "text_max_chars", "reconcile", "reconcile_use_model",
                  "reconcile_near_leaf", "reconcile_qualifier_mode"):
        del settings[field]
    settings["text_layout"] = "fixed_width"
    settings["analyze_prompt"] = "prompts/analyze_chunk.md"
    del payload["reconcile_call_allowance"]
    payload.update(schema_version=1, reconcile_mode="exact")
    envelope_path = store.path("plan.json")
    envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
    envelope.update(sha256=content_hash(payload), payload=payload)
    envelope_path.write_text(json.dumps(envelope), encoding="utf-8")
    state_path = store.path("job.json")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    # A finished earlier job: summary planning would otherwise read its plan too.
    state["payload"].update(plan_sha256=content_hash(payload), status="completed", outputs_ready=True)
    state["sha256"] = content_hash(state["payload"])
    state_path.write_text(json.dumps(state), encoding="utf-8")

    def never_called(command, prompt):
        pytest.fail("A plan frozen by an earlier engine dispatched a model call")

    message = "frozen by an earlier engine version [(]plan version 1[)]"
    approval = batch.BatchAuthorization(plan.job_id, content_hash(payload), 100)
    with pytest.raises(BatchError, match=message):
        batch_plan.BatchPlan.from_payload(payload)
    with pytest.raises(BatchError, match=message):
        store.read_plan()
    with pytest.raises(BatchError, match=message):
        batch.status(store.root)
    for operation in (batch.start, batch.resume):
        with pytest.raises(BatchError, match=message):
            operation(store.root, approval, runner=never_called, workers=1)
    with pytest.raises(BatchError, match=message):
        batch.plan_summary(store.root, "digest-check")
    with pytest.raises(BatchError, match="Freeze a new plan in a new job directory"):
        batch.status(store.root)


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
