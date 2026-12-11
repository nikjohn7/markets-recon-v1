"""Exercise batch recovery and publication with the real engine and fake transport."""

import csv
import json
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from openpyxl import load_workbook

from marketsrecon import batch, batch_publish, export, ingest, llm, reconcile, results, run
from marketsrecon.batch_dispatch import BatchDispatch, DispatchError, read_calls
from marketsrecon.batch_plan import BatchError, ModelSettings
from marketsrecon.batch_store import JobStore
from marketsrecon.batch_units import verify_unit
from marketsrecon.cli_transport import TransportStop
from marketsrecon.csvio import read_csv
from marketsrecon.recording import RecordingContext
from marketsrecon.source_records import parse_source_records


@dataclass(frozen=True)
class _Document:
    number: int
    firm: str
    leaf: str = "US Large Cap"
    view: str | None = "O"
    group: str = ""
    date: str = ""
    invalid: bool = False
    missing_evidence: bool = False

    @property
    def title(self):
        return f"Research note {self.number:03}"

    @property
    def source_id(self):
        return ingest.slugify(f"{self.firm} {self.title}")

    @property
    def quote(self):
        stance = {"O": "overweight", "U": "underweight"}[self.view]
        size = {"US Large Cap": "large", "US Small Cap": "small"}[self.leaf]
        return f"We are {stance} US {size}-cap equities in illustrative portfolio {self.number:03}."

    @property
    def proposed_quote(self):
        if self.missing_evidence:
            return "Lower yields encouraged a rotation away from municipal bonds last spring."
        return self.quote


def _write_inputs(root, documents):
    (root / "markdown").mkdir(parents=True)
    manifest = root / "sources.csv"
    has_group_column = any(document.group for document in documents)
    columns = ("firm", "source", "url", "local_file")
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow((*columns, "group") if has_group_column else columns)
        for document in documents:
            path = root / "markdown" / f"note-{document.number:03}.md"
            row = (document.firm, document.title, f"https://example.test/note/{document.number}", path.relative_to(root))
            writer.writerow((*row, document.group) if has_group_column else row)
            if document.invalid:
                path.write_bytes(b"\xff")
            else:
                body = document.quote if document.view else "This note lists the sections of the report."
                path.write_text(f"{document.date}\n\n{body}\n", encoding="utf-8")
    return manifest


class _FakeRunner:
    def __init__(self, documents, *, grouping=None):
        self.documents = {document.source_id: document for document in documents}
        self.grouping = grouping
        self.calls = []
        self.companion_reads = []
        self.interrupt_at = None

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "sources" in inputs:
            assert self.grouping is not None, "unexpected group resolution"
            self.calls.append(("resolve", None))
            payload = self.grouping
        elif "clusters" in inputs:
            # Judge every near-leaf cluster completely: each row stays a distinct call.
            self.calls.append(("near_leaf", tuple(row["leaf"] for cluster in inputs["clusters"] for row in cluster["rows"])))
            payload = {"clusters": [{
                "cluster_id": cluster["cluster_id"],
                "groups": [{"member_row_ids": [row["row_id"]], "relationship": "distinct",
                            "canonical_leaf": None, "primary_row_id": None,
                            "reason": "The notes state separate allocations."} for row in cluster["rows"]],
            } for cluster in inputs["clusters"]]}
        else:
            source_id = inputs["source_id"]
            document = self.documents[source_id]
            assert not document.invalid
            if "chunk_id" in inputs:
                self.calls.append(("analyze", source_id))
                if "## Companion document already analyzed in this grouped source set" in prompt:
                    self.companion_reads.append(source_id)
                candidates = []
                if document.view is not None:
                    assert document.quote in prompt
                    candidates.append({
                        "source_id": source_id, "chunk_id": inputs["chunk_id"], "view": document.view,
                        "sub_asset_raw": document.leaf, "sub_asset_class": document.leaf,
                        "taxonomy_match": "exact", "call_language": "explicit_stance", "evidence_kind": "prose",
                        "evidence_quote": document.proposed_quote, "locator": inputs["chunk_id"],
                        "reasoning": "The report states its relative allocation.",
                    })
                payload = {"summary": "Synthetic portfolio update", "candidates": candidates}
            else:
                self.calls.append(("check", source_id))
                [candidate] = inputs["candidates"]
                assert candidate["evidence_quote"] == document.proposed_quote
                payload = {"verdicts": [{
                    "index": candidate["index"], "supports_view": "pass", "forward_looking": "pass",
                    "asset_match": "pass", "evidence_strength": "decisive",
                }]}
        if self.calls[-1] == self.interrupt_at:
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    def reject(*args):
        pytest.fail("unexpected attempt to dispatch without the injected runner")

    monkeypatch.setattr(llm, "_default_runner", reject)


def _load(path):
    return results.load_results(path.read_text(encoding="utf-8"))


