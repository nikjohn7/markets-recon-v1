from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from marketsrecon.commentary import Commentary, Segment, commentary_from_row, row_columns
from marketsrecon.pagecheck import (
    ADDED,
    AMBIGUOUS,
    CONFIRMED,
    CORRECTED,
    NO_PDF,
    NOT_FOUND,
    PDF_READ,
    _key,
    check_row,
    check_segment,
    cited_pages,
    column_gutter,
    found_pages,
    load_pdf_column_pages,
    load_pdf_pages,
    page_check,
    render_summary,
    segment_note,
    strip_page,
    with_page,
    verified_page_count,
)

PAGES = [
    _key("Key takeaways. We underweight German Bunds, JGBs and cash."),
    _key("Equities. We expect Taiwan, Malaysia and Singapore to outperform regional peers."),
    _key("Appendix. We expect Taiwan, Malaysia and Singapore to outperform regional peers."),
]


def _seg(locator: str, evidence: str) -> Segment:
    return Segment("Doc A", locator, "Reason.", evidence)


class LocatorHelpersTest(unittest.TestCase):
    def test_cited_pages_and_strip(self) -> None:
        self.assertEqual((12,), cited_pages("p.12 - 'Rankings' table"))
        self.assertEqual((4, 5), cited_pages("pp. 4-5"))
        self.assertEqual((), cited_pages("'Rankings' table"))
        self.assertEqual("'Rankings' table", strip_page("p.12 - 'Rankings' table"))
        self.assertEqual("", strip_page("p.3"))

    def test_cited_pages_reads_only_the_page_reference(self) -> None:
        # A spaced dash before a bare number is title text, not a range end.
        self.assertEqual((3,), cited_pages("p.3 - 5 year yields"))
        self.assertEqual((4,), cited_pages("p.4 - 2026 outlook grid"))
        self.assertEqual((3, 4), cited_pages("p.3-p.4"))
        self.assertEqual((3, 4, 5), cited_pages("p.3 - p.5 - 'Grid'"))
        self.assertEqual((4, 7), cited_pages("p.4; p.7"))
        self.assertEqual((2,), cited_pages("p.2-2026"))
        # Quoted title text never cites a page.
        self.assertEqual((3,), cited_pages("p.3 - 'Q3 p.7 recap'"))
        self.assertEqual((), cited_pages("'See p.7' table"))
        self.assertEqual("'See p.7' table", strip_page("'See p.7' table"))
        self.assertEqual("5 year yields", strip_page("p.3 - 5 year yields"))

    def test_cited_pages_accepts_every_page_marker_form(self) -> None:
        self.assertEqual((3,), cited_pages("P.3 - 'Grid'"))
        self.assertEqual((3,), cited_pages("Page 3"))
        self.assertEqual((3, 4, 5), cited_pages("pages 3-5"))
        self.assertEqual((3,), cited_pages("p3"))
        self.assertEqual((), cited_pages("S&P 500 grid"))
        self.assertEqual((), cited_pages("up 5"))

    def test_apostrophes_are_not_quote_marks(self) -> None:
        self.assertEqual((3, 7), cited_pages("p.3 - Investors' p.7 outlook's"))
        self.assertEqual("Investors' outlook's", strip_page("p.3 - Investors' p.7 outlook's"))
        # A quoted title holding an apostrophe is still one quoted span.
        self.assertEqual((3,), cited_pages("p.3 - 'Asia's p.9 growth'"))

    def test_strip_page_removes_every_page_reference(self) -> None:
        self.assertEqual("'Table'", strip_page("p.7; p.8 - 'Table'"))
        self.assertEqual("p.5 - 'Table'", with_page("p.7; p.8 - 'Table'", 5))
        self.assertEqual("'Grid'", strip_page("'Grid', p.9"))

    def test_found_pages_ignores_spacing_hyphens_and_punctuation(self) -> None:
        self.assertEqual((1,), found_pages("underweight German-Bunds,JGBs and cash", PAGES))

    def test_ellipsis_spans_must_share_a_page(self) -> None:
        # Both spans are long enough to count: the first alone is on p.2, the
        # second on p.2 and p.3, so only their shared page is returned.
        self.assertEqual((2, 3), found_pages("Malaysia and Singapore to outperform", PAGES))
        self.assertEqual((2,), found_pages("Equities. We expect Taiwan ... Singapore to outperform regional peers", PAGES))
        self.assertEqual((1,), found_pages("Key takeaways. We underweight ... German Bunds, JGBs and cash", PAGES))
        # Each span is on some page, but never both on the same one.
        self.assertEqual((), found_pages("We underweight German Bunds ... Malaysia and Singapore to outperform", PAGES))

    def test_short_span_is_ignored(self) -> None:
        # "Key takeaways" is under MIN_SPAN_CHARS: it neither locates nor
        # restricts the page, so the quote is located by its long span only.
        self.assertEqual((2, 3), found_pages("Key takeaways ... Malaysia and Singapore to outperform", PAGES))

    def test_tolerates_glued_words_and_a_quote_cut_mid_word(self) -> None:
        # Deliberate: token edges are not required (see _key).
        pages = [_key("residential whole loans and agricultural mortgageswhile underweighting"),
                 _key("flat against the greenback.")]
        self.assertEqual((1,), found_pages("residential whole loans and agricultural mortgages", pages))
        self.assertEqual((2,), found_pages("flat against the green", pages))


