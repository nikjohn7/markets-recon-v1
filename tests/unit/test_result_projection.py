"""Exercise projections against the contract's synthetic decision shapes."""
from dataclasses import replace

from marketsrecon import result_projection as projection, results as rc
from tests.results_support import synthetic_results


def test_output_projection_uses_passages_and_result_order():
    data = synthetic_results()
    rows = projection.output_rows(replace(data, results=tuple(reversed(data.results))))
    first = min(data.results, key=lambda r: r.output_ordinal)
    assert rows[0]["Firm"] == first.firm
    assert rows[0]["review_flag"] == first.review_status
    merged = next(r for r in data.results if len(r.passage_ids) > 1)
    row = rows[merged.output_ordinal]
    passages = {p.passage_id: p for p in data.passages}
    for pid in merged.passage_ids:
        assert passages[pid].spans[0] in row["Verbatim Evidence"]


def test_audit_projection_includes_unresolved_and_near_leaf_supersede():
    data = synthetic_results(historical=True)
    exact = projection.exact_audit_rows(data)
    near = projection.near_leaf_audit_rows(data)
    assert any(row["action"] == "needs_human" for row in exact)
    assert any(row["mapping_action"] == "superseded" for row in near)
    assert any(row["mapping_action"] == "needs_human" for row in near)


def test_failure_projection_handles_non_candidate_failures_and_client_dedup():
    data = synthetic_results()
    failure = next(f for f in data.failures if f.reason_code == "ingest_error")
    repeat = replace(failure, occurrence=1, failure_id=rc.failure_id(
        failure.reason_code, failure.stage, failure.source_ref, failure.chunk_id,
        candidate=failure.candidate_id, decision=failure.decision_id, occurrence=1,
    ))
    data = replace(data, failures=(*data.failures, repeat))
    source = projection.source_failure_rows(data)
    document_failures = [row for row in source if row["reason_code"] == "ingest_error"]
    assert len(document_failures) == 2
    assert all(row["sub_asset_raw"] == "" for row in document_failures)
    client, reconciled = projection.failure_client_rows(data)
    assert sum(row["Source"] == failure.source_display for row in client) == 1
    assert len(reconciled) == sum(f.stage in {"exact_scope", "near_leaf"} for f in data.failures)
    assert all(row["What happened"] for row in client)
    assert projection.pagecheck_rows(data)
