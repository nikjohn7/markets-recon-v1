"""Exercise the qualifier experiment through extraction and authoritative reconciliation."""

import json
import subprocess
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pypdfium2
import pytest

from marketsrecon import ingest, pdfinventory, reconcile, results, run
from marketsrecon.recording import RecordingContext, RecordingError
from marketsrecon.schemas import CandidateCall


LEAF = "US Equities"
AMBIGUOUS = "qualifier_attachment_ambiguous"
MACHINE_INPUTS = "## Machine-readable inputs\n"
REMOVED_CONFLICT_SENTENCE = " A changed view or contradiction is never a duplicate: emit it and set `conflict`."


def _source(tmp_path, source_id, body, firm="Fixture Firm"):
    path = tmp_path / f"{source_id}.md"
    path.write_text(body + "\n", encoding="utf-8")
    return ingest.SourceRecord(source_id, firm, "2026-01-01", source_id, "", "", "md", path)


def _candidate(quote, *, leaf=LEAF, view="O", **fields):
    return {
        "sub_asset_raw": leaf, "sub_asset_class": leaf, "view": view, "taxonomy_match": "exact",
        "call_language": "explicit_stance", "evidence_kind": "prose", "evidence_quote": quote,
        "reasoning": "The position applies as stated.", "basis": "stated", **fields,
    }


def _qualifier(quote, kind="sizing"):
    return {"kind": kind, "quote": quote}


def _later(quote, *, leaf=LEAF, view="O", kind="sizing"):
    return {"sub_asset_class": leaf, "view": view, "qualifiers": [_qualifier(quote, kind)]}


def _identified(candidate, inputs):
    return {
        "source_id": inputs["source_id"], "chunk_id": inputs["chunk_id"],
        "locator": inputs["chunk_id"], **candidate,
    }


@pytest.fixture
def pipeline(tmp_path):
    def execute(
        sources, extraction, *, run_id="qualifiers", treatment=True, scope=None, near=None,
        winner=None, rejected_stance=None, visual=None, reconcile_qualifiers=False,
        historical_scope=False,
        qualifier_prompt=run.QUALIFIER_ANALYZE_PROMPT,
    ):
        captured = {}

        def fake_runner(command, prompt):
            inputs = json.loads(prompt.rsplit(MACHINE_INPUTS, 1)[1])
            if "chunk_id" in inputs:
                stage = "extraction"
                chunk = inputs["chunk_id"]
                key = chunk if chunk.startswith("pdf:") else chunk.startswith("char:0-")
                candidates, later = extraction[inputs["source_id"], key]
                payload = {
                    "summary": "Outlook for the positions described here.",
                    "candidates": [_identified(candidate, inputs) for candidate in candidates],
                    "qualifier_only": later,
                }
            elif "evidence_quote" in inputs:
                stage = "visual"
                assert visual is not None
                payload = {"judgment": visual(inputs)}
            elif "quotes" in inputs:
                stage = "visual"
                assert visual is not None
                judgment = visual(inputs)
                payload = {"judgments": [{"quote_id": item["quote_id"], "judgment": judgment}
                                         for item in inputs["quotes"]]} if isinstance(judgment, str) else judgment
            elif "native_source_path" in inputs:
                stage = "checker"
                payload = {"verdicts": [
                    {
                        "index": candidate["index"], "asset_match": "pass", "forward_looking": "pass",
                        "supports_view": "fail" if candidate["evidence_quote"] == rejected_stance else "pass",
                        "evidence_strength": "decisive",
                    }
                    for candidate in inputs["candidates"]
                ]}
            elif "candidates" in inputs:
                stage = "arbiter"
                assert winner is not None
                [selected] = [candidate for candidate in inputs["candidates"] if candidate["view"] == winner]
                payload = {"winning_index": selected["index"], "reasoning": "The current stance supersedes the old one."}
            elif "clusters" in inputs:
                stage = "near"
                assert near is not None
                payload = {"clusters": [
                    {"cluster_id": cluster["cluster_id"], "groups": near(cluster)}
                    for cluster in inputs["clusters"]
                ]}
            else:
                stage = "scope"
                assert scope is not None
                payload = {"groups": [
                    {"group_id": group["group_id"], "verdict": scope(group), "reason": "Claim comparison."}
                    for group in inputs["groups"]
                ]}
            captured.setdefault(stage, []).append((inputs, prompt))
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

        _, chunk_failures, batch_dir = run.run_pipeline(
            sources=sources, run_id=run_id, engine="claude", runner=fake_runner,
            out_root=tmp_path / "runs", text_layout=ingest.FIXED_WIDTH_TEXT_LAYOUT, evidence_gate=False,
            **({"analyze_prompt": qualifier_prompt} if treatment else {}),
        )
        assert len(captured["extraction"]) == len(extraction)
        paths = [batch_dir / "output.csv"]
        out_dir = batch_dir / "reconciled"
        reconciled = reconcile.run_reconcile(
            paths, runner=fake_runner, near_leaf=near is not None,
            context=RecordingContext(run_id, out_dir / "model-records", "reconcile"),
            qualifier_experiment=reconcile_qualifiers,
            _recorded_scope=historical_scope,
        )
        reconcile.write_outputs(reconciled, out_dir, paths)
        published = results.load_results((out_dir / "results.json").read_text(encoding="utf-8"))
        return published, captured, chunk_failures

    return execute


