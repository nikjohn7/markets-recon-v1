from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pdfplumber
import requests

from marketsrecon.ingest import (
    FETCH_MAX_ATTEMPTS,
    HtmlFetchResult,
    PDF_DATE_SCAN_CHARS,
    SourceRecord,
    _download_pdf,
    _extract_pdf_text,
    _fetch_html,
    _ocr_pdf_pages,
    _pdf_filename_from_url,
    _request_get_with_retries,
    count_visual_markup,
    create_snapshot,
    detect_scrambled_page,
    detect_source_type,
    extract_html_date,
    extract_pdf_text_date,
    markdown_to_text,
    is_visual_heavy,
    load_sources,
    load_target_sources,
    print_url_to_pdf,
    resolve_url,
    strip_tracking_params,
)


FIXTURES = Path(__file__).parents[1] / "fixtures"
FIXTURE_PRINTED_PDF = FIXTURES / "printed_page.pdf"


def _html_source() -> SourceRecord:
    return SourceRecord(
        source_id="aberdeen-outlook",
        firm="Aberdeen Investments",
        date="6/1/2026",
        source="EM Outlook",
        url="https://example.test/outlook",
        resolved_url="https://example.test/outlook",
        source_type="html",
    )


def _synthetic_source_records() -> list[SourceRecord]:
    """Seven synthetic source rows, including two documents for the same firm."""
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        rows = ["Firm,Date,Source,MR Link,local_file"]
        rows.append("Synthetic Web Firm,,Web Outlook,https://example.test/a.html,")
        for n in range(6):
            local = root / f"synthetic-{n}.pdf"
            local.write_bytes(b"%PDF-1.4\n")
            rows.append(f"Synthetic Firm {n // 2},,Outlook {n},https://example.test/{n},{local}")
        path = root / "sources.csv"
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        return load_sources(path)


class IngestTest(unittest.TestCase):
    def test_print_saved_html_to_pdf(self) -> None:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import Route

        # Serve allowed requests in memory to exercise the browser route offline.
        css_url = "https://source.test/research/report.css"
        font_url = "https://source.test/research/fonts/capture.woff2"
        allowed_requests: list[tuple[str, str]] = []

        def serve_asset(route: Route) -> None:
            request = route.request
            allowed_requests.append((request.resource_type, request.url))
            if request.url == css_url:
                route.fulfill(content_type="text/css", body="""
                    @font-face { font-family: Capture; src: url('fonts/capture.woff2'); }
                    h1 { font-family: Capture, sans-serif; }
                    figure::before { content: "Chart from stylesheet"; }
                """)
            else:
                route.fulfill(status=404, headers={"access-control-allow-origin": "*"})

        svg = (
            "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
            "width='100' height='60'%3E%3Crect width='100' height='60'/%3E%3C/svg%3E"
        )
        broken = "data:image/png;base64,broken"
        with tempfile.TemporaryDirectory() as directory:
            html = Path(directory) / "capture.html"
            pdf = Path(directory) / "capture.pdf"
            markup = (
                '<!-- <head> --><!DOCTYPE html><html><head>'
                '<base href="https://capture.test/">'
                '<link rel="stylesheet" href="report.css"></head>'
                '<body><div id="onetrust-consent-sdk">Consent overlay'
                '<form action="https://capture.test/consent">'
                '<button>Accept</button></form></div>'
                '<h1>Saved report</h1><a href="notes.html">Notes</a>'
                f'<figure><img loading="lazy" src="{svg}"></figure><img src="{broken}">'
                '<iframe src="away.html" style="display:none"></iframe>'
                "<script>document.querySelector('h1').remove()</script></body></html>"
            )
            html.write_text(markup, encoding="utf-8")

            try:
                with patch.object(Route, "continue_", serve_asset):
                    failures = print_url_to_pdf(
                        "https://source.test/research/report.html", pdf, saved_html=html
                    )
            except PlaywrightError as exc:
                if "Executable doesn't exist at" in str(exc):
                    self.skipTest("Chromium is absent; run python -m playwright install chromium")
                raise

            self.assertEqual((broken,), failures)
            self.assertEqual([("stylesheet", css_url), ("font", font_url)], allowed_requests)
            self.assertEqual(markup, html.read_text(encoding="utf-8"))
            with pdfplumber.open(pdf) as document:
                [page] = document.pages
                self.assertIn("Saved report", page.extract_text())
                self.assertIn("Chart from stylesheet", page.extract_text())
                self.assertNotIn("Consent overlay", page.extract_text())
                self.assertTrue(page.rects or page.images)
                self.assertEqual(
                    ["https://source.test/research/notes.html"],
                    [link["uri"] for link in page.hyperlinks],
                )

    def test_print_saved_html_rejects_a_blank_pdf(self) -> None:
        from playwright.sync_api import Error as PlaywrightError

        with tempfile.TemporaryDirectory() as directory:
            html = Path(directory) / "capture.html"
            pdf = Path(directory) / "capture.pdf"
            html.write_text(
                '<html><body style="color:white;background:white">Invisible text</body></html>',
                encoding="utf-8",
            )

            try:
                with self.assertRaisesRegex(ValueError, "rendered a blank PDF"):
                    print_url_to_pdf("https://source.test/report.html", pdf, saved_html=html)
            except PlaywrightError as exc:
                if "Executable doesn't exist at" in str(exc):
                    self.skipTest("Chromium is absent; run python -m playwright install chromium")
                raise

            self.assertFalse(pdf.exists())

    def test_read_url_unwraps_to_target_url(self) -> None:
        raw = "read://https_www.example.com/?url=https%3A%2F%2Fexample.com%2Foutlook.html"

        self.assertEqual("https://example.com/outlook.html", resolve_url(raw))

    def test_tracking_params_are_removed(self) -> None:
        url = "https://example.com/a?utm_source=x&keep=1&gclid=abc"

        self.assertEqual("https://example.com/a?keep=1", strip_tracking_params(url))

    def test_seismic_encoded_markers_are_decoded(self) -> None:
        raw = "https://eng4e.seismic.com/i/abcPLUSSIGNdef___ghi"

        self.assertEqual("https://eng4e.seismic.com/i/abc+def/ghi", resolve_url(raw))

    def test_explicit_sources_map_synthetic_local_pdfs(self) -> None:
        sources = _synthetic_source_records()
        self.assertEqual("html", sources[0].source_type)
        self.assertEqual("pdf", sources[1].source_type)
        self.assertEqual("synthetic-0.pdf", sources[1].local_path.name)

    def test_synthetic_source_ids_and_local_names_are_stable(self) -> None:
        resolved = {
            source.source_id: (source.local_path.name if source.local_path else None)
            for source in _synthetic_source_records()
        }
        expected = {"synthetic-web-firm-web-outlook": None}
        expected.update({f"synthetic-firm-{n // 2}-outlook-{n}": f"synthetic-{n}.pdf" for n in range(6)})
        self.assertEqual(expected, resolved)