class CheckSegmentTest(unittest.TestCase):
    def test_structured_segment_uses_origin_and_intake_pages(self) -> None:
        from marketsrecon.commentary import Segment, evidence_origin, Commentary
        from marketsrecon.pagecheck import check_segment

        segment = Segment("Synthetic", "S&P 500 table (read from PDF)", "reason",
                          "a sufficiently long piece of synthetic evidence",
                          (), "markdown")
        check = check_segment(segment, None)
        self.assertEqual("no_pdf", check.outcome)
        self.assertEqual((), check.cited)
        self.assertEqual("markdown", evidence_origin(Commentary((segment,))))
        pdf = Segment("Synthetic", "p.4", "reason", "evidence", (4,), "pdf")
        self.assertEqual("pdf_read", check_segment(pdf, []).outcome)
        self.assertEqual("pdf", evidence_origin(Commentary((pdf,))))
    def test_outcomes(self) -> None:
        bunds = "We underweight German Bunds, JGBs and cash"
        asia = "Taiwan, Malaysia and Singapore to outperform regional peers"
        self.assertEqual((CONFIRMED, "p.1"), self._run("p.1", bunds))
        self.assertEqual((CORRECTED, "p.1 - 'Key takeaways' box"), self._run("p.7 - 'Key takeaways' box", bunds))
        self.assertEqual((ADDED, "p.1"), self._run("", bunds))
        self.assertEqual((AMBIGUOUS, ""), self._run("p.2", asia))
        self.assertEqual((NOT_FOUND, "p.12 - 'Rankings' table"), self._run("p.12 - 'Rankings' table", "Long/short equity | Z-Score: 0.3"))
        self.assertEqual((NOT_FOUND, "'Rankings' table"), self._run("'Rankings' table", "Long/short equity | Z-Score: 0.3"))
        self.assertEqual(NO_PDF, check_segment(_seg("p.4", bunds), None).outcome)

    def _run(self, locator: str, evidence: str) -> tuple[str, str]:
        check = check_segment(_seg(locator, evidence), PAGES)
        return check.outcome, check.locator


class SummaryTest(unittest.TestCase):
    def test_unchecked_no_pdf_pages_are_not_counted_as_verified(self) -> None:
        def record(outcome: str, locator_after: str) -> dict[str, str]:
            return {"outcome": outcome, "locator_after": locator_after}

        audit = [
            record(CONFIRMED, "p.1"),
            record(CORRECTED, "p.1 - 'Key takeaways' box"),
            record(ADDED, "p.3"),
            record(PDF_READ, "p.2 (read from PDF)"),
            record(AMBIGUOUS, ""),
            record(NOT_FOUND, "p.12 - 'Rankings' table"),
            record(NO_PDF, "p.4"),  # the model's page, never checked
        ]
        self.assertEqual(4, verified_page_count(audit))
        self.assertIn("quotes with a verified page after the check: 4", render_summary(audit, 7))