def test_revised_prompt_deletes_only_the_conflict_sentence():
    original = run.QUALIFIER_ANALYZE_PROMPT.read_bytes()
    revised = run.QUALIFIER_REVISED_ANALYZE_PROMPT.read_bytes()
    sentence = REMOVED_CONFLICT_SENTENCE.encode()
    assert sha256(original).hexdigest() == "77e640c5d0add7aefe113e42dca4778d87ecb3b9635b2632bdf894992c167002"
    assert original.count(sentence) == 1
    assert revised == original.replace(sentence, b"")


def test_revised_prompt_bytes_match_the_reviewed_prompt():
    assert run.QUALIFIER_REVISED_ANALYZE_PROMPT.name == "analyze_qualifiers_revised.md"
    assert sha256(run.QUALIFIER_REVISED_ANALYZE_PROMPT.read_bytes()).hexdigest() == (
        "637b3f905dd3522783fcb138f5eabb5192e940b8ac71d15ea20dd25225a28afb"
    )
    assert run.QUALIFIER_ANALYZE_PROMPTS == {
        "original": run.QUALIFIER_ANALYZE_PROMPT, "revised": run.QUALIFIER_REVISED_ANALYZE_PROMPT,
    }


def test_qualifier_visual_page_budget_is_five():
    assert run.QUALIFIER_VISUAL_PAGE_BUDGET == 5


@pytest.mark.parametrize(("flags", "expected_prompt"), [
    ([], run.ANALYZE_PROMPT),
    (["--qualifier-experiment"], run.QUALIFIER_ANALYZE_PROMPT),
    (["--qualifier-experiment", "--qualifier-prompt-version", "original"], run.QUALIFIER_ANALYZE_PROMPT),
    (["--qualifier-experiment", "--qualifier-prompt-version", "revised"], run.QUALIFIER_REVISED_ANALYZE_PROMPT),
])
def test_cli_selects_qualifier_prompt(monkeypatch, flags, expected_prompt):
    monkeypatch.setattr("sys.argv", ["run", "--sources", "fixtures.csv", "--run-id", "test", *flags])
    monkeypatch.setattr(run, "load_sources", lambda _: [])

    def check_prompt(*, analyze_prompt, **kwargs):
        assert analyze_prompt == expected_prompt
        return SimpleNamespace(output_rows=[], failures=[]), [], Path("test")

    monkeypatch.setattr(run, "run_pipeline", check_prompt)
    assert run.main() == 0


def test_cli_qualifier_prompt_version_requires_the_experiment(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", [
        "run", "--sources", "fixtures.csv", "--run-id", "test", "--qualifier-prompt-version", "revised",
    ])
    with pytest.raises(SystemExit) as error:
        run.main()
    assert error.value.code == 2
    assert "--qualifier-prompt-version requires --qualifier-experiment" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("identity", "values", "stances"),
    [
        ("scope", ("whole portfolio", "growth sleeve"), (
            "We are overweight US equities in the whole portfolio.",
            "Within the growth sleeve, we separately hold US equities overweight.",
        )),
        ("horizon", ("this quarter", "next twelve months"), (
            "We are overweight US equities this quarter.",
            "We separately favor an overweight in US equities for the next twelve months.",
        )),
    ],
)
def test_distinct_scopes_and_horizons_reach_reconciliation(tmp_path, pipeline, identity, values, stances):
    source = _source(tmp_path, "outlook", "\n\n".join(stances))
    candidates = [_candidate(quote, **{identity: value}) for quote, value in zip(stances, values, strict=True)]

    data, requests, chunk_failures = pipeline([source], {("outlook", True): (candidates, [])})
    assert not chunk_failures
    assert "scope" not in requests
    [row] = data.results
    assert (row.sub_asset_class, row.view) == (LEAF, "O")
    assert all(value in row.display.reviewer_notes for value in values)
    passages = {passage.passage_id: passage for passage in data.passages}
    assert {passages[pid].spans for pid in row.passage_ids} == {(quote,) for quote in stances}


def test_distinct_scopes_merge_duplicate_identity_with_lineage(tmp_path, pipeline):
    quotes = ("We overweight US equities in the US sleeve.",
              "We favor US equities in the US sleeve.",
              "We overweight US equities in the European sleeve.")
    sources = [_source(tmp_path, f"outlook-{i}", quote) for i, quote in enumerate(quotes)]
    extraction = {(source.source_id, True): ([_candidate(quote, scope=scope)], [])
                  for source, quote, scope in zip(sources, quotes, ("US", "US", "Europe"))}
    data, _, _ = pipeline(sources, extraction)
    [row] = data.results
    assert len(row.lineage.contributing_call_ids) == 3
    assert sum(f.reason_code == "merged_by_reconcile" for f in data.failures) == 2
    from marketsrecon.result_projection import exact_audit_rows
    assert len(exact_audit_rows(data)) == 3


def test_conflict_rule_keeps_the_verified_qualifier_without_a_model_call(tmp_path, pipeline):
    over = "We are overweight US equities."
    under = "We are underweight US equities."
    qualification = "The overweight applies only to the retirement book."
    sources = [_source(tmp_path, "first", f"{over}\n\n{qualification}"),
               _source(tmp_path, "second", under)]
    extraction = {
        ("first", True): ([_candidate(over, qualifiers=[_qualifier(qualification, "scope")])], []),
        ("second", True): ([_candidate(under, view="U")], []),
    }

    data, requests, _ = pipeline(sources, extraction, reconcile_qualifiers=True)
    assert "scope" not in requests
    [row] = data.results
    assert row.view == "UNCERTAIN"
    assert {decision.kind for decision in data.decisions if decision.stage == "exact_scope"} == {
        "reconcile_exact_rule_uncertain"}
    assert {qualifier.quote for qualifier in row.qualifiers} == {qualification}


