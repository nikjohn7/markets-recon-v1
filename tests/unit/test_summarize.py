from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from docx import Document

from marketsrecon import results as rc, summarize
from marketsrecon.recording import RecordingContext
from marketsrecon.source_records import SourceRecords, source_records_json
from marketsrecon.summarize import SummarizeError, bind_pages, parse_firm_page, verify_binder_document
from tests.results_support import SyntheticBuilder, synthetic_results


def test_summaries_preserve_authoritative_calls_and_document_lineage(tmp_path):
    data = synthetic_results()
    results_path = tmp_path / "results.json"
    results_path.write_text(rc.dumps(data), encoding="utf-8")
    run = tmp_path / "run"
    by_document = rc.results_by_document(data)
    passages = {p.passage_id: p for p in data.passages}
    documents = {d.source_id: d for d in data.documents}
    firms = {d.firm for d in data.documents}
    seen = set()
    for doc in data.documents:
        directory = tmp_path / "work" / "run" / doc.source_id
        directory.mkdir(parents=True)
        key = doc.source_id.removesuffix("-source")
        (directory / "native.md").write_text(f"{key} source")
        if doc.pdf_sha256 is not None and doc.pdf_sha256 != doc.source_sha256:
            (directory / "paired.pdf").write_text(f"{key} pdf")
        (directory / "chunks.json").write_text('[{"source_path": "native.md"}]')
        (directory / "memory.md").write_text("Synthetic narrative context")

    def runner(command, prompt):
        inputs = json.loads(prompt.split("## Machine-readable inputs\n", 1)[1])
        if "native_source_path" in inputs:
            doc = documents[inputs["source_id"]]
            seen.add(doc.source_id)
            assert inputs["date"] == doc.date_iso
            assert "Synthetic narrative context" in prompt
            if doc.source_type == "md":
                assert Path(inputs["native_source_path"]).name == "native.md"
            expected = by_document[doc.document_version_id]
            assert [(c["sub_asset_leaf"], c["view"], c["review_status"]) for c in inputs["kept_calls"]] == [
                (r.sub_asset_class, r.view, r.review_status) for r in expected
            ]
            for call, result in zip(inputs["kept_calls"], expected, strict=True):
                assert call["passages"]
                expected_spans = [
                    list(passages[key].spans) for key in result.passage_ids
                    if passages[key].document_version_id == doc.document_version_id
                ]
                assert [p["evidence"] for p in call["passages"]] == expected_spans
            payload = {"firm": "Model copy", "document_title": "Model copy",
                       "themes": [], "stances": [{"asset_class": "Invented", "stance": "mixed"}]}
            stdout = json.dumps(payload)
        else:
            firm = inputs["firm"]
            seen.add(firm)
            expected = [r for r in rc.results_by_firm(data) if r.firm_key == summarize.normalize_firm(firm)]
            actual = inputs["final_calls"]
            assert [(c["sub_asset_leaf"], c["view"], c["resolution"], c["review_status"]) for c in actual] == [
                (r.sub_asset_class, r.view, rc.to_plain(r.resolution), r.review_status) for r in expected
            ]
            assert all("stances" not in digest for digest in inputs["digests"])
            stdout = f"# {firm}\n\n## Sources\n- Synthetic\n"
        return subprocess.CompletedProcess(command, 0, stdout, "")

    digests = tmp_path / "digests"
    for path in summarize.run_digests(run, results_path, digests, runner=runner):
        digest = json.loads(path.read_text())
        doc = documents[path.stem]
        assert digest["firm"] == doc.firm
        assert [s["stance"] for s in digest["stances"]] == [
            rc.VIEW_WORDS[r.view].lower() for r in by_document[doc.document_version_id]
        ]
    pages = tmp_path / "pages"
    written = summarize.run_firmpages(digests, results_path, pages, runner=runner)
    assert len(written) == len(firms)
    assert seen == firms | documents.keys()
    for page in written:
        metadata = json.loads(page.with_suffix(".results.json").read_text())
        text = page.read_text()
        firm = text.splitlines()[0][2:]
        for result in data.results:
            if result.firm_key == summarize.normalize_firm(firm) and result.resolution.status == "unresolved":
                assert "## Unresolved allocation calls" in text
                assert f"- {result.sub_asset_class}: {rc.VIEW_WORDS[result.view]}" in text
        assert metadata == {"results_content_sha256": data.content_sha256,
                            "page_sha256": hashlib.sha256(page.read_bytes()).hexdigest()}

    doc = data.documents[0]
    native = tmp_path / "work" / "run" / doc.source_id / "native.md"
    native.write_text("A later document version with the same source ID")
    with pytest.raises(summarize.SummarizeError, match="native document version does not match"):
        summarize.run_digests(run, results_path, digests, runner=lambda *_: pytest.fail("dispatched"))

    path = next(digests.glob("*.json"))
    stale = json.loads(path.read_text())
    stale["results_content_sha256"] = "different"
    path.write_text(json.dumps(stale))
    with pytest.raises(summarize.SummarizeError, match="different results"):
        summarize.run_firmpages(digests, results_path, pages, runner=lambda *_: pytest.fail("dispatched"))


