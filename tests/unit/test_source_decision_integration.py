"""Synthetic source decisions exercised through final contract validation."""
from dataclasses import replace

import pytest

from marketsrecon import assemble, reconcile, results as rc, sharedevidence
from marketsrecon.csvio import write_csv
from marketsrecon.recording import RecordingContext
from marketsrecon.schemas import CandidateCall, CheckVerdict, SourceInfo
from marketsrecon.source_producer import source_records_from_assembly
from marketsrecon.source_records import parse_source_records, source_records_json
from marketsrecon.taxonomy import load_taxonomy
from tests.results_support import refreshed


QUOTE = "Duration and Long-Dated Bonds are attractive for the coming year."
SNAPSHOT = (QUOTE + " Additional synthetic context. ") * 40


def candidate(leaf="Duration", view="O", **changes):
    base = CandidateCall("source", "char:0-100", leaf, leaf, "exact", view, "directional",
                         "prose", (QUOTE,), "p.1", "Synthetic reasoning.",
                         chunk_kind="text_chars", chunk_char_start=0, chunk_char_end=100)
    return replace(base, **changes)


def build(tmp_path, candidates, *, verdicts=None, arbiter=None, judge=None, snapshot=SNAPSHOT):
    digest = "a" * 64
    doc_id = rc.document_version_id("source", digest, None)
    document = rc.DocumentVersion(doc_id, "source", "Firm", "firm", "Document", "", "md",
                                  "", None, "", None, digest, None, None, (), (), ())
    processing_id = rc.processing_id("extraction", "unknown", None, "b" * 64, "c" * 64, {}, ())
    processing = rc.ProcessingRef(processing_id, "extraction", "unknown", None, "b" * 64, "c" * 64, {}, ())
    sources = {"source": SourceInfo("source", "Firm", "", "Document", "")}
    snapshots = {("source", "char:0-100"): snapshot}
    if verdicts is None:
        verdicts = {i: CheckVerdict(i, "pass", "pass", "pass", "decisive") for i in range(len(candidates))}
    assembled = assemble.assemble_candidates(candidates, sources=sources, taxonomy=load_taxonomy(),
        snapshots=snapshots, verdicts=verdicts, arbiter=arbiter, shared_evidence_judge=judge)
    source = source_records_from_assembly(processing=processing, documents={"source": document},
        candidates=candidates, scored_calls=assembled.scored_calls, verdicts=verdicts,
        snapshots=snapshots, page_counts={}, decisions=assembled.decisions, survivors=assembled.survivors,
        failures=assembled.failures, checks={}, source_infos=sources)
    source_path = tmp_path / "source_records.json"
    source_path.write_text(source_records_json(source), encoding="utf-8")
    assert parse_source_records(source_path.read_text(encoding="utf-8")) == source
    csv_path = write_csv(tmp_path / "output.csv", assemble.OUTPUT_COLUMNS, assembled.output_rows,
                         spreadsheet_safe=False)
    context = RecordingContext("synthetic", tmp_path / "model-records", "reconcile")
    run = reconcile.run_reconcile([csv_path], use_llm=False, context=context)
    reconcile.write_outputs(run, tmp_path / "reconciled", [csv_path])
    final = rc.load_results((tmp_path / "reconciled" / "results.json").read_text(encoding="utf-8"))
    return source, final


def test_stated_over_implied_keeps_challenge_in_lineage(tmp_path):
    source, final = build(tmp_path, [candidate(), candidate(view="U", basis="inferred")])
    decision = next(d for d in source.decisions if d.kind == "assembly_stated_over_implied")
    assert {m.role for m in decision.members} == {"winner", "challenger"}
    assert {f.reason_code for f in final.failures} == {"implied_challenges_stated"}
    result = final.results[0]
    assert decision.decision_id in result.lineage.decision_ids
    assert len(result.lineage.displaced_call_ids) == 1
    assert "implied_challenge" in {r.code for r in result.review_reasons}


def test_unresolved_assembly_keeps_failures_without_result(tmp_path):
    source, final = build(tmp_path, [candidate(), candidate(view="U")], arbiter=lambda group: (None, "no decision"))
    decision = next(d for d in source.decisions if d.kind == "assembly_unresolved")
    assert {m.role for m in decision.members} == {"dropped_unresolved"}
    assert not final.results
    assert [f.reason_code for f in final.failures] == ["unresolved_conflict", "unresolved_conflict"]


def test_cross_leaf_drop_keeps_decision_and_failure(tmp_path):
    source, final = build(tmp_path, [candidate(), candidate(leaf="US Treasuries")])
    decision = next(d for d in source.decisions if d.kind == "assembly_cross_leaf")
    assert {m.role for m in decision.members} == {"kept", "dropped"}
    assert decision.decision_id in final.results[0].lineage.decision_ids
    assert [f.reason_code for f in final.failures] == ["duplicate_cross_leaf"]


def test_failed_shared_evidence_keeps_both_open(tmp_path):
    def failed(groups):
        return {group.group_id: sharedevidence.GroupVerdict((), "unavailable", failed=True) for group in groups}
    source, final = build(tmp_path, [candidate(), candidate(leaf="Long-Dated Bonds")], judge=failed)
    decision = next(d for d in source.decisions if d.kind == "assembly_shared_evidence_failed")
    assert len(final.results) == 2
    assert all(result.resolution.status == "unresolved" for result in final.results)
    assert all(decision.decision_id in result.resolution.unresolved_decision_ids for result in final.results)
    assert all("shared_evidence_unranked" in {r.code for r in result.review_reasons} for result in final.results)