def _source_records(root):
    return parse_source_records((root / "source_records.json").read_text(encoding="utf-8"))


def _material_results(data):
    documents = {document.document_version_id: document for document in data.documents}
    passages = {passage.passage_id: passage for passage in data.passages}

    def evidence(passage):
        return (documents[passage.document_version_id].source_id, passage.spans, passage.evidence_origin,
                passage.quote_match, passage.page_outcome, passage.locator, replace(passage.checker, model_record=None))

    return [
        (row.firm, row.sub_asset_class, row.view, row.confidence, row.band, row.review_status, row.resolution.status,
         tuple(evidence(passages[passage_id]) for passage_id in row.passage_ids))
        for row in data.results
    ]


def _failure_rows(data):
    return [
        (item.reason_code, item.stage, item.scope, item.source_ref, item.firm, item.source_display,
         item.sub_asset_class, item.view, item.message, item.evidence_retained)
        for item in data.failures
    ]


def _stage_settings(data):
    return {
        (stage.stage, stage.text_layout, tuple(setting for setting in stage.model_settings if setting.stage != "grouper"),
         tuple(sorted((name, digest) for name, digest in stage.prompt_sha256.items()
                      if name != run.GROUPS_PROMPT.name)))
        for stage in data.processing
    }


def _assert_export_twins(directory, baseline):
    for stem in ("output-client", "failures-client"):
        columns, rows = read_csv(directory / f"{stem}.csv", spreadsheet_escaped=True)
        expected = [tuple(columns), *(tuple(row[column] for column in columns) for row in rows)]
        assert (columns, rows) == read_csv(baseline / f"{stem}.csv", spreadsheet_escaped=True)
        workbook = load_workbook(directory / f"{stem}.xlsx", read_only=True)
        try:
            assert [tuple(value if value is not None else "" for value in row)
                    for row in workbook.active.values] == expected
        finally:
            workbook.close()