def test_summaries_bind_each_run_and_digest_to_its_document_version(tmp_path):
    builder = SyntheticBuilder()
    firm = "Alpha Asset Management"
    original = builder.document("original", firm, pdf=False)
    paired = builder.document("paired", firm)
    paired = replace(
        paired, source_id=original.source_id, source_sha256=original.source_sha256,
        document_version_id=rc.document_version_id(original.source_id, original.source_sha256, paired.pdf_sha256),
    )
    builder.documents["paired"] = paired
    original_call = builder.call(
        original, "US Large Cap", "O", "Original passage",
        match_basis="unverified", outcome="no_pdf", found=(),
    )
    paired_call = builder.call(paired, "Duration", "U", "Paired passage")
    builder.result(firm, "US Large Cap", "O", [original_call])
    builder.result(firm, "Duration", "U", [paired_call])
    data = builder.finish()
    results_path = tmp_path / "results.json"
    results_path.write_text(rc.dumps(data), encoding="utf-8")
    by_title = {
        original.title: ("US Large Cap", "O", "Original passage"),
        paired.title: ("Duration", "U", "Paired passage"),
    }

    def make_run(name):
        run = tmp_path / name
        run.mkdir()
        directory = tmp_path / "work" / name / original.source_id
        directory.mkdir(parents=True)
        (directory / "native.md").write_text("original source")
        (directory / "chunks.json").write_text("[]")
        (directory / "memory.md").write_text(name)
        return run, directory

    def runner(command, prompt):
        inputs = json.loads(prompt.split("## Machine-readable inputs\n", 1)[1])
        if "native_source_path" in inputs:
            title = inputs["document_title"]
            leaf, view, passage = by_title[title]
            assert Path(inputs["native_source_path"]).name == "native.md"
            (call,) = inputs["kept_calls"]
            assert (call["sub_asset_leaf"], call["view"]) == (leaf, view)
            assert [p["evidence"] for p in call["passages"]] == [[passage]]
            stdout = json.dumps({"firm": firm, "document_title": title,
                                 "themes": [{"label": title, "summary": passage}], "stances": []})
        else:
            assert {
                d["document_title"]: d["themes"][0]["summary"] for d in inputs["digests"]
            } == {title: facts[2] for title, facts in by_title.items()}
            assert {(c["sub_asset_leaf"], c["view"]) for c in inputs["final_calls"]} == {
                facts[:2] for facts in by_title.values()
            }
            stdout = f"# {firm}\n\n## Sources\n- Synthetic\n"
        return subprocess.CompletedProcess(command, 0, stdout, "")

    original_run, _ = make_run("original-run")
    paired_run, paired_dir = make_run("paired-run")
    pdf = paired_dir / "paired.pdf"
    pdf.write_text("paired pdf")
    digests = tmp_path / "digests"
    pages = tmp_path / "pages"
    only = {original.source_id}

    def no_dispatch(*_):
        pytest.fail("dispatched with unverified digest inputs")

    (first_path,) = summarize.run_digests(original_run, results_path, digests, only=only, runner=runner)
    with pytest.raises(summarize.SummarizeError, match=paired.document_version_id):
        summarize.run_firmpages(digests, results_path, pages, runner=no_dispatch)
    with pytest.raises(summarize.SummarizeError, match="multiple captured document versions"):
        summarize.run_digests(paired_run, results_path, digests, only=only, runner=no_dispatch)

    sidecar = paired_run / "source_records.json"
    sidecar.write_text(source_records_json(SourceRecords((), (paired,), (), (), (), (), (), ())))
    (paired_run / "manifest.md").write_text("- source records: source_records.json\n")
    (second_path,) = summarize.run_digests(paired_run, results_path, digests, only=only, runner=runner)
    assert first_path != second_path
    assert json.loads(first_path.read_text())["document_version_id"] == original.document_version_id
    assert json.loads(second_path.read_text())["document_version_id"] == paired.document_version_id
    sidecar_hash = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    assert f"-source_records.json: {sidecar_hash}" in (digests / "provenance" / "digest.md").read_text()
    record_dir = paired_dir.parent / "model-records"
    (attempt,) = json.loads((record_dir / "index.json").read_text())["attempts"]
    record = json.loads((record_dir / attempt["file"]).read_text())
    assert record["input_file_hashes"][str(sidecar.resolve())] == sidecar_hash
    assert len(summarize.run_firmpages(digests, results_path, pages, runner=runner)) == 1

    pdf.write_text("wrong PDF bytes")
    with pytest.raises(summarize.SummarizeError, match="native document version does not match"):
        summarize.run_digests(paired_run, results_path, digests, only=only, runner=no_dispatch)
    sidecar.unlink()
    with pytest.raises(summarize.SummarizeError, match="source records are missing"):
        summarize.run_digests(paired_run, results_path, digests, only=only, runner=no_dispatch)
    second_path.write_bytes(first_path.read_bytes())
    with pytest.raises(summarize.SummarizeError, match="different document version"):
        summarize.run_firmpages(digests, results_path, pages, runner=no_dispatch)


