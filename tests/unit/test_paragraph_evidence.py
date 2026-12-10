import json
import subprocess
from dataclasses import replace

import pytest

from marketsrecon import assemble, confidence, results
from marketsrecon.ingest import PARAGRAPH_TEXT_LAYOUT, SourceRecord
from marketsrecon.run import run_pipeline
from marketsrecon.schemas import CandidateCall, SourceInfo
from marketsrecon.source_records import parse_source_records
from marketsrecon.taxonomy import load_taxonomy


@pytest.mark.parametrize("checker_context", [False, True])
def test_text_call_uses_ingested_body_for_quote_and_passage_offsets(tmp_path, checker_context):
    previous = "We are underweight European corporate bonds."
    repeated = "We are overweight Japanese government bonds."
    prior_qualification = "Any increase depends on improved valuations."
    first = f"{previous} {repeated} " + ("Market background. " * 405) + prior_qualification
    current = f"{repeated} " + "Current market background. " * 30
    snapshot = f"Portfolio view\n\nFixed income\n\n{first}\n\n{current.rstrip()}\n"
    expected_start = len(f"Portfolio view\n\nFixed income\n\n{first}\n\n")
    extractor_summary = "Extractor-only summary marker"
    extractor_reasoning = "Extractor-only reasoning marker"
    source_path = tmp_path / "outlook.md"
    source_path.write_text(f"# Portfolio view\n\n## Fixed income\n\n{first}\n\n{current}\n", encoding="utf-8")
    source = SourceRecord("s", "Fixture Firm", "", "Outlook", "", "", "md", source_path)
    extraction_calls = []

    def runner(command, prompt):
        inputs = json.loads(prompt.split("## Machine-readable inputs\n", 1)[1])
        if "candidates" in inputs:
            assert extractor_summary in prompt
            supported, carried, mixed = inputs["candidates"]
            assert all(item["reasoning"] == extractor_reasoning for item in (supported, carried, mixed))
            assert all("source_passages" not in item for item in (supported, carried, mixed))
            assert all("evidence_context" not in item for item in (carried, mixed))
            if checker_context:
                window = supported["evidence_context"]
                assert f"{repeated} Current market background." in window
                assert prior_qualification in window
                assert previous not in window
                assert window in snapshot
                assert snapshot.index(window) > snapshot.index(repeated)
            else:
                assert "evidence_context" not in supported
            verdicts = [
                dict(index=item["index"], supports_view="pass", forward_looking="pass",
                     asset_match="pass", evidence_strength="decisive")
                for item in inputs["candidates"]
            ]
            output = {"verdicts": verdicts}
        else:
            extraction_calls.append(inputs["chunk_id"])
            calls = []
            if "### Previous paragraph (context only)" in prompt:
                prior, body = prompt.split("### Current chunk (new evidence)\n", 1)
                assert "### Governing headings (context only)\nPortfolio view\nFixed income" in prior
                assert f"### Previous paragraph (context only)\n{first}" in prior
                assert body.lstrip().startswith(current.rstrip())
                assert previous not in body
                base = dict(source_id="s", chunk_id="char:0-11", view="O",
                            sub_asset_raw="Duration", sub_asset_class="Duration",
                            taxonomy_match="exact", call_language="explicit_stance",
                            evidence_kind="prose", locator=inputs["chunk_id"],
                            reasoning=extractor_reasoning, paragraph_chunk=False,
                            chunk_char_start=0, chunk_char_end=len(first))
                calls = [dict(base, evidence_quote=repeated),
                         dict(base, evidence_quote=previous),
                         dict(base, evidence_quote=[previous, repeated])]
            output = {"summary": extractor_summary, "candidates": calls}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(output), stderr="")

    result, chunk_failures, run_dir = run_pipeline(
        sources=[source], run_id="synthetic", engine="claude", model="sonnet",
        checker_engine="claude", checker_model="sonnet",
        runner=runner, out_root=tmp_path, evidence_gate=False, checker_context=checker_context,
        text_layout=PARAGRAPH_TEXT_LAYOUT,
    )
    assert len(extraction_calls) == 2
    assert not chunk_failures
    assert [call.candidate.evidence_quote for call in result.scored_calls] == [repeated]
    assert [failure.reason_code for failure in result.failures] == ["quote_not_found"] * 2
    manifest = (run_dir / "manifest.md").read_text(encoding="utf-8")
    assert "- text layout: paragraph" in manifest
    records = parse_source_records((run_dir / "source_records.json").read_text(encoding="utf-8"))
    [passage] = records.passages
    chunk = records.candidates[0].chunk
    assert chunk.chunk_id == extraction_calls[1]
    assert passage.locator.char_span == results.CharSpan(expected_start, expected_start + len(repeated))
    assert records.validated_calls[0].read_quality_ok