def test_opposite_sibling_tripwire_is_structured(tmp_path):
    source, final = build(tmp_path, [candidate(), candidate(leaf="Long-Dated Bonds", view="U")])
    decision = next(d for d in source.decisions if d.kind == "assembly_sibling_tripwire")
    assert len(final.results) == 2
    assert all(decision.decision_id in result.lineage.decision_ids for result in final.results)
    assert all("sibling_opposite_views" in {r.code for r in result.review_reasons} for result in final.results)


@pytest.mark.parametrize("changes,verdict,code", [
    ({"conflict": True}, CheckVerdict(0, "pass", "pass", "pass", "decisive"), "within_source_conflict"),
    ({"view": "UNCERTAIN"}, CheckVerdict(0, "pass", "pass", "pass", "decisive"), "uncertain_view"),
    ({}, None, "checker_missing"),
    ({}, CheckVerdict(0, "unclear", "pass", "pass", "adequate"), "checker_unclear"),
    ({}, CheckVerdict(0, "pass", "pass", "pass", "thin"), "checker_thin"),
    ({}, CheckVerdict(0, "pass", "pass", "pass", ""), "checker_strength_missing"),
    ({"basis": "inferred"}, CheckVerdict(0, "pass", "pass", "pass", "decisive"), "basis_inferred"),
    ({"basis": "forecast_delta", "delta_value": 50.0, "delta_unit": "bp"},
     CheckVerdict(0, "pass", "pass", "pass", "decisive"), "basis_forecast_delta"),
    ({"call_language": "explicit_dial"}, CheckVerdict(0, "pass", "pass", "pass", "decisive"),
     "call_language_downgraded"),
])
def test_call_fact_reasons_come_from_source_stage(tmp_path, changes, verdict, code):
    source, final = build(tmp_path, [candidate(**changes)], verdicts={0: verdict} if verdict else {})
    assert code in {reason.code for reason in source.rows[0].review_reasons}
    assert code in {reason.code for reason in final.results[0].review_reasons}


@pytest.mark.parametrize("view,checker_overrides,status", [
    pytest.param("UNCERTAIN", {}, "none", id="uncertain-all-pass"),
    pytest.param("UNCERTAIN", {"forward_looking": "unclear"}, "none", id="uncertain-stance-only"),
    pytest.param("UNCERTAIN", {"supports_view": "unclear"}, "review", id="uncertain-direction-doubt"),
    pytest.param("UNCERTAIN", {"asset_match": "unclear"}, "review", id="uncertain-scope-doubt"),
    pytest.param("O", {"forward_looking": "unclear"}, "review", id="directional-stance-doubt"),
    pytest.param("O", {"supports_view": "unclear"}, "review", id="directional-direction-doubt"),
    pytest.param("O", {"asset_match": "unclear"}, "review", id="directional-scope-doubt"),
])
def test_checker_review_policy(tmp_path, view, checker_overrides, status):
    quote = "Duration could offer protection if growth slows." if view == "UNCERTAIN" else QUOTE
    snapshot = (quote + " Additional synthetic context. ") * 4
    verdict = replace(
        CheckVerdict(0, "pass", "pass", "pass", "adequate"),
        **checker_overrides,
    )
    _, final = build(
        tmp_path, [candidate(view=view, evidence_spans=(quote,))],
        verdicts={0: verdict}, snapshot=snapshot,
    )
    result, = final.results
    call, = final.validated_calls
    reasons = {reason.code: reason.severity for reason in result.review_reasons}
    assert result.review_status == call.review_status == status
    assert reasons.get("uncertain_view") == ("info" if view == "UNCERTAIN" else None)
    assert reasons.get("checker_unclear") == ("review" if status == "review" else None)
    if checker_overrides:
        assert result.band == "Medium"
        assert "checker_unconfirmed" in call.score_caps


def test_historical_uncertain_review_is_still_valid(tmp_path):
    _, final = build(tmp_path, [candidate(view="UNCERTAIN")])
    call, = final.validated_calls
    result, = final.results
    old_result = replace(result, review_status="review", review_reasons=tuple(
        replace(reason, severity="review") if reason.code == "uncertain_view" else reason
        for reason in result.review_reasons
    ))
    old_call = replace(call, review_status="review", review_policy=None)
    historical = refreshed(replace(final, validated_calls=(old_call,), results=(old_result,)))
    assert "review_policy" not in rc.to_plain(historical)["validated_calls"][0]
    assert rc.load_results(rc.dumps(historical)) == historical
    current = refreshed(replace(historical, validated_calls=(replace(old_call, review_policy=call.review_policy),)))
    with pytest.raises(rc.ResultsValidationError, match="review status does not follow the review rule"):
        rc.load_results(rc.dumps(current))


def test_uncertain_retained_evidence_can_raise_review(tmp_path):
    _, final = build(tmp_path, [candidate(view="UNCERTAIN"), candidate(view="UNCERTAIN", basis="inferred")],
        verdicts={0: CheckVerdict(0, "pass", "unclear", "pass", "adequate"),
                  1: CheckVerdict(1, "pass", "unclear", "unclear", "adequate")})
    result, = final.results
    assert result.review_status == "review"
    assert len(result.passage_ids) == 2
    reason, = [reason for reason in result.review_reasons if reason.code == "checker_unclear"]
    assert reason.passage_id == final.validated_calls[1].passage_id
    assert "Uncertain view; review required." not in result.display.reviewer_notes


def test_low_confidence_drives_strong_review(tmp_path):
    low = candidate(call_language="none", taxonomy_match="semantic", conflict=True)
    source, final = build(tmp_path, [low], snapshot=QUOTE)
    assert "low_confidence" in {reason.code for reason in source.rows[0].review_reasons}
    assert final.results[0].confidence < 50
    assert final.results[0].review_status == "strong_review"