class CheckRowTest(unittest.TestCase):
    def test_grouped_audit_uses_the_cited_documents_firm(self) -> None:
        from marketsrecon.commentary import Segment

        quote = "We underweight German Bunds, JGBs and cash"
        segment = Segment("Companion", "p.1", "reason", quote, (1,), "markdown",
                          document_version_id="doc-version")
        commentary = Commentary((segment,))
        row = {"Firm": "Group firm", "Source": "Companion", **row_columns(commentary)}
        pdf = Path("companion.pdf")
        checked, audit = check_row(row, {}, {pdf: PAGES}, structured_commentary=commentary,
            pdf_for_document={"doc-version": pdf}, firm_for_document={"doc-version": "Cited document firm"})
        self.assertEqual("Cited document firm", audit[0]["Firm"])
        self.assertEqual("Group firm", checked["Firm"])

    def test_structured_source_binding_handles_duplicate_titles(self) -> None:
        from marketsrecon.commentary import Segment

        quote = "We underweight German Bunds, JGBs and cash"
        segment = Segment("Same title", "p.2", "reason", quote, (2,), "markdown",
                          source_id="source-a")
        commentary = Commentary((segment,))
        row = {"Firm": "F", "Source": "Same title", **row_columns(commentary)}
        a, b = Path("a.pdf"), Path("b.pdf")
        checks = []
        out, audit = check_row(row, {"same title": b}, {a: PAGES, b: ["unrelated text"]},
                               structured_commentary=commentary,
                               pdf_for_source={"source-a": a}, segment_checks=checks)
        self.assertEqual("p.1", out["Locator"])
        self.assertEqual("corrected", audit[0]["outcome"])
        self.assertEqual((1,), checks[0].found)

    def test_row_locators_are_rewritten_with_one_note(self) -> None:
        commentary = Commentary(
            (
                _seg("p.7", "We underweight German Bunds, JGBs and cash"),
                _seg("p.2", "Taiwan, Malaysia and Singapore to outperform regional peers"),
            ),
            "Checker: not run.",
        )
        row = {"Firm": "MetLife IM", "Source": "Doc A", "Sub-Asset Class": "German Bunds", "View": "U",
               "review_flag": "none", **row_columns(commentary)}
        out, audit = check_row(row, {"doc a": Path("doc-a.pdf")}, {Path("doc-a.pdf"): PAGES})
        segments = commentary_from_row(out).segments
        self.assertEqual(["p.1", ""], [s.locator for s in segments])
        self.assertEqual([CORRECTED, AMBIGUOUS], [a["outcome"] for a in audit])
        self.assertIn("Page check: 'Doc A' p.7 corrected to p.1", out["Reviewer Notes"])
        self.assertIn("appears on p.2, p.3 of the PDF", out["Reviewer Notes"])
        self.assertTrue(out["Reviewer Notes"].startswith("Checker: not run."))
        self.assertEqual("none", out["review_flag"])  # page notes never flag

    def test_unchanged_row_gets_no_note(self) -> None:
        row = {"Firm": "F", "Source": "Doc A", **row_columns(Commentary((_seg("p.1", "We underweight German Bunds, JGBs and cash"),)))}
        out, _ = check_row(row, {"doc a": Path("x.pdf")}, {Path("x.pdf"): PAGES})
        self.assertNotIn("Page check", out["Reviewer Notes"])

    def test_retained_citation_note_is_idempotent_with_other_page_notes(self) -> None:
        commentary = Commentary((
            _seg("p.12 - 'Rankings' table", "Long/short equity | Z-Score: 0.3"),
            _seg("p.7", "We underweight German Bunds, JGBs and cash"),
        ))
        row = {"Firm": "F", "Source": "Doc A", **row_columns(commentary)}
        pdf = Path("x.pdf")
        checked, audit = check_row(row, {"doc a": pdf}, {pdf: PAGES})
        self.assertEqual([NOT_FOUND, CORRECTED], [entry["outcome"] for entry in audit])
        self.assertIn("p.12 not text-verified", checked["Reviewer Notes"])
        self.assertIn("p.7 corrected to p.1", checked["Reviewer Notes"])
        rechecked, audit = check_row(checked, {"doc a": pdf}, {pdf: PAGES})
        self.assertEqual([NOT_FOUND, CONFIRMED], [entry["outcome"] for entry in audit])
        self.assertEqual(checked, rechecked)

    def test_mixed_origin_row_checks_markdown_and_leaves_pdf_read_segment(self) -> None:
        pdf_locator = "p.2 - 'Positioning grid' (read from PDF)"
        commentary = Commentary(
            (
                _seg("p.7", "We underweight German Bunds, JGBs and cash"),
                _seg(pdf_locator, "German Bunds: underweight dot"),
            )
        )
        row = {"Firm": "F", "Source": "Doc A", **row_columns(commentary)}
        out, audit = check_row(row, {"doc a": Path("x.pdf")}, {Path("x.pdf"): PAGES})
        segments = commentary_from_row(out).segments
        self.assertEqual(["p.1", pdf_locator], [s.locator for s in segments])
        self.assertEqual([CORRECTED, PDF_READ], [a["outcome"] for a in audit])
        self.assertEqual("both", out["evidence_origin"])


