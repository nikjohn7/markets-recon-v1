import json
import subprocess

import pytest

from marketsrecon import ingest, pdfinventory, results, run
from marketsrecon.source_records import parse_source_records


def _assert_partition(chunks, text, expected_sizes):
    slices = []
    cursor = 0
    assert len(chunks) == len(expected_sizes)
    for chunk, size in zip(chunks, expected_sizes, strict=True):
        assert chunk.char_start == cursor
        assert chunk.char_end - cursor == size <= ingest.WHOLE_DOCUMENT_MAX_CHARS
        assert chunk.kind == "text_chars"
        assert chunk.chunk_id == chunk.locator == f"char:{cursor}-{cursor + size}"
        assert chunk.requires_current_text
        slices.append(text[cursor:chunk.char_end].encode("utf-8"))
        cursor = chunk.char_end
    assert b"".join(slices) == text.encode("utf-8")


@pytest.mark.parametrize(("length", "part_count"), [
    (0, 1),
    (1, 1),
    (8_000, 1),
    (30_000, 1),
    (30_001, 1),
    (39_999, 1),
    (40_000, 1),
    (40_001, 2),
    (59_999, 2),
    (60_000, 2),
    (60_001, 3),
    (89_999, 3),
    (90_000, 3),
    (90_001, 4),
    (120_000, 4),
    (120_001, 5),
    (500_000, 17),
    (1_000_000, 34),
])
def test_whole_document_size_bands_and_long_paragraph(tmp_path, length, part_count):
    text = "é" * length
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, [])
    sizes = [chunk.char_end - chunk.char_start for chunk in chunks]
    assert len(chunks) == part_count
    assert max(sizes) - min(sizes) <= 1
    assert all(sizes) or length == 0
    assert all(not chunk.heading_spans and chunk.carry_span is None and not chunk.paragraph_chunk
               for chunk in chunks)
    _assert_partition(chunks, text, sizes)


@pytest.mark.parametrize(("heading_offset", "expected_cut"), [
    (22_500, 22_500), (27_500, 27_500), (27_501, 25_000),
])
def test_heading_within_ten_percent_wins_over_nearer_paragraph(tmp_path, heading_offset, expected_cut):
    text = "a" * (min(heading_offset, 25_000) - 2) + "\n\n"
    if heading_offset > 25_000:
        text += "b" * (heading_offset - len(text) - 2) + "\n\n"
        heading = "Regional views"
        text += heading + "\n\n"
    else:
        heading = "Regional views"
        text += heading + "\n\n"
        text += "b" * (25_000 - len(text) - 2) + "\n\n"
    text += "c" * (50_000 - len(text))
    blocks = [ingest._TextBlock(heading_offset, heading_offset + len(heading), 2)]
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, blocks)
    _assert_partition(chunks, text, [expected_cut, len(text) - expected_cut])


def test_heading_outside_ten_percent_is_not_a_paragraph_break(tmp_path):
    left_break, heading_start, right_break = 22_250, 27_501, 28_000
    heading = "Regional views"
    text = (
        "a" * (left_break - 2) + "\n\n"
        + "b" * (heading_start - left_break - 2) + "\n\n"
        + heading + "\n" * (right_break - heading_start - len(heading))
        + "c" * (50_000 - right_break)
    )
    blocks = [ingest._TextBlock(heading_start, heading_start + len(heading), 2)]
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, blocks)
    _assert_partition(chunks, text, [left_break, len(text) - left_break])


def test_nearest_paragraph_tie_uses_earlier_boundary(tmp_path):
    text = ("a" * 24_498 + "\n\n") + ("b" * 998 + "\n\n") + "c" * 24_500
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, [])
    _assert_partition(chunks, text, [24_500, 25_500])


def test_sparse_boundaries_do_not_leave_slivers(tmp_path):
    text = "Introduction.\n\n" + "a" * 45_000 + "\n\nEnd."
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, [])
    first = len(text) // 2
    _assert_partition(chunks, text, [first, len(text) - first])


def test_only_feasible_paragraph_boundary_can_leave_a_short_part(tmp_path):
    text = "a" + "b" * 40_000
    blocks = [ingest._TextBlock(0, 1)]  # A captured structural block.
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, blocks)
    _assert_partition(chunks, text, [1, 40_000])


def test_infeasible_boundaries_reserve_room_for_remaining_parts(tmp_path):
    text = "a" * 37_498 + "\n\n" + "b" * 42_498 + "\n\n" + "c" * 10_001
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, [])
    _assert_partition(chunks, text, [37_500, 7_500, 35_000, 10_001])
    assert chunks[2].carry_span is None
    assert chunks[3].carry_span is None  # The prior paragraph began two parts earlier.