def test_firm_page_parser_requires_heading_and_sources():
    with pytest.raises(ValueError):
        parse_firm_page("no heading and no sources")
    with pytest.raises(ValueError):
        parse_firm_page("# Acme\n\nbody but no sources section")
    assert parse_firm_page("# Acme\n\n## Sources\n- Acme\n").startswith("# Acme")


def test_firm_page_repair_requests_markdown(tmp_path):
    attempts = []

    def runner(command, prompt):
        attempts.append((command, prompt))
        stdout = "missing heading" if len(attempts) == 1 else "# Synthetic\n\n## Sources\n"
        return subprocess.CompletedProcess(command, 0, stdout, "")

    context = RecordingContext("summary", tmp_path / "records", "firm_page")
    summarize.write_firm_page("Synthetic", [], [], [], engine="claude", model="claude-sonnet-5-5",
                              effort="high", runner=runner, context=context)
    (initial_command, initial_prompt), (repair_command, repair_prompt) = attempts
    template, marker, inputs = initial_prompt.partition("## Machine-readable inputs\n")
    repaired_template, repair_marker, repair_inputs = repair_prompt.partition(
        "The previous response did not satisfy the Markdown contract. "
        "Return only corrected Markdown.\n\n"
    )
    assert marker and repair_marker
    assert template == repaired_template
    assert initial_command[:-1] == repair_command[:-1]
    assert json.loads(inputs) == json.loads(repair_inputs)["original_inputs"]


_ORACLE_HEADING = r"(#{3,6})[ \t]+(.+)"
_ORACLE_BULLET = r"[-*+][ \t]+(.+)"
_ORACLE_CODE = r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)"

# Synthetic firm pages that exercise every formatting rule and its edges.
_TRICKY_PAGES = {
    "alpha.md": "\n".join((
        "# Alpha", "", "Framing with `inline code` and a lone ` backtick.", "",
        "## Allocation", "### Credit", "- Top-level point with `code`", "  - Nested dash point",
        "  * Nested star point", "  + Nested plus point", "+ Plus at the margin",
        "#### Fourth `level` heading", "##### Fifth heading", "###### Sixth heading",
        "  - Bullet right after a heading", "####### Seven marks stay plain", "  ## Two marks stay plain",
        "###NoSpace stays plain", "### ", "  - Double ``tick `inner` span`` here",
        "  - Unbalanced `` span", "  -NoSpace stays plain", "   ", "",
        "## Sources", "- [Alpha note](https://example.test/alpha)", "- Untitled note", "",
    )),
    "beta.md": "\n".join((
        "# Beta", "", "## Equities", "Prose line.", "  ### `Code` heading after indentation",
        "  - `only code`", "  - ```triple``` span", "1. Numbered `step`", "", "## Sources",
        "- [Beta note](https://example.test/beta)", "",
    )),
}


