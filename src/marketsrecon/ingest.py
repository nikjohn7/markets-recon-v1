"""Thin deterministic ingestion helpers for source snapshots and chunks."""

from __future__ import annotations

import csv
import hashlib
import html as html_lib
import json
import re
import shutil
import subprocess
import tempfile
import time
from bisect import bisect_left, bisect_right
from contextlib import closing
from copy import copy
from dataclasses import dataclass, replace
from fractions import Fraction
from math import ceil, floor
from pathlib import Path
from threading import Lock
from typing import Literal
from unicodedata import normalize
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import pdfplumber
import pypdfium2
import requests
import trafilatura
from htmldate import find_date
from trafilatura.xml import xmltotxt


from marketsrecon.recording import atomic_json
from marketsrecon.resources import invocation_root

PDF_PAGE_CHUNK_SIZE = 5
# Chunk-id prefix for a Markdown source's paired-PDF pages (flagged pages only).
PDF_CHUNK_PREFIX = "pdf:"
HTML_CHAR_CHUNK_SIZE = 8000
WHOLE_DOCUMENT_TARGET_CHARS = 30_000
WHOLE_DOCUMENT_MAX_CHARS = 40_000
PARAGRAPH_TEXT_LAYOUT = "paragraph"
FIXED_WIDTH_TEXT_LAYOUT = "fixed_width"
WHOLE_DOCUMENT_TEXT_LAYOUT = "whole_document"
TextLayout = Literal["paragraph", "fixed_width", "whole_document"]
TEXT_LAYOUTS = (PARAGRAPH_TEXT_LAYOUT, FIXED_WIDTH_TEXT_LAYOUT, WHOLE_DOCUMENT_TEXT_LAYOUT)
DEFAULT_TEXT_LAYOUT: TextLayout = WHOLE_DOCUMENT_TEXT_LAYOUT

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

# Some manager sites are slow or intermittently reset requests. Plain fetches
# get three 90s attempts, but 4xx anti-bot responses are not retried here.
FETCH_TIMEOUT_SECONDS = 90
FETCH_MAX_ATTEMPTS = 3
FETCH_BACKOFF_SECONDS = (2, 8)
FETCH_BROWSER_FALLBACK_STATUSES = frozenset({401, 403, 406, 429})

# Source-CSV header aliases. A pilot-family CSV names five canonical fields;
# each accepts any of these headers (case-insensitive, trimmed) so a real-world
# export using e.g. `Entity Name` / `Title` / `External link` loads without
# editing. `firm`, `source`, and `url` are required; `date` and `local_file`
# and pdf_file are optional (a missing date is "", a missing local_file
# fetches the URL; pdf_file pairs a PDF with a Markdown local_file and is
# rejected on any other row).
_COLUMN_ALIASES = {
    "firm": ("firm", "entity name", "entity", "manager", "asset manager", "company", "provider"),
    "date": ("date", "published at", "published", "publish date"),
    "source": ("source", "title", "document title", "document"),
    "url": ("url", "mr link", "external link", "source link", "link"),
    "local_file": ("local_file", "local file", "local pdf", "file"),
    "pdf_file": ("pdf_file",),
}
_REQUIRED_SOURCE_FIELDS = ("firm", "source", "url")

# Graphics in HTML are invisible to every text path we have (trafilatura text,
# raw markup, markdown fetch), so a page that carries its views in charts or
# infographics can silently under-report calls. Content graphics (<img>,
# <canvas>, <figure>) at or above this count flag the source `visual_heavy`;
# <svg> is counted but excluded from the flag because it is overwhelmingly
# icons/logos. A visual_heavy source is printed to PDF with a headless browser
# and then flows through the PDF path (rendered pages, page locators, per-page
# text snapshot) so its graphics are readable, not just its extracted text.
VISUAL_MARKUP_TAGS = ("img", "svg", "canvas", "figure")
VISUAL_HEAVY_IMAGE_THRESHOLD = 5

# Document dates: the source CSV's date is UNRELIABLE (client instruction,
# 2026-07-07) and is never used for the run's outputs. The Date on every output
# row comes only from the document itself, as strict DD/MM/YYYY, or stays blank.
# For HTML the fetched markup goes through htmldate (meta tags, JSON-LD, visible
# text - publication date, not update date), which already normalizes to
# DD/MM/YYYY. For PDFs only the top of the first page's text is scanned -
# cover/masthead territory - and only a full worded date (day + month + year)
# is accepted: numeric forms (15/06/2026) are skipped as DD/MM-vs-MM/DD
# ambiguous, a bare month-year ("June 2026") yields blank rather than
# fabricating a day, and PDF metadata (CreationDate) is never used because a
# downloaded or print-captured file carries the capture date, not the
# publication date. Result is always DD/MM/YYYY or "".
PDF_DATE_SCAN_CHARS = 1500
_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_MONTH_RE = "|".join(_MONTH_NAMES)
_YEAR_RE = r"(?:19|20)\d{2}"
_DAY_FIRST_DATE_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_RE})\s+({_YEAR_RE})\b", re.IGNORECASE
)
_MONTH_FIRST_DATE_RE = re.compile(
    rf"\b({_MONTH_RE})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+({_YEAR_RE})\b", re.IGNORECASE
)

# Local Markdown documents (a client's PDF-to-Markdown conversion). The received
# file is copied byte-for-byte as the native source; the snapshot the model
# reads and quotes are checked against is a plain-text rendering of it, the
# same role pdfplumber's text plays for a PDF. Only presentation markup is
# removed (heading hashes, bold/italic markers, inline HTML tags such as <br>,
# <u>, <sup>, link/image targets, backslash escapes); every word, number and
# table cell is kept in order, so a quote taken from the snapshot is a quote
# from the document. HTML comments are kept as bracketed text: the client's
# converter wraps text OCR'd from a chart or image in
# `<!-- Start of picture text -->` / `<!-- End of picture text -->`, and the
# model needs to see that boundary. Markdown has no pages, so locators are
# char ranges.
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
_MD_COMMENT = re.compile(r"<!--\s*(.*?)\s*-->", re.DOTALL)
# A numeric footnote marker ("2027<sup>2</sup>") is dropped, never glued on:
# "20272" would corrupt the figure a quote is checked against.
_MD_FOOTNOTE_MARK = re.compile(r"<sup>\s*[0-9*\u2020\u2021,\s]+\s*</sup>", re.IGNORECASE)
_MD_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_MD_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]*)?/?>")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_HEADING = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+")
_MD_SETEXT = re.compile(r"^[ \t]{0,3}(=+|-+)[ \t]*$")
_MD_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_BLANK_LINE = re.compile(r"\n[^\S\n]*\n")
_HTML_BLOCK_TAGS = frozenset({"head", "p", "list", "table", "quote"})
_MD_STRONG_BETWEEN_WORDS = re.compile(r"(?<=\w)(?:\*\*|__)(?=\w)")  # "**Title**Body"
_MD_STRONG = re.compile(r"\*\*|__")
_MD_EMPHASIS = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_MD_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!<>|$~])")

_PDFIUM_LOCK = Lock()  # PDFium cannot validate simultaneous renders in multiple threads.

PRINTED_PDF_NAME = "printed.pdf"
PRINT_NAVIGATION_TIMEOUT_MS = 60_000
PRINT_NETWORK_IDLE_TIMEOUT_MS = 15_000

# Cookie banners and "professional investor" gates are position:fixed, so
# chromium repeats them over the content of every printed page. Before
# printing, buttons matching this pattern are clicked (best-effort, stacked
# dialogs handled by looping) to clear such overlays.
CONSENT_BUTTON_PATTERN = re.compile(
    r"^\s*(accept( all)?( cookies)?|i agree|agree( and continue)?|"
    r"i accept|got it|continue|confirm|ok)\s*$",
    re.IGNORECASE,
)
MAX_CONSENT_DIALOGS = 3