def test_batch_of_105_matches_whole_engine_and_exports(tmp_path, monkeypatch):
    special = (
        _Document(2, "Companion Firm", group="linked-notes"),
        _Document(4, "No Signal Firm", view=None),
        _Document(7, "Unreadable Firm", invalid=True),
        _Document(12, "Unverifiable Evidence Firm", missing_evidence=True),
        _Document(16, "Companion Firm", leaf="US Small Cap", group="linked-notes"),
        _Document(8, "Agreement Firm"), _Document(21, "Agreement Firm"),
        _Document(9, "Conflict Firm"), _Document(24, "Conflict Firm", view="U"),
        _Document(10, "Vote Firm"), _Document(41, "Vote Firm", view="U"), _Document(73, "Vote Firm"),
        _Document(11, "Dated Firm", date="10 January 2026"),
        _Document(51, "Dated Firm", date="10 February 2026", view="U"),
        _Document(85, "Companion Firm", leaf="US Small Cap", group="linked-notes"),
        _Document(105, "Companion Firm", group="linked-notes"),
    )
    overrides = {document.number: document for document in special}
    documents = [overrides.get(number, _Document(number, f"Sample Firm {number:03}")) for number in range(1, 106)]
    manifest = _write_inputs(tmp_path / "submission", documents)
    job = tmp_path / "job"
    runner = _FakeRunner(documents)
    monkeypatch.chdir(tmp_path)

    frozen = batch.plan(manifest, job)
    companion_ids = tuple(overrides[number].source_id for number in (2, 16, 85, 105))
    group = next(unit for unit in frozen.units if unit.group_id)
    assert group.group_id == "linked-notes" and group.source_ids == companion_ids
    queued = batch.status(job)
    assert queued.plan == frozen
    assert queued.state.status == "queued" and not queued.state.outputs_ready
    assert queued.calls_used == 0 and runner.calls == []

    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    completed = batch.start(job, authorization, runner=runner, workers=1)
    assert Path.cwd() == tmp_path.resolve()
    assert completed == batch.status(job)
    assert completed.state.status == "partially_failed" and completed.state.outputs_ready
    assert completed.state.review_status == "review"
    assert completed.completed_outputs == ("reconcile", "export")
    assert [(item.source_id, item.status) for item in completed.sources] == [
        (document.source_id, "failed" if document.invalid else "completed") for document in documents
    ]
    assert sum(attempt.stage == "unit" and attempt.status == "completed" for attempt in completed.attempts) == 102
    expected_dispatches = Counter(("analyze", document.source_id) for document in documents if not document.invalid)
    expected_dispatches.update(("check", document.source_id) for document in documents if document.view and not document.invalid)
    # The companion firm's large- and small-cap calls form the one near-leaf cluster.
    expected_dispatches[("near_leaf", ("US Large Cap", "US Small Cap"))] = 1
    assert runner.calls[-1] == ("near_leaf", ("US Large Cap", "US Small Cap"))
    assert completed.calls_used == len(runner.calls) == 208
    assert completed.calls_remaining == frozen.proposed_call_limit - 208
    assert Counter(runner.calls) == expected_dispatches
    assert runner.companion_reads == list(companion_ids[1:])

    sidecars = {path.parent: _source_records(path.parent) for path in job.rglob("source_records.json")}
    assert len(sidecars) == 102
    assert Counter(document.source_id for records in sidecars.values() for document in records.documents) == Counter(
        document.source_id for document in documents if not document.invalid
    )
    no_signal = next(records for records in sidecars.values()
                     if [document.source_id for document in records.documents] == [overrides[4].source_id])
    assert no_signal.rows == no_signal.candidates == no_signal.failures == ()
    companions = next(records for records in sidecars.values() if len(records.documents) == 4)
    assert tuple(document.source_id for document in companions.documents) == companion_ids
    assert all(document.group_id == "linked-notes" for document in companions.documents)

    actual = _load(job / "reconciled/results.json")
    assert [document.source_id for document in actual.documents] == [
        document.source_id for document in documents if not document.invalid
    ]
    material = _material_results(actual)
    omitted = {4, 7, 11, 12, 21, 24, 41, 73, 85, 105}
    expected_rows = [document for document in documents if document.number not in omitted]
    assert [(row[0], row[1]) for row in material] == [(document.firm, document.leaf) for document in expected_rows]
    by_key = {(row[0], row[1]): row for row in material}
    for number, view, review, retained in (
        (8, "O", "none", (8, 21)), (9, "UNCERTAIN", "review", (9, 24)),
        (10, "O", "review", (10, 41, 73)), (51, "U", "review", (51,)),
    ):
        document = overrides[number]
        row = by_key[document.firm, document.leaf]
        assert (row[2], row[5]) == (view, review)
        assert [(source_id, spans) for source_id, spans, *_ in row[-1]] == [
            (overrides[index].source_id, (overrides[index].quote,)) for index in retained
        ]
    assert Counter(item.reason_code for item in actual.failures) == {
        "ingest_error": 1, "quote_not_found": 1, "merged_by_reconcile": 1, "conflicting_views_consolidated": 3,
        "superseded_by_reconcile": 1, "duplicate_same_view": 2,
    }
    assert [failure.source_ref for failure in actual.failures[:4]] == [
        overrides[12].source_id, overrides[105].source_id, overrides[85].source_id, overrides[7].source_id,
    ]
    assert Counter(decision.rule for decision in actual.decisions if decision.kind.startswith("reconcile_exact")) == {
        "same_view_merge": 1, "two_row_conflict": 1, "majority_view": 1, "recency": 1,
    }

    whole_root = tmp_path / "standalone"
    whole_notes = tmp_path / "standalone-notes.txt"
    note = "Read the companion firm's four research notes together."
    whole_notes.write_text(note + "\n", encoding="utf-8")
    whole_runner = _FakeRunner(
        documents, grouping={"groups": [{"source_ids": list(companion_ids), "note": note}], "unmatched_notes": []},
    )
    with monkeypatch.context() as standalone:
        standalone.chdir(manifest.parent)
        standalone.setattr(llm, "_default_runner", whole_runner)
        # The standalone engine runs the batch plan's profile: the revised qualifier prompt.
        standalone.setattr("sys.argv", ["run", "--sources", str(manifest), "--run-id", "whole-batch",
                                         "--out-root", str(whole_root), "--group-notes", str(whole_notes),
                                         "--qualifier-experiment", "--qualifier-prompt-version", "revised"])
        assert run.main() == 0
    whole_run = whole_root / "whole-batch"
    output_paths = [whole_run / "output.csv"]
    whole_reconciled = whole_run / "reconciled"
    # The standalone reconciliation uses the plan's frozen reconciliation profile.
    assert frozen.settings.reconcile == ModelSettings("codex", "gpt-6.2-sol", "medium")
    assert (frozen.settings.reconcile_use_model, frozen.settings.reconcile_near_leaf,
            frozen.settings.reconcile_qualifier_mode) == (True, True, True)
    whole = reconcile.run_reconcile(
        output_paths, engine="codex", model="gpt-6.2-sol", effort="medium", near_leaf=True, use_llm=True,
        qualifier_experiment=True, runner=whole_runner,
        context=RecordingContext("whole-batch", whole_run / "reconcile-model-records", "reconcile"),
    )
    reconcile.write_outputs(whole, whole_reconciled, output_paths, include_client_export=False)
    whole_results = whole_reconciled / "results.json"
    whole_exports = whole_run / "exports"
    export.export(whole_results, whole_exports)

    assert whole_runner.calls[0] == ("resolve", None)
    assert Counter(whole_runner.calls[1:]) == expected_dispatches
    assert whole_runner.companion_reads == list(companion_ids[1:])
    baseline = _load(whole_results)
    assert material == _material_results(baseline)
    assert _failure_rows(actual) == _failure_rows(baseline)
    assert _stage_settings(actual) == _stage_settings(baseline)
    _, near_leaf_rows = read_csv(job / "reconciled/reconcile-nearleaf-audit.csv")
    assert [(row["Firm"], row["original_leaf"], row["mapping_action"], row["relationship_verdict"]) for row in near_leaf_rows] == [
        ("Companion Firm", "US Large Cap", "kept", "distinct"), ("Companion Firm", "US Small Cap", "kept", "distinct"),
    ]
    for name in ("output.csv", "failures.csv", "pagecheck-audit.csv", "reconcile-audit.csv",
                 "reconcile-nearleaf-audit.csv", "taxonomy-coverage-review.csv"):
        assert read_csv(job / "reconciled" / name) == read_csv(whole_reconciled / name)
    _assert_export_twins(job / "exports", whole_exports)