@pytest.mark.parametrize(("limit", "peer_inside_adjacent", "expected"), [
    (3, False, ["heading", "carry", "adjacent overlap"]),
    (4, False, ["heading", "carry", "adjacent overlap", "peer"]),
    (4, True, ["ancestor", "heading", "carry", "adjacent overlap"]),
])
def test_checker_related_budget_preserves_adjacent_excerpt(limit, peer_inside_adjacent, expected):
    from marketsrecon.checker_sources import with_peer_passages

    def passage(start, text, role="related", **metadata):
        return dict(locator=f"char:{start}-{start + len(text)}", text=text, role=role, **metadata)

    primary = passage(100, "current", role="primary")
    heading = passage(60, "heading", context_kind="chunk_start_heading")
    carry = passage(80, "carry", context_kind="previous_chunk_paragraph")
    adjacent = passage(107, "adjacent overlap")
    related = [heading, carry, adjacent]
    if limit == 4:
        related.insert(0, passage(30, "ancestor", context_kind="chunk_start_heading"))
    peer = passage(116, "overlap", role="primary") if peer_inside_adjacent else passage(200, "peer", role="primary")

    passages = with_peer_passages([primary, *related], [peer], related_limit=limit)

    assert [item["text"] for item in passages if item["role"] == "related"] == expected
    assert primary in passages
    assert heading in passages
    assert carry in passages


@pytest.mark.parametrize("related_limit", [3, 6])
def test_checker_skips_separator_when_quote_opens_chunk(related_limit):
    from marketsrecon.checker_sources import paragraph_bounds, text_passages, with_peer_passages

    heading = "Sovereign holdings"
    previous = "We have increased duration since June."
    quote = "We would add to that position."
    qualification = "Only if valuations improve at month end."
    peer_text = "Other maturities remain attractive."
    snapshot = "\n\n".join((heading, previous, quote, qualification, peer_text))
    start, end = snapshot.index(quote), snapshot.index(qualification)
    candidate = CandidateCall(
        "s", f"char:{start}-{end}", "Duration", "Duration", "exact", "O",
        "explicit_stance", "prose", (quote,), f"char:{start}-{end}", "reason",
        chunk_kind="text_chars", chunk_char_start=start, chunk_char_end=end, paragraph_chunk=True,
    )
    previous_start = snapshot.index(previous)
    passages, located = text_passages(
        candidate, snapshot, paragraph_bounds(snapshot), related_limit=related_limit,
        heading_spans=((0, len(heading)),), carry_span=(previous_start, previous_start + len(previous)),
    )
    peer_start = snapshot.index(peer_text)
    peer = {"locator": f"char:{peer_start}-{len(snapshot)}", "text": peer_text, "role": "primary"}
    combined = with_peer_passages(passages, [peer], related_limit=related_limit)
    related = [item["text"] for item in combined if item["role"] == "related"]

    assert located
    assert related == [heading, previous, qualification] + ([peer_text] if related_limit == 6 else [])
    for item in combined:
        left, right = map(int, item["locator"].removeprefix("char:").split("-"))
        assert item["text"] == snapshot[left:right]


