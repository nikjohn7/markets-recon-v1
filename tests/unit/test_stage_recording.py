"""Exercise the real stage callers and adapter with synthetic documents only."""
import hashlib
import json
import subprocess
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from marketsrecon import llm, preflight, reconcile, results as rc, run, sharedevidence, summarize
from marketsrecon.csvio import write_csv
from marketsrecon.recording import RecordingContext, RecordingError, jsonable
from marketsrecon.schemas import CandidateCall, SourceInfo
from marketsrecon.taxonomy import load_taxonomy
from tests.results_support import SyntheticBuilder
from tests.unit.test_run import _echoed_candidate, _ingested_md, _md_source, _passing_verdicts
from tests.unit.test_reconcile import _row, _nl_row


QUOTE = "We are overweight US Equities, Emerging Markets Equities, UK Equities and Japan Equities in our portfolio over the coming year."


def _invoke(stage, root, runner, context):
    source = _md_source("s1", "Synthetic", "Synthetic outlook")
    ingested = _ingested_md(source, root / "work", QUOTE)
    candidate = CandidateCall.from_mapping(_echoed_candidate("s1", "char:0-2000", "US Equities", QUOTE, "char:0-2000"))
    kwargs = dict(engine="claude", model="fable", effort="high", runner=runner, context=context)
    if stage == "analyze":
        return run.analyze_source(ingested, root / "work", taxonomy_block="US Equities", brain_text="", **kwargs)
    if stage == "checker":
        return run._check_candidates(source, [candidate], **kwargs)
    if stage == "arbiter":
        return run._make_arbiter("", **kwargs)([SimpleNamespace(candidate=candidate)])
    if stage == "visual_verifier":
        native = root / "synthetic.pdf"
        native.write_bytes(b"%PDF synthetic fake runner input")
        return run._make_quote_visual_verifier(**kwargs)(candidate, SourceInfo("s1", "Synthetic", "", "Synthetic outlook", ""), native)
    if stage == "group_resolver":
        return run._resolve_groups([source, _md_source("s2", "Synthetic", "Second")], "group these", **kwargs)
    if stage == "shared_evidence":
        members = tuple(sharedevidence.Member(i, leaf, "O", "stance", "stated", "Equities", "Equities") for i, leaf in enumerate(["US Equities", "Emerging Markets Equities"]))
        return sharedevidence.judge_groups([sharedevidence.EvidenceGroup(0, "Synthetic", "Synthetic outlook", QUOTE, members, "s1")], **kwargs)
    if stage == "preflight_content":
        record = preflight.PreflightRecord("s1", "Synthetic", "Synthetic outlook", "", "ok", "md")
        return preflight.run_content_check([record], {"s1": QUOTE}, **kwargs)
    if stage == "reconcile_scope":
        return reconcile.scope_verdicts([[_row(source="A"), _row(source="B", view="U")]], **kwargs)
    if stage == "reconcile_nearleaf":
        rows = [_nl_row("Synthetic", leaf, "O", "Synthetic outlook") for leaf in ["US Treasuries", "Intermediate US Treasuries"]]
        taxonomy = load_taxonomy()
        clusters = reconcile.build_clusters(rows, reconcile.generate_candidates(rows, taxonomy), taxonomy)
        return reconcile.nearleaf_verdicts(clusters, **kwargs)
    if stage == "digest":
        doc = SyntheticBuilder().document("test", "Synthetic", pdf=False)
        memory = root / "memory.md"
        chunks = root / "chunks.json"
        memory.write_text("ledger")
        chunks.write_text("[]")
        return summarize.digest_source(summarize.RunSource(doc, ingested.native_source_path, memory, chunks, ()), **kwargs)
    if stage == "firm_page":
        return summarize.write_firm_page("Synthetic", [], [], [], **kwargs)
    raise AssertionError(stage)