def test_recency_moves_the_dropped_rows_qualifier_to_its_failure_row(tmp_path, pipeline):
    over = "We are overweight US equities."
    under = "We are underweight US equities."
    qualification = "The overweight applies only to the retirement book."
    # The run reads a document's date from its own text, never the source list.
    older = _source(tmp_path, "first", f"1 January 2026\n\n{over}\n\n{qualification}")
    newer = _source(tmp_path, "second", f"1 February 2026\n\n{under}")
    extraction = {
        ("first", True): ([_candidate(over, qualifiers=[_qualifier(qualification, "scope")])], []),
        ("second", True): ([_candidate(under, view="U")], []),
    }

    data, requests, _ = pipeline([older, newer], extraction, reconcile_qualifiers=True)
    assert "scope" not in requests
    [row] = data.results
    assert sorted(d.date_iso for d in data.documents) == ["2026-01-01", "2026-02-01"]
    [decision] = [d for d in data.decisions if d.stage == "exact_scope"]
    assert (row.view, decision.kind, decision.rule) == ("U", "reconcile_exact_rule_resolved", "recency")
    assert row.qualifiers == ()
    assert len(row.lineage.displaced_call_ids) == 1
    [failure] = [f for f in data.failures if f.reason_code == "superseded_by_reconcile"]
    assert failure.call_id in row.lineage.displaced_call_ids and not failure.evidence_retained
    assert {qualifier.quote for qualifier in failure.qualifiers} == {qualification}


def test_later_qualifier_matches_exact_source_leaf_and_view(tmp_path, pipeline):
    portfolio = "We are overweight US equities in the total portfolio."
    sleeve = "For the defensive sleeve, we also hold an overweight in US equities."
    gold = "We are neutral on gold."
    other_us = "Our US equities allocation remains overweight."
    other_uk = "The committee holds an overweight in UK equities."
    cap = "Size increases are capped at two percent."
    single = "Keep this gold exposure in listed funds."
    wrong_view = "This clause is scoped to the underweight."
    wrong_leaf = "Cap the UK position at one percent."
    prior_only = "The funding sleeve may supply new capital."
    # Keep the proposed excerpts clear of the real fixed-width chunk boundary.
    outlook = _source(
        tmp_path, "outlook",
        "\n\n".join((portfolio, sleeve, gold, prior_only, "Background. " * 690,
                     cap, single, wrong_view, wrong_leaf)),
    )
    other = _source(tmp_path, "another-outlook", f"{other_us}\n\n{other_uk}", firm="Other Fixture Firm")
    extraction = {
        ("outlook", True): ([
            _candidate(portfolio, scope="total portfolio"),
            _candidate(sleeve, scope="defensive sleeve"),
            _candidate(gold, leaf="Gold/Precious", view="N"),
        ], []),
        ("outlook", False): ([], [
            _later(cap), _later(single, leaf="Gold/Precious", view="N", kind="instrument"),
            _later(wrong_view, view="U"), _later(wrong_leaf, leaf="UK Equities"), _later(prior_only),
        ]),
        ("another-outlook", True): ([_candidate(other_us), _candidate(other_uk, leaf="UK Equities")], []),
    }
    data, requests, _ = pipeline([outlook, other], extraction)
    assert len(data.results) == 4
    assert {candidate["evidence_quote"] for payload, _ in requests["checker"] for candidate in payload["candidates"]} == {
        portfolio, sleeve, gold, other_us, other_uk,
    }
    [us_row] = [row for row in data.results if row.firm == outlook.firm and row.sub_asset_class == LEAF]
    assert {item.quote for item in us_row.qualifiers} == {cap}
    assert all(scope in us_row.display.reviewer_notes for scope in ("total portfolio", "defensive sleeve"))
    assert {reason.code for reason in us_row.review_reasons if reason.severity == "review"} == {AMBIGUOUS}
    [gold_row] = [row for row in data.results if row.sub_asset_class == "Gold/Precious"]
    assert [item.quote for item in gold_row.qualifiers] == [single]
    assert gold_row.review_status == "none"
    assert all(not row.qualifiers and row.review_status == "none" for row in data.results if row.firm == other.firm)
    assert Counter(failure.reason_code for failure in data.failures) == {
        "qualifier_unattached": 2, "qualifier_quote_not_found": 1,
        "merged_by_reconcile": 1,
    }
    unattached = {
        qualifier.quote for failure in data.failures if failure.reason_code == "qualifier_unattached"
        for qualifier in failure.qualifiers
    }
    assert unattached == {wrong_view, wrong_leaf}
    [rejected] = [failure for failure in data.failures if failure.reason_code == "qualifier_quote_not_found"]
    assert rejected.rejected_qualifier.quote == prior_only
    snapshot = (tmp_path / "runs/work/qualifiers/outlook/snapshot.txt").read_text(encoding="utf-8")
    documents = {document.document_version_id: document.source_id for document in data.documents}
    assert {qualifier.quote for qualifier in data.validated_qualifiers} == {cap, single, wrong_view, wrong_leaf}
    for qualifier in data.validated_qualifiers:
        assert documents[qualifier.document_version_id] == outlook.source_id
        assert qualifier.evidence_origin == "markdown"
        span = qualifier.char_span
        assert span.start >= ingest.HTML_CHAR_CHUNK_SIZE
        assert snapshot[span.start:span.end] == qualifier.quote