def test_interleaved_companions_keep_whole_engine_audit_order(tmp_path, monkeypatch):
    documents = (
        _Document(1, "Aster Firm", group="aster", view=None),
        _Document(2, "Birch Firm", group="birch"),
        _Document(3, "Birch Firm", group="birch"),
        _Document(4, "Aster Firm", group="aster"),
        _Document(5, "Aster Firm", group="aster"),
    )
    manifest = _write_inputs(tmp_path / "submission", documents)
    job = tmp_path / "job"
    monkeypatch.chdir(tmp_path)
    frozen = batch.plan(manifest, job, outputs=("reconcile",))
    assert [unit.group_id for unit in frozen.units] == ["aster", "birch"]
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    done = batch.start(job, authorization, runner=_FakeRunner(documents), workers=1)
    assert done.state.outputs_ready
    actual = _load(job / "reconciled/results.json")

    monkeypatch.chdir(manifest.parent)
    # The standalone engine runs the frozen plan's extraction profile.
    _, _, whole = run.run_pipeline(
        sources=ingest.load_sources(manifest), run_id="whole-audit",
        resolved_group_map={document.source_id: document.group for document in documents},
        runner=_FakeRunner(documents), out_root=tmp_path / "standalone",
        **frozen.settings.pipeline_options(),
    )
    paths = [whole / "output.csv"]
    reconciled = whole / "reconciled"
    result = reconcile.run_reconcile(
        paths, engine="codex", model="gpt-6.2-sol", effort="medium", near_leaf=True, use_llm=True,
        qualifier_experiment=True, runner=_FakeRunner(documents),
        context=RecordingContext("whole-audit", whole / "reconcile-model-records", "reconcile"),
    )
    reconcile.write_outputs(result, reconciled, paths, include_client_export=False)
    baseline = _load(reconciled / "results.json")

    assert [(decision.kind, decision.members[0].firm_display) for decision in baseline.decisions] == [
        ("assembly_same_view", "Birch Firm"), ("assembly_same_view", "Aster Firm"),
    ]
    assert _material_results(actual) == _material_results(baseline)
    assert _failure_rows(actual) == _failure_rows(baseline)
    assert _stage_settings(actual) == _stage_settings(baseline)
    assert [document.document_version_id for document in actual.documents] == [
        document.document_version_id for document in baseline.documents
    ]
    assert [candidate.candidate_id for candidate in actual.candidates] == [
        candidate.candidate_id for candidate in baseline.candidates
    ]
    assert [call.call_id for call in actual.validated_calls] == [call.call_id for call in baseline.validated_calls]
    assert [passage.passage_id for passage in actual.passages] == [passage.passage_id for passage in baseline.passages]
    assert [decision.decision_id for decision in actual.decisions] == [
        decision.decision_id for decision in baseline.decisions
    ]
    assert actual.content_sha256 == baseline.content_sha256