RESPONSES = {
    "analyze": {"summary": "stance", "candidates": [_echoed_candidate("s1", "char:0-2000", "US Equities", QUOTE, "char:0-2000")]},
    "checker": json.loads(_passing_verdicts(1)),
    "arbiter": {"winning_index": 0, "reasoning": "specific"},
    "visual_verifier": {"judgment": "present_verbatim"},
    "group_resolver": {"groups": [{"source_ids": ["s1", "s2"], "note": "paired"}]},
    "shared_evidence": {"groups": [{"group_id": 0, "keep": [0], "reason": "direct"}]},
    "preflight_content": {"verdicts": [{"index": 0, "verdict": "looks_right", "reason": "matches"}]},
    "reconcile_scope": {"groups": [{"group_id": 0, "verdict": "same_claim", "reason": "The same dial."}]},
    "reconcile_nearleaf": {"clusters": [{"cluster_id": 0, "groups": [{"member_row_ids": [0, 1], "relationship": "same_claim", "canonical_leaf": "US Treasuries", "reason": "same"}]}]},
    "digest": {"firm": "Synthetic", "document_title": "Synthetic outlook", "date": "", "url": "", "themes": [], "stances": []},
    "firm_page": "# Synthetic\n\n## Sources\n- Synthetic outlook\n",
}


@pytest.mark.parametrize("stage", RESPONSES)
@pytest.mark.parametrize("mode", ["repair", "nonzero", "timeout"])
def test_every_stage_records_every_attempt(stage, mode, tmp_path):
    context = RecordingContext("stages", tmp_path / "records", stage)
    calls = []
    response = RESPONSES[stage]
    response = response if isinstance(response, str) else json.dumps(response)

    def runner(command, prompt):
        calls.append(prompt)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(command, 1, output="partial", stderr="timeout")
        if mode == "nonzero":
            return subprocess.CompletedProcess(command, 9, "partial", "failure")
        return subprocess.CompletedProcess(command, 0, "bad" if len(calls) == 1 else response, "")

    try:
        _invoke(stage, tmp_path, runner, context)
    except (RuntimeError, subprocess.TimeoutExpired):
        pass  # Some stage callers fail closed; others propagate the recorded error.
    index = json.loads((context.record_dir / "index.json").read_text())
    assert index["record_count"] == len(calls) == (2 if mode == "repair" else 1)
    records = [json.loads((context.record_dir / item["file"]).read_text()) for item in index["attempts"]]
    assert {r["stage"] for r in records} == {stage}
    assert [r["status"] for r in records] == ({"repair": ["parse_error", "success"], "nonzero": ["engine_error"], "timeout": ["timeout"]}[mode])
    assert all(r["usage"] is None for r in records)
    if mode == "repair":
        import importlib

        module, name = records[-1]["parser"].rsplit(".", 1)
        parser = getattr(importlib.import_module(module), name)
        assert jsonable(parser(records[-1]["response_text"])) == records[-1]["parsed_payload"]


def test_firm_page_reports_markdown_error_when_repairs_are_exhausted(tmp_path):
    context = RecordingContext("stages", tmp_path / "records", "firm_page")
    responses = iter(["missing heading", "still missing heading", "# Synthetic"])

    def runner(command, prompt):
        return subprocess.CompletedProcess(command, 0, next(responses), "")

    with pytest.raises(llm.LLMParseError) as error:
        _invoke("firm_page", tmp_path, runner, context)

    records = [json.loads(path.read_text()) for path in error.value.record_paths]
    assert [record["attempt"] for record in records] == [1, 2, 3]
    assert all(record["status"] == "parse_error" for record in records)
    detail = "firm page must contain a `## Sources` section"
    assert str(error.value) == f"invalid LLM Markdown after repair attempts: {detail}"