def test_hard_split_divides_remaining_text_when_cumulative_cut_is_outside_part(tmp_path):
    text = "a" * 37_498 + "\n\n" + "b" * 39_498 + "\n\n" + "c" * 13_001
    chunks = ingest._whole_document_chunks(tmp_path / "snapshot.txt", text, [])
    _assert_partition(chunks, text, [37_500, 39_500, 6_500, 6_501])


def test_layout_is_selected_on_rendered_markdown_and_keeps_exact_bytes(tmp_path):
    source_path = tmp_path / "outlook.md"
    words = "é" * 39_990
    raw = f"# **Outlook**\r\n\r\n[{words}](https://example.test/hidden)\r\n"
    source_path.write_bytes(raw.encode("utf-8"))
    source = ingest.SourceRecord("s", "Fixture Firm", "", "Outlook", "", "", "md", source_path)
    ingested = ingest.create_snapshot(source, tmp_path / "work", text_layout="whole_document")
    text = f"Outlook\n\n{words}\n"
    assert len(text) == 40_000 < len(raw)
    assert len(text.encode("utf-8")) > len(text)
    assert ingested.snapshot_text_path.read_bytes() == text.encode("utf-8")
    assert ingested.native_source_path.read_bytes() == source_path.read_bytes()
    _assert_partition(ingested.chunks, text, [40_000])
    [chunk] = ingested.chunks
    assert "Current chunk (new evidence)" not in run._chunk_content(ingested, chunk)
    assert "example.test" not in run._chunk_content(ingested, chunk)


@pytest.mark.parametrize("text_layout", ["whole_document", "fixed_width", None])
def test_pipeline_preserves_rolling_memory_and_current_text_evidence(tmp_path, text_layout):
    previous = "We are underweight European corporate bonds."
    repeated = "We are overweight Japanese government bonds."
    preceding = f"{previous} {repeated} " + "a" * 22_311
    heading = "Regional rates"
    source_path = tmp_path / "outlook.md"
    source_path.write_text(
        f"# Portfolio outlook\n\n## Global rates\n\n{preceding}\n\n"
        f"## {heading}\n\n{repeated} {'b' * 19_500}\n",
        encoding="utf-8",
    )
    source = ingest.SourceRecord("s", "Fixture Firm", "", "Outlook", "", "", "md", source_path)
    snapshot = ingest.markdown_to_text(source_path.read_text(encoding="utf-8"))
    current_quote_start = snapshot.rfind(repeated)
    extraction = []

    def runner(command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "candidates" in inputs:
            payload = {"verdicts": [
                dict(index=candidate["index"], supports_view="pass", forward_looking="pass",
                     asset_match="pass", evidence_strength="decisive")
                for candidate in inputs["candidates"]
            ]}
        else:
            chunk_id = inputs["chunk_id"]
            start, end = map(int, chunk_id.removeprefix("char:").split("-"))
            extraction.append(chunk_id)
            candidates = []
            if start <= current_quote_start < end:
                assert "Summary from first extraction" in prompt
                if text_layout in ("whole_document", None):
                    assert snapshot[start:end].startswith(heading)
                    assert "Governing headings (context only)\nPortfolio outlook" in prompt
                    assert "Governing headings (context only)\nPortfolio outlook\nGlobal rates" not in prompt
                    assert f"Previous paragraph (context only)\n{preceding}" in prompt
                else:
                    assert "### Current chunk (new evidence)" not in prompt
                for quote in (repeated, previous):
                    candidates.append(dict(
                        source_id="s", chunk_id=chunk_id, view="O", sub_asset_raw="Duration",
                        sub_asset_class="Duration", taxonomy_match="exact", call_language="explicit_stance",
                        evidence_kind="prose", evidence_quote=quote, locator=chunk_id, reasoning="Source stance.",
                    ))
            summary = "Summary from first extraction" if start == 0 else "Other extraction"
            payload = {"summary": summary, "candidates": candidates}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    layout_options = {} if text_layout is None else {"text_layout": text_layout}
    result, chunk_failures, run_dir = run.run_pipeline(
        sources=[source], run_id="fixture", engine="claude", model="sonnet", runner=runner,
        out_root=tmp_path / "out", evidence_gate=False, **layout_options,
    )
    if text_layout in ("whole_document", None):
        assert len(extraction) == 2
    else:
        assert extraction == [
            f"char:{start}-{min(start + 8_000, len(snapshot))}"
            for start in range(0, len(snapshot), 8_000)
        ]
    assert not chunk_failures
    assert [call.candidate.evidence_quote for call in result.scored_calls] == [repeated]
    assert [failure.reason_code for failure in result.failures] == ["quote_not_found"]
    records = parse_source_records((run_dir / "source_records.json").read_text(encoding="utf-8"))
    processing = {ref.stage: ref for ref in records.processing}
    ref = processing["extraction"]
    assert ref.text_layout == (text_layout or "whole_document")
    args = (ref.stage, ref.code_commit, ref.working_tree_clean, ref.implementation_sha256,
            ref.taxonomy_sha256, ref.prompt_sha256, ref.model_settings)
    assert ref.processing_id == results.processing_id(*args, ref.text_layout)
    assert ref.processing_id != results.processing_id(*args, "paragraph")
    assert ref.processing_id == results.processing_id(*args, text_layout or "whole_document")
    assert all(item.text_layout is None for stage, item in processing.items() if stage != "extraction")
    [passage] = records.passages
    assert passage.locator.char_span == results.CharSpan(current_quote_start, current_quote_start + len(repeated))
    assert f"- text layout: {text_layout or 'whole_document'}" in (run_dir / "manifest.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(("layout_args", "expected_ranges"), [
    ((), [(0, 20_000), (20_000, 40_001)]),
    (("--text-layout", "whole_document"), [(0, 20_000), (20_000, 40_001)]),
    (("--text-layout", "fixed_width"), [(start, min(start + 8_000, 40_001)) for start in range(0, 40_001, 8_000)]),
    (("--text-layout", "paragraph"), [(0, 40_001)]),
])
def test_cli_ingest_honors_text_layout(tmp_path, monkeypatch, layout_args, expected_ranges):
    path = tmp_path / "outlook.md"
    path.write_text("a" * 40_000, encoding="utf-8")
    sources = tmp_path / "sources.csv"
    sources.write_text(f"firm,source,url,local_file\nFirm,Outlook,,{path}\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", [
        "run", "--sources", str(sources), "--run-id", "fixture", "--out-root", str(tmp_path / "out"),
        "--ingest-only", *layout_args,
    ])
    assert run.main() == 0
    [metadata] = (tmp_path / "out" / "work" / "fixture").glob("*/chunks.json")
    chunks = json.loads(metadata.read_text(encoding="utf-8"))
    assert [item["chunk_id"] for item in chunks] == [f"char:{start}-{end}" for start, end in expected_ranges]
    if "paragraph" not in layout_args:
        assert all(item["current_text_only"] for item in chunks)


