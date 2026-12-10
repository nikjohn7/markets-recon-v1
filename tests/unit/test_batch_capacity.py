"""Exercise one 105-source batch through the run and reconcile commands."""

import csv
import json
import subprocess
from collections import Counter

from marketsrecon import llm, reconcile, results, run
from marketsrecon.csvio import read_csv


def test_single_batch_reconciles_105_sources(tmp_path, monkeypatch):
    boundary_positions = {20, 21}
    failed_positions = {7, 105}
    boundary_firm = "Synthetic Boundary Firm"
    boundary_titles = {f"Outlook {position:03}" for position in boundary_positions}
    source_csv = tmp_path / "sources.csv"
    quotes = {}
    failures_by_source = {}
    boundary_sources = set()
    with source_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["firm", "date", "source", "url", "local_file"])
        for position in range(1, 106):
            firm = boundary_firm if position in boundary_positions else f"Synthetic Firm {position:03}"
            title = f"Outlook {position:03}"
            source_id = f"{firm} {title}".lower().replace(" ", "-")
            path = tmp_path / f"outlook-{position:03}.md"
            writer.writerow([firm, "2026-01-01", title, "", path])
            if position in failed_positions:
                path.write_bytes(b"\xff")
                failures_by_source[source_id] = (firm, title)
            else:
                quote = f"We are overweight US large-cap equities in model portfolio {position:03}."
                path.write_text(quote + "\n", encoding="utf-8")
                quotes[source_id] = quote
                if position in boundary_positions:
                    boundary_sources.add(source_id)

    analyzed = Counter()
    checked = Counter()
    scope_calls = []

    def fake_runner(command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "chunk_id" in inputs:
            source_id, chunk_id = inputs["source_id"], inputs["chunk_id"]
            analyzed[source_id] += 1
            payload = {
                "summary": "Synthetic portfolio stance",
                "candidates": [{
                    "source_id": source_id, "chunk_id": chunk_id, "view": "O",
                    "sub_asset_raw": "US Large Cap", "sub_asset_class": "US Large Cap",
                    "taxonomy_match": "exact", "call_language": "explicit_stance",
                    "evidence_kind": "prose", "evidence_quote": quotes[source_id],
                    "locator": chunk_id, "reasoning": "Explicit overweight.",
                }],
            }
        elif "candidates" in inputs:
            source_id = inputs["source_id"]
            checked[source_id] += 1
            [candidate] = inputs["candidates"]
            assert candidate["evidence_quote"] == quotes[source_id]
            payload = {"verdicts": [{
                "index": candidate["index"], "supports_view": "pass", "forward_looking": "pass",
                "asset_match": "pass", "evidence_strength": "decisive",
            }]}
        else:
            [group] = inputs["groups"]
            scope_calls.append({row["source_title"] for row in group["rows"]})
            payload = {"groups": [{
                "group_id": group["group_id"], "verdict": "same_claim",
                "reason": "Both outlooks express the same US large-cap stance.",
            }]}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(llm, "_default_runner", fake_runner)
    out_root = tmp_path / "batches"
    run_id = "synthetic-capacity"
    monkeypatch.setattr("sys.argv", [
        "run", "--sources", str(source_csv), "--run-id", run_id, "--out-root", str(out_root),
    ])
    assert run.main() == 0
    batch_dir = out_root / run_id
    reconciled_dir = batch_dir / "reconciled"
    assert reconcile.main([
        "--outputs", str(batch_dir / "output.csv"), "--out-dir", str(reconciled_dir),
    ]) == 0

    expected_successes = Counter(quotes.keys())
    assert analyzed == checked == expected_successes
    assert scope_calls == []
    results_path = reconciled_dir / "results.json"
    assert list(out_root.rglob("results.json")) == [results_path]
    data = results.load_results(results_path.read_text(encoding="utf-8"))

    assert Counter(document.source_id for document in data.documents) == expected_successes
    assert Counter(failure.reason_code for failure in data.failures) == {
        "ingest_error": len(failures_by_source),
        "merged_by_reconcile": 1,
    }
    ingest_failures = [failure for failure in data.failures if failure.reason_code == "ingest_error"]
    assert Counter(failure.source_ref for failure in ingest_failures) == Counter(failures_by_source.keys())
    assert all(failure.document_version_id is None for failure in ingest_failures)
    _, client_rows = read_csv(reconciled_dir / "failures-client.csv", spreadsheet_escaped=True)
    client_failures = Counter(
        (row["Firm"], row["Source"]) for row in client_rows
        if row["What happened"] == "Document could not be ingested"
    )
    assert client_failures == Counter(failures_by_source.values())

    documents = {document.document_version_id: document.source_id for document in data.documents}
    passages = {passage.passage_id: passage for passage in data.passages}
    all_retained_passages = [
        passages[passage_id] for row in data.results for passage_id in row.passage_ids
    ]
    assert Counter(documents[passage.document_version_id] for passage in all_retained_passages) == expected_successes
    assert all(
        passage.spans == (quotes[documents[passage.document_version_id]],)
        for passage in all_retained_passages
    )
    assert len(data.results) == len(quotes) - 1

    [merged] = [row for row in data.results if row.firm == boundary_firm]
    assert (merged.sub_asset_class, merged.view) == ("US Large Cap", "O")
    merged_passages = [passages[passage_id] for passage_id in merged.passage_ids]
    assert {documents[passage.document_version_id] for passage in merged_passages} == boundary_sources
    contributing_calls = {passage.call_id for passage in merged_passages}
    assert set(merged.lineage.contributing_call_ids) == contributing_calls
    [decision] = [decision for decision in data.decisions if decision.kind == "reconcile_exact_merge"]
    assert decision.decision_id in merged.lineage.decision_ids
    assert {member.primary_call_id for member in decision.members} == contributing_calls
    assert {member.role for member in decision.members} == {"winner", "merged"}