def test_multisource_grouping_shared_gate_index_and_source_artifacts(tmp_path):
    sources = [_md_source(sid, "Synthetic", "Synthetic " + sid) for sid in ["s1", "s2"]]
    calls = []

    def runner(command, prompt):
        inputs = json.loads(prompt.split("## Machine-readable inputs\n", 1)[1])
        if "sources" in inputs:
            stage, payload = "group_resolver", RESPONSES["group_resolver"]
        elif "chunk_id" in inputs:
            stage = "analyze"
            payload = {"summary": "stances", "candidates": [_echoed_candidate(inputs["source_id"], inputs["chunk_id"], leaf, QUOTE, "char:0-2000") for leaf in (["US Equities", "Emerging Markets Equities"] if inputs["source_id"] == "s1" else ["UK Equities", "Japan Equities"])]}
        elif "candidates" in inputs:
            stage, payload = "checker", json.loads(_passing_verdicts(2))
        elif "groups" in inputs:
            stage = "shared_evidence"
            payload = {"groups": [{"group_id": g["group_id"], "keep": [m["row_id"] for m in g["candidates"]], "reason": "both explicit"} for g in inputs["groups"]]}
        else:
            raise AssertionError(inputs)
        calls.append((stage, inputs))
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    with patch("marketsrecon.run.create_snapshot", side_effect=lambda source, work: _ingested_md(source, work, QUOTE)):
        _, failures, run_dir = run.run_pipeline(sources=sources, run_id="multi", engine="claude", model="fable", effort="high", runner=runner, group_notes_text="pair these", evidence_gate=True, out_root=tmp_path)
    assert not failures
    records_dir = tmp_path / "work" / "multi" / "model-records"
    index = json.loads((records_dir / "index.json").read_text())
    assert index["record_count"] == len(calls) == 6
    assert Counter(item["stage"] for item in index["attempts"]) == Counter(stage for stage, _ in calls)
    assert Counter((item["stage"], item["source_id"]) for item in index["attempts"] if item["stage"] in {"analyze", "checker"}) == Counter((stage, sid) for stage in ["analyze", "checker"] for sid in ["s1", "s2"])
    for item in index["attempts"]:
        record = json.loads((records_dir / item["file"]).read_text())
        assert record["status"] == "success"
        if record["stage"] == "shared_evidence":
            assert set(record["upstream_lineage"]) == {"s1", "s2"}
    manifest = (run_dir / "manifest.md").read_text()
    assert f"record directory: {records_dir}" in manifest
    assert "record count: 6" in manifest
    for sid in ["s1", "s2"]:
        source_dir = records_dir.parent / sid
        assert (source_dir / "memory.md").exists()
        candidates = json.loads((source_dir / "candidates" / "chunk-0.json").read_text())
        assert len(candidates["candidates"]) == 2
        assert len(json.loads((source_dir / "checker-verdicts.json").read_text())["verdicts"]) == 2


def _related_leaf_rows():
    return [_nl_row("Synthetic", "US Treasuries", "O", "A"), _nl_row("Synthetic", "Intermediate US Treasuries", "O", "B")]


def _nearleaf_runner(command, prompt):
    return subprocess.CompletedProcess(command, 0, json.dumps(RESPONSES["reconcile_nearleaf"]), "")


def test_exact_conflict_rule_records_no_model_attempt(tmp_path):
    rows = [_row(source="A"), _row(source="B", view="U")]
    source = write_csv(tmp_path / "input.csv", reconcile.OUTPUT_COLUMNS, [r.raw for r in rows], spreadsheet_safe=False)
    context = RecordingContext("reconcile", tmp_path / "work" / "model-records", "reconcile", input_files=(source,))
    result = reconcile.run_reconcile([source], context=context, runner=lambda *_: pytest.fail("no model call"))
    assert [row["View"] for row in result.output_rows] == ["UNCERTAIN"]
    assert not (tmp_path / "work" / "model-records" / "index.json").exists()


def test_independent_reconcile_recording_and_provenance(tmp_path):
    rows = _related_leaf_rows()
    source = write_csv(tmp_path / "input.csv", reconcile.OUTPUT_COLUMNS, [r.raw for r in rows], spreadsheet_safe=False)
    context = RecordingContext("reconcile", tmp_path / "work" / "model-records", "reconcile", input_files=(source,))

    result = reconcile.run_reconcile([source], context=context, runner=_nearleaf_runner, near_leaf=True)
    assert len(result.output_rows) == 1
    written = reconcile.write_outputs(result, tmp_path / "out", [source])
    report = written["summary"].read_text()
    assert "## Provenance" in report and "record count: 1" in report
    provenance_section = report.split("## Provenance", 1)[1].split("## Model-call records", 1)[0]
    assert str(source.resolve()) not in provenance_section
    assert hashlib.sha256(source.read_bytes()).hexdigest() in provenance_section