def test_notes_group_restarts_after_interrupted_checker_and_keeps_cumulative_limit(tmp_path):
    documents = (
        _Document(1, "Finished Firm"), _Document(2, "Companion Firm"), _Document(3, "Pending Firm"),
        _Document(4, "Companion Firm", leaf="US Small Cap"),
    )
    finished, first, pending, second = (document.source_id for document in documents)
    manifest = _write_inputs(tmp_path / "submission", documents)
    notes = tmp_path / "notes.txt"
    note = "Read the second and fourth research notes together."
    notes.write_text(note + "\n", encoding="utf-8")
    job = tmp_path / "job"
    runner = _FakeRunner(documents, grouping={"groups": [{"source_ids": [second, first], "note": note}],
                                               "unmatched_notes": []})

    request = batch.preview_grouping(job, manifest, notes)
    assert batch.status(job).calls_used == 0 and runner.calls == []
    with pytest.raises(BatchError, match="authorization"):
        batch.resolve_grouping(job, request.sha256, None, runner=runner)
    approved_grouping = batch.GroupingAuthorization(request.job_id, request.sha256)
    receipt = batch.resolve_grouping(job, request.sha256, approved_grouping, runner=runner)
    assert batch.resolve_grouping(job, request.sha256, approved_grouping, runner=runner) == receipt
    frozen = batch.plan(manifest, job, notes_path=notes)
    assert frozen.grouping == receipt
    assert receipt.warnings == ()
    assert [group.source_ids for group in receipt.groups] == [(first, second)]
    assert batch.status(job).calls_used == 1 and runner.calls == [("resolve", None)]

    limit = 7
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, limit)
    runner.interrupt_at = ("check", second)
    with pytest.raises(KeyboardInterrupt):
        batch.start(job, authorization, runner=runner, workers=1)
    interrupted = batch.status(job)
    assert interrupted.state.status == "interrupted" and not interrupted.state.outputs_ready
    assert interrupted.calls_used == limit and interrupted.calls_remaining == 0
    assert [item.status for item in interrupted.sources] == ["completed", "interrupted", "queued", "interrupted"]
    grouping, completed, partial = interrupted.attempts
    assert grouping.status == completed.status == "completed" and partial.status == "interrupted"
    assert runner.calls == [("resolve", None), ("analyze", finished), ("check", finished), ("analyze", first),
                            ("check", first), ("analyze", second), ("check", second)]

    runner.interrupt_at = None
    with pytest.raises(BatchError, match="call limit exhausted"):
        batch.resume(job, authorization, runner=runner, workers=1)
    exhausted = batch.status(job)
    assert exhausted.calls_used == len(runner.calls) == limit
    assert exhausted.calls_remaining == 0 and not exhausted.state.outputs_ready

    renewed = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    ready = batch.resume(job, renewed, runner=runner, workers=1)
    assert ready.state.status == "completed" and ready.state.outputs_ready
    assert ready.attempts[:3] == interrupted.attempts
    restarted = [attempt for attempt in ready.attempts if attempt.unit_id == partial.unit_id]
    assert [attempt.status for attempt in restarted] == ["interrupted", "failed", "completed"]
    assert len({attempt.attempt_id for attempt in restarted}) == 3
    assert runner.calls[limit:] == [("analyze", first), ("check", first), ("analyze", second), ("check", second),
                                    ("analyze", pending), ("check", pending), ("near_leaf", ("US Large Cap", "US Small Cap"))]
    assert ready.calls_used == 14 and runner.companion_reads == [second, second]
    final = _load(job / "reconciled/results.json")
    assert [document.source_id for document in final.documents] == [finished, first, pending, second]
    [binding] = receipt.groups
    assert [document.group_id for document in final.documents] == [None, binding.group_id, None, binding.group_id]
    assert len(final.results) == 4


_NEAR_LEAF = ("near_leaf", ("US Large Cap", "US Small Cap"))


class _NearLeafFault(_FakeRunner):
    """Answer the first near-leaf request with ``fault`` and every later one completely."""

    def __init__(self, documents, fault):
        super().__init__(documents)
        self.fault = fault

    def __call__(self, command, prompt):
        completed = super().__call__(command, prompt)
        if self.calls[-1] != _NEAR_LEAF or self.fault is None:
            return completed
        fault, self.fault = self.fault, None
        if isinstance(fault, BaseException):
            raise fault
        returncode, stdout = fault
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")


def _no_dispatch(*_):
    pytest.fail("Resume dispatched a model call")


def _near_leaf_job(tmp_path):
    """Two units hold one firm's large- and small-cap calls, which form one near-leaf cluster."""
    documents = (
        _Document(1, "Paired Firm"), _Document(2, "Paired Firm", leaf="US Small Cap"), _Document(3, "Single Firm"),
    )
    manifest = _write_inputs(tmp_path / "submission", documents)
    job = tmp_path / "job"
    frozen = batch.plan(manifest, job)
    assert frozen.reconcile_call_allowance == 6
    assert frozen.proposed_call_limit >= 6 + frozen.reconcile_call_allowance
    return documents, job, frozen


def _reconcile_attempts(progress):
    return [attempt for attempt in progress.attempts if attempt.stage == "reconcile"]


def _reconcile_records(job, attempt):
    directory = job / "work/publications/reconcile" / attempt.attempt_id / "model-records"
    records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(directory.glob("attempt-*.json"))]
    index = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    assert index["run_id"] == attempt.attempt_id
    assert {entry["file"] for entry in index["attempts"]} == {
        path.name for path in directory.glob("attempt-*.json")
    }
    return records


def _assert_sealed_units(job, frozen):
    store = JobStore(job)
    for unit in frozen.units:
        verify_unit(store, frozen, unit.unit_id)
    unit_records = [json.loads(path.read_text(encoding="utf-8"))
                    for path in (job / "work/units").rglob("model-records/attempt-*.json")]
    assert unit_records and all(record["stage"] != "reconcile_nearleaf" for record in unit_records)


def _near_leaf_audit(job):
    _, rows = read_csv(job / "reconciled/reconcile-nearleaf-audit.csv")
    return [(row["Firm"], row["original_leaf"], row["mapping_action"]) for row in rows]