def test_two_scopes_survive_arbitration_of_a_conflict_in_one_scope(tmp_path, pipeline):
    portfolio = "We are overweight US equities in the total portfolio."
    sleeve = "The growth sleeve is also overweight US equities."
    older = "The total portfolio previously held US equities underweight."
    source = _source(tmp_path, "outlook", "\n\n".join((portfolio, sleeve, older)))
    extraction = {("outlook", True): ([
        _candidate(portfolio, scope="total portfolio", conflict=True),
        _candidate(sleeve, scope="growth sleeve"),
        _candidate(older, scope="Total  portfolio", view="U", conflict=True),
    ], [])}

    data, requests, _ = pipeline([source], extraction, winner="O")
    assert len(requests["arbiter"]) == 1
    assert "scope" not in requests
    assert len(requests["arbiter"][0][0]["candidates"]) == 2
    [row] = data.results
    assert len(row.passage_ids) == 2
    assert all(scope in row.display.reviewer_notes for scope in ("total portfolio", "growth sleeve"))
    assert {failure.reason_code for failure in data.failures} == {"arbitrated_out", "merged_by_reconcile"}


def test_duplicate_unions_survive_assembly_exact_and_near_leaf(tmp_path, pipeline):
    general = "We overweight AI equities across technology allocations."
    repeat = "We hold a standing overweight in AI equities."
    exact = "AI equities remain our technology overweight."
    related = "We keep technology equities overweight through our AI allocation."
    limits = (
        "This tilt is restricted to listed companies.",
        "Position sizes may rise by one percent at most.",
        "Begin with companies that already generate operating profit.",
        "Use unlevered instruments for the allocation.",
    )
    related_leaf = "IT/Tech/Telecomms (inc. AI)"
    sources = [
        _source(tmp_path, "first", "\n\n".join((general, repeat, *limits[:2]))),
        _source(tmp_path, "second", f"{exact}\n\n{limits[2]}"),
        _source(tmp_path, "third", f"{related}\n\n{limits[3]}"),
    ]
    extraction = {
        ("first", True): ([
            _candidate(general, leaf="AI", qualifiers=[_qualifier(limits[0], "mandate")]),
            _candidate(repeat, leaf="AI", qualifiers=[_qualifier(limits[1])]),
        ], []),
        ("second", True): ([_candidate(exact, leaf="AI", qualifiers=[_qualifier(limits[2], "quality")])], []),
        ("third", True): (
            [_candidate(related, leaf=related_leaf, qualifiers=[_qualifier(limits[3], "instrument")])], [],
        ),
    }

    def near(cluster):
        assert {row["leaf"] for row in cluster["rows"]} == {"AI", related_leaf}
        return [{
            "member_row_ids": [row["row_id"] for row in cluster["rows"]],
            "relationship": "same_claim", "canonical_leaf": "AI", "reason": "The same implementation.",
        }]

    data, requests, chunk_failures = pipeline(sources, extraction, near=near)
    assert not chunk_failures
    assert "near" in requests and "scope" not in requests
    [row] = data.results
    assert (row.sub_asset_class, row.view) == ("AI", "O")
    assert Counter(item.quote for item in row.qualifiers) == Counter(limits)
    assert len(row.lineage.contributing_call_ids) == 4
    assert {"assembly_same_view", "reconcile_exact_merge", "reconcile_near_leaf_merge"} <= {
        decision.kind for decision in data.decisions if decision.decision_id in row.lineage.decision_ids
    }


@pytest.mark.parametrize(
    ("experiment", "verdict", "near_view", "carries"),
    [
        (False, "same_claim", None, False),
        (True, "distinct_claims", None, False),
        (True, "same_claim", None, True),
        (True, "same_claim", "O", True),
        (True, "same_claim", "U", False),
    ],
)
def test_qualifiers_from_exact_precedence_follow_the_same_claim_and_view(
    tmp_path, pipeline, experiment, verdict, near_view, carries,
):
    leaf = "AI"
    older = "We hold AI equities overweight in this allocation."
    older_repeat = "We maintain our overweight position in AI equities."
    current = "We currently hold an overweight in AI equities."
    opposite = "We hold AI equities underweight for this period."
    limits = ("Hold listed shares only.", "Use cash instruments only.")
    opposite_limit = "Apply the underweight to the core book only."
    sources = [
        _source(tmp_path, "older", "\n\n".join(("Published 1 January 2026", older, older_repeat, *limits))),
        _source(tmp_path, "opposite", f"Published 1 January 2026\n\n{opposite}\n\n{opposite_limit}"),
        _source(tmp_path, "current", f"Published 2 January 2026\n\n{current}"),
    ]
    extraction = {
        ("older", True): ([_candidate(quote, leaf=leaf, qualifiers=[_qualifier(limit)])
                           for quote, limit in zip((older, older_repeat), limits, strict=True)], []),
        ("opposite", True): ([_candidate(opposite, leaf=leaf, view="U", qualifiers=[_qualifier(opposite_limit)])], []),
        ("current", True): ([_candidate(current, leaf=leaf)], []),
    }

    def near(cluster):
        [related] = [row for row in cluster["rows"] if row["leaf"] != leaf]
        return [{
            "member_row_ids": [row["row_id"] for row in cluster["rows"]], "primary_row_id": related["row_id"],
            "relationship": "same_claim", "canonical_leaf": leaf, "reason": "The same allocation.",
        }]

    if near_view is not None:
        related = "Our technology position implements our adopted view on AI."
        sources.append(_source(tmp_path, "related", related))
        extraction["related", True] = ([_candidate(related, leaf="IT/Tech/Telecomms (inc. AI)", view=near_view)], [])

    data, _, _ = pipeline(sources, extraction, scope=lambda _: verdict, historical_scope=True,
                          near=near if near_view else None, reconcile_qualifiers=experiment)
    summary = tmp_path / "runs/qualifiers/reconciled/reconcile-summary.md"
    assert ("`--qualifier-experiment`" in summary.read_text(encoding="utf-8")) == experiment
    [row] = data.results
    assert row.view == (near_view or "O")
    assert {item.quote for item in row.qualifiers} == (set(limits) if carries else set())
    [decision] = [d for d in data.decisions if d.kind == "reconcile_exact_precedence"]
    assert decision.verdict == verdict
    dropped_calls = {cid for member in decision.members if member.role == "superseded" for cid in member.call_ids}
    assert dropped_calls <= set(row.lineage.displaced_call_ids)
    assert dropped_calls.isdisjoint(row.lineage.contributing_call_ids)
    failures = [f for f in data.failures if f.reason_code == "superseded_by_reconcile"]
    assert len(failures) == 2
    assert all(f.related_result_id == row.result_id and not f.evidence_retained for f in failures)
    assert {f.view: {q.quote for q in f.qualifiers} for f in failures} == {
        "O": set() if carries else set(limits), "U": {opposite_limit},
    }
    if carries:
        with pytest.raises(results.ResultsValidationError, match="missing from every final result and failure row"):
            results.validate_results(_with_result_qualifiers(data, ()))

    invalid_quote = limits[0] if verdict == "distinct_claims" or near_view == "U" else opposite_limit
    invalid = next(q for q in data.validated_qualifiers if q.quote == invalid_quote)
    changed = _with_result_qualifiers(data, (*row.qualifiers, invalid))
    with pytest.raises(results.ResultsValidationError, match="does not match its retained stance lineage"):
        results.validate_results(changed)