def _oracle_format(document) -> None:
    """The reviewed two-pass binder formatting, written independently of the engine."""
    import re

    for paragraph in document.paragraphs:
        if paragraph.style.name == "Normal" and len(paragraph.runs) == 1:
            match = re.fullmatch(_ORACLE_HEADING, paragraph.runs[0].text)
            if match:
                paragraph.style = document.styles[f"Heading {len(match.group(1))}"]
                paragraph.runs[0].text = match.group(2)
        for run in paragraph.runs:
            run.text = re.sub(_ORACLE_CODE, lambda found: found.group(2), run.text)
    for paragraph in document.paragraphs:
        if paragraph.style.name == "Normal" and len(paragraph.runs) == 1:
            match = re.fullmatch(_ORACLE_BULLET, paragraph.runs[0].text)
            if match:
                paragraph.style = document.styles["List Bullet 2"]
                paragraph.runs[0].text = match.group(1)


def _paragraphs(document) -> list[tuple[str, str, int]]:
    return [(paragraph.style.name, paragraph.text, len(paragraph.runs)) for paragraph in document.paragraphs]


@pytest.mark.parametrize("title", [None, "Synthetic binder"])
def test_binder_formatting_matches_the_reviewed_two_pass_rendering(tmp_path, title):
    pages = tmp_path / "pages"
    pages.mkdir()
    for name, text in _TRICKY_PAGES.items():
        (pages / name).write_text(text, encoding="utf-8")

    plain = bind_pages(pages, tmp_path / "plain" / "binder.docx", title=title)
    formatted = bind_pages(pages, tmp_path / "formatted" / "binder.docx", title=title, format_markdown=True)
    oracle = Document(str(plain))
    unformatted = _paragraphs(oracle)
    _oracle_format(oracle)
    expected = _paragraphs(oracle)

    assert _paragraphs(Document(str(formatted))) == expected
    assert expected != unformatted
    styles = {style for style, _, _ in expected}
    assert {"Heading 3", "Heading 4", "Heading 5", "Heading 6", "List Bullet 2"} <= styles
    for kept in ("####### Seven marks stay plain", "## Two marks stay plain", "###NoSpace stays plain",
                 "-NoSpace stays plain", "Framing with inline code and a lone ` backtick."):
        assert ("Normal", kept, 1) in expected
    assert ("Heading 4", "Fourth level heading", 1) in expected
    assert ("Heading 3", "Code heading after indentation", 1) in expected
    assert ("List Bullet 2", "Double tick `inner` span here", 1) in expected
    assert ("List Bullet 2", "Unbalanced `` span", 1) in expected
    assert ("List Bullet 2", "triple span", 1) in expected
    assert ("List Bullet 2", "Bullet right after a heading", 1) in expected
    assert ("List Bullet", "Top-level point with code", 1) in expected
    assert ("List Number", "Numbered step", 1) in expected


