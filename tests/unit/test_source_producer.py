from dataclasses import replace

import pytest

from marketsrecon import assemble, confidence, pagecheck, reconcile, results as rc
from marketsrecon.pagecheck import SegmentCheck
from marketsrecon.recording import RecordingContext
from marketsrecon.schemas import CandidateCall, CheckVerdict, SourceInfo
from marketsrecon.source_producer import CandidateFactory, checked_passage, document_for_ingested, validated_record
from marketsrecon.source_records import parse_source_records
from marketsrecon.taxonomy import load_taxonomy
from tests.results_support import SyntheticBuilder


def test_source_factories_capture_identity_score_and_column_match():
    doc_id = rc.document_version_id("s", "a" * 64, "b" * 64)
    doc = rc.DocumentVersion(doc_id, "s", "Firm", "firm", "Title", "", "md", "", None,
                             "", None, "a" * 64, "b" * 64, 3, (), (), ())
    raw = CandidateCall("s", "char:0-100", "Duration", "Duration", "exact", "O",
                        "directional", "prose", ("Duration is attractive for the coming year.",),
                        "p.2", "reason")
    chunk = rc.ChunkRef("char:0-100", "text_chars", (), 0, 100)
    factory = CandidateFactory()
    record = factory.create(raw, doc, chunk, "prc_" + "a" * 32)
    repeat = factory.create(replace(raw, reasoning="changed"), doc, chunk, record.processing_id)
    assert record.cited_pages == (2,)
    assert (record.occurrence, repeat.occurrence) == (0, 1)
    assert record.candidate_id != repeat.candidate_id
    verdict = CheckVerdict(0, "pass", "pass", "pass", "thin")
    snapshot = raw.evidence_quote * 40
    scored = confidence.score_candidate(raw, taxonomy=load_taxonomy(), snapshot_text=snapshot,
                                        verdict=verdict, checker_enabled=True)
    call, passage = validated_record(record, doc, scored, verdict, snapshot, None)
    assert call.score_caps == ("checker_thin",)
    assert passage.locator.char_span == rc.CharSpan(0, len(raw.evidence_quote))
    checked = checked_passage(passage, SegmentCheck("corrected", (2,), (1,), "p.1", True))
    assert checked.match_basis == "columns"
    assert checked.locator.cited_pages == (2,)
    assert checked.locator.pages == (1,)


@pytest.mark.parametrize(("locator", "cited_pages", "basis"), [
    ("p.12 - Outlook", (12,), "unverified"),
    ("Outlook", (), "not_found"),
])
def test_unmatched_pdf_quote_through_source_records_and_results(tmp_path, monkeypatch, locator, cited_pages, basis):
    build = SyntheticBuilder()
    doc = build.document("synthetic", "Example Firm")
    candidate = CandidateCall(
        doc.source_id, "char:0-100", "Duration", "Duration", "exact", "O", "explicit_stance",
        "prose", ("Duration is attractive for the coming year.",), locator, "reason",
        document_version_id=doc.document_version_id,
    )
    sources = {doc.source_id: SourceInfo(doc.source_id, doc.firm, doc.date_text, doc.title, doc.url,
                                         str(tmp_path / "paired.pdf"))}
    snapshots = {(doc.source_id, candidate.chunk_id): candidate.evidence_quote * 40}
    verdicts = {0: CheckVerdict(0, "pass", "pass", "pass", "decisive")}
    monkeypatch.setattr(pagecheck, "load_pdf_pages", lambda path: ["unrelatedpdftext"] * 20)
    monkeypatch.setattr(pagecheck, "load_pdf_column_pages", lambda path: [None] * 20)
    source_run = tmp_path / "source"
    assembly = assemble.assemble_candidates([candidate], sources=sources, taxonomy=build.taxonomy,
                                            snapshots=snapshots, verdicts=verdicts)
    assemble.write_run_outputs(assembly, source_run, sources=sources, source_record_inputs={
        "processing": build.processing, "documents": {doc.source_id: doc}, "candidates": [candidate],
        "snapshots": snapshots, "verdicts": verdicts, "page_counts": {},
    })
    records = parse_source_records((source_run / "source_records.json").read_text())
    [source_passage] = records.passages

    paths = [source_run / "output.csv"]
    context = RecordingContext("synthetic", tmp_path / "records", "reconcile")
    final = reconcile.run_reconcile(paths, context=context, use_llm=False)
    reconcile.write_outputs(final, tmp_path / "reconciled", paths)
    file = rc.load_results((tmp_path / "reconciled" / "results.json").read_text())
    [passage] = file.passages
    [result] = file.results
    assert passage == source_passage
    assert passage.locator.display == passage.locator.display_before_check == result.display.locator == locator
    assert passage.locator.pages == passage.locator.cited_pages == cited_pages
    assert passage.locator.found_pages == ()
    assert (passage.match_basis, passage.page_outcome) == (basis, "not_found")
    assert result.review_status == "none"
    page_reasons = [(reason.code, reason.severity) for reason in result.review_reasons if reason.stage == "page_check"]
    if cited_pages:
        assert page_reasons == [("page_not_verified", "info")]
        assert result.display.reviewer_notes.endswith(
            "Page check: p.12 not text-verified (quote not found word for word in the PDF text)."
        )
    else:
        assert page_reasons == []
        assert "Page check:" not in result.display.reviewer_notes