@pytest.mark.parametrize("qualifier_prompt", [run.QUALIFIER_ANALYZE_PROMPT, run.QUALIFIER_REVISED_ANALYZE_PROMPT])
def test_conflict_arbitration_and_checker_ledger_are_preserved(tmp_path, pipeline, qualifier_prompt):
    overweight = "We initially held US equities overweight."
    underweight = "Our current US equity allocation is now underweight."
    expired = "Limit the original overweight to established issuers."
    valid = "Reduce the position only in liquid names."
    paraphrased = "Reduce the position only in highly liquid names."
    scope_marker = "Surplus allocation book"
    horizon_marker = "Through the next committee review"
    first = "\n\n".join((overweight, underweight, expired, valid, "Background. " * 690))
    source = _source(tmp_path, "conflict", f"{first}\n\nPlaceholder for the second extraction part.")
    candidates = [
        _candidate(overweight, conflict=True, qualifiers=[_qualifier(expired, "quality")]),
        _candidate(underweight, view="U", conflict=True, scope=scope_marker, horizon=horizon_marker,
                   qualifiers=[_qualifier(valid, "condition"), _qualifier(paraphrased, "condition")]),
    ]
    extraction = {("conflict", True): (candidates, []), ("conflict", False): ([], [])}
    baseline, old_requests, old_failures = pipeline(
        [source], extraction, run_id="historical", treatment=False, winner="U",
    )
    treatment, new_requests, _ = pipeline([source], extraction, winner="U", qualifier_prompt=qualifier_prompt)
    [processing] = [record for record in treatment.processing if record.stage == "extraction"]
    assert processing.prompt_sha256[qualifier_prompt.name] == sha256(qualifier_prompt.read_bytes()).hexdigest()
    assert not old_failures
    [old] = baseline.results
    [treated] = treatment.results
    assert old.view == treated.view == "U"
    assert old.confidence == treated.confidence
    assert {reason.code for reason in old.review_reasons} == {reason.code for reason in treated.review_reasons}
    assert not old.qualifiers
    assert not baseline.validated_qualifiers
    assert [item.quote for item in treated.qualifiers] == [valid]
    assert new_requests["arbiter"] == old_requests["arbiter"]
    for data in (baseline, treatment):
        [decision] = [decision for decision in data.decisions if decision.kind == "assembly_arbiter"]
        assert {member.role for member in decision.members} == {"winner", "arbitrated_out"}
    [displaced] = [failure for failure in treatment.failures if failure.reason_code == "arbitrated_out"]
    assert [item.quote for item in displaced.qualifiers] == [expired]
    [rejected] = [failure for failure in treatment.failures if failure.reason_code == "qualifier_quote_not_found"]
    assert (rejected.rejected_qualifier.kind, rejected.rejected_qualifier.quote) == ("condition", paraphrased)
    [(old_inputs, old_prompt)] = old_requests["checker"]
    [(new_inputs, new_prompt)] = new_requests["checker"]
    # The staged native document paths differ by run ID. The rest of the
    # historical checker payload, including every byte of its ledger, must match.
    old_path = old_inputs["native_source_path"]
    new_path = new_inputs["native_source_path"]
    assert new_prompt.replace(new_path, old_path).encode() == old_prompt.encode()
    assert all(set(candidate).isdisjoint({"scope", "horizon", "qualifiers"}) for candidate in new_inputs["candidates"])
    assert all(piece not in new_prompt for piece in (scope_marker, horizon_marker, expired, valid, paraphrased))
    second_extractor = new_requests["extraction"][1][1]
    assert (REMOVED_CONFLICT_SENTENCE in second_extractor) == (qualifier_prompt == run.QUALIFIER_ANALYZE_PROMPT)
    assert scope_marker in second_extractor and horizon_marker in second_extractor
    assert "qualifiers=2" in second_extractor