class BinderTests(unittest.TestCase):
    def _pages(self, tmp: Path) -> Path:
        pages = tmp / "pages"
        pages.mkdir()
        (pages / "acme.md").write_text(
            "# Acme\n\nFraming paragraph.\n\n## Macro: shift\n- named specific\n\n"
            "## Sources\n- [Acme A](http://a)\n- [Acme B](http://b)\n",
            encoding="utf-8",
        )
        (pages / "beta.md").write_text(
            "# Beta\n\nBeta framing.\n\n## Equities\nProse line.\n\n## Sources\n- [Beta X](http://x)\n",
            encoding="utf-8",
        )
        return pages

    def _document_xml(self, path: Path) -> bytes:
        with zipfile.ZipFile(path) as archive:
            return archive.read("word/document.xml")

    def test_binder_renders_subheadings_and_nested_bullets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pages = self._pages(root)
            (pages / "acme.md").write_text(
                "# Acme\n## Allocation\n### Credit\n- Main point\n"
                "  - Follow-up on `credit`\n"
                "## Sources\n- [Acme A](http://a)\n",
                encoding="utf-8",
            )

            out = bind_pages(pages, root / "sample.docx", format_markdown=True)
            paragraphs = [(p.style.name, p.text) for p in Document(str(out)).paragraphs]
            self.assertIn(("Heading 3", "Credit"), paragraphs)
            self.assertIn(("List Bullet", "Main point"), paragraphs)
            self.assertIn(("List Bullet 2", "Follow-up on credit"), paragraphs)
            self.assertIn(b"w:hyperlink", self._document_xml(out))

    def test_docx_has_expected_headings_and_pagebreaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            out = bind_pages(self._pages(tmp), tmp / "sample.docx", title="2026 Summaries")
            document = Document(str(out))
            h1 = [p.text for p in document.paragraphs if p.style.name == "Heading 1"]
            self.assertEqual(["Acme", "Beta"], h1)
            # One break after the title and one between firms.
            self.assertEqual(2, self._document_xml(out).count(b"w:type=\"page\""))

    def test_content_stable_across_two_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pages = self._pages(tmp)
            a = bind_pages(pages, tmp / "a.docx")
            b = bind_pages(pages, tmp / "b.docx")
            self.assertEqual(self._document_xml(a), self._document_xml(b))


_BINDER_PAGES = {
    "alpha.md": "# Alpha\n\nFraming with `code`.\n\n## Allocation\n### Credit\n- Main point\n  - Nested **point**\n\n"
                "## Sources\n- [Alpha note](https://example.test/alpha)\n- Untitled note\n",
    "beta.md": "# Beta\n\n## Equities\n1. Numbered step\n\n## Sources\n- [Beta note](http://example.test/beta)\n",
}


def _bound(tmp_path, *, title="Synthetic binder", format_markdown=True, pages=None):
    directory = tmp_path / "pages"
    directory.mkdir(exist_ok=True)
    for name, text in (pages or _BINDER_PAGES).items():
        (directory / name).write_text(text, encoding="utf-8")
    binder = bind_pages(directory, tmp_path / "out" / "binder.docx", title=title, format_markdown=format_markdown)
    return binder, directory


@pytest.mark.parametrize("title", [None, "Synthetic binder"])
@pytest.mark.parametrize("format_markdown", [True, False])
def test_a_bound_binder_passes_verification(tmp_path, title, format_markdown):
    binder, pages = _bound(tmp_path, title=title, format_markdown=format_markdown)
    verify_binder_document(binder, pages, title=title, format_markdown=format_markdown, expected_pages=2)


def _add_page_break(binder):
    document = Document(str(binder))
    document.add_page_break()
    document.save(str(binder))


@pytest.mark.parametrize("change, problem", [
    (lambda binder, pages: {"title": "Another title"}, "differs from the requested title"),
    (lambda binder, pages: {"title": None}, "differs from the requested title"),
    (lambda binder, pages: {"expected_pages": 3}, "2 firm pages bound, 3 expected"),
    (lambda binder, pages: (pages / "beta.md").rename(pages / "0-beta.md") and {}, "firm headings"),
    (lambda binder, pages: (pages / "beta.md").write_text("Beta\n## Sources\n", encoding="utf-8") and {},
     "does not open with an `# ` firm heading"),
    (lambda binder, pages: _add_page_break(binder) or {}, "page breaks"),
])
def test_a_binder_that_differs_from_its_pages_fails_verification(tmp_path, change, problem):
    binder, pages = _bound(tmp_path)
    options = {"title": "Synthetic binder", "format_markdown": True, "expected_pages": 2}
    options.update(change(binder, pages))
    with pytest.raises(SummarizeError, match=f"binder failed verification: .*{re.escape(problem)}"):
        verify_binder_document(binder, pages, **options)


def test_a_binder_with_a_non_web_source_link_fails_verification(tmp_path):
    pages = {**_BINDER_PAGES, "beta.md": "# Beta\n\n## Sources\n- [Beta note](ftp://example.test/beta)\n"}
    binder, directory = _bound(tmp_path, pages=pages)
    with pytest.raises(SummarizeError, match=re.escape("source hyperlinks are not http(s) links")):
        verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=True, expected_pages=2)