def test_document_binding_hashes_actual_source_and_pdf_and_dates(tmp_path):
    from marketsrecon.ingest import IngestedSource, SourceRecord
    import hashlib

    primary, pdf, snapshot = tmp_path / "doc.md", tmp_path / "doc.pdf", tmp_path / "snapshot.txt"
    primary.write_text("Synthetic source", encoding="utf-8")
    pdf.write_bytes(b"synthetic PDF bytes")
    snapshot.write_text("Synthetic source", encoding="utf-8")
    source = SourceRecord("s", "Firm", "31/10/2026", "Title", "", "", "md")
    ingested = IngestedSource(source, snapshot, primary, [], pdf_native_path=pdf,
                              pdf_page_count=3, flagged_pages=(2,), pdf_scrambled_pages=(2,))
    doc = document_for_ingested(ingested, "group")
    assert doc.source_sha256 == hashlib.sha256(primary.read_bytes()).hexdigest()
    assert doc.pdf_sha256 == hashlib.sha256(pdf.read_bytes()).hexdigest()
    assert (doc.date_iso, doc.date_from, doc.flagged_pages, doc.scrambled_pages) == (
        "2026-10-31", "md_text", (2,), (2,))
    assert document_for_ingested(replace(ingested, source=replace(source, date="31/02/2026"))).date_iso is None


def test_assembly_records_decisions_failures_and_review_reasons():
    from marketsrecon.assemble import assemble_candidates
    from marketsrecon.schemas import SourceInfo
    from marketsrecon.source_producer import source_records_from_assembly
    from marketsrecon.source_records import parse_source_records, source_records_json

    source_hash = "a" * 64
    doc_id = rc.document_version_id("s", source_hash, None)
    doc = rc.DocumentVersion(doc_id, "s", "Firm", "firm", "Title", "", "md", "", None,
                             "", None, source_hash, None, None, (), (), ())
    prompt_hashes = {}
    pid = rc.processing_id("extraction", "unknown", None, "b" * 64, "c" * 64, prompt_hashes, ())
    processing = rc.ProcessingRef(pid, "extraction", "unknown", None, "b" * 64, "c" * 64, prompt_hashes, ())
    quote = "Duration is attractive for the coming year."
    base = CandidateCall("s", "char:0-100", "Duration", "Duration", "exact", "O", "directional",
                         "prose", (quote,), "p.1", "reason", chunk_kind="text_chars",
                         chunk_char_start=0, chunk_char_end=100, document_version_id=doc_id)
    candidates = [base, replace(base, reasoning="same evidence"), replace(base, view="U"),
                  replace(base, sub_asset_class="Not a leaf")]
    snapshot = quote * 40
    snapshots = {("s", "char:0-100"): snapshot}
    verdicts = {i: CheckVerdict(i, "pass", "pass", "pass", "decisive") for i in range(4)}
    verdicts[0] = replace(verdicts[0], evidence_strength="")
    result = assemble_candidates(candidates, sources={"s": SourceInfo("s", "Firm", "", "Title", "", "")},
        taxonomy=load_taxonomy(), snapshots=snapshots, verdicts=verdicts,
        arbiter=lambda group: (0, "synthetic judgment"))
    records = source_records_from_assembly(processing=processing, documents={"s": doc}, candidates=candidates,
        scored_calls=result.scored_calls, verdicts=verdicts, snapshots=snapshots, page_counts={},
        decisions=(replace(result.decisions[0], model_attempt=("a" * 32, 2)),),
        survivors=result.survivors, failures=result.failures, checks={},
        visual_attempts={id(base): ("b" * 32, 1)})
    assert parse_source_records(source_records_json(records)) == records
    assert [d.kind for d in records.decisions] == ["assembly_arbiter"]
    assert records.decisions[0].model_record == rc.ModelRecordRef("a" * 32, 2)
    assert records.candidates[0].visual_verifier_record == rc.ModelRecordRef("b" * 32, 1)
    assert len(records.candidates) == 4
    assert len(records.validated_calls) == 3
    assert {f.reason_code for f in records.failures} == {"taxonomy_no_match", "arbitrated_out"}
    assert len(records.rows[0].displaced_call_ids) == 2
    assert [r.code for r in records.rows[0].review_reasons] == ["checker_strength_missing", "arbiter_resolved"]

    # A retained corroborating passage keeps its own missing-strength fact.
    duplicates = candidates[:2]
    duplicate_verdicts = {0: replace(verdicts[0], evidence_strength="decisive"),
                          1: replace(verdicts[1], evidence_strength="")}
    merged = assemble_candidates(duplicates, sources={"s": SourceInfo("s", "Firm", "", "Title", "", "")},
        taxonomy=load_taxonomy(), snapshots=snapshots, verdicts=duplicate_verdicts)
    retained = source_records_from_assembly(processing=processing, documents={"s": doc}, candidates=duplicates,
        scored_calls=merged.scored_calls, verdicts=duplicate_verdicts, snapshots=snapshots, page_counts={},
        decisions=merged.decisions, survivors=merged.survivors, failures=merged.failures, checks={})
    [reason] = [r for r in retained.rows[0].review_reasons if r.code == "checker_strength_missing"]
    assert (reason.scope, reason.passage_id) == ("passage", retained.validated_calls[1].passage_id)