def test_weak_commentary_cannot_supply_a_stance(tmp_path, pipeline):
    weak = "Smaller moves might be preferable if volatility rises."
    source = _source(tmp_path, "commentary", weak)
    data, requests, _ = pipeline([source], {("commentary", True): (
        [_candidate(weak, call_language="implied", basis="inferred")], [_later(weak, kind="condition")],
    )}, rejected_stance=weak)
    assert not data.results
    assert not data.validated_calls
    assert "arbiter" not in requests
    assert Counter(failure.reason_code for failure in data.failures) == {
        "checker_sign_mismatch": 1, "qualifier_unattached": 1,
    }


def _with_result_qualifiers(data, qualifiers):
    [row] = data.results
    changed_row = replace(row, qualifiers=qualifiers)
    version = results.result_version(
        changed_row, {item.passage_id: item for item in data.passages},
        {item.call_id: item for item in data.validated_calls},
        {item.candidate_id: item for item in data.candidates},
    )
    changed = replace(data, results=(replace(changed_row, result_version=version),))
    return replace(changed, content_sha256=results.content_sha256(changed))


def test_dropping_validated_qualifier_fails_after_rehash(tmp_path, pipeline):
    stance = "We are overweight US equities."
    limit = "Add exposure only through existing mandates."
    source = _source(tmp_path, "outlook", f"{stance}\n\n{limit}")
    data, _, chunk_failures = pipeline([source], {("outlook", True): (
        [_candidate(stance, qualifiers=[_qualifier(limit, "mandate")])], [],
    )})
    assert not chunk_failures
    [row] = data.results
    [qualifier] = row.qualifiers
    assert qualifier in data.validated_qualifiers
    with pytest.raises(results.ResultsValidationError, match="qualifier"):
        results.validate_results(_with_result_qualifiers(data, ()))


@pytest.mark.parametrize(("quote", "valid"), [("1", False), ("growth", False), ("11%", True)])
def test_markdown_qualifier_requires_whole_tokens(tmp_path, quote, valid):
    source = tmp_path / "outlook.md"
    source.write_text("The growthier segment has an 11% limit.")
    chunk = ingest.Chunk("char:0-40", "text", source)
    candidate = CandidateCall.from_mapping({
        "source_id": "fixture", "chunk_id": chunk.chunk_id, "locator": "text",
        **_candidate("The growthier segment", qualifiers=[_qualifier(quote)]),
    })
    candidate = replace(candidate, candidate_id="candidate")
    document = SimpleNamespace(source_id="fixture", document_version_id="document")
    accepted, failed = run._validate_qualifiers(chunk, [candidate], (), document, visual_pdf=None, pdf_texts={})
    assert bool(accepted) == valid
    assert bool(failed) != valid
    if valid:
        span = accepted[0].char_span
        assert source.read_text()[span.start:span.end] == quote


def test_pdf_qualifier_prefers_cited_page_and_rejects_out_of_range(tmp_path, monkeypatch):
    text = "Existing positions only."
    other = "Use only unlevered instruments."
    source = tmp_path / "outlook.pdf"
    chunk = ingest.Chunk("pdf:p2-3", "p.2-3", source, kind="paired_pdf_pages", pages=(2, 3))
    candidate = CandidateCall.from_mapping({
        "source_id": "fixture", "chunk_id": chunk.chunk_id, "locator": "p.3",
        **_candidate("We overweight US equities.", qualifiers=[_qualifier(text), _qualifier(other)]),
    })
    candidate = replace(candidate, candidate_id="candidate")
    monkeypatch.setattr(run, "_pdf_page_texts", lambda _: [other, text, text])
    document = SimpleNamespace(source_id="fixture", document_version_id="document")
    accepted, failed = run._validate_qualifiers(
        chunk, [candidate], (), document, visual_pdf=run.VisualPdfRequest(source, (2, 3), True), pdf_texts={},
    )
    [qualifier] = accepted
    assert (qualifier.physical_page, qualifier.evidence_origin, qualifier.char_span) == (3, "pdf", None)
    [failure] = failed
    assert failure.reason_code == "qualifier_quote_not_found"
    assert failure.rejected_qualifier.quote == other