def test_text_only_quote_cannot_be_rescued_by_linked_pdf(tmp_path):
    prior = "We are overweight Japanese government bonds."
    body = "Our Japanese government bond holdings changed little."
    snapshot = f"{prior}\n\n{body}"
    text_start = len(prior) + 2
    text = CandidateCall(
        "s", f"char:{text_start}-{len(snapshot)}", "Duration", "Duration",
        "exact", "O", "explicit_stance", "prose", (prior,), "p.2", "reason",
        chunk_kind="text_chars", chunk_char_start=text_start,
        chunk_char_end=len(snapshot), paragraph_chunk=True,
    )
    pdf = replace(text, chunk_id="pdf:p2-2", chunk_kind="paired_pdf_pages",
                  chunk_pages=(2,), chunk_char_start=None, chunk_char_end=None,
                  paragraph_chunk=False)
    linked = tmp_path / "linked.pdf"
    calls = []

    def verify(candidate, source, path):
        calls.append((candidate, path))
        return "present_verbatim"

    result = assemble.assemble_candidates(
        [text, pdf], sources={"s": SourceInfo("s", "Fixture Firm", "", "Outlook", "")},
        taxonomy=load_taxonomy(), snapshots={("s", text.chunk_id): snapshot,
                                             ("s", pdf.chunk_id): "A low-quality PDF text layer."},
        native_source_paths={"s": linked, ("s", pdf.chunk_id): linked}, quote_visual_verifier=verify,
    )
    assert calls == [(pdf, linked)]
    assert [call.candidate for call in result.scored_calls] == [pdf]
    [failure] = result.failures
    assert (failure.chunk_id, failure.reason_code) == (text.chunk_id, "quote_not_found")


def test_formatted_artifact_quote_requires_its_stance_and_numbers_in_the_current_text():
    prior = "US equities | Underweight | 4%"
    body = "UK equities\n\nOverweight | 7%"
    snapshot = f"{prior}\n\n{body}"
    start = len(prior) + 2
    candidate = CandidateCall(
        "s", f"char:{start}-{len(snapshot)}", "UK Equities", "UK Equities",
        "exact", "O", "explicit_stance", "table", ("US equities: Underweight, 4%",),
        "p.2 - Positions table", "reason", chunk_kind="text_chars", paragraph_chunk=True,
        chunk_char_start=start, chunk_char_end=len(snapshot),
    )
    assert not confidence.evidence_passes(candidate, snapshot).passed
    assert not confidence.evidence_passes(replace(candidate, evidence_spans=("US equities: Overweight, 7%",)),
                                          snapshot).passed
    assert confidence.evidence_passes(replace(candidate, evidence_spans=("UK equities: Overweight, 7%",)),
                                      snapshot).passed
    assert not confidence.evidence_passes(replace(candidate, evidence_spans=("7%, Overweight: UK equities",)),
                                          snapshot).passed


@pytest.mark.parametrize(("earlier", "current"), [
    ("ow", "uw"),
    ("O", "U"),
    ("↑", "↓"),
    ("🟢", "🔴"),
    ("+", "−"),
    ("25%", "25 bp"),
    ("−1.25%", "+1.25%"),
    ("7%", "− 7%"),
    ("Overweight", "not Overweight"),
])
@pytest.mark.parametrize("kind", ["table", "visual"])
def test_formatted_evidence_preserves_contrary_stance_symbols_and_units(earlier, current, kind):
    prior = f"European duration | {earlier}"
    body = f"European duration | {current}"
    snapshot = f"{prior}\n\n{body}"
    start = len(prior) + 2
    candidate = CandidateCall(
        "s", f"char:{start}-{len(snapshot)}", "Duration", "Duration", "exact", "O",
        "explicit_stance", kind, (f"European duration: {earlier}",), "p.2 - Positioning grid",
        "reason", chunk_kind="text_chars", paragraph_chunk=True,
        chunk_char_start=start, chunk_char_end=len(snapshot),
    )
    assert not confidence.evidence_passes(candidate, snapshot).passed
    assert confidence.evidence_passes(replace(candidate, evidence_spans=(f"European duration: {current}",)),
                                      snapshot).passed