def test_unchecked_grouped_segment_keeps_its_rendered_locator():
    from marketsrecon.assemble import assemble_candidates
    from marketsrecon.schemas import SourceInfo
    from marketsrecon.source_producer import source_records_from_assembly

    doc_id = rc.document_version_id("s", "a" * 64, None)
    doc = rc.DocumentVersion(doc_id, "s", "Firm", "firm", "Title", "", "md", "", None,
                             "", "g", "a" * 64, None, None, (), (), ())
    pid = rc.processing_id("extraction", "unknown", None, "b" * 64, "c" * 64, {}, ())
    processing = rc.ProcessingRef(pid, "extraction", "unknown", None, "b" * 64, "c" * 64, {}, ())
    quote = "Duration is attractive for the coming year."
    candidate = CandidateCall("s", "char:0-100", "Duration", "Duration", "exact", "O", "directional",
        "prose", (quote,), "p.1", "reason", chunk_kind="text_chars", chunk_char_start=0,
        chunk_char_end=100, document_version_id=doc_id)
    snapshots = {("s", candidate.chunk_id): quote * 40}
    verdicts = {}
    sources = {"s": SourceInfo("s", "Firm", "", "Title", "", ""),
               "other": SourceInfo("other", "Firm", "31/12/2026", "Companion", "", "")}
    result = assemble_candidates([candidate], sources=sources, taxonomy=load_taxonomy(),
                                  snapshots=snapshots, verdicts=verdicts, group_map={"s": "g", "other": "g"})
    segment = result.commentaries[0].segments[0]
    records = source_records_from_assembly(processing=processing, documents={"s": doc}, candidates=[candidate],
        scored_calls=result.scored_calls, verdicts=verdicts, snapshots=snapshots, page_counts={},
        decisions=result.decisions, survivors=result.survivors, failures=result.failures, checks={},
        segment_locators={id(candidate): segment.locator}, checker_attempts={"s": ("d" * 32, 3)},
        source_infos=sources, group_map={"s": "g", "other": "g"})
    assert records.passages[0].page_outcome == "not_checked"
    assert records.passages[0].locator.display == "p.1 (Title)"
    assert records.passages[0].checker.status == "missing"
    assert records.passages[0].checker.model_record == rc.ModelRecordRef("d" * 32, 3)
    assert records.rows[0].group_date_iso == "2026-12-31"


def test_arbiter_record_reference_survives_assembly(tmp_path):
    import subprocess
    from marketsrecon.assemble import assemble_candidates
    from marketsrecon.recording import RecordingContext
    from marketsrecon.run import _make_arbiter
    from marketsrecon.schemas import SourceInfo

    candidate = CandidateCall("s", "char:0-100", "Duration", "Duration", "exact", "O", "directional",
        "prose", ("Duration is attractive for the coming year.",), "p.1", "reason")
    other = replace(candidate, view="U")
    def runner(command, prompt):
        return subprocess.CompletedProcess(command, 0, '{"winning_index": 0, "reasoning": "winner"}', "")
    arbiter = _make_arbiter("conventions", engine="claude", model="sonnet", effort="medium", runner=runner,
                            context=RecordingContext("test", tmp_path / "records", "run"))
    result = assemble_candidates([candidate, other], sources={"s": SourceInfo("s", "Firm", "", "Title", "")},
        taxonomy=load_taxonomy(), snapshots={("s", candidate.chunk_id): candidate.evidence_quote * 40},
        arbiter=arbiter)
    assert result.decisions[0].kind == "assembly_arbiter"
    assert result.decisions[0].model_attempt[1] == 1


def test_failed_companion_metadata_keeps_valid_date_tokens():
    from marketsrecon.source_producer import group_input_date

    assert group_input_date("31/12/2026 09:00") == "2026-12-31"
    assert group_input_date("published 01/02/2026; revised 03/04/2026") == "2026-04-03"
    assert group_input_date("31/02/2026") is None
    assert group_input_date("") is None
    for text in ("x31/12/2026x", "131/12/2026", "31/12/20261"):
        assert group_input_date(text) is None