def test_reconciliation_calls_are_reserved_against_the_cumulative_limit(tmp_path):
    documents, job, frozen = _near_leaf_job(tmp_path)
    # An incomplete first answer needs a repair, which the limit no longer covers.
    runner = _NearLeafFault(documents, (0, json.dumps({"clusters": [{"cluster_id": 0, "groups": []}]})))
    limit = 7
    with pytest.raises(BatchError, match="call limit exhausted"):
        batch.start(job, batch.BatchAuthorization(frozen.job_id, frozen.sha256, limit), runner=runner, workers=1)

    exhausted = batch.status(job)
    assert len(runner.calls) == exhausted.calls_used == limit and runner.calls[-1] == _NEAR_LEAF
    assert exhausted.calls_remaining == 0 and exhausted.state.status == "failed"
    assert not exhausted.state.outputs_ready and exhausted.completed_outputs == ()
    [failed] = _reconcile_attempts(exhausted)
    assert failed.status == "failed" and "call limit exhausted" in failed.error
    assert [record["status"] for record in _reconcile_records(job, failed)] == ["parse_error"]
    assert not (job / "reconciled").exists()

    renewed = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    ready = batch.resume(job, renewed, runner=runner, workers=1)
    assert ready.state.outputs_ready and ready.completed_outputs == ("reconcile", "export")
    assert runner.calls[limit:] == [_NEAR_LEAF]
    assert ready.calls_used == limit + 1 and ready.calls_remaining == frozen.proposed_call_limit - limit - 1
    kept, completed = _reconcile_attempts(ready)
    assert kept == failed and completed.status == "completed"
    assert [record["status"] for record in _reconcile_records(job, failed)] == ["parse_error"]
    assert [record["status"] for record in _reconcile_records(job, completed)] == ["success"]
    calls = read_calls(JobStore(job))
    assert [(call.attempt_id, call.stage, call.status) for call in calls if call.stage == "reconcile_nearleaf"] == [
        (failed.attempt_id, "reconcile_nearleaf", "parse_error"),
        (completed.attempt_id, "reconcile_nearleaf", "success"),
    ]
    assert all((call.engine, call.model, call.effort) == ("codex", "gpt-6.2-sol", "medium")
               for call in calls if call.stage == "reconcile_nearleaf")
    assert _near_leaf_audit(job) == [("Paired Firm", "US Large Cap", "kept"), ("Paired Firm", "US Small Cap", "kept")]
    _assert_sealed_units(job, frozen)


def test_interrupted_reconciliation_resumes_in_a_new_attempt_with_authorization(tmp_path):
    documents, job, frozen = _near_leaf_job(tmp_path)
    runner = _FakeRunner(documents)
    runner.interrupt_at = _NEAR_LEAF
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    with pytest.raises(KeyboardInterrupt):
        batch.start(job, authorization, runner=runner, workers=1)

    interrupted = batch.status(job)
    assert interrupted.state.status == "interrupted" and not interrupted.state.outputs_ready
    assert interrupted.calls_used == len(runner.calls) == 7
    assert all(source.status == "completed" for source in interrupted.sources)
    [stopped] = _reconcile_attempts(interrupted)
    assert stopped.status == "interrupted"
    assert [record["status"] for record in _reconcile_records(job, stopped)] == ["interrupted"]

    # Without a matching authorization, resume stops before any call.
    for approval in (
        None,
        batch.BatchAuthorization(frozen.job_id, "0" * 64, frozen.proposed_call_limit),
        batch.BatchAuthorization("f" * 32, frozen.sha256, frozen.proposed_call_limit),
    ):
        with pytest.raises(BatchError, match="authorization"):
            batch.resume(job, approval, runner=_no_dispatch, workers=1)
    assert batch.status(job).calls_used == 7

    runner.interrupt_at = None
    ready = batch.resume(job, authorization, runner=runner, workers=1)
    assert ready.state.outputs_ready and ready.state.status == "completed"
    assert runner.calls[7:] == [_NEAR_LEAF]
    assert ready.calls_used == 8
    assert sum(attempt.stage == "unit" for attempt in ready.attempts) == len(frozen.units)
    kept, completed = _reconcile_attempts(ready)
    assert kept == stopped and completed.status == "completed"
    assert [record["status"] for record in _reconcile_records(job, stopped)] == ["interrupted"]
    [record] = _reconcile_records(job, completed)
    assert (record["status"], record["stage"], record["engine"], record["model"], record["effort"]) == (
        "success", "reconcile_nearleaf", "codex", "gpt-6.2-sol", "medium",
    )
    assert _near_leaf_audit(job) == [("Paired Firm", "US Large Cap", "kept"), ("Paired Firm", "US Small Cap", "kept")]
    _assert_sealed_units(job, frozen)
    assert batch.status(job) == ready