@pytest.mark.parametrize("current_directory", [False, True])
def test_independent_summarize_records_and_stage_provenance(tmp_path, monkeypatch, current_directory):
    run_dir = tmp_path / "synthetic"
    build = SyntheticBuilder()
    doc = build.document("test", "Synthetic", pdf=False)
    build.result(doc.firm, "US Equities", "O", [build.call(doc, "US Equities", "O", QUOTE,
        match_basis="unverified", outcome="no_pdf", found=())])
    results_path = tmp_path / "results.json"
    results_path.write_text(rc.dumps(build.finish()))
    run_dir.mkdir()
    source_dir = tmp_path / "work" / "synthetic" / doc.source_id
    source_dir.mkdir(parents=True)
    native = source_dir / "native.md"
    native.write_text("test source")
    memory = source_dir / "memory.md"
    chunks = source_dir / "chunks.json"
    memory.write_text("# Synthetic - Synthetic outlook  (s1)\n")
    chunks.write_text(json.dumps([{"source_path": str(native)}]))
    digest_hashes = {hashlib.sha256(path.read_bytes()).hexdigest() for path in (results_path, memory, chunks, native)}
    stages = []

    def runner(command, prompt):
        inputs = json.loads(prompt.split("## Machine-readable inputs\n", 1)[1])
        stage = "digest" if "source_id" in inputs else "firm_page"
        stages.append(stage)
        if stage == "digest":
            memory.write_text("changed after capture")
        value = RESPONSES[stage]
        return subprocess.CompletedProcess(command, 0, value if isinstance(value, str) else json.dumps(value), "")

    digests = tmp_path / "digests"
    pages = tmp_path / "pages"
    if current_directory:
        monkeypatch.chdir(run_dir)
    summarize.run_digests(Path(".") if current_directory else run_dir, results_path, digests, runner=runner)
    if current_directory:
        pages.mkdir()
        monkeypatch.chdir(pages)
    summarize.run_firmpages(digests, results_path, Path(".") if current_directory else pages, runner=runner)
    assert stages == ["digest", "firm_page"]
    for stage, directory in [("digest", digests), ("firm_page", pages)]:
        report = (directory / "provenance" / f"{stage}.md").read_text()
        assert "## Provenance" in report and "record count: 1" in report
        if stage == "digest":
            assert all(digest in report for digest in digest_hashes)
            assert hashlib.sha256(memory.read_bytes()).hexdigest() not in report
    assert len(list(digests.glob("*.json"))) == len(list(pages.glob("*.md"))) == 1
    summarize.bind_pages(pages, tmp_path / "binder.docx")
    assert "## Provenance" in (tmp_path / "provenance" / "bind.md").read_text()


def test_missing_context_and_recording_io_failure_do_not_degrade(tmp_path):
    groups = [[_row(source="A"), _row(source="B")]]
    with pytest.raises(ValueError, match="RecordingContext"):
        reconcile.scope_verdicts(groups, engine="claude", model="fable", effort="high", runner=lambda c, p: None)
    context = RecordingContext("broken", tmp_path / "records", "reconcile_scope")
    with patch("marketsrecon.llm.write_attempt", side_effect=RecordingError("disk full")):
        with pytest.raises(RecordingError, match="disk full"):
            reconcile.scope_verdicts(groups, context=context, engine="claude", model="fable", effort="high", runner=lambda c, p: subprocess.CompletedProcess(c, 0, json.dumps(RESPONSES["reconcile_scope"]), ""))


def test_visual_assembly_does_not_swallow_recording_failure(tmp_path):
    from marketsrecon.assemble import _visual_quote_check

    def verifier(*args):
        raise RecordingError("disk full")

    with pytest.raises(RecordingError, match="disk full"):
        _visual_quote_check(None, None, None, verifier)


def test_checker_missing_expected_document_is_visible(tmp_path):
    context = RecordingContext("missing", tmp_path / "records", "checker")
    source = _md_source("s1", "Synthetic", "Synthetic outlook")
    with pytest.raises(RecordingError, match="inputs"):
        run._check_candidates(source, [], engine="claude", model="fable", effort="high", context=context,
                              native_source_path=tmp_path / "missing.pdf", runner=lambda *args: pytest.fail("runner must not be called"))


def test_unrecordable_checker_payload_propagates(tmp_path):
    context = RecordingContext("bad", tmp_path / "records", "checker")
    calls = []
    def runner(command, prompt):
        calls.append(prompt)
        return subprocess.CompletedProcess(command, 0, "{}", "")
    with patch("marketsrecon.run.parse_verdicts", lambda _: [SimpleNamespace(index=0)]):
        with pytest.raises(RecordingError, match="parser payload"):
            _invoke("checker", tmp_path, runner, context)
    assert len(calls) == 1
    assert json.loads((context.record_dir / "index.json").read_text())["attempts"][0]["status"] == "recording_error"