@pytest.mark.parametrize(("earlier", "current"), [
    ("Target 25%", "Target 25 bp"),
    ("Target +1.25%", "Target −1.25%"),
    ("1% below consensus", "−1% below consensus"),
    ("1% below consensus", "–1% below consensus"),
    ("7%", "− 7%"),
    ("25", "25 BPS"),
    ("Stance Overweight", "Stance not Overweight"),
    ("Current stance\n↑", "Current stance\n↓"),
])
def test_prose_quotes_cannot_drop_signs_negation_or_standalone_stance_symbols(earlier, current):
    from marketsrecon.checker_sources import paragraph_bounds, text_passages

    snapshot = f"{earlier}\n\n{current}"
    start = len(earlier) + 2
    candidate = CandidateCall(
        "s", f"char:{start}-{len(snapshot)}", "Duration", "Duration", "exact", "O",
        "explicit_stance", "prose", (earlier,), "p.2", "reason",
        chunk_kind="text_chars", paragraph_chunk=True, chunk_char_start=start,
        chunk_char_end=len(snapshot),
    )
    assert not confidence.evidence_passes(candidate, snapshot).passed
    current_candidate = replace(candidate, evidence_spans=(current,))
    assert confidence.evidence_passes(current_candidate, snapshot).passed
    paragraphs = paragraph_bounds(snapshot)
    assert not text_passages(candidate, snapshot, paragraphs, related_limit=3)[1]
    assert text_passages(current_candidate, snapshot, paragraphs, related_limit=3)[1]


def test_prose_quotes_allow_whitespace_folding_and_explicit_ordered_elisions():
    body = "We favor\nJapanese corporate bonds.\n\nMarket background.\n\nWe expect elevated inflation volatility."
    spans = ("We favor Japanese corporate bonds.", "We expect elevated inflation volatility.")
    candidate = CandidateCall(
        "s", f"char:0-{len(body)}", "Duration", "Duration", "exact", "O",
        "explicit_stance", "prose", spans, "p.2", "reason", chunk_kind="text_chars",
        paragraph_chunk=True, chunk_char_start=0, chunk_char_end=len(body),
    )
    assert confidence.evidence_passes(candidate, body).quote_match == "normalized"
    assert not confidence.evidence_passes(replace(candidate, evidence_spans=spans[::-1]), body).passed


@pytest.mark.parametrize(("raw", "normalized"), [
    ("cafe\u0301", "café"),
    ("\u1100\u1161", "가"),
])
def test_checker_normalized_quote_offsets_keep_combining_source_characters(raw, normalized):
    from marketsrecon.checker_sources import _locate_spans

    quote = f"We favor {normalized}"
    source_quote = f"We favor {raw}"
    carry = f"{source_quote}\n\n"
    body = f"Current stance: {source_quote}  \n\nLater discussion."
    snapshot = carry + body
    expected_start = len(carry) + len("Current stance: ")
    assert _locate_spans(snapshot, (quote,), len(carry), len(snapshot), preserve_tokens=True) == [
        (expected_start, expected_start + len(source_quote))
    ]


def test_checker_locates_late_formatted_artifact_in_current_raw_text():
    from marketsrecon.checker_sources import paragraph_bounds, text_passages

    earlier = "UK equities | 🟢 | 7%\n\n"
    expected_row = "UK equities | 🔴 | 7%"
    snapshot = earlier + "Additional analysis. " * 200 + "\n\n" + expected_row
    start, end = len(earlier), len(snapshot)
    candidate = CandidateCall(
        "s", f"char:{start}-{end}", "UK Equities", "UK Equities", "exact", "U",
        "explicit_stance", "table", ("UK equities: 🔴, 7%",), "p.2 - Positioning grid",
        "reason", chunk_kind="text_chars", paragraph_chunk=True,
        chunk_char_start=start, chunk_char_end=end,
    )
    paragraphs = paragraph_bounds(snapshot)
    passages, located = text_passages(candidate, snapshot, paragraphs, related_limit=3)
    assert located and confidence.evidence_passes(candidate, snapshot).passed
    assert any(expected_row in item["text"] for item in passages if item["role"] == "primary")
    assert all(item["text"] == snapshot[slice(*map(int, item["locator"][5:].split("-")))] for item in passages)
    carried = replace(candidate, evidence_spans=("UK equities: 🟢, 7%",))
    assert not text_passages(carried, snapshot, paragraphs, related_limit=3)[1]
    assert not confidence.evidence_passes(carried, snapshot).passed