# Scrambled-page detection. pdfplumber reads a page row by row, so a
# multi-column layout is emitted with the columns interleaved line-by-line
# ("left-clause right-clause left-clause right-clause..."). No contiguous quote
# of the rendered page then survives a verbatim check against the snapshot,
# even though the model (which reads the rendered page) quoted it correctly.
# We flag such pages deterministically by their defining physical property: a
# persistent, near-empty vertical gutter that runs the full body height with
# substantial text on both sides. Line length alone does NOT work - a wide
# single-column page can also have long lines. The gutter distinguishes the
# layouts.
SCRAMBLE_BODY_TOP_FRAC = 0.10  # ignore header band when measuring the gutter
SCRAMBLE_BODY_BOTTOM_FRAC = 0.92  # ignore footer band
SCRAMBLE_MIN_BODY_WORDS = 20  # too little text to judge column structure
SCRAMBLE_Y_ROWS = 40  # vertical resolution of the gutter coverage probe
SCRAMBLE_X_BINS = 100  # horizontal resolution of the interior gutter scan
SCRAMBLE_INTERIOR_MIN = 0.30  # a column gutter sits in the page interior,
SCRAMBLE_INTERIOR_MAX = 0.70  # not in the outer margins
SCRAMBLE_MIN_SIDE_WORDS = 15  # each column must carry real text, not a sliver
SCRAMBLE_COVERAGE_MAX = 0.12  # gutter is empty across ~all body rows

# OCR candidates use the same 200 chars/page floor as confidence.py's PDF read
# quality check. Pages below this are likely image-only, so their OCR text
# replaces only that page's snapshot text when local OCR tools are available.
OCR_MIN_CHARS_PER_PAGE = 200
OCR_RENDER_DPI = 200


@dataclass(frozen=True, slots=True)
class SourceRecord:
    source_id: str
    firm: str
    date: str
    source: str
    url: str
    resolved_url: str
    source_type: str
    local_path: Path | None = None
    pdf_path: Path | None = None


@dataclass(frozen=True, slots=True)
class Chunk:
    chunk_id: str
    locator: str
    source_path: Path
    kind: str = ""
    pages: tuple[int, ...] = ()
    char_start: int | None = None
    char_end: int | None = None
    heading_spans: tuple[tuple[int, int], ...] = ()
    carry_span: tuple[int, int] | None = None
    paragraph_chunk: bool = False
    current_text_only: bool = False

    @property
    def requires_current_text(self) -> bool:
        return self.paragraph_chunk or self.current_text_only


@dataclass(frozen=True, slots=True)
class _TextBlock:
    start: int
    end: int
    heading_level: int = 0

    @property
    def span(self) -> tuple[int, int]:
        return self.start, self.end


@dataclass(frozen=True, slots=True)
class IngestedSource:
    source: SourceRecord
    snapshot_text_path: Path
    native_source_path: Path
    chunks: list[Chunk]
    page_count: int | None = None  # PDF page count; None for text-path HTML
    visual_markup: dict[str, int] | None = None  # HTML tag counts; None for PDF
    visual_heavy: bool = False  # HTML likely carries views in graphics the text paths cannot see
    printed_pdf: bool = False  # visual_heavy HTML captured as print-to-PDF and analyzed as a PDF
    scrambled_pages: tuple[int, ...] = ()  # 1-indexed pages whose text layer is column-interleaved
    ocr_pages: tuple[int, ...] = ()  # 1-indexed pages detected as image-only / low text layer
    ocr_note: str = ""  # empty when no OCR issue; otherwise applied/skipped details
    # Markdown source with a paired PDF: the copied PDF, its extracted text and
    # the pages read as `pdf:` chunks. The PDF page sets stay separate from the
    # source-level fields above, which describe the Markdown read.
    pdf_native_path: Path | None = None
    pdf_snapshot_text_path: Path | None = None
    pdf_page_count: int | None = None
    flagged_pages: tuple[int, ...] = ()
    pdf_scrambled_pages: tuple[int, ...] = ()
    pdf_ocr_pages: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class HtmlFetchResult:
    html: str
    fetched_via: str


def load_sources(path: str | Path) -> list[SourceRecord]:
    """Load a source CSV in the pilot column family.

    Canonical fields - firm, date, source (title), url, optional local_file and pdf_file -
    each accept a few header aliases (see `_COLUMN_ALIASES`), so an export CSV
    using `Entity Name` / `Title` / `External link` loads with no editing.
    A row's `source_type` is `pdf` when it resolves to a local PDF (`local_file`)
    or its URL points at a `.pdf` (fetched remotely); `txt` when local_file is a
    plain-text transcript (video sources ship as transcripts); `md` when it is a
    Markdown document; otherwise `html`.
    An optional `pdf_file` resolves to `pdf_path` for later PDF assistance;
    it never changes the primary source type or snapshot, and is only valid on
    a Markdown (`md`) row - see `_resolve_paired_pdf`.
    See `_resolve_local_file` for the local_file contract. Any second test set is
    a CSV of this family - pointing `--sources <path>` at it needs no code change.
    """
    rows = _read_csv(path)
    header = _map_source_headers(rows, path)
    sources: list[SourceRecord] = []
    source_ids: set[str] = set()
    for row in rows:
        firm = row[header["firm"]].strip()
        title = row[header["source"]].strip()
        source_id = slugify(f"{firm} {title}")
        if source_id in source_ids:
            raise ValueError(f"duplicate source ID {source_id!r} for {firm!r} / {title!r}")
        source_ids.add(source_id)
        url = row[header["url"]].strip()
        date = row[header["date"]].strip() if "date" in header else ""
        local_raw = row[header["local_file"]] if "local_file" in header else ""
        local_path = _resolve_local_file(local_raw, firm=firm, title=title)
        pdf_raw = row[header["pdf_file"]] if "pdf_file" in header else ""
        resolved_url = resolve_url(url)
        source_type = (
            _local_source_type(local_path) if local_path else detect_source_type(resolved_url)
        )
        pdf_path = _resolve_paired_pdf(pdf_raw, source_type=source_type, firm=firm, title=title)
        sources.append(
            SourceRecord(
                source_id=source_id,
                firm=firm,
                date=date,
                source=title,
                url=url,
                resolved_url=resolved_url,
                source_type=source_type,
                local_path=local_path,
                pdf_path=pdf_path,
            )
        )
    return sources


def _map_source_headers(rows: list[dict[str, str]], path: str | Path) -> dict[str, str]:
    """Map a source CSV's actual headers to canonical field names via aliases.

    Returns {canonical field -> actual header}. Raises if a required field
    (firm/source/url) has no matching header, naming what was seen."""
    fieldnames = list(rows[0].keys()) if rows else []
    mapping: dict[str, str] = {}
    for raw_header in fieldnames:
        canon = _match_header_alias(raw_header)
        if canon and canon not in mapping:
            mapping[canon] = raw_header
    missing = [field for field in _REQUIRED_SOURCE_FIELDS if field not in mapping]
    if missing:
        raise ValueError(
            f"source CSV {path} is missing required column(s) {missing}; "
            f"headers seen: {fieldnames}. Each canonical field accepts these "
            f"aliases (case-insensitive): {_COLUMN_ALIASES}"
        )
    return mapping


def _match_header_alias(header: str | None) -> str | None:
    if not header:
        return None
    key = header.strip().lower()
    for canon, aliases in _COLUMN_ALIASES.items():
        if key in aliases:
            return canon
    return None