def test_reconcile_default_destination_and_all_input_lineage(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    paths = [write_csv(tmp_path / "runs" / name / "output.csv", reconcile.OUTPUT_COLUMNS,
                       [row.raw], spreadsheet_safe=False)
             for name, row in zip(("first", "second"), _related_leaf_rows())]
    reconcile.run_reconcile(paths, runner=_nearleaf_runner, near_leaf=True)
    records_dir = tmp_path / "reconcile-model-records"
    index = json.loads((records_dir / "index.json").read_text())
    record = json.loads((records_dir / index["attempts"][0]["file"]).read_text())
    assert record["upstream_lineage"] == [str(path) for path in paths]
    assert set(record["input_file_hashes"]) == {str(path.resolve()) for path in paths}
    assert not (tmp_path / "work" / "first" / "model-records").exists()


@pytest.mark.parametrize("with_extras", [False, True])
def test_reconcile_supplied_context_includes_required_inputs_and_preserves_extras(tmp_path, with_extras):
    paths = [write_csv(tmp_path / name / "output.csv", reconcile.OUTPUT_COLUMNS,
                       [row.raw], spreadsheet_safe=False)
             for name, row in zip(("first", "second"), _related_leaf_rows())]
    extra = tmp_path / "extra.txt"
    extra.write_text("additional input")
    context = RecordingContext("batch", tmp_path / "records", "reconcile",
                               input_files=(extra, paths[0]) if with_extras else (),
                               upstream_lineage=("prior", str(paths[0])) if with_extras else ())
    reconcile.run_reconcile(paths, context=context, runner=_nearleaf_runner, near_leaf=True)
    index = json.loads((context.record_dir / "index.json").read_text())
    record = json.loads((context.record_dir / index["attempts"][0]["file"]).read_text())
    assert record["upstream_lineage"] == (["prior"] if with_extras else []) + list(map(str, paths))
    assert set(record["input_file_hashes"]) == {str(path.resolve()) for path in ([extra] if with_extras else []) + paths}
    assert not (tmp_path / "work" / "first" / "model-records").exists()


def test_reconcile_cli_current_directory_without_llm(tmp_path, monkeypatch):
    source = write_csv(tmp_path / "input.csv", reconcile.OUTPUT_COLUMNS,
                       [_row().raw], spreadsheet_safe=False)
    monkeypatch.chdir(tmp_path)
    assert reconcile.main(["--outputs", str(source), "--out-dir", ".", "--no-llm"]) == 0
    assert (tmp_path / "output.csv").is_file()
    summary = (tmp_path / "reconcile-summary.md").read_text()
    expected_records = tmp_path.parent / "work" / tmp_path.name / "model-records"
    assert f"record directory: {expected_records}" in summary


def test_repeated_pipeline_counts_invocations_and_custom_checker_destination(tmp_path):
    source = _md_source("s1", "Synthetic", "Synthetic outlook")
    calls = []
    def runner(command, prompt):
        inputs = json.loads(prompt.split("## Machine-readable inputs\n", 1)[1])
        calls.append(inputs)
        payload = ({"summary": "stance", "candidates": [_echoed_candidate("s1", inputs["chunk_id"], "US Equities", QUOTE, "char:0-2000")]}
                   if "chunk_id" in inputs else json.loads(_passing_verdicts(1)))
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
    record_dir = tmp_path / "outside" / "records"
    with patch("marketsrecon.run.create_snapshot", side_effect=lambda source, work: _ingested_md(source, work, QUOTE)):
        for _ in range(2):
            context = RecordingContext("repeat", record_dir, "run")
            before = len(calls)
            _, failures, run_dir = run.run_pipeline(sources=[source], run_id="repeat", engine="claude", model="fable", effort="high", runner=runner, out_root=tmp_path, context=context)
            assert not failures
            manifest = (run_dir / "manifest.md").read_text()
            assert f"- record count: {len(calls) - before}\n" in manifest
            assert f"- directory total record count: {len(calls)}\n" in manifest
    assert (tmp_path / "work" / "repeat" / "s1" / "checker-verdicts.json").exists()