def test_legacy_ingest_uses_historical_layout_with_an_alternate_default(tmp_path, monkeypatch):
    path = tmp_path / "outlook.md"
    path.write_text("a" * 80_000, encoding="utf-8")
    source = ingest.SourceRecord("s", "Fixture Firm", "", "Outlook", "", "", "md", path)
    monkeypatch.setattr(ingest, "DEFAULT_TEXT_LAYOUT", ingest.PARAGRAPH_TEXT_LAYOUT)
    legacy = ingest.create_snapshot(source, tmp_path / "legacy", legacy_fixed_width=True)
    assert len(legacy.chunks) == 11
    assert all(not chunk.requires_current_text for chunk in legacy.chunks)


@pytest.mark.parametrize("text_layout", ["whole_document", "fixed_width"])
def test_paired_pdf_reads_follow_text_and_native_pdfs_keep_five_pages(tmp_path, monkeypatch, text_layout):
    markdown = tmp_path / "outlook.md"
    markdown.write_text("a" * 40_000, encoding="utf-8")  # Rendering adds the final new line.
    pdf = tmp_path / "outlook.pdf"
    pdf.write_bytes(b"%PDF synthetic")
    selected = (1, 2, 3, 4, 5, 6, 8)
    monkeypatch.setattr(ingest, "_extract_pdf_text", lambda *args, **kwargs: ("PDF evidence", 9, (), (), ""))
    monkeypatch.setattr(pdfinventory, "inventory_selection",
                        lambda *_: pdfinventory.PdfInventorySelection(selected, (7,)))
    source = ingest.SourceRecord("paired", "Fixture Firm", "", "Outlook", "", "", "md", markdown, pdf)
    paired = ingest.create_snapshot(source, tmp_path / "work", text_layout=text_layout)
    text_chunks, selected_chunks = paired.chunks[:-3], paired.chunks[-3:]
    assert len(text_chunks) == (2 if text_layout == "whole_document" else 6)
    assert all(chunk.kind == "text_chars" for chunk in text_chunks)
    assert [chunk.pages for chunk in selected_chunks] == [(1, 2, 3, 4, 5), (6,), (8,)]
    assert all(chunk.kind == "paired_pdf_pages" and not chunk.requires_current_text for chunk in selected_chunks)
    assert paired.flagged_pages == selected

    source = ingest.SourceRecord("native", "Fixture Firm", "", "Outlook", "", "", "pdf", pdf)
    native = ingest.create_snapshot(source, tmp_path / "work", text_layout=text_layout)
    assert [chunk.pages for chunk in native.chunks] == [(1, 2, 3, 4, 5), (6, 7, 8, 9)]
    assert all(chunk.kind == "native_pdf_pages" and not chunk.requires_current_text for chunk in native.chunks)