def load_target_sources(path: str | Path) -> list[SourceRecord]:
    """Load the target-batch CSV (`Id`, `Firm`, `Title`, `Published At`,
    `Source Link`). It carries no `local_file` column, which resolves as empty
    for every row (all URLs fetched) - loading is unchanged; the optional
    `local_file` and `pdf_file` columns are honoured if a future target CSV adds
    them (same contracts as `load_sources`; preflight tries this loader
    first, so a paired PDF must not be dropped here)."""
    rows = _read_csv(path)
    sources: list[SourceRecord] = []
    source_ids: set[str] = set()
    for row in rows:
        raw_url = row["Source Link"]
        firm, title = row["Firm"], row["Title"]
        local_path = _resolve_local_file(row.get("local_file"), firm=firm, title=title)
        source_id = row["Id"] or slugify(f"{firm} {title}")
        if source_id in source_ids:
            raise ValueError(f"duplicate source ID {source_id!r} for {firm!r} / {title!r}")
        source_ids.add(source_id)
        resolved_url = resolve_url(raw_url)
        source_type = (
            _local_source_type(local_path) if local_path else detect_source_type(resolved_url)
        )
        pdf_path = _resolve_paired_pdf(
            row.get("pdf_file"), source_type=source_type, firm=firm, title=title
        )
        sources.append(
            SourceRecord(
                source_id=str(source_id),
                firm=firm,
                date=row["Published At"],
                source=title,
                url=raw_url,
                resolved_url=resolved_url,
                source_type=source_type,
                local_path=local_path,
                pdf_path=pdf_path,
            )
        )
    return sources


def resolve_url(raw_url: str) -> str:
    url = raw_url.strip()
    if url.startswith("read://"):
        parsed = urlparse(url.replace("read://", "https://", 1))
        target = parse_qs(parsed.query).get("url", [""])[0]
        if target:
            return strip_tracking_params(target)
    if "seismic.com" in url:
        url = url.replace("PLUSSIGN", "+").replace("___", "/")
    return strip_tracking_params(url)