@pytest.mark.parametrize(
    ("proposed", "page_text", "earlier_page_text", "page_verdicts", "verified_page", "visual_pages"),
    [
        ("Limit increases to two percent.", "Limit increas-\nes to two\npercent.", "", {}, 3, []),
        ("Use investment-grade assets only.", "Use investment-\ngrade assets only.", "", {}, 3, []),
        ("Hold only short maturity bonds.", "Hold only Other column\nshort maturity bonds.", "",
         {3: "present_verbatim"}, 3, [2, 3]),
        ("Start with the first sleeve.", "", "", {3: "present_verbatim"}, 3, [2, 3]),
        ("Use existing holdings only.", "", "Use existing holdings only.", {}, None, [2, 3]),
        ("Raise the limit.", "We do not raise the limit.", "", {3: "present_paraphrase"}, None, [2, 3]),
        ("Cap the position at 1 percent.", "Cap the position at 11 percent.", "", {}, None, [2, 3]),
        ("Hold only … maturity bonds.", "Hold only short maturity bonds.", "", {}, None, []),
        ("1%", "Hold 1%–2% for reserves.", "", {3: "present_verbatim"}, None, [2]),
        ("1%", "The limit is -\n1%.", "", {3: "present_verbatim"}, None, [2]),
        ("Cap at 102 percent.", "Cap at 10² percent.", "", {}, None, [2, 3]),
        ("grade", "Use investment-\ngrade assets.", "", {3: "present_verbatim"}, None, [2]),
        ("1", "The limit is 1 percent.", "", {3: "present_verbatim"}, None, [2]),
        ("1.0", "Use 1.0 percentage points.", "", {3: "present_verbatim"}, None, [2]),
        ("1", "Limit exposure to 1 000 units.", "", {3: "present_verbatim"}, None, [2]),
        ("1%", "The sleeve accounts for 1%ish.", "", {3: "present_verbatim"}, None, [2]),
        ("1%", "Hold 1% through 2% for reserves.", "", {3: "present_verbatim"}, None, [2]),
        ("2%", "Hold 1% up to 2% for reserves.", "", {3: "present_verbatim"}, None, [2]),
        ("Start with the first sleeve.", "", "", {3: "runner_missing"}, None, [2, 3]),
        ("Only the first tranche.", "", "", {2: "recording_error"}, None, [2]),
        ("Only the first tranche.", "", "", {2: "duplicate_id", 3: "omitted_id"}, None, [2, 3]),
    ],
    ids=["wrap", "compound", "scrambled", "image-only", "wrong-page", "paraphrase", "absent", "ellipsis",
         "range-prefix", "wrapped-sign", "exponent", "partial-compound", "dropped-unit",
         "dropped-unit-words", "digit-group", "unit-prefix", "range-through", "range-up-to", "runner-error",
         "optional-recorder-error", "invalid-ids"],
)
def test_pdf_later_qualifiers_require_verbatim_evidence_on_a_requested_page(
    tmp_path, monkeypatch, pipeline, proposed, page_text, earlier_page_text, page_verdicts,
    verified_page, visual_pages,
):
    stance = "We are overweight US equities."
    source = _source(tmp_path, "outlook", stance)
    pdf = tmp_path / "outlook.pdf"
    fixture = Path(__file__).parents[1] / "fixtures/printed_page.pdf"
    with pypdfium2.PdfDocument(fixture) as original, pypdfium2.PdfDocument.new() as paired:
        for _ in range(3):
            paired.import_pages(original, [0])
        paired.save(pdf)
    source = replace(source, pdf_path=pdf)
    layers = [earlier_page_text, "Notes for an adjacent allocation.", page_text]
    monkeypatch.setattr(run, "_pdf_page_texts", lambda _: layers)
    monkeypatch.setattr(
        ingest, "_extract_pdf_text", lambda *args, **kwargs: ("\n\n".join(layers), len(layers), (3,), (), ""),
    )
    monkeypatch.setattr(
        pdfinventory, "inventory_selection",
        lambda *args: SimpleNamespace(selected_pages=(2, 3), shadow_addition_pages=()),
    )

    attempted = []

    def visual(inputs):
        page = inputs["physical_page"]
        attempted.append((page, inputs))
        verdict = page_verdicts.get(page, "absent")
        if verdict == "runner_missing":
            raise FileNotFoundError("Synthetic runner missing")
        if verdict == "recording_error":
            raise RecordingError("Synthetic recording failure")
        if verdict == "duplicate_id":
            return {"judgments": [{"quote_id": 0, "judgment": "present_verbatim"}] * 2}
        if verdict == "omitted_id":
            return {"judgments": []}
        return verdict

    extraction = {("outlook", True): ([_candidate(stance)], []),
                  ("outlook", "pdf:p2-3"): ([], [_later(proposed)])}
    data, _, _ = pipeline([source], extraction, visual=visual)
    assert [page for page, _ in attempted] == visual_pages
    record_dir = tmp_path / "runs/work/qualifiers/model-records"
    records = [json.loads(path.read_text(encoding="utf-8")) for path in record_dir.glob("attempt-*.json")]
    visual_records = {record["inputs"]["physical_page"]: record
                      for record in records if record["stage"] == "visual_verifier"}
    assert set(visual_records) == set(visual_pages)
    assert sum(record["stage"] == "visual_verifier" for record in records) == len(visual_pages)
    for page, request in attempted:
        assert request["quotes"] == [{"quote_id": 0, "quote": proposed}]
        # The check reads the full original PDF; only the checked page is requested.
        original = tmp_path / "runs/work/qualifiers/outlook/outlook.pdf"
        assert request["native_source_path"] == str(original)
        assert original.read_bytes() == pdf.read_bytes()
        assert not (record_dir / "qualifier-pages").exists()
        record = visual_records[page]
        assert (record["source_id"], record["chunk_id"]) == (source.source_id, f"qualifiers:p{page}")
        assert record["visual_pdf"]["pdf_path"] == str(original)
        assert record["visual_pdf"]["requested_pages"] == [page]
        assert record["configuration"]["max_repair_attempts"] == 0
        assert {"rate_limit_retries", "rate_limit_restarts"} <= record["configuration"].keys()
        assert record["input_file_hashes"] == {str(original): sha256(pdf.read_bytes()).hexdigest()}
    [row] = data.results
    assert not data.failures
    [qualifier] = row.qualifiers
    assert data.validated_qualifiers == (qualifier,)
    assert (qualifier.quote, qualifier.evidence_origin, qualifier.physical_page) == (proposed, "pdf", verified_page)
    assert qualifier.target_candidate_id is None and qualifier.char_span is None
    assert qualifier.attachment_status == "not_independently_checked"
    if verified_page is not None:
        assert qualifier.verification_status == ("visual_verified" if visual_pages else "text_verified")
    elif any(page_verdicts.get(page, "absent") in {"absent", "present_paraphrase"} for page in visual_pages):
        assert qualifier.verification_status == "not_verified"
    else:
        assert qualifier.verification_status == "not_independently_checked"

    baseline, baseline_requests, _ = pipeline([source], extraction, run_id="historical", treatment=False)
    assert baseline_requests.keys() == {"extraction", "checker"}
    assert not baseline.validated_qualifiers and not baseline.failures