LEFT_COLUMN = (
    "We therefore reiterate our view that long-term",
    "interest rates remain too low despite the start",
    "of a correction in line with our outlook.",
)
RIGHT_COLUMN = (
    "As for credit spreads we remain positive but",
    "selective in terms of both issuer quality",
    "and sector allocation across the cycle.",
)
COLUMN_QUOTE = (
    "We therefore reiterate our view that long-term interest rates remain too low "
    "despite the start of a correction in line with our outlook."
)


def _word(x0: float, x1: float) -> dict[str, float]:
    return {"x0": x0, "x1": x1}


def _two_column_pdf(path: Path) -> None:
    """A one-page PDF whose two text columns share baselines, so the whole-page
    text layer interleaves them line by line."""
    lines = []
    for index, (left, right) in enumerate(zip(LEFT_COLUMN, RIGHT_COLUMN)):
        y = 700 - 14 * index
        for x, text in ((50, left), (330, right)):
            lines.append(f"BT /F1 10 Tf {x} {y} Td ({text}) Tj ET")
    stream = "\n".join(lines).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    body, offsets = b"%PDF-1.4\n", []
    for number, content in enumerate(objects, 1):
        offsets.append(len(body))
        body += f"{number} 0 obj\n".encode() + content + b"\nendobj\n"
    xref = len(body)
    body += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    body += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(body)