def test_prepared_reconciliation_is_promoted_without_new_calls(tmp_path, monkeypatch):
    documents, job, frozen = _near_leaf_job(tmp_path)
    runner = _FakeRunner(documents)
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    original = batch_publish.os.rename

    def rename(source, destination):
        if Path(destination) == JobStore(job).path("reconciled"):
            raise KeyboardInterrupt
        original(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(batch_publish.os, "rename", rename)
        with pytest.raises(KeyboardInterrupt):
            batch.start(job, authorization, runner=runner, workers=1)
    assert runner.calls[-1] == _NEAR_LEAF and batch.status(job).calls_used == 7

    ready = batch.resume(job, authorization, runner=_no_dispatch, workers=1)
    assert ready.state.outputs_ready and ready.calls_used == 7
    [promoted] = _reconcile_attempts(ready)
    assert promoted.status == "completed"
    assert [record["status"] for record in _reconcile_records(job, promoted)] == ["success"]


def test_transport_stop_halts_reconciliation_but_model_failures_degrade(tmp_path):
    documents, job, frozen = _near_leaf_job(tmp_path)
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    runner = _NearLeafFault(documents, TransportStop("the request must never be sent"))
    with pytest.raises(BatchError, match="must never be sent"):
        batch.start(job, authorization, runner=runner, workers=1)
    stopped = batch.status(job)
    assert stopped.state.status == "failed" and not stopped.state.outputs_ready
    [failed] = _reconcile_attempts(stopped)
    assert failed.status == "failed" and not (job / "reconciled").exists()

    # An engine failure is an ordinary model outcome: its cluster needs a human.
    runner.fault = (1, "")
    ready = batch.resume(job, authorization, runner=runner, workers=1)
    assert ready.state.outputs_ready and ready.calls_used == 8
    assert runner.calls[6:] == [_NEAR_LEAF, _NEAR_LEAF]
    _, completed = _reconcile_attempts(ready)
    assert [record["status"] for record in _reconcile_records(job, completed)] == ["engine_error"]
    assert _near_leaf_audit(job) == [
        ("Paired Firm", "US Large Cap", "needs_human"), ("Paired Firm", "US Small Cap", "needs_human"),
    ]


def test_reconciliation_dispatches_only_near_leaf_judgments(tmp_path):
    documents, job, frozen = _near_leaf_job(tmp_path)
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    store = JobStore(job)
    with store.writer() as writer:
        dispatch = BatchDispatch.for_batch(writer, frozen, authorization)
        attempt = writer.begin_attempt("reconcile", frozen.sha256)
        records = writer.path(f"work/publications/reconcile/{attempt.attempt_id}/model-records")
        context = dispatch.bind(attempt, RecordingContext(attempt.attempt_id, records, "reconcile"))
        checker = frozen.settings.checker
        with pytest.raises(DispatchError, match="Only the near-leaf step"):
            llm.call_parsed(
                run.CHECK_PROMPT, {"candidates": []}, engine=checker.engine, model=checker.model,
                effort=checker.effort, parser=llm.parse_verdicts, runner=_no_dispatch,
                context=context.for_stage("checker"),
            )
        assert dispatch.used == 0
    assert read_calls(store) == ()


def test_resumed_reconciliation_keeps_the_batch_identity_of_an_uninterrupted_run(tmp_path):
    documents, job, frozen = _near_leaf_job(tmp_path)
    copy = tmp_path / "uninterrupted-job"
    shutil.copytree(job, copy)
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    assert batch.status(copy).plan == frozen
    assert batch.start(copy, authorization, runner=_FakeRunner(documents), workers=1).state.outputs_ready
    uninterrupted = _load(copy / "reconciled/results.json")

    runner = _FakeRunner(documents)
    runner.interrupt_at = _NEAR_LEAF
    with pytest.raises(KeyboardInterrupt):
        batch.start(job, authorization, runner=runner, workers=1)
    runner.interrupt_at = None
    ready = batch.resume(job, authorization, runner=runner, workers=1)
    stopped, completed = _reconcile_attempts(ready)
    assert stopped.status == "interrupted" and completed.status == "completed"
    resumed = _load(job / "reconciled/results.json")

    # The job id, not the reconciliation attempt, labels the published results.
    assert resumed.batch.label == uninterrupted.batch.label == frozen.job_id
    assert resumed.batch.batch_id == uninterrupted.batch.batch_id
    assert resumed.batch.batch_id == results.batch_id(frozen.job_id, (
        document.document_version_id for document in resumed.documents))
    assert _material_results(resumed) == _material_results(uninterrupted)
    assert [record["run_id"] for record in _reconcile_records(job, completed)] == [completed.attempt_id]


class _NearLeafMerge(_FakeRunner):
    """Judge every near-leaf cluster as one claim on the large-cap leaf.

    A cluster whose rows hold different views names the large-cap row as primary.
    """

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "clusters" not in inputs:
            return super().__call__(command, prompt)
        self.calls.append(("near_leaf", tuple(row["leaf"] for cluster in inputs["clusters"] for row in cluster["rows"])))
        verdicts = []
        for cluster in inputs["clusters"]:
            rows = cluster["rows"]
            primary = next(row["row_id"] for row in rows if row["leaf"] == "US Large Cap")
            verdicts.append({"cluster_id": cluster["cluster_id"], "groups": [{
                "member_row_ids": [row["row_id"] for row in rows], "relationship": reconcile.NL_SAME_CLAIM,
                "canonical_leaf": "US Large Cap",
                "primary_row_id": primary if len({row["view"] for row in rows}) > 1 else None,
                "reason": "The notes describe one allocation to US equities.",
            }]})
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"clusters": verdicts}), stderr="")