class LocalFileLoaderTest(unittest.TestCase):
    def test_chunks_keep_structured_origin_without_changing_saved_shape(self) -> None:
        from marketsrecon.ingest import _chunk_to_dict, _flagged_pdf_chunks, _html_chunks, _pdf_chunks

        path = Path("synthetic.txt")
        text = _html_chunks(path, 5, chunk_size=3)
        self.assertEqual([(c.kind, c.char_start, c.char_end) for c in text],
                         [("text_chars", 0, 3), ("text_chars", 3, 5)])
        native = _pdf_chunks(path, 3, page_chunk_size=2)
        paired = _flagged_pdf_chunks(path, (1, 3))
        self.assertEqual((native[0].kind, native[0].pages), ("native_pdf_pages", (1, 2)))
        self.assertEqual((paired[1].kind, paired[1].pages), ("paired_pdf_pages", (3,)))
        self.assertEqual(set(_chunk_to_dict(text[0])), {"chunk_id", "locator", "source_path"})
    """The optional `local_file` column's three-way contract."""

    HEADER = "Firm,Date,Source,MR Link,local_file\n"

    def test_duplicate_slug_is_rejected_before_ingestion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sources.csv"
            path.write_text("Firm,Source,URL\nFirm,Same title,https://example.test/a\nFirm,Same-title,https://example.test/b\n")
            with self.assertRaisesRegex(ValueError, "duplicate source ID"):
                load_sources(path)

    def test_optional_paired_pdf_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "outlook.md").write_text("# Outlook", encoding="utf-8")
            (root / "outlook.pdf").write_bytes(b"%PDF-1.4\n")
            csv_path = root / "sources.csv"
            with patch("marketsrecon.ingest.invocation_root", return_value=root):
                for value in ("outlook.pdf", "", None, "missing.pdf", "outlook.md"):
                    with self.subTest(pdf_file=value):
                        header = "Firm,Source,URL,local_file"
                        row = "Test Firm,Outlook,,outlook.md"
                        if value is not None:
                            header += ",pdf_file"
                            row += f",{value}"
                        csv_path.write_text(header + "\n" + row + "\n", encoding="utf-8")
                        if value == "missing.pdf":
                            with self.assertRaisesRegex(FileNotFoundError, "pdf_file.*Outlook"):
                                load_sources(csv_path)
                        elif value == "outlook.md":
                            with self.assertRaisesRegex(ValueError, r"pdf_file.*must be a \.pdf"):
                                load_sources(csv_path)
                        else:
                            [source] = load_sources(csv_path)
                            self.assertEqual("md", source.source_type)
                            expected = root / "outlook.pdf" if value else None
                            self.assertEqual(expected, source.pdf_path)

    def test_paired_pdf_on_a_non_markdown_row_is_rejected(self) -> None:
        # pdf_file is read only for md rows; on pdf/txt/html it must fail loudly,
        # not be validated and then silently ignored.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "outlook.pdf").write_bytes(b"%PDF-1.4\n")
            (root / "talk.txt").write_text("transcript", encoding="utf-8")
            csv_path = root / "sources.csv"
            cases = {
                "pdf": "Test Firm,Outlook,,outlook.pdf,outlook.pdf",
                "txt": "Test Firm,Outlook,,talk.txt,outlook.pdf",
                "html": "Test Firm,Outlook,https://example.test/a.html,,outlook.pdf",
            }
            with patch("marketsrecon.ingest.invocation_root", return_value=root):
                for source_type, row in cases.items():
                    with self.subTest(source_type=source_type):
                        csv_path.write_text(
                            "Firm,Source,URL,local_file,pdf_file\n" + row + "\n", encoding="utf-8"
                        )
                        with self.assertRaisesRegex(
                            ValueError, rf"pdf_file.*Outlook.*Markdown.*'{source_type}'"
                        ):
                            load_sources(csv_path)

    def test_target_loader_resolves_paired_pdf(self) -> None:
        # preflight tries load_target_sources first, so a target-shaped CSV with
        # a Markdown local_file + pdf_file must keep its paired PDF.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "outlook.md").write_text("# Outlook", encoding="utf-8")
            (root / "outlook.pdf").write_bytes(b"%PDF-1.4\n")
            csv_path = root / "sources.csv"
            header = "Id,Firm,Title,Published At,Source Link,local_file,pdf_file\n"
            with patch("marketsrecon.ingest.invocation_root", return_value=root):
                csv_path.write_text(
                    header + "7,Test Firm,Outlook,,https://example.test/a,outlook.md,outlook.pdf\n",
                    encoding="utf-8",
                )
                [source] = load_target_sources(csv_path)
                self.assertEqual("md", source.source_type)
                self.assertEqual(root / "outlook.pdf", source.pdf_path)

                csv_path.write_text(
                    header + "7,Test Firm,Outlook,,https://example.test/a.html,,outlook.pdf\n",
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "pdf_file.*Markdown"):
                    load_target_sources(csv_path)

    def test_target_fallback_identity_survives_reordering(self) -> None:
        from marketsrecon.results import document_version_id

        header = "Id,Firm,Title,Published At,Source Link\n"
        rows = [",Test Firm,First,,https://example.test/first\n",
                "retained-id,Test Firm,Second,,https://example.test/second\n"]
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "sources.csv"
            identities = []
            for ordered in (rows, rows[::-1]):
                path.write_text(header + "".join(ordered), encoding="utf-8")
                sources = load_target_sources(path)
                identities.append({s.source: (s.source_id, document_version_id(
                    s.source_id, "a" * 64, None)) for s in sources})
            self.assertEqual(identities[0], identities[1])
            self.assertEqual("test-firm-first", identities[0]["First"][0])
            self.assertEqual("retained-id", identities[0]["Second"][0])

    def test_target_duplicate_ids_are_rejected(self) -> None:
        header = "Id,Firm,Title,Published At,Source Link\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "sources.csv"
            for ids in (("", ""), ("same", "same"), ("", "test-firm-outlook")):
                with self.subTest(ids=ids):
                    path.write_text(header + "".join(
                        f"{sid},Test Firm,Outlook,,https://example.test/{i}\n"
                        for i, sid in enumerate(ids)), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "duplicate source ID"):
                        load_target_sources(path)

    def test_target_fallback_does_not_change_preflight_request(self) -> None:
        from marketsrecon.preflight import PreflightRecord, run_content_check
        from marketsrecon.recording import RecordingContext
        from marketsrecon.ingest import slugify

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "sources.csv"
            path.write_text("Id,Firm,Title,Published At,Source Link\n"
                            ",Test Firm,Outlook,,https://example.test/outlook\n", encoding="utf-8")
            [source] = load_target_sources(path)
            prompts = []

            def runner(command, prompt):
                prompts.append(prompt)
                return subprocess.CompletedProcess(command, 0, json.dumps({"verdicts": [
                    {"index": 0, "verdict": "looks_right", "reason": ""}]}), "")

            for source_id in (slugify("1 Test Firm Outlook"), source.source_id):
                record = PreflightRecord(source_id, source.firm, source.source, source.url, "ok")
                run_content_check([record], {source_id: "Synthetic outlook body"},
                                  runner=runner, context=RecordingContext("test", root / "records", "test"))
            self.assertEqual(2, len(prompts))
            self.assertEqual(prompts[0], prompts[1])

    def _write_csv(self, temp_dir: str, body: str) -> Path:
        path = Path(temp_dir) / "sources.csv"
        path.write_text(self.HEADER + body, encoding="utf-8")
        return path

    def test_present_and_existing_local_file_is_ingested(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            local = Path(temp_dir) / "synthetic.pdf"
            local.write_bytes(b"%PDF-1.4\n")
            csv_path = self._write_csv(
                temp_dir, f"Test Firm,4/2/2026,A Doc,https://example.test/a,{local}\n",
            )
            [source] = load_sources(csv_path)
        self.assertEqual("pdf", source.source_type)
        self.assertEqual("synthetic.pdf", source.local_path.name)
        self.assertEqual("https://example.test/a", source.url)


    def test_missing_local_file_hard_errors_naming_the_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = self._write_csv(
                temp_dir,
                "Test Firm,4/2/2026,Ghost Doc,https://example.test/a,does-not-exist.pdf\n",
            )
            with self.assertRaises(FileNotFoundError) as ctx:
                load_sources(csv_path)

        self.assertIn("Ghost Doc", str(ctx.exception))
        self.assertIn("does-not-exist.pdf", str(ctx.exception))

    def test_empty_local_file_fetches_the_url(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = self._write_csv(
                temp_dir, "Test Firm,4/2/2026,A Doc,https://example.test/a.html,\n"
            )
            [source] = load_sources(csv_path)

        self.assertIsNone(source.local_path)
        self.assertEqual("html", source.source_type)

    def test_absent_local_file_column_behaves_as_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "sources.csv"
            path.write_text(
                "Firm,Date,Source,MR Link\nTest Firm,4/2/2026,A Doc,https://example.test/a.html\n",
                encoding="utf-8",
            )
            [source] = load_sources(path)

        self.assertIsNone(source.local_path)
        self.assertEqual("html", source.source_type)

    def test_txt_local_file_loads_as_transcript_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "vanguard-update.txt"
            transcript.write_text("transcript body", encoding="utf-8")
            csv_path = self._write_csv(
                temp_dir,
                f"Vanguard,,Mid-year update,https://example.test/video,{transcript}\n",
            )
            [source] = load_sources(csv_path)

        self.assertEqual("txt", source.source_type)
        self.assertEqual("vanguard-update.txt", source.local_path.name)
        self.assertEqual("https://example.test/video", source.url)  # URL kept as metadata

    def test_md_local_file_loads_as_markdown_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            doc = Path(temp_dir) / "AAO_4Q2026.md"
            doc.write_text("# Outlook", encoding="utf-8")
            csv_path = self._write_csv(temp_dir, f"Neuberger Berman,,Asset Allocation Outlook,,{doc}\n")
            [source] = load_sources(csv_path)

        self.assertEqual("md", source.source_type)
        self.assertEqual("AAO_4Q2026.md", source.local_path.name)

    def test_unsupported_local_file_extension_hard_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            doc = Path(temp_dir) / "outlook.docx"
            doc.write_text("not ingestible", encoding="utf-8")
            csv_path = self._write_csv(
                temp_dir, f"Test Firm,,Word Doc,https://example.test/a,{doc}\n"
            )
            with self.assertRaises(ValueError) as ctx:
                load_sources(csv_path)

        self.assertIn(".docx", str(ctx.exception))
        self.assertIn("Word Doc", str(ctx.exception))

    def test_arbitrary_pilot_format_csv_loads(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            body = "".join(
                f"Firm {n},4/2/2026,Doc {n},https://example.test/{n}.html,\n" for n in range(3)
            )
            csv_path = self._write_csv(temp_dir, body)
            sources = load_sources(csv_path)

        self.assertEqual(3, len(sources))

    def test_same_firm_documents_map_to_distinct_local_pdfs(self) -> None:
        records = [source for source in _synthetic_source_records() if source.firm == "Synthetic Firm 0"]
        self.assertEqual(2, len(records))
        self.assertEqual({"synthetic-0.pdf", "synthetic-1.pdf"}, {source.local_path.name for source in records})
        self.assertEqual({"pdf"}, {source.source_type for source in records})


    def test_another_same_firm_pair_keeps_distinct_source_ids(self) -> None:
        records = [source for source in _synthetic_source_records() if source.firm == "Synthetic Firm 1"]
        self.assertEqual(2, len({source.source_id for source in records}))
        self.assertEqual({"synthetic-2.pdf", "synthetic-3.pdf"}, {source.local_path.name for source in records})
        self.assertEqual({"pdf"}, {source.source_type for source in records})


    def test_detect_pdf_from_path_or_url(self) -> None:
        self.assertEqual("pdf", detect_source_type("https://example.com/a.pdf"))
        self.assertEqual("html", detect_source_type("https://example.com/a"))

    def test_visual_markup_counts_content_graphics(self) -> None:
        html = "<html>" + '<img src="c.png">' * 4 + "<figure></figure>" + "<svg></svg>" * 30 + "</html>"

        counts = count_visual_markup(html)

        self.assertEqual(4, counts["img"])
        self.assertEqual(1, counts["figure"])
        self.assertEqual(30, counts["svg"])

    def test_visual_heavy_flag_ignores_svg_icons(self) -> None:
        self.assertTrue(is_visual_heavy({"img": 4, "svg": 0, "canvas": 0, "figure": 1}))
        self.assertFalse(is_visual_heavy({"img": 3, "svg": 40, "canvas": 0, "figure": 0}))





def _single_column_words() -> list[dict[str, object]]:
    # 30 lines that each span the page center - no interior gutter.
    return [
        {"x0": 50.0, "x1": 500.0, "top": 40.0 + row * 15, "bottom": 52.0 + row * 15}
        for row in range(30)
    ]


def _two_column_words() -> list[dict[str, object]]:
    # A left and a right column with an empty gutter across the page center.
    words: list[dict[str, object]] = []
    for row in range(30):
        top = 40.0 + row * 15
        words.append({"x0": 50.0, "x1": 250.0, "top": top, "bottom": top + 12})
        words.append({"x0": 330.0, "x1": 530.0, "top": top, "bottom": top + 12})
    return words


class ScrambleDetectorTest(unittest.TestCase):
    def test_flags_synthetic_interleaved_columns_with_word_boxes(self) -> None:
        words = []
        for row in range(32):
            for column_start in (45.0, 340.0):
                for offset in range(5):
                    x0 = column_start + 35.0 * offset
                    words.append({"text": f"word{offset}", "x0": x0, "x1": x0 + 25,
                                  "top": 45.0 + row * 16, "bottom": 57.0 + row * 16})
        self.assertTrue(detect_scrambled_page(words, 595.0, 842.0))


    def test_does_not_flag_synthetic_single_column_word_boxes(self) -> None:
        words = []
        for row in range(32):
            for offset in range(13):
                x0 = 45.0 + (row % 4) * 3.0 + 37.0 * offset
                words.append({"text": f"word{offset}", "x0": x0, "x1": x0 + 28,
                              "top": 45.0 + row * 16, "bottom": 57.0 + row * 16})
        self.assertFalse(detect_scrambled_page(words, 595.0, 842.0))


    def test_flags_synthetic_two_column_layout(self) -> None:
        self.assertTrue(detect_scrambled_page(_two_column_words(), 595.0, 842.0))

    def test_does_not_flag_synthetic_single_column_layout(self) -> None:
        self.assertFalse(detect_scrambled_page(_single_column_words(), 595.0, 842.0))

    def test_too_little_text_is_not_flagged(self) -> None:
        self.assertFalse(detect_scrambled_page(_two_column_words()[:10], 595.0, 842.0))


class PrintToPdfIngestTest(unittest.TestCase):
    def test_visual_heavy_html_is_printed_and_flows_through_the_pdf_path(self) -> None:
        html = "<html>" + '<img src="chart.png">' * 6 + "<p>views live in charts</p></html>"
        printed_urls: list[str] = []

        def fake_printer(url: str, output_path: Path) -> None:
            printed_urls.append(url)
            shutil.copy2(FIXTURE_PRINTED_PDF, output_path)

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest._fetch_html", return_value=html), patch("marketsrecon.ingest._ocr_pdf_pages", return_value=({}, "OCR stubbed")):
                ingested = create_snapshot(_html_source(), temp_dir, printer=fake_printer)
            snapshot = ingested.snapshot_text_path.read_text(encoding="utf-8")
            meta = json.loads(
                (Path(temp_dir) / "aberdeen-outlook" / "ingest_meta.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(["https://example.test/outlook"], printed_urls)
        self.assertTrue(ingested.printed_pdf)
        self.assertEqual(1, ingested.page_count)
        self.assertEqual("printed.pdf", ingested.native_source_path.name)
        # Page chunks, not char chunks: the source is analyzed as a PDF.
        self.assertEqual(["p1-1"], [chunk.chunk_id for chunk in ingested.chunks])
        self.assertIn("Quarterly Outlook Fixture", snapshot)
        self.assertTrue(meta["printed_pdf"])
        self.assertTrue(meta["visual_heavy"])

    def test_light_html_keeps_the_text_path_and_never_prints(self) -> None:
        html = '<html><img src="logo.png"><p>' + "prose " * 50 + "</p></html>"

        def forbidden_printer(url: str, output_path: Path) -> None:
            raise AssertionError("printer must not run for a non-visual-heavy source")

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest._fetch_html", return_value=html):
                ingested = create_snapshot(_html_source(), temp_dir, printer=forbidden_printer)

        self.assertFalse(ingested.printed_pdf)
        self.assertIsNone(ingested.page_count)
        self.assertTrue(all(chunk.chunk_id.startswith("char:") for chunk in ingested.chunks))


class FetchRetryTest(unittest.TestCase):
    class FakeResponse:
        def __init__(
            self,
            status_code: int = 200,
            *,
            text: str = "<html>ok</html>",
            content: bytes = b"%PDF body",
        ) -> None:
            self.status_code = status_code
            self.text = text
            self.content = content
            self.headers = {"Content-Type": "application/pdf"}

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                error = requests.exceptions.HTTPError(f"{self.status_code} error")
                error.response = self
                raise error

    class FakeSession:
        def __init__(self, outcomes: list[object]) -> None:
            self.outcomes = outcomes
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    def test_retry_succeeds_on_second_try(self) -> None:
        session = self.FakeSession(
            [requests.exceptions.Timeout("slow"), self.FakeResponse(text="ok")]
        )

        with patch("marketsrecon.ingest.time.sleep"):
            response = _request_get_with_retries("https://x.test/a", session=session)

        self.assertEqual("ok", response.text)
        self.assertEqual(2, session.calls)

    def test_retry_exhausts_and_raises_last_timeout(self) -> None:
        session = self.FakeSession(
            [requests.exceptions.Timeout("slow")] * FETCH_MAX_ATTEMPTS
        )

        with patch("marketsrecon.ingest.time.sleep"):
            with self.assertRaises(requests.exceptions.Timeout):
                _request_get_with_retries("https://x.test/a", session=session)

        self.assertEqual(FETCH_MAX_ATTEMPTS, session.calls)

    def test_4xx_raises_immediately(self) -> None:
        session = self.FakeSession(
            [self.FakeResponse(403), self.FakeResponse(200, text="should not fetch")]
        )

        with self.assertRaises(requests.exceptions.HTTPError):
            _request_get_with_retries("https://x.test/a", session=session)

        self.assertEqual(1, session.calls)

    def test_5xx_retries(self) -> None:
        session = self.FakeSession(
            [self.FakeResponse(503), self.FakeResponse(200, text="recovered")]
        )

        with patch("marketsrecon.ingest.time.sleep"):
            response = _request_get_with_retries("https://x.test/a", session=session)

        self.assertEqual("recovered", response.text)
        self.assertEqual(2, session.calls)


class BrowserFallbackFetchTest(unittest.TestCase):
    def test_blocked_status_uses_browser_fallback(self) -> None:
        session = FetchRetryTest.FakeSession([FetchRetryTest.FakeResponse(403)])
        browser_calls: list[str] = []

        def browser_fetcher(url: str) -> str:
            browser_calls.append(url)
            return "<html><p>browser body</p></html>"

        result = _fetch_html(
            "https://x.test/blocked",
            session=session,
            browser_fetcher=browser_fetcher,
        )

        self.assertEqual("browser", result.fetched_via)
        self.assertIn("browser body", result.html)
        self.assertEqual(["https://x.test/blocked"], browser_calls)

    def test_requests_success_never_touches_browser(self) -> None:
        session = FetchRetryTest.FakeSession(
            [FetchRetryTest.FakeResponse(text="<html><p>request body</p></html>")]
        )

        def forbidden_browser(url: str) -> str:
            raise AssertionError("browser fallback must not run")

        result = _fetch_html(
            "https://x.test/ok",
            session=session,
            browser_fetcher=forbidden_browser,
        )

        self.assertEqual("requests", result.fetched_via)
        self.assertIn("request body", result.html)

    def test_browser_fallback_retries_transient_failures(self) -> None:
        session = FetchRetryTest.FakeSession(
            [requests.exceptions.Timeout("slow")] * FETCH_MAX_ATTEMPTS
        )
        browser_calls = 0

        def flaky_browser(url: str) -> str:
            nonlocal browser_calls
            browser_calls += 1
            if browser_calls < 3:
                raise RuntimeError("ERR_NAME_NOT_RESOLVED")
            return "<html><p>browser recovered</p></html>"

        with patch("marketsrecon.ingest.time.sleep"):
            result = _fetch_html(
                "https://x.test/flaky",
                session=session,
                browser_fetcher=flaky_browser,
            )

        self.assertEqual("browser", result.fetched_via)
        self.assertIn("browser recovered", result.html)
        self.assertEqual(3, browser_calls)

    def test_fallback_result_flows_into_snapshot_meta(self) -> None:
        browser_result = "<html><body><p>" + "browser prose " * 50 + "</p></body></html>"

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest._fetch_html") as fetch:
                fetch.side_effect = lambda url, browser_fetcher=None: (
                    HtmlFetchResult(browser_result, "browser")
                )
                ingested = create_snapshot(
                    _html_source(),
                    temp_dir,
                    browser_fetcher=lambda url: browser_result,
                )
            meta = json.loads(
                (Path(temp_dir) / "aberdeen-outlook" / "ingest_meta.json").read_text(
                    encoding="utf-8"
                )
            )
            snapshot = ingested.snapshot_text_path.read_text(encoding="utf-8")

        self.assertEqual("browser", meta["fetched_via"])
        self.assertIn("browser prose", snapshot)


class DocumentDateFallbackTest(unittest.TestCase):
    """The source-CSV date is unreliable and never used: the run's Date always
    comes from the document itself (strict DD/MM/YYYY) or stays blank."""

    def test_uppercase_month_names(self) -> None:
        from marketsrecon.ingest import extract_pdf_text_date
        self.assertEqual("15/06/2026", extract_pdf_text_date("15 JUNE 2026"))
        self.assertEqual("15/06/2026", extract_pdf_text_date("JUNE 15, 2026"))

    DATED_HTML = (
        '<html><head><meta property="article:published_time" '
        'content="2026-06-10T09:00:00+00:00"/></head><body><p>'
        + "outlook prose " * 40
        + "</p></body></html>"
    )

    def test_pdf_day_first_date_is_normalized(self) -> None:
        self.assertEqual(
            "15/06/2026", extract_pdf_text_date("Published 15 June 2026\nOutlook")
        )

    def test_pdf_month_first_date_is_normalized(self) -> None:
        self.assertEqual(
            "09/06/2026", extract_pdf_text_date("Mid-Year View\nJune 9, 2026")
        )

    def test_pdf_month_year_with_no_day_yields_blank(self) -> None:
        # A bare month-year is not a full date; blank rather than a fabricated day.
        self.assertEqual(
            "", extract_pdf_text_date("EMD review and outlook\nMay 2026")
        )

    def test_pdf_full_date_beats_month_year(self) -> None:
        self.assertEqual(
            "15/06/2026",
            extract_pdf_text_date("May 2026 review, published 15 June 2026"),
        )

    def test_pdf_numeric_and_absent_dates_stay_blank(self) -> None:
        self.assertEqual("", extract_pdf_text_date("Published 15/06/2026"))
        self.assertEqual("", extract_pdf_text_date("2026 Midyear Outlook"))

    def test_pdf_date_beyond_first_page_window_is_ignored(self) -> None:
        text = "x" * PDF_DATE_SCAN_CHARS + " 15 June 2026"
        self.assertEqual("", extract_pdf_text_date(text))

    def test_html_meta_date_is_extracted_day_first(self) -> None:
        self.assertEqual("10/06/2026", extract_html_date(self.DATED_HTML))

    def test_blank_csv_date_is_filled_from_html(self) -> None:
        source = replace(_html_source(), date="")

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest._fetch_html", return_value=self.DATED_HTML):
                ingested = create_snapshot(source, temp_dir)
            meta = json.loads(
                (Path(temp_dir) / "aberdeen-outlook" / "ingest_meta.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual("10/06/2026", ingested.source.date)
        self.assertEqual("10/06/2026", meta["date"])
        self.assertEqual("html", meta["date_from"])

    def test_csv_date_is_ignored_document_date_used(self) -> None:
        # The CSV row carries a date (_html_source: "6/1/2026"); ingestion must
        # discard it and use the document's own date instead.
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest._fetch_html", return_value=self.DATED_HTML):
                ingested = create_snapshot(_html_source(), temp_dir)
            meta = json.loads(
                (Path(temp_dir) / "aberdeen-outlook" / "ingest_meta.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual("10/06/2026", ingested.source.date)
        self.assertEqual("html", meta["date_from"])

    def test_csv_date_ignored_undated_document_leaves_blank(self) -> None:
        # A CSV date must not survive even when the document has no date.
        html = "<html><body><p>" + "undated prose " * 40 + "</p></body></html>"
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest._fetch_html", return_value=html):
                ingested = create_snapshot(_html_source(), temp_dir)
            meta = json.loads(
                (Path(temp_dir) / "aberdeen-outlook" / "ingest_meta.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual("", ingested.source.date)
        self.assertEqual("", meta["date_from"])

    def test_undated_document_leaves_date_blank(self) -> None:
        source = replace(_html_source(), date="")
        html = "<html><body><p>" + "undated prose " * 40 + "</p></body></html>"

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest._fetch_html", return_value=html):
                ingested = create_snapshot(source, temp_dir)
            meta = json.loads(
                (Path(temp_dir) / "aberdeen-outlook" / "ingest_meta.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual("", ingested.source.date)
        self.assertEqual("", meta["date_from"])


class HeaderAliasTest(unittest.TestCase):
    """A pilot-family CSV using aliased headers (Entity Name / Title / External
    link) loads with no editing."""

    def _load(self, temp_dir: str, text: str) -> list:
        path = Path(temp_dir) / "sources.csv"
        path.write_text(text, encoding="utf-8")
        return load_sources(path)

    def test_aliased_headers_map_to_canonical_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            sources = self._load(
                temp_dir,
                "Entity Name,Title,Date,External link\n"
                "BlackRock,Equity Outlook,3/25/2026,https://example.test/a.pdf\n"
                "T. Rowe Price,Monthly Update,4/8/2026,https://example.test/b.html\n",
            )

        self.assertEqual(["BlackRock", "T. Rowe Price"], [s.firm for s in sources])
        self.assertEqual(["Equity Outlook", "Monthly Update"], [s.source for s in sources])
        self.assertEqual(["3/25/2026", "4/8/2026"], [s.date for s in sources])
        # .pdf URL -> pdf route (remote), non-pdf -> html route.
        self.assertEqual(["pdf", "html"], [s.source_type for s in sources])
        self.assertEqual([None, None], [s.local_path for s in sources])

    def test_missing_required_column_raises_naming_what_was_seen(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(ValueError) as ctx:
                # No firm-like column.
                self._load(temp_dir, "Title,Date,External link\nDoc,4/8/2026,https://x.test/a\n")

        self.assertIn("firm", str(ctx.exception))
        self.assertIn("Title", str(ctx.exception))

    def test_local_file_alias_is_honoured(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            local = Path(temp_dir) / "synthetic.pdf"
            local.write_bytes(b"%PDF-1.4\n")
            [source] = self._load(
                temp_dir,
                "Entity Name,Title,Date,External link,Local File\n"
                f"Synthetic Firm,A Doc,4/8/2026,https://example.test/a,{local}\n",
            )
        self.assertEqual("synthetic.pdf", source.local_path.name)
        self.assertEqual("pdf", source.source_type)


class RemotePdfTest(unittest.TestCase):
    def _remote_pdf_source(self) -> SourceRecord:
        return SourceRecord(
            source_id="blackrock-outlook",
            firm="BlackRock",
            date="3/25/2026",
            source="Equity Outlook",
            url="https://example.test/docs/outlook.pdf?view=true",
            resolved_url="https://example.test/docs/outlook.pdf?view=true",
            source_type="pdf",
            local_path=None,
        )

    def test_remote_pdf_is_downloaded_and_flows_through_the_pdf_path(self) -> None:
        fetched: list[str] = []

        def fake_downloader(url: str, output_dir: Path) -> Path:
            fetched.append(url)
            target = output_dir / "outlook.pdf"
            shutil.copy2(FIXTURE_PRINTED_PDF, target)
            return target

        with tempfile.TemporaryDirectory() as temp_dir, patch("marketsrecon.ingest._ocr_pdf_pages", return_value=({}, "OCR stubbed")):
            ingested = create_snapshot(
                self._remote_pdf_source(), temp_dir, downloader=fake_downloader
            )

        self.assertEqual(["https://example.test/docs/outlook.pdf?view=true"], fetched)
        self.assertEqual(1, ingested.page_count)
        self.assertEqual(["p1-1"], [chunk.chunk_id for chunk in ingested.chunks])

    def test_filename_is_derived_from_the_url_path(self) -> None:
        self.assertEqual(
            "outlook.pdf", _pdf_filename_from_url("https://x.test/docs/outlook.pdf?view=true")
        )
        # A path without a .pdf suffix still lands on a .pdf file on disk.
        self.assertEqual("report.pdf", _pdf_filename_from_url("https://x.test/report"))

    def test_download_rejects_a_non_pdf_body(self) -> None:
        # A .pdf URL that actually returns an HTML consent/error page must fail
        # loudly, not feed junk to pdfplumber.
        class FakeResponse:
            status_code = 200
            content = b"<!doctype html><html>Access denied</html>"
            headers = {"Content-Type": "text/html"}

            def raise_for_status(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("marketsrecon.ingest.requests.get", return_value=FakeResponse()):
                with self.assertRaises(ValueError) as ctx:
                    _download_pdf("https://x.test/a.pdf", Path(temp_dir))

        self.assertIn("did not return a PDF", str(ctx.exception))


class OcrPdfTest(unittest.TestCase):
    def test_extract_pdf_text_records_low_text_pages_and_replaces_with_ocr(self) -> None:
        def fake_runner(command, **kwargs):
            if command[0] == "pdftoppm":
                Path(command[-1]).with_suffix(".png").write_text("image", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            if command[0] == "tesseract":
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout="OCR text says Global Equities are overweight.",
                    stderr="",
                )
            raise AssertionError(command)

        text, page_count, scrambled_pages, ocr_pages, ocr_note = _extract_pdf_text(
            FIXTURE_PRINTED_PDF,
            ocr_runner=fake_runner,
        )

        self.assertEqual(1, page_count)
        self.assertEqual((), scrambled_pages)
        self.assertEqual((1,), ocr_pages)
        self.assertIn("Global Equities", text)
        self.assertIn("ocr applied", ocr_note)

    def test_ocr_missing_tools_gracefully_returns_no_text(self) -> None:
        with patch("marketsrecon.ingest.shutil.which", return_value=None):
            text_by_page, note = _ocr_pdf_pages(FIXTURE_PRINTED_PDF, [1])

        self.assertEqual({}, text_by_page)
        self.assertIn("missing tool", note)


class TxtTranscriptIngestTest(unittest.TestCase):
    """Local `.txt` transcripts (video sources) take a text path: the file is
    the document AND the quote-check corpus, chunked by char ranges."""

    BODY = (
        "Recorded 22 June 2026. We stay overweight European equities into the "
        "second half while trimming duration back to benchmark."
    )

    def _snapshot(self, body: str) -> tuple:
        with tempfile.TemporaryDirectory() as temp_dir:
            transcript = Path(temp_dir) / "vanguard-update.txt"
            transcript.write_text(body, encoding="utf-8")
            source = SourceRecord(
                source_id="vanguard-mid-year",
                firm="Vanguard",
                date="",
                source="Mid-year update",
                url="https://example.test/video",
                resolved_url="https://example.test/video",
                source_type="txt",
                local_path=transcript,
            )
            work_dir = Path(temp_dir) / "work"
            ingested = create_snapshot(source, work_dir)
            snapshot_text = ingested.snapshot_text_path.read_text(encoding="utf-8")
            meta = json.loads(
                (work_dir / source.source_id / "ingest_meta.json").read_text(encoding="utf-8")
            )
        return ingested, snapshot_text, meta

    def test_transcript_is_copied_and_snapshot_equals_the_file(self) -> None:
        ingested, snapshot_text, meta = self._snapshot(self.BODY)

        self.assertEqual(self.BODY, snapshot_text)
        self.assertEqual("vanguard-update.txt", ingested.native_source_path.name)
        self.assertEqual("txt", meta["source_type"])
        self.assertIsNone(ingested.page_count)
        self.assertFalse(ingested.visual_heavy)
        self.assertFalse(ingested.printed_pdf)

    def test_transcript_chunks_use_char_range_locators(self) -> None:
        ingested, _, _ = self._snapshot(self.BODY)

        self.assertEqual(1, len(ingested.chunks))
        self.assertEqual(f"char:0-{len(self.BODY)}", ingested.chunks[0].locator)
        self.assertEqual(
            ingested.snapshot_text_path, ingested.chunks[0].source_path
        )

    def test_transcript_worded_date_is_extracted_with_txt_provenance(self) -> None:
        ingested, _, meta = self._snapshot(self.BODY)

        self.assertEqual("22/06/2026", ingested.source.date)
        self.assertEqual("22/06/2026", meta["date"])
        self.assertEqual("txt_text", meta["date_from"])

    def test_transcript_without_worded_date_stays_blank(self) -> None:
        ingested, _, meta = self._snapshot("No date is spoken in this video at all.")

        self.assertEqual("", ingested.source.date)
        self.assertEqual("", meta["date_from"])


class MarkdownToTextTest(unittest.TestCase):
    """The Markdown snapshot drops presentation markup only: every word and
    number survives in order, so a quote from it is a quote from the document."""

    def test_markup_is_removed_and_words_kept(self) -> None:
        markdown = (
            "## **Market Views Executive Summary**Based on Outlook\n"
            "- **Equities.** We are *overweight* [EM equities](https://x.test).\n"
            "Housing &amp; credit\\* remain <u>underweight</u>.\n"
        )
        self.assertEqual(
            "Market Views Executive Summary Based on Outlook\n"
            "- Equities. We are overweight EM equities.\n"
            "Housing & credit* remain underweight.\n",
            markdown_to_text(markdown),
        )

    def test_table_rows_stay_on_one_line(self) -> None:
        markdown = "|Asset|View|\n|---|---|\n|US<br>Treasuries|Underweight|\n"
        self.assertIn("|US Treasuries|Underweight|", markdown_to_text(markdown))

    def test_footnote_marker_is_dropped_not_glued_to_a_number(self) -> None:
        text = markdown_to_text("Growth slows in 2027<sup>2</sup> as rates rise.")
        self.assertEqual("Growth slows in 2027 as rates rise.\n", text)

    def test_picture_text_boundaries_stay_visible(self) -> None:
        text = markdown_to_text("<!-- Start of picture text -->\nOW UW N<br><!-- End of picture text -->")
        self.assertEqual("[Start of picture text]\nOW UW N [End of picture text]\n", text)


class MarkdownIngestTest(unittest.TestCase):
    """Local `.md` documents: the received file is copied byte-for-byte, the
    snapshot is its plain-text rendering, chunked by char ranges."""

    BODY = "# House View\n\nPublished 8 October 2026. We are **overweight** European equities.\n"

    def test_native_copy_is_verbatim_and_snapshot_is_rendered(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            doc = Path(temp_dir) / "house-view.md"
            doc.write_text(self.BODY, encoding="utf-8")
            source = SourceRecord(
                source_id="allianz-house-view", firm="Allianz Global Investors", date="",
                source="House View Q4 2026", url="", resolved_url="", source_type="md",
                local_path=doc,
            )
            work_dir = Path(temp_dir) / "work"
            ingested = create_snapshot(source, work_dir)
            native = ingested.native_source_path.read_bytes()
            snapshot_text = ingested.snapshot_text_path.read_text(encoding="utf-8")
            meta = json.loads((work_dir / source.source_id / "ingest_meta.json").read_text(encoding="utf-8"))
            self.assertFalse((work_dir / source.source_id / "pdf_inventory_audit.json").exists())

        self.assertEqual(self.BODY.encode("utf-8"), native)
        self.assertEqual("House View\n\nPublished 8 October 2026. We are overweight European equities.\n", snapshot_text)
        self.assertEqual([f"char:0-{len(snapshot_text)}"], [c.locator for c in ingested.chunks])
        self.assertEqual("md", meta["source_type"])
        self.assertEqual(("08/10/2026", "md_text"), (ingested.source.date, meta["date_from"]))

    def test_paired_pdf_adds_chunks_for_flagged_pages_after_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            doc = Path(temp_dir) / "house-view.md"
            doc.write_text(self.BODY, encoding="utf-8")
            pdf = Path(temp_dir) / "house-view.pdf"
            pdf.write_bytes(b"%PDF-1.4 stub")
            source = SourceRecord(
                source_id="allianz-house-view", firm="Allianz Global Investors", date="",
                source="House View Q4 2026", url="", resolved_url="", source_type="md",
                local_path=doc, pdf_path=pdf,
            )
            work_dir = Path(temp_dir) / "work"
            pdf_text = ("page text", 13, (5,), (12,), "")
            covered = "We are overweight European equities. " * 10
            missing = "Forecasts improved markedly. " * 14
            raster_box = {"x0": 0, "x1": 100, "top": 0, "bottom": 25}
            one_eighth = dict(raster_box, x1=50)
            overlapping_large_box = dict(raster_box, bottom=80)
            page_specs = [
                # Clipping makes the first box cover exactly 25% of the page.
                (covered, [dict(raster_box, x0=-50, x1=50, bottom=50)]),
                ("Chart 2", [raster_box]),
                (covered, [dict(raster_box, x0=-100, x1=99)]),
                (missing, []),
                *[("Chart", [raster_box])] * 5,
                # Overlapping boxes are counted by the existing capped sum.
                ("Sparse text", [one_eighth, one_eighth]),
                ("Important legal information\n" + covered, [dict(raster_box, bottom=100)]),
                ("", [one_eighth]),
                (covered, [overlapping_large_box, overlapping_large_box]),
            ]
            pages = [
                SimpleNamespace(
                    page_number=number, width=100, height=100, curves=[], lines=[], rects=[],
                    images=images, extract_text=lambda content=text: content, close=lambda: None,
                )
                for number, (text, images) in enumerate(page_specs, start=1)
            ]
            with patch("marketsrecon.ingest._extract_pdf_text", return_value=pdf_text), patch(
                "marketsrecon.pdfinventory.pdfplumber.open"
            ) as inventory_open:
                inventory_open.return_value.__enter__.return_value.pages = pages
                ingested = create_snapshot(source, work_dir)
            source_dir = work_dir / source.source_id
            inventory_open.assert_called_once_with(source_dir / pdf.name)
            audit = json.loads((source_dir / "pdf_inventory_audit.json").read_text(encoding="utf-8"))
            meta = json.loads((source_dir / "ingest_meta.json").read_text(encoding="utf-8"))
            chunk_records = json.loads((source_dir / "chunks.json").read_text(encoding="utf-8"))
            pdf_snapshot = ingested.pdf_snapshot_text_path.read_text(encoding="utf-8")
            expected_sha256 = hashlib.sha256(pdf.read_bytes()).hexdigest()
            expected_source_sha256 = hashlib.sha256(doc.read_bytes()).hexdigest()

        expected_chunk_ids = ["char:0-75", "pdf:p2-2", "pdf:p4-8", "pdf:p9-9", "pdf:p12-12"]
        self.assertEqual(expected_chunk_ids, [c.chunk_id for c in ingested.chunks])
        self.assertEqual(expected_chunk_ids, [record["chunk_id"] for record in chunk_records])
        self.assertEqual("p.4-8", ingested.chunks[2].locator)
        self.assertEqual(work_dir / source.source_id / "house-view.pdf", ingested.chunks[1].source_path)
        self.assertEqual("page text", pdf_snapshot)
        # PDF page issues stay off the source-level (Markdown) fields.
        self.assertEqual(((), ()), (ingested.scrambled_pages, ingested.ocr_pages))
        self.assertEqual(((5,), (12,)), (ingested.pdf_scrambled_pages, ingested.pdf_ocr_pages))
        self.assertEqual(13, meta["pdf_page_count"])
        self.assertEqual([2, 4, 5, 6, 7, 8, 9, 12], meta["flagged_pages"])
        self.assertNotIn("shadow_addition_pages", meta)
        self.assertEqual({
            "schema_version": 1,
            "source_id": source.source_id,
            "source_sha256": expected_source_sha256,
            "pdf_sha256": expected_sha256,
            "pdf_page_count": 13,
            "selected_pages": meta["flagged_pages"],
            "shadow_addition_pages": [1, 10, 13],
        }, audit)

    def test_paired_pdf_inventory_records_empty_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            doc = root / "outlook.md"
            doc.write_text(self.BODY, encoding="utf-8")
            source = SourceRecord(
                source_id="outlook", firm="Synthetic Firm", date="", source="Outlook",
                url="", resolved_url="", source_type="md", local_path=doc, pdf_path=FIXTURE_PRINTED_PDF,
            )
            with patch("marketsrecon.ingest._ocr_pdf_pages", return_value=({}, "")):
                ingested = create_snapshot(source, root / "work")
            audit_path = ingested.native_source_path.parent / "pdf_inventory_audit.json"
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            create_snapshot(replace(source, pdf_path=None), root / "work")
            self.assertFalse(audit_path.exists())

        self.assertEqual(1, audit["pdf_page_count"])
        self.assertEqual([], audit["selected_pages"])
        self.assertEqual([], audit["shadow_addition_pages"])
        self.assertEqual(["char:0-75"], [chunk.chunk_id for chunk in ingested.chunks])

    def test_failed_paired_pdf_ingest_invalidates_previous_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            doc = root / "outlook.md"
            doc.write_text(self.BODY, encoding="utf-8")
            source = SourceRecord(
                source_id="outlook", firm="Synthetic Firm", date="", source="Outlook",
                url="", resolved_url="", source_type="md", local_path=doc, pdf_path=FIXTURE_PRINTED_PDF,
            )
            work_dir = root / "work"
            with patch("marketsrecon.ingest._ocr_pdf_pages", return_value=({}, "")):
                create_snapshot(source, work_dir)
            audit_path = work_dir / source.source_id / "pdf_inventory_audit.json"
            self.assertTrue(audit_path.is_file())

            with self.assertRaises(FileNotFoundError):
                create_snapshot(replace(source, pdf_path=root / "missing.pdf"), work_dir)
            self.assertFalse(audit_path.exists())


if __name__ == "__main__":
    unittest.main()