def test_qualifier_visual_budget_resets_per_document_and_preserves_unchecked_proposals(tmp_path, monkeypatch, pipeline):
    stance = "We are overweight US equities."
    pdf = tmp_path / "paired.pdf"
    with pypdfium2.PdfDocument.new() as paired:
        for _ in range(6):
            paired.new_page(612, 792).close()
        paired.save(pdf)
    monkeypatch.setattr(run, "_pdf_page_texts", lambda _: [""] * 6)
    monkeypatch.setattr(ingest, "_extract_pdf_text", lambda *args, **kwargs: ("", 6, (), (), ""))
    monkeypatch.setattr(pdfinventory, "inventory_selection",
                        lambda *args: SimpleNamespace(selected_pages=tuple(range(1, 7)), shadow_addition_pages=()))
    sources = [replace(_source(tmp_path, source_id, stance, firm=source_id), pdf_path=pdf)
               for source_id in ("synthetic-one", "synthetic-two")]
    first = "Use only listed instruments."
    second = "Use only existing holdings."
    unchecked = "The guidance covers new subscriptions."
    extraction = {}
    for source in sources:
        extraction[source.source_id, True] = ([_candidate(stance)], [])
        extraction[source.source_id, "pdf:p1-5"] = ([], [_later(first), _later(second)])
        extraction[source.source_id, "pdf:p6-6"] = ([], [_later(unchecked)])

    def visual(inputs):
        if inputs["physical_page"] == 1:
            assert [item["quote"] for item in inputs["quotes"]] == [first, second]
            return {"judgments": [{"quote_id": 0, "judgment": "present_verbatim"}]}
        assert [item["quote"] for item in inputs["quotes"]] == [second]
        return "absent"

    data, requests, _ = pipeline(sources, extraction, visual=visual)
    assert [inputs["physical_page"] for inputs, _ in requests["visual"]] == list(range(1, 6)) * 2
    assert len(data.results) == 2
    for row in data.results:
        by_quote = {q.quote: q for q in row.qualifiers}
        assert by_quote[first].physical_page == 1 and by_quote[first].verification_status == "visual_verified"
        assert by_quote[second].verification_status == "not_verified" and by_quote[second].physical_page is None
        assert by_quote[unchecked].verification_status == "not_independently_checked"
        assert by_quote[unchecked].physical_page is None and by_quote[unchecked].chunk.pages == (6,)
        assert {q.attachment_status for q in row.qualifiers} == {"not_independently_checked"}


def test_qualifier_batch_tries_in_scope_candidate_citation_first(tmp_path, monkeypatch):
    pdf = tmp_path / "outlook.pdf"
    quotes = ("Use existing holdings only.", "Allow no new hedges.")
    chunk = ingest.Chunk("pdf:p2-3", "p.2-3", pdf, kind="paired_pdf_pages", pages=(2, 3))
    candidate = CandidateCall.from_mapping({
        "source_id": "fixture", "chunk_id": chunk.chunk_id, "locator": "p.1, p.3",
        **_candidate("We overweight US equities.", qualifiers=[_qualifier(quote) for quote in quotes]),
    })
    candidate = replace(candidate, candidate_id="candidate")
    monkeypatch.setattr(run, "_pdf_page_texts", lambda _: ["", "", ""])
    document = SimpleNamespace(source_id="fixture", document_version_id="document")
    pending = []
    accepted, failures = run._validate_qualifiers(
        chunk, [candidate], (), document, visual_pdf=run.VisualPdfRequest(pdf, (2, 3), True),
        pdf_texts={}, pending_pdf=pending,
    )
    attempts = []

    def verify(path, page, batch):
        assert path == pdf
        attempts.append((page, batch))
        return {quotes[0]: "absent", quotes[1]: "present_verbatim"} if page == 3 else {quotes[0]: "present_verbatim"}

    checked = run._verify_pdf_qualifiers(pending, verify)
    assert not failures and attempts == [(3, quotes), (2, quotes[:1])]
    assert [(checked[q].physical_page, checked[q].candidate_cited_pages) for q in accepted] == [(2, (3,)), (3, (3,))]


def test_crossed_qualifier_citations_share_page_reads_and_favor_own_cited_location(tmp_path):
    pdf = tmp_path / "outlook.pdf"
    chunk = results.ChunkRef("pdf:p2-3", "paired_pdf_pages", (2, 3), None, None)
    a = results.ValidatedQualifier("sizing", "Use existing holdings only.", "doc", chunk, "pdf", LEAF, "O",
                                   candidate_cited_pages=(2,))
    b = replace(a, quote="Allow no new hedges.", candidate_cited_pages=(3,))
    requests = [run._PendingPdfQualifier(a, pdf, (2, 3)), run._PendingPdfQualifier(b, pdf, (3, 2))]
    pages = []

    def verify(path, page, quotes):
        assert path == pdf
        pages.append((page, quotes))
        return {quote: "present_verbatim" for quote in quotes}

    checked = run._verify_pdf_qualifiers(requests, verify)
    assert pages == [(2, (a.quote, b.quote)), (3, (b.quote,))]
    assert (checked[a].physical_page, checked[b].physical_page) == (2, 3)

    pages.clear()
    checked = run._verify_pdf_qualifiers(requests, verify, page_budget=1)
    assert pages == [(2, (a.quote, b.quote))] and set(checked) == {a}