def test_near_leaf_merges_match_the_standalone_engine(tmp_path, monkeypatch):
    documents = (
        _Document(1, "Merged Firm"), _Document(2, "Merged Firm", leaf="US Small Cap"),
        _Document(3, "Primary Firm"), _Document(4, "Primary Firm", leaf="US Small Cap", view="U"),
        _Document(5, "Single Firm"),
    )
    manifest = _write_inputs(tmp_path / "submission", documents)
    job = tmp_path / "job"
    monkeypatch.chdir(tmp_path)
    frozen = batch.plan(manifest, job)
    assert (frozen.settings.reconcile_use_model, frozen.settings.reconcile_near_leaf,
            frozen.settings.reconcile_qualifier_mode) == (True, True, True)
    reconcile_model = frozen.settings.reconcile
    runner = _NearLeafMerge(documents)
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    done = batch.start(job, authorization, runner=runner, workers=1)
    assert done.state.outputs_ready and done.completed_outputs == ("reconcile", "export")
    near_leaf_calls = [leaves for kind, leaves in runner.calls if kind == "near_leaf"]
    assert near_leaf_calls == [("US Large Cap", "US Small Cap", "US Large Cap", "US Small Cap")]
    actual = _load(job / "reconciled/results.json")

    monkeypatch.chdir(manifest.parent)
    standalone_runner = _NearLeafMerge(documents)
    # The standalone engine runs the frozen plan's extraction profile.
    _, _, whole = run.run_pipeline(
        sources=ingest.load_sources(manifest), run_id="whole-merge",
        runner=standalone_runner, out_root=tmp_path / "standalone",
        **frozen.settings.pipeline_options(),
    )
    paths = [whole / "output.csv"]
    reconciled = whole / "reconciled"
    result = reconcile.run_reconcile(
        paths, engine=reconcile_model.engine, model=reconcile_model.model, effort=reconcile_model.effort,
        near_leaf=True, use_llm=True, qualifier_experiment=True, runner=standalone_runner,
        context=RecordingContext("whole-merge", whole / "reconcile-model-records", "reconcile"),
    )
    reconcile.write_outputs(result, reconciled, paths, include_client_export=False)
    baseline = _load(reconciled / "results.json")
    assert [leaves for kind, leaves in standalone_runner.calls if kind == "near_leaf"] == near_leaf_calls

    material = _material_results(actual)
    assert material == _material_results(baseline)
    assert _stage_settings(actual) == _stage_settings(baseline)
    assert [(row[0], row[1], row[2], row[5]) for row in material] == [
        ("Merged Firm", "US Large Cap", "O", "review"), ("Primary Firm", "US Large Cap", "O", "review"),
        ("Single Firm", "US Large Cap", "O", "none"),
    ]
    by_firm = {row[0]: row for row in material}
    for firm, numbers in (("Merged Firm", (1, 2)), ("Primary Firm", (3, 4))):
        assert [spans for _, spans, *_ in by_firm[firm][-1]] == [(documents[n - 1].quote,) for n in numbers]
    assert _failure_rows(actual) == _failure_rows(baseline)
    assert Counter(item.reason_code for item in actual.failures) == {
        "near_leaf_merged": 1, "near_leaf_superseded": 1,
    }
    _, near_leaf_rows = read_csv(job / "reconciled/reconcile-nearleaf-audit.csv")
    assert [(row["Firm"], row["original_leaf"], row["canonical_leaf"], row["mapping_action"])
            for row in near_leaf_rows] == [
        ("Merged Firm", "US Large Cap", "US Large Cap", "winner"),
        ("Merged Firm", "US Small Cap", "US Large Cap", "merged"),
        ("Primary Firm", "US Large Cap", "US Large Cap", "winner"),
        ("Primary Firm", "US Small Cap", "US Large Cap", "superseded"),
    ]
    for name in ("output.csv", "failures.csv", "pagecheck-audit.csv", "reconcile-audit.csv",
                 "reconcile-nearleaf-audit.csv", "taxonomy-coverage-review.csv"):
        assert read_csv(job / "reconciled" / name) == read_csv(reconciled / name)