class ColumnFallbackTest(unittest.TestCase):
    def test_gutter_needs_a_clear_central_gap(self) -> None:
        two_columns = [_word(50 + 20 * i, 65 + 20 * i) for i in range(12)]
        two_columns += [_word(330 + 20 * i, 345 + 20 * i) for i in range(12)]
        gutter = column_gutter(two_columns, 0, 600)
        self.assertIsNotNone(gutter)
        self.assertTrue(285 < gutter < 330)
        # Offset pages report the gutter in page coordinates.
        shifted = [_word(w["x0"] + 100, w["x1"] + 100) for w in two_columns]
        self.assertEqual(gutter + 100, column_gutter(shifted, 100, 600))
        # Full-width prose crosses the centre on every line: no gutter.
        full_width = [_word(40, 560) for _ in range(30)]
        self.assertIsNone(column_gutter(full_width, 0, 600))
        # Too few words to call a layout.
        self.assertIsNone(column_gutter(two_columns[:5], 0, 600))

    def test_columns_are_consulted_only_when_no_page_matches(self) -> None:
        def unused() -> list[str | None]:
            raise AssertionError("column text read although the whole page matched")

        bunds = "We underweight German Bunds, JGBs and cash"
        self.assertEqual(CONFIRMED, check_segment(_seg("p.1", bunds), PAGES, unused).outcome)
        asia = "Taiwan, Malaysia and Singapore to outperform regional peers"
        self.assertEqual(AMBIGUOUS, check_segment(_seg("p.2", asia), PAGES, unused).outcome)

    def test_column_match_needs_exactly_one_page(self) -> None:
        quote = "long-term interest rates remain too low despite the start"
        one = lambda: [None, _key(quote), None]  # noqa: E731
        check = check_segment(_seg("", quote), PAGES, one)
        self.assertEqual((ADDED, "p.2", (2,), True), (check.outcome, check.locator, check.found, check.by_columns))
        self.assertIn("p.2 added (quote found on that page of the PDF, reading its columns in order)",
                      segment_note(check, "Doc A", False))
        cited = check_segment(_seg("p.2", quote), PAGES, one)
        self.assertEqual((CONFIRMED, True), (cited.outcome, cited.by_columns))
        moved = check_segment(_seg("p.7", quote), PAGES, one)
        self.assertEqual((CORRECTED, "p.2"), (moved.outcome, moved.locator))
        self.assertIn("reading its columns in order", segment_note(moved, "Doc A", False))
        two = lambda: [_key(quote), None, _key(quote)]  # noqa: E731
        ambiguous = check_segment(_seg("p.4", quote), PAGES, two)
        self.assertEqual((AMBIGUOUS, "", (1, 3)), (ambiguous.outcome, ambiguous.locator, ambiguous.found))
        self.assertEqual("page removed: the quote appears on p.1, p.3 of the PDF",
                         segment_note(ambiguous, "Doc A", False))
        missing = check_segment(_seg("p.4", quote), PAGES, lambda: [None, None, None])
        self.assertEqual((NOT_FOUND, "p.4", False), (missing.outcome, missing.locator, missing.by_columns))
        self.assertEqual("p.4 not text-verified (quote not found word for word in the PDF text)",
                         segment_note(missing, "Doc A", False))

    def test_check_row_without_column_cache_keeps_whole_page_rule(self) -> None:
        quote = "long-term interest rates remain too low despite the start"
        row = {"Firm": "F", "Source": "Doc A", "review_flag": "none",
               **row_columns(Commentary((_seg("", quote),)))}
        _, audit = check_row(row, {"doc a": Path("x.pdf")}, {Path("x.pdf"): PAGES})
        self.assertEqual(NOT_FOUND, audit[0]["outcome"])
        out, audit = check_row(row, {"doc a": Path("x.pdf")}, {Path("x.pdf"): PAGES},
                               {Path("x.pdf"): [None, _key(quote), None]})
        self.assertEqual((ADDED, "p.2"), (audit[0]["outcome"], audit[0]["locator_after"]))
        self.assertEqual("none", out["review_flag"])  # page notes never flag

    def test_two_column_pdf_end_to_end(self) -> None:
        with TemporaryDirectory() as name:
            pdf = Path(name) / "two-column.pdf"
            _two_column_pdf(pdf)
            self.assertEqual((), found_pages(COLUMN_QUOTE, load_pdf_pages(pdf)))
            self.assertEqual((1,), found_pages(COLUMN_QUOTE, load_pdf_column_pages(pdf)))
            right = " ".join(RIGHT_COLUMN)
            self.assertEqual((1,), found_pages(right, load_pdf_column_pages(pdf)))
            row = {"Firm": "F", "Source": "Doc A", "review_flag": "none",
                   **row_columns(Commentary((_seg("", COLUMN_QUOTE),)))}
            _, audit = page_check([row], {"doc a": pdf}, column_fallback=False)
            self.assertEqual(NOT_FOUND, audit[0]["outcome"])
            out, audit = page_check([row], {"doc a": pdf})
            self.assertEqual((ADDED, "p.1"), (audit[0]["outcome"], audit[0]["locator_after"]))
            self.assertIn("reading its columns in order", out[0]["Reviewer Notes"])


if __name__ == "__main__":
    unittest.main()
