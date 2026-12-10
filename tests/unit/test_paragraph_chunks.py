from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import trafilatura

from marketsrecon.ingest import (
    PARAGRAPH_TEXT_LAYOUT, SourceRecord, _markdown_snapshot, _paragraph_chunks, create_snapshot,
)


def test_markdown_chunks_keep_nested_heading_and_previous_paragraph_offsets(tmp_path):
    source = (
        "# **Portfolio &amp; outlook**\n\n## Global\n\n"
        "Introduction about global markets.\nContinues on this line.\n\n"
        "A paragraph with an intentionally oversized string: " + "é" * 100 + "\n\n"
        "Then a short conclusion.\n\n## Regions\n\n"
        "This paragraph starts under a sibling heading and fills the chunk.\n"
    )
    text, headings = _markdown_snapshot(source)
    chunks = _paragraph_chunks(tmp_path / "snapshot.txt", text, headings, chunk_size=90)

    def heading_text(chunk):
        return [text[start:end] for start, end in chunk.heading_spans]

    assert len(chunks) == 4
    assert "".join(text[chunk.char_start:chunk.char_end] for chunk in chunks) == text
    assert heading_text(chunks[0]) == []
    assert heading_text(chunks[1]) == ["Portfolio & outlook", "Global"]
    assert heading_text(chunks[2]) == ["Portfolio & outlook", "Global"]
    assert heading_text(chunks[3]) == ["Portfolio & outlook"]
    assert text[chunks[3].char_start:chunks[3].char_end].startswith("Regions\n")
    assert text[slice(*chunks[1].carry_span)] == "Introduction about global markets.\nContinues on this line."
    assert text[slice(*chunks[2].carry_span)].endswith("é" * 100)
    assert text[slice(*chunks[3].carry_span)] == "Then a short conclusion."
    assert text[chunks[1].char_start:chunks[1].char_end].strip().endswith("é" * 100)
    for chunk in chunks[1:]:
        assert chunk.carry_span[1] <= chunk.char_start
        assert all(end <= chunk.char_start for _, end in chunk.heading_spans)


def test_blank_source_and_preamble_need_no_synthetic_heading(tmp_path):
    path = tmp_path / "snapshot.txt"
    blank = _paragraph_chunks(path, "", [])
    assert [chunk.chunk_id for chunk in blank] == ["char:0-0"]
    text = "Introductory material.\n\nOther text before the headings."
    chunks = _paragraph_chunks(path, text, [], chunk_size=40)
    assert all(chunk.heading_spans == () for chunk in chunks)
    assert text[slice(*chunks[1].carry_span)] == "Introductory material."

    text, headings = _markdown_snapshot("#   \n\nFirst paragraph.\n\nSecond paragraph.")
    chunks = _paragraph_chunks(path, text, headings, chunk_size=24)
    assert headings == []
    assert text[slice(*chunks[1].carry_span)] == "First paragraph."


def test_local_transcript_uses_paragraph_chunks_and_legacy_mode_is_exact(tmp_path):
    path = tmp_path / "source.txt"
    first = "α " * 2900 + "end of first paragraph."
    second = "β " * 2900 + "end of second paragraph."
    source = first + "\n\n" + second
    path.write_text(source, encoding="utf-8")
    record = SourceRecord("s", "Firm", "", "Report", "", "", "txt", path)
    current = create_snapshot(record, tmp_path / "current", text_layout=PARAGRAPH_TEXT_LAYOUT)
    old = create_snapshot(record, tmp_path / "legacy", legacy_fixed_width=True)
    assert current.snapshot_text_path.read_bytes() == old.snapshot_text_path.read_bytes() == path.read_bytes()
    chunks = json.loads((current.snapshot_text_path.parent / "chunks.json").read_text())
    assert chunks[1]["carry_span"] == [0, len(first)]
    assert chunks[1]["char_start"] == len(first) + 2
    assert chunks[1]["char_end"] == len(source)
    legacy_chunks = json.loads((old.snapshot_text_path.parent / "chunks.json").read_text())
    assert legacy_chunks[1]["chunk_id"] == f"char:8000-{len(source)}"
    assert set(legacy_chunks[1]) == {"chunk_id", "locator", "source_path"}


def test_html_preserves_snapshot_and_real_paragraphs_with_internal_line_break(tmp_path):
    first = "Rates outlook. " * 270
    second = "Growth outlook. " * 270
    third = "FX outlook. " * 410
    html = (
        "<html><body><article><p>Fixed income</p><h1>Fixed <i>income</i></h1>"
        f"<p>{first}<br>First paragraph continues.</p><h2>Regional rates</h2>"
        f"<p>{second}</p><p>{third}</p></article></body></html>"
    )
    source = SourceRecord("s", "Firm", "", "Report", "", "https://example.test/report", "html")
    with patch("marketsrecon.ingest._fetch_html", return_value=html):
        ingested = create_snapshot(source, tmp_path, text_layout=PARAGRAPH_TEXT_LAYOUT)
    text = ingested.snapshot_text_path.read_text()
    assert text == trafilatura.extract(html, include_tables=True)
    assert len(ingested.chunks) == 3
    middle = ingested.chunks[1]
    assert [text[slice(*span)] for span in middle.heading_spans] == ["Fixed income"]
    assert middle.heading_spans[0][0] == len("Fixed income\n")
    assert text[middle.char_start:middle.char_end].startswith("Regional rates\n")
    assert text[slice(*middle.carry_span)] == first + "\nFirst paragraph continues."
    assert text[slice(*ingested.chunks[2].carry_span)] == second.strip()


def test_markdown_fenced_example_does_not_replace_governing_heading(tmp_path):
    text, headings = _markdown_snapshot(
        "# Real heading\n\nFirst paragraph.\n\n"
        "```text\n# Example heading\n```\n\n"
        "Final paragraph for the real section.\n"
    )
    chunks = _paragraph_chunks(Path(tmp_path) / "snapshot.txt", text, headings, chunk_size=40)
    assert all([text[slice(*span)] for span in chunk.heading_spans] == ["Real heading"] for chunk in chunks[1:])