def strip_tracking_params(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.query:
        return url
    query = parse_qs(parsed.query, keep_blank_values=True)
    kept = {
        key: values
        for key, values in query.items()
        if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"}
    }
    return urlunparse(parsed._replace(query=urlencode(kept, doseq=True)))


def detect_source_type(locator: str) -> str:
    path = urlparse(locator).path if "://" in locator else locator
    return "pdf" if path.lower().endswith(".pdf") else "html"


def _local_source_type(local_path: Path) -> str:
    suffix = local_path.suffix.lower()
    if suffix == ".txt":
        return "txt"
    if suffix in MARKDOWN_SUFFIXES:
        return "md"
    return "pdf"


def date_provenance(source_type: str) -> str:
    """Where a filled document date came from, keyed by source type: the PDF's
    first-page text, the transcript's or Markdown's text, or the HTML markup."""
    return {"pdf": "pdf_text", "txt": "txt_text", "md": "md_text"}.get(source_type, "html")


def markdown_to_text(markdown: str) -> str:
    """Plain-text rendering of a Markdown document (see MARKDOWN_SUFFIXES):
    presentation markup removed, content and order untouched. Table rows stay
    one line each (a <br> inside a cell becomes a space)."""
    return _markdown_snapshot(markdown)[0]


def _markdown_snapshot(markdown: str) -> tuple[str, list[_TextBlock]]:
    text = _MD_COMMENT.sub(lambda m: f" [{m.group(1)}] " if m.group(1) else " ", markdown)
    text = _MD_FOOTNOTE_MARK.sub("", text)
    text = _MD_BREAK.sub(" ", text)
    text = _MD_TAG.sub("", text)
    text = _MD_IMAGE.sub(r"\1", text)
    text = _MD_LINK.sub(r"\1", text)
    lines = text.split("\n")
    heading_lines = _heading_lines(lines)
    starts = []
    rendered = []
    start = 0
    for line in lines:
        starts.append(start)
        plain = _render_markdown_line(line)
        rendered.append(plain)
        start += len(plain) + 1
    untrimmed = "\n".join(rendered)
    text = untrimmed.strip() + "\n"
    trim_start = len(untrimmed) - len(untrimmed.lstrip())
    return text, _heading_blocks(text, heading_lines, starts, trim_start)


def _render_markdown_line(line: str) -> str:
    text = _MD_HEADING.sub("", line)
    text = _MD_STRONG_BETWEEN_WORDS.sub(" ", text)
    text = _MD_STRONG.sub("", text)
    text = _MD_EMPHASIS.sub(r"\1", text)
    text = _MD_ESCAPE.sub(r"\1", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    # splitlines also normalizes decoded line breaks inside a physical line.
    return "\n".join(part.strip() for part in (text + "\n").splitlines())


def _heading_lines(lines: list[str]) -> list[tuple[int, int, int]]:
    """Return line ranges and levels for explicit ATX and Setext headings."""
    headings = []
    fence = ""
    previous_is_prose = False
    for index, line in enumerate(lines):
        marker = _MD_FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            previous_is_prose = False
            continue
        heading = _MD_HEADING.match(line)
        underline = _MD_SETEXT.fullmatch(line)
        if heading:
            headings.append((index, index + 1, len(heading[1])))
        elif underline and previous_is_prose:
            headings.append((index - 1, index + 1, 1 if underline[1][0] == "=" else 2))
        previous_is_prose = bool(line.strip()) and not (heading or underline)
    return headings


def _heading_blocks(
    text: str,
    heading_lines: list[tuple[int, int, int]],
    starts: list[int],
    trim_start: int = 0,
) -> list[_TextBlock]:
    headings = []
    for first, after_last, level in heading_lines:
        start = max(0, starts[first] - trim_start)
        end = min(len(text), starts[after_last] - trim_start) if after_last < len(starts) else len(text)
        if block := _nonblank_block(text, start, end, level):
            headings.append(block)
    return headings


def _plain_headings(text: str) -> list[_TextBlock]:
    lines = text.split("\n")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    return _heading_blocks(text, _heading_lines(lines), starts)


def extract_html_date(html: str) -> str:
    """Publication date the HTML states (meta tags / JSON-LD / visible text),
    as DD/MM/YYYY, or "" when none is found. `original_date=True` asks
    htmldate for the publication date rather than the last-update date."""
    try:
        found = find_date(html, original_date=True)
    except ValueError:
        return ""
    if not found:
        return ""
    year, month, day = found.split("-")
    return f"{day}/{month}/{year}"


def extract_pdf_text_date(snapshot_text: str) -> str:
    """Date stated near the top of a PDF's first page (see the constant block
    above for what is and is not accepted). Only a full worded date (day +
    month + year) is returned, as DD/MM/YYYY; a bare month-year yields "" rather
    than a fabricated day; otherwise ""."""
    window = snapshot_text[:PDF_DATE_SCAN_CHARS]
    day_first = _DAY_FIRST_DATE_RE.search(window)
    if day_first:
        day, month_name, year = day_first.groups()
        return f"{int(day):02d}/{_MONTH_NAMES.index(month_name.title()) + 1:02d}/{year}"
    month_first = _MONTH_FIRST_DATE_RE.search(window)
    if month_first:
        month_name, day, year = month_first.groups()
        return f"{int(day):02d}/{_MONTH_NAMES.index(month_name.title()) + 1:02d}/{year}"
    return ""


def create_snapshot(
    source: SourceRecord,
    work_dir: str | Path,
    *,
    printer=None,
    downloader=None,
    browser_fetcher=None,
    ocr_runner=None,
    legacy_fixed_width: bool = False,
    text_layout: TextLayout | None = None,
) -> IngestedSource:
    """printer overrides the headless-browser print-to-PDF step, and downloader
    overrides the remote-PDF fetch (both for tests). Historical replays can
    request the original fixed-width text ranges and evidence behavior."""
    if legacy_fixed_width and text_layout is not None:
        raise ValueError("Historical fixed-width replay cannot use a modern text layout")
    if text_layout is None:
        text_layout = DEFAULT_TEXT_LAYOUT
    if text_layout not in TEXT_LAYOUTS:
        raise ValueError(f"Unknown text layout: {text_layout!r}")

    output_dir = Path(work_dir) / source.source_id
    output_dir.mkdir(parents=True, exist_ok=True)
    inventory_audit_path = output_dir / "pdf_inventory_audit.json"
    inventory_audit_path.unlink(missing_ok=True)

    page_count: int | None = None
    visual_markup: dict[str, int] | None = None
    visual_heavy = False
    printed_pdf = False
    scrambled_pages: tuple[int, ...] = ()
    ocr_pages: tuple[int, ...] = ()
    ocr_note = ""
    fetched_via = ""
    document_date = ""
    pdf_native_path: Path | None = None
    pdf_snapshot_path: Path | None = None
    pdf_page_count: int | None = None
    flagged: tuple[int, ...] = ()
    shadow_additions: tuple[int, ...] = ()
    pdf_scrambled: tuple[int, ...] = ()
    pdf_ocr: tuple[int, ...] = ()
    pdf_ocr_note = ""
    if source.source_type in ("txt", "md"):
        # A local text document - a plain-text transcript (video sources) or a
        # Markdown conversion: the text IS the document, so it doubles as the
        # snapshot / quote-check corpus (Markdown rendered to plain text first).
        native_path = output_dir / source.local_path.name
        shutil.copy2(source.local_path, native_path)
        snapshot_text = native_path.read_text(encoding="utf-8")
        if source.source_type == "md":
            snapshot_text, blocks = _markdown_snapshot(snapshot_text)
        else:
            blocks = _plain_headings(snapshot_text)
        snapshot_path = output_dir / "snapshot.txt"
        snapshot_path.write_text(snapshot_text, encoding="utf-8")
        chunks = (_html_chunks(snapshot_path, len(snapshot_text)) if legacy_fixed_width
                  else _text_chunks(snapshot_path, snapshot_text, blocks, text_layout))
        document_date = extract_pdf_text_date(snapshot_text)
        if source.source_type == "md" and source.pdf_path is not None:
            # The paired PDF's flagged pages are read as rendered pages after
            # the Markdown chunks, so the rolling memory already holds the
            # text's calls. Imported here: pdfinventory imports this module.
            from marketsrecon.pdfinventory import inventory_selection

            pdf_native_path = output_dir / source.pdf_path.name
            shutil.copy2(source.pdf_path, pdf_native_path)
            pdf_text, pdf_page_count, pdf_scrambled, pdf_ocr, pdf_ocr_note = _extract_pdf_text(
                pdf_native_path, ocr_runner=ocr_runner
            )
            pdf_snapshot_path = output_dir / "pdf_snapshot.txt"
            pdf_snapshot_path.write_text(pdf_text, encoding="utf-8")
            selection = inventory_selection(native_path, pdf_native_path)
            flagged = selection.selected_pages
            shadow_additions = selection.shadow_addition_pages
            chunks += _flagged_pdf_chunks(pdf_native_path, flagged)
    elif source.source_type == "pdf":
        native_path = _copy_pdf(source, output_dir, downloader=downloader)
        snapshot_text, page_count, scrambled_pages, ocr_pages, ocr_note = _extract_pdf_text(
            native_path, ocr_runner=ocr_runner
        )
        snapshot_path = output_dir / "snapshot.txt"
        snapshot_path.write_text(snapshot_text, encoding="utf-8")
        chunks = _pdf_chunks(native_path, page_count)
        document_date = extract_pdf_text_date(snapshot_text)
    else:
        html_path = output_dir / "snapshot.html"
        html_result = _fetch_html(source.resolved_url, browser_fetcher=browser_fetcher)
        if isinstance(html_result, str):  # Backcompat for tests that patch _fetch_html.
            html = html_result
            fetched_via = "requests"
        else:
            html = html_result.html
            fetched_via = html_result.fetched_via
        html_path.write_text(html, encoding="utf-8")
        visual_markup = count_visual_markup(html)
        visual_heavy = is_visual_heavy(visual_markup)
        document_date = extract_html_date(html)
        snapshot_path = output_dir / "snapshot.txt"
        if visual_heavy:
            native_path = output_dir / PRINTED_PDF_NAME
            (printer or print_url_to_pdf)(source.resolved_url, native_path)
            snapshot_text, page_count, scrambled_pages, ocr_pages, ocr_note = _extract_pdf_text(
                native_path, ocr_runner=ocr_runner
            )
            snapshot_path.write_text(snapshot_text, encoding="utf-8")
            chunks = _pdf_chunks(native_path, page_count)
            printed_pdf = True
        else:
            native_path = html_path
            if legacy_fixed_width:
                text = trafilatura.extract(html, include_tables=True) or ""
                chunks = _html_chunks(snapshot_path, len(text))
            else:
                text, blocks = _html_snapshot(html)
                snapshot_text = _universal_newlines(text)
                chunks = _text_chunks(snapshot_path, snapshot_text, blocks, text_layout)
                if text_layout != PARAGRAPH_TEXT_LAYOUT:
                    text = snapshot_text
            snapshot_path.write_text(text, encoding="utf-8")

    # The source CSV's date is unreliable (client instruction) and is discarded
    # here: the run's Date comes only from the document itself, or stays blank.
    date_from = date_provenance(source.source_type) if document_date else ""
    source = replace(source, date=document_date)

    (output_dir / "chunks.json").write_text(
        json.dumps([_chunk_to_dict(chunk) for chunk in chunks], indent=2),
        encoding="utf-8",
    )
    (output_dir / "ingest_meta.json").write_text(
        json.dumps(
            {
                "source_id": source.source_id,
                "source_type": source.source_type,
                "date": source.date,
                "date_from": date_from,
                "page_count": page_count,
                "visual_markup": visual_markup,
                "visual_heavy": visual_heavy,
                "printed_pdf": printed_pdf,
                "scrambled_pages": list(scrambled_pages),
                "ocr_pages": list(ocr_pages),
                "ocr_note": ocr_note,
                "fetched_via": fetched_via,
                "pdf_file": str(pdf_native_path) if pdf_native_path else "",
                "pdf_page_count": pdf_page_count,
                "flagged_pages": list(flagged),
                "pdf_scrambled_pages": list(pdf_scrambled),
                "pdf_ocr_pages": list(pdf_ocr),
                "pdf_ocr_note": pdf_ocr_note,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    if pdf_native_path is not None:
        with native_path.open("rb") as markdown, pdf_native_path.open("rb") as pdf:
            source_sha256 = hashlib.file_digest(markdown, "sha256").hexdigest()
            pdf_sha256 = hashlib.file_digest(pdf, "sha256").hexdigest()
        atomic_json(inventory_audit_path, {
            "schema_version": 1,
            "source_id": source.source_id,
            "source_sha256": source_sha256,
            "pdf_sha256": pdf_sha256,
            "pdf_page_count": pdf_page_count,
            "selected_pages": flagged,
            "shadow_addition_pages": shadow_additions,
        })
    return IngestedSource(
        source,
        snapshot_path,
        native_path,
        chunks,
        page_count=page_count,
        visual_markup=visual_markup,
        visual_heavy=visual_heavy,
        printed_pdf=printed_pdf,
        scrambled_pages=scrambled_pages,
        ocr_pages=ocr_pages,
        ocr_note=ocr_note,
        pdf_native_path=pdf_native_path,
        pdf_snapshot_text_path=pdf_snapshot_path,
        pdf_page_count=pdf_page_count,
        flagged_pages=flagged,
        pdf_scrambled_pages=pdf_scrambled,
        pdf_ocr_pages=pdf_ocr,
    )


def print_url_to_pdf(
    url: str, output_path: Path, *, saved_html: Path | None = None
) -> tuple[str, ...] | None:
    """Capture a rendered web page as a paginated PDF via headless chromium.

    Screen CSS is emulated (print stylesheets often hide the page's graphics),
    consent/investor-gate overlays are dismissed so they don't mask every
    printed page, the page is scrolled once so lazy-loaded images actually
    load, and the network-idle wait is best-effort (analytics beacons keep
    some pages from ever going idle).

    For a saved capture, prevent captured scripts from navigating away,
    resolve assets against its source URL, and allow only images,
    stylesheets, and fonts. Return the URLs of images that failed to load.
    A blank saved render raises before publishing an output PDF.
    """
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    failed_images: set[str] = set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            if saved_html is None:
                page = browser.new_page()
                page.goto(url, wait_until="load", timeout=PRINT_NAVIGATION_TIMEOUT_MS)
            else:
                context = browser.new_context(service_workers="block")
                context.route(
                    "**/*",
                    lambda route: route.continue_()
                    if route.request.resource_type in {"image", "stylesheet", "font"}
                    else route.abort(),
                )
                context.route_web_socket("**/*", lambda socket: socket.close())
                page = context.new_page()
                page.on(
                    "requestfailed",
                    lambda request: failed_images.add(request.url)
                    if request.resource_type == "image" else None,
                )
                page.on(
                    "response",
                    lambda response: failed_images.add(response.url)
                    if response.request.resource_type == "image" and response.status >= 400
                    else None,
                )
                markup = saved_html.read_text(encoding="utf-8-sig")
                opening = re.match(
                    r"(?:\s+|<!--.*?-->|<!doctype[^>]*>|<html\b[^>]*>)*"
                    r"(?:<head\b[^>]*>)?",
                    markup, re.IGNORECASE | re.DOTALL,
                )
                offset = opening.end()
                head = (
                    """<meta http-equiv="Content-Security-Policy" content="script-src 'none'">"""
                    f'<base href="{html_lib.escape(url, quote=True)}">'
                )
                page.set_content(
                    markup[:offset] + head + markup[offset:],
                    wait_until="domcontentloaded",
                    timeout=PRINT_NAVIGATION_TIMEOUT_MS,
                )
            try:
                page.wait_for_load_state(
                    "networkidle", timeout=PRINT_NETWORK_IDLE_TIMEOUT_MS
                )
            except PlaywrightTimeoutError:
                pass
            if saved_html is None:
                dismiss_consent_dialogs(page, playwright_error=PlaywrightError)
            else:
                # A saved consent button can submit a form and navigate away.
                page.add_style_tag(content="""
                    #onetrust-consent-sdk, #__tealiumGDPRecModal, .cti-cookie-bar,
                    #modalCookies, #gateway-modal, body > .modal-backdrop,
                    body > .fsi-modal-mask[data-modal-mask],
                    #geo-snippet:has([aria-modal="true"]),
                    #default-snippet:has([aria-modal="true"]) {
                        display: none !important;
                    }
                    body.modal-open { overflow: visible !important; padding-right: 0 !important; }
                    img, svg, canvas { max-width: min(100%, 190mm) !important; height: auto; }
                    /* Fit the captured allocation matrix without horizontal scrolling. */
                    .cti-market-table .elementor-widget-container:has(> table) {
                        overflow: visible !important;
                    }
                    .cti-market-table table {
                        width: 180mm !important;
                        min-width: 0 !important;
                        table-layout: fixed;
                    }
                """)
            # Scroll slowly enough for lazy images AND scroll-triggered JS
            # charts to render, then let chart animations finish before
            # printing (a fast pass leaves chart bodies blank in the PDF).
            page.evaluate(
                """async () => {
                    for (let y = 0; y < document.body.scrollHeight; y += 600) {
                        window.scrollTo(0, y);
                        await new Promise((resolve) => setTimeout(resolve, 250));
                    }
                    window.scrollTo(0, 0);
                }"""
            )
            page.wait_for_timeout(2_000)
            page.emulate_media(media="screen")
            if saved_html is not None:
                try:
                    page.wait_for_function(
                        """() => Array.from(document.images).every(img =>
                            img.complete || (img.loading === "lazy" && !img.currentSrc))""",
                        timeout=PRINT_NETWORK_IDLE_TIMEOUT_MS,
                    )
                except PlaywrightTimeoutError:
                    pass
                failed_images.update(page.evaluate(
                    """() => Array.from(document.images)
                        .filter(img => !img.complete || img.naturalWidth === 0)
                        .map(img => img.currentSrc || img.src)
                        .filter(Boolean)"""
                ))
            pdf_bytes = page.pdf(
                path=str(output_path) if saved_html is None else None,
                format="A4",
                print_background=True,
            )
            if saved_html is not None:
                with _PDFIUM_LOCK, pypdfium2.PdfDocument(pdf_bytes) as document:
                    for pdf_page in document:
                        with closing(pdf_page), closing(pdf_page.render()) as bitmap:
                            if any(low < 255 for low, _ in bitmap.to_pil().getextrema()):
                                break
                    else:
                        raise ValueError("Saved HTML rendered a blank PDF")
                output_path.write_bytes(pdf_bytes)
                return tuple(sorted(failed_images))
        finally:
            browser.close()


def fetch_html_with_browser(url: str) -> str:
    """Fetch rendered HTML via headless chromium for anti-bot-blocked pages."""
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(url, wait_until="load", timeout=PRINT_NAVIGATION_TIMEOUT_MS)
            try:
                page.wait_for_load_state(
                    "networkidle", timeout=PRINT_NETWORK_IDLE_TIMEOUT_MS
                )
            except PlaywrightTimeoutError:
                pass
            dismiss_consent_dialogs(page, playwright_error=PlaywrightError)
            return page.content()
        finally:
            browser.close()


def dismiss_consent_dialogs(page, *, playwright_error=Exception) -> None:
    """Best-effort shared dismissal for cookie/professional-investor overlays."""
    for _ in range(MAX_CONSENT_DIALOGS):
        try:
            page.get_by_role("button", name=CONSENT_BUTTON_PATTERN).first.click(timeout=2_000)
            page.wait_for_timeout(500)
        except playwright_error:
            break


def count_visual_markup(html: str) -> dict[str, int]:
    return {
        tag: len(re.findall(rf"<{tag}\b", html, flags=re.IGNORECASE))
        for tag in VISUAL_MARKUP_TAGS
    }


def is_visual_heavy(visual_markup: dict[str, int]) -> bool:
    content_graphics = (
        visual_markup.get("img", 0)
        + visual_markup.get("canvas", 0)
        + visual_markup.get("figure", 0)
    )
    return content_graphics >= VISUAL_HEAVY_IMAGE_THRESHOLD


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "source"


def _read_csv(path: str | Path) -> list[dict[str, str]]:
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _resolve_local_file(
    local_file: str | None, *, firm: str, title: str
) -> Path | None:
    """Resolve a source row's optional `local_file` value to a local PDF, a
    plain-text transcript (`.txt`, for video sources) or a Markdown document
    (`.md`).

    `local_file` is relative to the invocation directory. Its
    three-way contract, shared by every source CSV:
      - present and the file exists  -> ingest that local file; the row's URL is
        kept only as metadata (the mapped-local-file behavior);
      - present but missing on disk  -> hard error naming the row (never a silent
        fall back to the URL - a typo would otherwise fetch the wrong thing);
      - absent or empty              -> None; fetch the URL (a `.pdf` URL is
        downloaded and read as a PDF, anything else takes the HTML path).
    A CSV without the column at all behaves as empty for every row (no local
    files), so an existing format keeps loading unchanged.
    """
    raw = (local_file or "").strip()
    if not raw:
        return None
    path = invocation_root() / raw
    if not path.exists():
        raise FileNotFoundError(
            f"local_file '{raw}' for source '{firm} - {title}' does not exist "
            f"(resolved to {path}); fix the path or clear the column to fetch the URL"
        )
    if path.suffix.lower() not in {".pdf", ".txt"} | MARKDOWN_SUFFIXES:
        raise ValueError(
            f"local_file '{raw}' for source '{firm} - {title}' must be a .pdf, "
            f"a .txt transcript or a .md document; got '{path.suffix}'"
        )
    return path


def _resolve_pdf_file(pdf_file: str | None, *, firm: str, title: str) -> Path | None:
    """Resolve an optional paired PDF, with the local_file path contract."""
    raw = (pdf_file or "").strip()
    if not raw:
        return None
    path = invocation_root() / raw
    if not path.is_file():
        raise FileNotFoundError(
            f"pdf_file '{raw}' for source '{firm} - {title}' does not exist "
            f"(resolved to {path})"
        )
    if path.suffix.lower() != ".pdf":
        raise ValueError(f"pdf_file '{raw}' for source '{firm} - {title}' must be a .pdf")
    return path


def _resolve_paired_pdf(
    pdf_file: str | None, *, source_type: str, firm: str, title: str
) -> Path | None:
    """Resolve `pdf_file` for a row whose primary source type is known.

    Only the Markdown + PDF mode reads a paired PDF (`create_snapshot` reads it
    for `md` rows alone), so a `pdf_file` on a pdf/txt/html row is a hard error
    rather than a path that is validated, never read, and yet still handed to
    the page check."""
    pdf_path = _resolve_pdf_file(pdf_file, firm=firm, title=title)
    if pdf_path is not None and source_type != "md":
        raise ValueError(
            f"pdf_file '{(pdf_file or '').strip()}' for source '{firm} - {title}' "
            f"is only supported with a Markdown (.md) local_file; this row's "
            f"source type is '{source_type}'. Clear pdf_file or point local_file "
            f"at the Markdown document"
        )
    return pdf_path


def _copy_pdf(source: SourceRecord, output_dir: Path, *, downloader=None) -> Path:
    """Materialize the source's PDF into output_dir. A local_file is copied; a
    PDF URL (no local_file) is downloaded. downloader overrides the fetch in
    tests: (url, output_dir) -> written Path."""
    if source.local_path is not None:
        target = output_dir / source.local_path.name
        shutil.copy2(source.local_path, target)
        return target
    return (downloader or _download_pdf)(source.resolved_url, output_dir)


def _download_pdf(url: str, output_dir: Path) -> Path:
    """Fetch a remote PDF into output_dir, named from the URL path. Verifies the
    response is actually a PDF (`%PDF` magic) so an HTML error/consent page
    returned for a `.pdf` URL fails loudly instead of feeding pdfplumber junk."""
    response = _request_get_with_retries(url)
    response.raise_for_status()
    if not response.content[:4] == b"%PDF":
        raise ValueError(
            f"URL {url} did not return a PDF (body does not start with %PDF; "
            f"content-type {response.headers.get('Content-Type', '?')})"
        )
    target = output_dir / _pdf_filename_from_url(url)
    target.write_bytes(response.content)
    return target


def _pdf_filename_from_url(url: str) -> str:
    name = Path(urlparse(url).path).name or "download.pdf"
    return name if name.lower().endswith(".pdf") else f"{name}.pdf"


def _extract_pdf_text(
    path: Path,
    *,
    ocr_runner=None,
) -> tuple[str, int, tuple[int, ...], tuple[int, ...], str]:
    with pdfplumber.open(path) as pdf:
        text_parts: list[str] = []
        scrambled: list[int] = []
        ocr_candidates: list[int] = []
        for page_number, page in enumerate(pdf.pages, start=1):
            page_text = page.extract_text() or ""
            text_parts.append(page_text)
            if len(page_text.strip()) < OCR_MIN_CHARS_PER_PAGE:
                ocr_candidates.append(page_number)
            if detect_scrambled_page(
                page.extract_words(use_text_flow=False),
                float(page.width),
                float(page.height),
            ):
                scrambled.append(page_number)

    ocr_note = ""
    if ocr_candidates:
        ocr_text, ocr_note = _ocr_pdf_pages(path, ocr_candidates, runner=ocr_runner)
        for page_number, text in ocr_text.items():
            if text.strip():
                text_parts[page_number - 1] = text
    return (
        "\n\n".join(text_parts),
        len(text_parts),
        tuple(scrambled),
        tuple(ocr_candidates),
        ocr_note,
    )


def _ocr_pdf_pages(
    path: Path,
    pages: list[int],
    *,
    runner=None,
) -> tuple[dict[int, str], str]:
    """OCR selected PDF pages. Missing tools or page-level failures never crash.

    Uses Poppler `pdftoppm` for page rendering and Tesseract for OCR. The caller
    records the detected page numbers even when OCR cannot run.
    """
    missing = [tool for tool in ("pdftoppm", "tesseract") if shutil.which(tool) is None]
    if missing:
        return {}, f"ocr skipped: missing tool(s): {', '.join(missing)}"

    runner = runner or subprocess.run
    texts: dict[int, str] = {}
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        for page_number in pages:
            prefix = temp_path / f"page-{page_number}"
            render = runner(
                [
                    "pdftoppm",
                    "-f",
                    str(page_number),
                    "-l",
                    str(page_number),
                    "-r",
                    str(OCR_RENDER_DPI),
                    "-png",
                    "-singlefile",
                    str(path),
                    str(prefix),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if render.returncode != 0:
                failures.append(f"p.{page_number} render failed: {render.stderr.strip()[:120]}")
                continue
            image_path = prefix.with_suffix(".png")
            ocr = runner(
                ["tesseract", str(image_path), "stdout", "--psm", "6"],
                capture_output=True,
                text=True,
                check=False,
            )
            if ocr.returncode != 0:
                failures.append(f"p.{page_number} OCR failed: {ocr.stderr.strip()[:120]}")
                continue
            texts[page_number] = ocr.stdout
    note = f"ocr applied to pages: {', '.join(f'p.{page}' for page in sorted(texts))}"
    if failures:
        note = f"{note}; skipped: {'; '.join(failures)}" if texts else "ocr skipped: " + "; ".join(failures)
    return texts, note


def detect_scrambled_page(
    words: list[dict[str, object]],
    page_width: float,
    page_height: float,
) -> bool:
    """Return True when a PDF page's extracted text is column-interleaved.

    Deterministic and model-free. `words` is a pdfplumber ``extract_words``
    list (each a mapping with ``x0``/``x1``/``top``/``bottom``). We look only
    for the physical signature of a multi-column page: a near-empty vertical
    band in the page interior that separates two well-populated columns across
    the full body height. A single-column page - however wide its lines - has
    text crossing every interior x, so it never trips this.
    """
    body = [
        word
        for word in words
        if SCRAMBLE_BODY_TOP_FRAC * page_height
        < float(word["top"])
        < SCRAMBLE_BODY_BOTTOM_FRAC * page_height
    ]
    if len(body) < SCRAMBLE_MIN_BODY_WORDS or page_width <= 0:
        return False
    y_top = min(float(word["top"]) for word in body)
    y_bottom = max(float(word["bottom"]) for word in body)
    y_span = y_bottom - y_top
    if y_span <= 0:
        return False

    for column_bin in range(SCRAMBLE_X_BINS):
        x = (column_bin + 0.5) / SCRAMBLE_X_BINS * page_width
        if not (SCRAMBLE_INTERIOR_MIN * page_width < x < SCRAMBLE_INTERIOR_MAX * page_width):
            continue
        left = right = 0
        covered_rows: set[int] = set()
        for word in body:
            if float(word["x1"]) < x:
                left += 1
            elif float(word["x0"]) > x:
                right += 1
            else:  # this word straddles x, so the gutter is not empty at this row
                row = int((float(word["top"]) - y_top) / y_span * SCRAMBLE_Y_ROWS)
                covered_rows.add(min(SCRAMBLE_Y_ROWS - 1, row))
        if (
            left >= SCRAMBLE_MIN_SIDE_WORDS
            and right >= SCRAMBLE_MIN_SIDE_WORDS
            and len(covered_rows) / SCRAMBLE_Y_ROWS <= SCRAMBLE_COVERAGE_MAX
        ):
            return True
    return False


def _pdf_chunks(
    path: Path,
    page_count: int,
    *,
    page_chunk_size: int = PDF_PAGE_CHUNK_SIZE,
) -> list[Chunk]:
    chunks: list[Chunk] = []
    for start in range(1, page_count + 1, page_chunk_size):
        end = min(start + page_chunk_size - 1, page_count)
        chunk_id = f"p{start}-{end}"
        chunks.append(Chunk(chunk_id=chunk_id, locator=f"p.{start}-{end}", source_path=path,
                            kind="native_pdf_pages", pages=tuple(range(start, end + 1))))
    return chunks


def _flagged_pdf_chunks(
    path: Path,
    pages: tuple[int, ...],
    *,
    page_chunk_size: int = PDF_PAGE_CHUNK_SIZE,
) -> list[Chunk]:
    """`pdf:` chunks over consecutive runs of flagged pages, at most
    page_chunk_size pages each."""
    runs: list[list[int]] = []
    for page in pages:
        if runs and page == runs[-1][-1] + 1 and len(runs[-1]) < page_chunk_size:
            runs[-1].append(page)
        else:
            runs.append([page])
    return [
        Chunk(
            chunk_id=f"{PDF_CHUNK_PREFIX}p{run[0]}-{run[-1]}",
            locator=f"p.{run[0]}-{run[-1]}",
            source_path=path,
            kind="paired_pdf_pages",
            pages=tuple(run),
        )
        for run in runs
    ]


def _html_chunks(
    snapshot_path: Path,
    text_length: int,
    *,
    chunk_size: int = HTML_CHAR_CHUNK_SIZE,
    current_text_only: bool = False,
) -> list[Chunk]:
    if text_length == 0:
        return [_text_chunk(snapshot_path, 0, 0, current_text_only=current_text_only)]
    return [
        _text_chunk(snapshot_path, start, min(start + chunk_size, text_length),
                    current_text_only=current_text_only)
        for start in range(0, text_length, chunk_size)
    ]


def _text_chunk(
    snapshot_path: Path,
    start: int,
    end: int,
    *,
    heading_spans: tuple[tuple[int, int], ...] = (),
    carry_span: tuple[int, int] | None = None,
    paragraph_chunk: bool = False,
    current_text_only: bool = False,
) -> Chunk:
    locator = f"char:{start}-{end}"
    return Chunk(locator, locator, snapshot_path, kind="text_chars", char_start=start, char_end=end,
                 heading_spans=heading_spans, carry_span=carry_span, paragraph_chunk=paragraph_chunk,
                 current_text_only=current_text_only)


def _text_chunks(
    snapshot_path: Path, text: str, blocks: list[_TextBlock], text_layout: TextLayout,
) -> list[Chunk]:
    if text_layout == WHOLE_DOCUMENT_TEXT_LAYOUT:
        return _whole_document_chunks(snapshot_path, text, blocks)
    if text_layout == FIXED_WIDTH_TEXT_LAYOUT:
        return _html_chunks(snapshot_path, len(text), current_text_only=True)
    return _paragraph_chunks(snapshot_path, text, blocks)


def _universal_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _html_snapshot(html: str) -> tuple[str, list[_TextBlock]]:
    """Render Trafilatura's plain text and retain the extracted block positions."""
    document = trafilatura.bare_extraction(html, output_format="txt", include_tables=True)
    if document is None:
        return "", []
    body = xmltotxt(document.body, False)
    text = body
    if document.commentsbody is not None:
        text = f"{body}\n{xmltotxt(document.commentsbody, False)}".strip()
    text = normalize("NFC", text)
    snapshot = _universal_newlines(text)
    blocks = _html_text_blocks(document.body, snapshot)
    if document.commentsbody is not None:
        blocks.extend(_html_text_blocks(document.commentsbody, snapshot, len(_universal_newlines(
            normalize("NFC", body.strip())
        ))))
    return text, blocks


def _html_text_blocks(tree, text: str, cursor: int = 0) -> list[_TextBlock]:
    blocks = []
    for node in tree.iter(*_HTML_BLOCK_TAGS):
        if next(node.iterancestors(*_HTML_BLOCK_TAGS), None) is not None:
            continue  # The enclosing table, list or paragraph owns the nested text.
        block_node = copy(node)
        block_node.tail = None
        rendered = _universal_newlines(normalize("NFC", xmltotxt(block_node, False))).strip()
        if not rendered:
            continue
        # Match in extraction order and require a complete text block. A
        # fallback which discarded a heading or paragraph need not map it.
        pattern = r"(?m)^" + re.escape(rendered) + r"$"
        match = re.compile(pattern).search(text, cursor)
        if match is None:
            continue
        level = node.get("rend", "")
        level = int(level[1]) if node.tag == "head" and re.fullmatch(r"h[1-6]", level) else 0
        blocks.append(_TextBlock(*match.span(), level))
        cursor = match.end()
    return blocks


def _nonblank_block(text: str, start: int, end: int, heading_level: int = 0) -> _TextBlock | None:
    if end <= start:
        return None
    fragment = text[start:end]
    if not fragment.strip():
        return None
    start += len(fragment) - len(fragment.lstrip())
    end -= len(fragment) - len(fragment.rstrip())
    return _TextBlock(start, end, heading_level)


def _paragraph_blocks(text: str, structural_blocks: list[_TextBlock]):
    """Fill the unstructured ranges between headings or known HTML blocks."""
    start = 0
    for next_block in [*structural_blocks, _TextBlock(len(text), len(text))]:
        for separator in _BLANK_LINE.finditer(text, start, next_block.start):
            if block := _nonblank_block(text, start, separator.start()):
                yield block
            start = separator.end()
        if block := _nonblank_block(text, start, next_block.start):
            yield block
        if next_block.start < next_block.end:
            yield next_block
        start = next_block.end


def _advance_heading_path(headings: list[_TextBlock], block: _TextBlock) -> None:
    while headings and headings[-1].heading_level >= block.heading_level:
        headings.pop()
    headings.append(block)


def _paragraph_chunks(
    snapshot_path: Path,
    text: str,
    structural_blocks: list[_TextBlock],
    *,
    chunk_size: int = HTML_CHAR_CHUNK_SIZE,
) -> list[Chunk]:
    """Pack adjacent paragraphs up to the target. An oversized paragraph is
    its own new-text unit so its claims and qualifications stay together.
    Heading and carry context are sourced separately from the new range."""
    chunks = []
    headings: list[_TextBlock] = []
    previous: tuple[int, int] | None = None
    chunk_start = 0
    chunk_headings: tuple[tuple[int, int], ...] = ()
    chunk_carry: tuple[int, int] | None = None
    has_paragraph = False
    next_heading_start: int | None = None

    def save_chunk(end: int) -> None:
        chunks.append(_text_chunk(snapshot_path, chunk_start, end, heading_spans=chunk_headings,
                                  carry_span=chunk_carry, paragraph_chunk=True))

    for block in _paragraph_blocks(text, structural_blocks):
        if block.heading_level:
            _advance_heading_path(headings, block)
            if next_heading_start is None:
                next_heading_start = block.start
            continue
        if has_paragraph and block.end - chunk_start > chunk_size:
            boundary = block.start if next_heading_start is None else next_heading_start
            save_chunk(boundary)
            chunk_start = boundary
            has_paragraph = False
        if not has_paragraph and chunk_start:
            chunk_headings = tuple(heading.span for heading in headings if heading.end <= chunk_start)
            chunk_carry = previous
        has_paragraph = True
        previous = block.span
        next_heading_start = None
    save_chunk(len(text))
    return chunks


def _nearest_boundary(
    boundaries: list[int], ideal: Fraction, minimum: int, maximum: int,
) -> int | None:
    left = bisect_left(boundaries, minimum)
    right = bisect_right(boundaries, maximum, lo=left)
    if left == right:
        return None
    index = bisect_left(boundaries, ideal, left, right)
    if index == left:
        return boundaries[index]
    if index == right:
        return boundaries[index - 1]
    before, after = boundaries[index - 1], boundaries[index]
    return before if ideal - before <= after - ideal else after


def _whole_document_chunks(
    snapshot_path: Path, text: str, structural_blocks: list[_TextBlock],
) -> list[Chunk]:
    text_length = len(text)
    if text_length <= WHOLE_DOCUMENT_MAX_CHARS:
        return [_text_chunk(snapshot_path, 0, text_length, current_text_only=True)]

    part_count = (text_length + WHOLE_DOCUMENT_TARGET_CHARS - 1) // WHOLE_DOCUMENT_TARGET_CHARS
    nominal_width = Fraction(text_length, part_count)
    heading_margin = nominal_width / 10
    blocks = list(_paragraph_blocks(text, structural_blocks))
    heading_starts = [block.start for block in blocks if block.heading_level]
    paragraph_starts = [block.start for block in blocks if not block.heading_level]

    cuts = [0]
    for part in range(1, part_count):
        remaining = part_count - part
        ideal = nominal_width * part
        start = cuts[-1]
        lower = max(start + 1, text_length - remaining * WHOLE_DOCUMENT_MAX_CHARS)
        upper = min(start + WHOLE_DOCUMENT_MAX_CHARS, text_length - remaining)
        boundary = _nearest_boundary(
            heading_starts, ideal, max(lower, ceil(ideal - heading_margin)),
            min(upper, floor(ideal + heading_margin)),
        )
        if boundary is None:
            boundary = _nearest_boundary(paragraph_starts, ideal, lower, upper)
        if boundary is None:
            if not lower <= round(ideal) <= upper:
                # An earlier structural break may leave both cumulative and
                # clamped cuts far from even. Balance the remaining text then.
                ideal = start + Fraction(text_length - start, remaining + 1)
            boundary = round(ideal)
        cuts.append(boundary)
    cuts.append(text_length)

    chunks = []
    headings: list[_TextBlock] = []
    previous_paragraph: _TextBlock | None = None
    block_index = 0
    for part, (start, end) in enumerate(zip(cuts, cuts[1:])):
        while block_index < len(blocks) and blocks[block_index].end <= start:
            block = blocks[block_index]
            if block.heading_level:
                _advance_heading_path(headings, block)
            else:
                previous_paragraph = block
            block_index += 1

        # A heading inside the new part replaces the carried heading at
        # its own level and below if it comes before the part's first prose.
        leading_level = 7
        for index in range(block_index, len(blocks)):
            block = blocks[index]
            if block.start >= end or not block.heading_level:
                break
            leading_level = min(leading_level, block.heading_level)
        heading_spans = tuple(heading.span for heading in headings if heading.heading_level < leading_level)
        carry = None
        if part and previous_paragraph is not None and previous_paragraph.start >= cuts[part - 1]:
            carry = previous_paragraph.span
        chunks.append(_text_chunk(snapshot_path, start, end, heading_spans=heading_spans, carry_span=carry,
                                  paragraph_chunk=bool(heading_spans or carry), current_text_only=True))

    return chunks


def _request_get_with_retries(url: str, *, session=None):
    """GET with bounded retries for transient network and 5xx failures.

    4xx responses are returned immediately after raise_for_status() fails; they
    are not retried because auth/anti-bot blocks do not heal with repetition.
    """
    client = session or requests
    last_error: Exception | None = None
    for attempt in range(FETCH_MAX_ATTEMPTS):
        try:
            response = client.get(
                url,
                timeout=FETCH_TIMEOUT_SECONDS,
                headers={"User-Agent": _BROWSER_UA},
            )
            if 500 <= response.status_code < 600 and attempt < FETCH_MAX_ATTEMPTS - 1:
                _sleep_before_retry(attempt)
                continue
            response.raise_for_status()
            return response
        except requests.exceptions.HTTPError:
            raise
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_error = exc
            if attempt >= FETCH_MAX_ATTEMPTS - 1:
                raise
            _sleep_before_retry(attempt)
    if last_error is not None:
        raise last_error
    raise RuntimeError("request retry helper exhausted without a response")


def _sleep_before_retry(attempt: int) -> None:
    if attempt < len(FETCH_BACKOFF_SECONDS):
        time.sleep(FETCH_BACKOFF_SECONDS[attempt])


def _fetch_html(url: str, *, session=None, browser_fetcher=None) -> HtmlFetchResult:
    try:
        response = _request_get_with_retries(url, session=session)
        return HtmlFetchResult(response.text, "requests")
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status not in FETCH_BROWSER_FALLBACK_STATUSES:
            raise
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        pass
    html = _browser_fetch_with_retries(url, browser_fetcher=browser_fetcher)
    return HtmlFetchResult(html, "browser")


def _browser_fetch_with_retries(url: str, *, browser_fetcher=None) -> str:
    """Browser fallback retry discipline mirrors the requests path.

    The browser path is used only after requests is blocked or transiently
    broken, so retrying all browser exceptions is appropriate: Playwright DNS,
    navigation timeout, and browser startup failures all arrive as exceptions
    rather than HTTP statuses. Permanent 4xx decisions still come only from the
    requests path and are not retried before falling back.
    """
    fetcher = browser_fetcher or fetch_html_with_browser
    last_error: Exception | None = None
    for attempt in range(FETCH_MAX_ATTEMPTS):
        try:
            return fetcher(url)
        except Exception as exc:
            last_error = exc
            if attempt >= FETCH_MAX_ATTEMPTS - 1:
                raise
            _sleep_before_retry(attempt)
    if last_error is not None:
        raise last_error
    raise RuntimeError("browser retry helper exhausted without a response")


def _chunk_to_dict(chunk: Chunk) -> dict[str, object]:
    record: dict[str, object] = {
        "chunk_id": chunk.chunk_id,
        "locator": chunk.locator,
        "source_path": str(chunk.source_path),
    }
    if chunk.paragraph_chunk:
        record.update(
            paragraph_chunk=True, char_start=chunk.char_start, char_end=chunk.char_end,
            heading_spans=chunk.heading_spans, carry_span=chunk.carry_span,
        )
    if chunk.current_text_only:
        record.update(current_text_only=True, char_start=chunk.char_start, char_end=chunk.char_end)
    return record