def test_a_binder_with_a_source_link_that_has_no_destination_fails_verification(tmp_path):
    pages = {**_BINDER_PAGES, "beta.md": "# Beta\n\n## Sources\n- [Beta note]()\n"}
    binder, directory = _bound(tmp_path, pages=pages)
    with pytest.raises(SummarizeError, match=re.escape("Sources links with no destination: ['Beta note']")):
        verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=True, expected_pages=2)


_PLAIN_MARKDOWN_PAGE = (
    "# Gamma\n\nGamma keeps `__init__` names, a lone ` mark, an unbalanced **mark and snake__case.\n\n"
    "See [the appendix](https://example.test/appendix).\n\n`### Literal heading`\n\n## Equities\n"
    "- Uses `__init__` style names and a lone ` tick.\n- Prefers snake__case and 3. numbered aside\n\n"
    "## Sources\n- [Gamma note](https://example.test/gamma)\n"
)


@pytest.mark.parametrize("pages", [_TRICKY_PAGES, {"gamma.md": _PLAIN_MARKDOWN_PAGE}],
                         ids=["tricky-pages", "plain-markdown-characters"])
def test_a_formatted_binder_with_kept_markdown_characters_passes_verification(tmp_path, pages):
    binder, directory = _bound(tmp_path, pages=pages)
    if "gamma.md" in pages:
        kept = [paragraph.text for paragraph in Document(str(binder)).paragraphs if paragraph.style.name == "Normal"]
        assert "### Literal heading" in kept
    verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=True,
                           expected_pages=len(pages))


def _replace_paragraph_text(binder, old, new):
    document = Document(str(binder))
    [paragraph] = [paragraph for paragraph in document.paragraphs if paragraph.text == old]
    paragraph.runs[0].text = new
    document.save(str(binder))


def test_an_unformatted_binder_fails_verification_when_formatting_is_on(tmp_path):
    binder, directory = _bound(tmp_path, format_markdown=False)
    with pytest.raises(SummarizeError, match=r"Markdown markers remain in 2 paragraphs, first '### Credit'"):
        verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=True, expected_pages=2)


@pytest.mark.parametrize("leftover", ["#### Unconverted heading", "+ Unconverted bullet", "-\tTabbed bullet"])
def test_a_plain_paragraph_left_as_a_heading_or_bullet_fails_verification(tmp_path, leftover):
    binder, directory = _bound(tmp_path)
    _replace_paragraph_text(binder, "Framing with code.", leftover)
    with pytest.raises(SummarizeError, match=f"Markdown markers remain in 1 paragraphs, first {re.escape(repr(leftover))}"):
        verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=True, expected_pages=2)


def test_a_code_span_heading_on_one_page_does_not_excuse_another_page(tmp_path):
    pages = {
        "alpha.md": "# Alpha\n\n`### Credit heading`\n\n## Sources\n- [Alpha note](https://example.test/alpha)\n",
        "beta.md": "# Beta\n\nBeta framing.\n\n## Sources\n- [Beta note](https://example.test/beta)\n",
    }
    binder, directory = _bound(tmp_path, pages=pages)
    verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=True, expected_pages=2)
    _replace_paragraph_text(binder, "Beta framing.", "### Credit heading")
    document = Document(str(binder))
    beta = [paragraph.text for paragraph in document.paragraphs].index("Beta")
    assert "### Credit heading" in [paragraph.text for paragraph in document.paragraphs[beta:]
                                    if paragraph.style.name == "Normal"]
    problem = "Markdown markers remain in 1 paragraphs, first '### Credit heading'"
    with pytest.raises(SummarizeError, match=re.escape(problem)):
        verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=True, expected_pages=2)


def test_markdown_leftovers_are_checked_only_when_formatting_is_on(tmp_path):
    binder, directory = _bound(tmp_path, format_markdown=False)
    verify_binder_document(binder, directory, title="Synthetic binder", format_markdown=False, expected_pages=2)


def test_a_dropped_source_hyperlink_fails_verification(tmp_path):
    binder, pages = _bound(tmp_path)
    (pages / "beta.md").write_text(
        _BINDER_PAGES["beta.md"] + "- [Extra note](https://example.test/extra)\n", encoding="utf-8")
    with pytest.raises(SummarizeError, match="source hyperlinks differ"):
        verify_binder_document(binder, pages, title="Synthetic binder", format_markdown=True)


if __name__ == "__main__":
    unittest.main()
