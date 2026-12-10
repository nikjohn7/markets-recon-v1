"""Deterministic page check of a Markdown run against the paired PDFs.

A Markdown conversion has no pages, but the client's converter keeps the PDF's
running footers, so the extraction model works out page numbers from them.
Those pages are unverified. This step checks every quote against the paired
PDF's own text layer, page by page, with no model call:

- the quote is found on exactly ONE page   -> the Locator carries that page
  (confirmed when it is the cited page; corrected when the model cited another
  page; added when the model cited none);
- found on several pages                  -> the page number is removed and
  a reviewer note explains the ambiguity;
- found on no page                        -> the locator is kept and any cited
  pages are marked not text-verified. A model may quote a table or chart in a
  compressed form that does not appear verbatim in the text layer.

A two-column page's text layer interleaves its columns line by line, so a
prose quote can be on a page yet match none. Only when the whole-page match
finds no page at all, the quote is matched again against each page's text read
column by column (left column, then right, split at a detected gutter). The
same one-page rule applies; the note says the columns were read in order.

A page is never guessed. The step reads a finished run's `output.csv` and
writes NEW files (never edits a run in place), so the Markdown baseline stays
as it was:

    python -m marketsrecon.pagecheck --output <run>/output.csv \\
        --sources <split.csv with a pdf_file column> --out-dir <run>/pagecheck

Outputs: `output.csv` (page-checked, every column), `output-client.csv/.xlsx`
and `failures-client.csv/.xlsx` (the run's failures re-exported alongside),
`pagecheck-audit.csv` (one row per checked quote) and `pagecheck-summary.md`.
The page notes are information, not judgments: they never set review_flag.

Every run now does this itself (marketsrecon.assemble.write_run_outputs, for rows whose
source has a paired PDF); the CLI stays for runs made before that. A segment
whose locator carries PDF_READ_MARKER was read from the PDF page itself, so
its page is kept as it is and audited as `pdf_read`.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pdfplumber

from marketsrecon.commentary import PDF_READ_MARKER, Commentary, Segment, commentary_from_row, row_columns
from marketsrecon.confidence import normalize_quote_text
from marketsrecon.csvio import read_csv, write_csv
from marketsrecon.resources import invocation_root

NOTE_PREFIX = "Page check:"

# A page marker, any case: "p.12", "pp. 4", "P.3", "page 3", "pages 3", "p3".
# Not after a letter, digit or "&", so "S&P 500" and "up 5" cite nothing.
_PAGE_MARK = r"(?<![\w&])(?:pages?\s*|pp?\.\s*|pp?(?=\d))"
# A cited page or page range: "p.12", "p. 4-5", "pp.3-4", "p.3-p.4", "p.3 - p.9".
# A range end needs an unspaced dash or its own marker, so the number in
# "p.3 - 5 year yields" is title text, not page 5.
_PAGE_TOKEN = re.compile(
    rf"{_PAGE_MARK}(\d+)(?:[-–—](?:{_PAGE_MARK})?(\d+)|\s+[-–—]\s+{_PAGE_MARK}(\d+))?",
    re.IGNORECASE,
)
# Quoted title text ("p.3 - 'Q3 p.7 recap'") never cites a page. A single
# quote opens only after a non-word character and closes only before one, so
# apostrophes ("Investors' outlook", "Asia's growth") are not quote marks.
_QUOTED = re.compile(r"(?<!\w)'.*?'(?!\w)|\"[^\"]*\"|‘[^’]*’|“[^”]*”")
# Separators left behind inside or after the locator once page tokens go.
_TRAILING_SEP = re.compile(r"[\s,;:\-–]+$")
# A range end past this is a year or a figure ("p.2-2026"), not a page.
_MAX_PAGE = 999
# Separators left dangling once the page token is removed: "p.12 - 'Table'".
_LEADING_SEP = re.compile(r"^[\s,;:\-–]+")
# A quote's spans: the model joins non-adjacent passages with an ellipsis.
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…)\s*")
# Spans shorter than this (in letters/digits) match too easily to locate a page.
MIN_SPAN_CHARS = 15
# Column gutter search: the gutter lies in this central band of the page width,
# is at least this wide (points), and is crossed by at most this share of the
# page's words (a full-width heading may cross it). Pages with fewer words are
# not split.
GUTTER_BAND = (0.30, 0.70)
GUTTER_MIN_WIDTH = 6
GUTTER_MAX_CROSSING = 0.03
GUTTER_MIN_WORDS = 20

CONFIRMED = "confirmed"
CORRECTED = "corrected"
ADDED = "added"
AMBIGUOUS = "ambiguous"
NOT_FOUND = "not_found"
NO_PDF = "no_pdf"
PDF_READ = "pdf_read"
OUTCOMES = (CONFIRMED, CORRECTED, ADDED, AMBIGUOUS, NOT_FOUND, PDF_READ, NO_PDF)
# Outcomes whose page is grounded in the PDF: found in its text layer, or the
# PDF page the quote was read from. NO_PDF keeps the model's page unchecked;
# NOT_FOUND also keeps cited pages, with a note that the text check found none.
VERIFIED_OUTCOMES = (CONFIRMED, CORRECTED, ADDED, PDF_READ)

AUDIT_COLUMNS = (
    "Firm", "Source", "Sub-Asset Class", "View", "outcome",
    "cited_pages", "found_pages", "locator_before", "locator_after", "evidence",
)


def _key(text: str) -> str:
    """Letters and digits only, after the quote matcher's normalization: the
    text layer and the Markdown differ in spacing, hyphenation and punctuation,
    never in the words.

    Word boundaries are dropped on purpose, so a span may match inside a longer
    word. Requiring token edges was measured on the October run (377 quotes
    against their paired PDFs): it prevented no wrong page and lost 3 correct
    ones, where the text layer glues words ("mortgageswhile") or the model cut
    its quote mid-word ("...against the green" for "greenback"). Spans of at
    least MIN_SPAN_CHARS letters keep an accidental in-word match negligible,
    and a quote found on more than one page loses its page anyway."""
    return re.sub(r"[^a-z0-9]", "", normalize_quote_text(text).lower())


def load_pdf_pages(path: Path) -> list[str]:
    with pdfplumber.open(path) as pdf:
        return [_key(page.extract_text() or "") for page in pdf.pages]


def column_gutter(words: list[dict], left: float, width: float) -> float | None:
    """The x position of a two-column page's gutter (page coordinates, the page
    starting at `left`), or None when the page has no clear one: the widest run
    of least-crossed points in the central band, provided few words cross it."""
    if len(words) < GUTTER_MIN_WORDS:
        return None
    low, high = int(width * GUTTER_BAND[0]), int(width * GUTTER_BAND[1])
    crossing = [0] * (high - low)
    for word in words:
        x0, x1 = int(word["x0"] - left), int(word["x1"] - left)
        for x in range(max(low, x0), min(high, x1 + 1)):
            crossing[x - low] += 1
    least = min(crossing)
    if least > max(2, len(words) * GUTTER_MAX_CROSSING):
        return None
    best, start = (0, 0, 0), None
    for x, count in enumerate([*crossing, least + 1]):
        if count == least and start is None:
            start = x
        elif count != least and start is not None:
            best = max(best, (x - start, start, x))
            start = None
    run, begin, end = best
    if run < GUTTER_MIN_WIDTH:
        return None
    return left + low + (begin + end) / 2


def load_pdf_column_pages(path: Path) -> list[str | None]:
    """Each page's text read column by column (None for a page with no gutter)."""
    columns: list[str | None] = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            x0, top, x1, bottom = page.bbox
            gutter = column_gutter(page.extract_words(), x0, x1 - x0)
            if gutter is None:
                columns.append(None)
                continue
            left = page.crop((x0, top, gutter, bottom)).extract_text() or ""
            right = page.crop((gutter, top, x1, bottom)).extract_text() or ""
            columns.append(_key(left) + _key(right))
    return columns


def _page_matches(locator: str) -> list[re.Match[str]]:
    """Page tokens outside quoted title text, in order."""
    locator = locator or ""
    quoted = [m.span() for m in _QUOTED.finditer(locator)]
    return [
        m for m in _PAGE_TOKEN.finditer(locator)
        if not any(start <= m.start() < end for start, end in quoted)
    ]


def cited_pages(locator: str) -> tuple[int, ...]:
    """Every page a locator cites, ranges expanded, in order: "p.3-5" ->
    (3, 4, 5); "p.4; p.7" -> (4, 7). Shared by the page check and assembly's
    `pdf:` chunk page guard, so both read a locator the same way."""
    pages: list[int] = []
    for match in _page_matches(locator):
        start = int(match.group(1))
        end_text = match.group(2) or match.group(3)
        end = int(end_text) if end_text else start
        if end < start or end > _MAX_PAGE:
            end = start
        pages.extend(range(start, end + 1))
    return tuple(dict.fromkeys(pages))


def found_pages(evidence: str, pages: list[str | None]) -> tuple[int, ...]:
    """1-indexed pages whose text holds every locatable span of the quote (a
    None page has no such text)."""
    spans = [_key(span) for span in _ELLIPSIS.split(evidence or "")]
    spans = [span for span in spans if len(span) >= MIN_SPAN_CHARS]
    if not spans:
        return ()
    return tuple(
        i + 1 for i, text in enumerate(pages)
        if text is not None and all(span in text for span in spans)
    )


def strip_page(locator: str) -> str:
    """The locator without its page tokens (every unquoted one, so a corrected
    page never sits beside a stale one): "p.12 - 'Rankings' table" ->
    "'Rankings' table"; "p.7; p.8 - 'Table'" -> "'Table'"; "p.12" -> ""."""
    locator = locator or ""
    matches = _page_matches(locator)
    if not matches:
        return locator.strip()
    text, cursor = "", 0
    for match in matches:
        text += locator[cursor : match.start()]
        cursor = match.end()
    text += locator[cursor:]
    text = _TRAILING_SEP.sub("", _LEADING_SEP.sub("", text))
    return re.sub(r"\s{2,}", " ", text).strip()


def with_page(locator: str, page: int) -> str:
    rest = strip_page(locator)
    return f"p.{page} - {rest}" if rest else f"p.{page}"


@dataclass(frozen=True, slots=True)
class SegmentCheck:
    outcome: str
    cited: tuple[int, ...]
    found: tuple[int, ...]
    locator: str  # the locator to write
    by_columns: bool = False  # found only in the column-ordered page text


def check_segment(
    segment: Segment,
    pages: list[str] | None,
    columns: Callable[[], list[str | None]] | None = None,
) -> SegmentCheck:
    """Check one quote. `columns` lazily supplies the column-ordered page text,
    consulted only when the whole-page text holds the quote on no page."""
    cited = (segment.cited_pages if segment.cited_pages is not None else
             tuple(page for page in cited_pages(segment.locator) if page >= 1))
    is_pdf_read = (segment.evidence_origin == "pdf" if segment.evidence_origin is not None
                   else PDF_READ_MARKER in segment.locator)
    if is_pdf_read:
        # Read from the PDF page itself: a chart quote missing from the text
        # layer must not cost it its page.
        return SegmentCheck(PDF_READ, cited, (), segment.locator)
    if pages is None:
        return SegmentCheck(NO_PDF, cited, (), segment.locator)
    found = found_pages(segment.evidence, pages)
    by_columns = False
    if not found and columns is not None:
        found = found_pages(segment.evidence, columns())
        by_columns = bool(found)
    if len(found) == 1:
        page = found[0]
        if cited == (page,):
            return SegmentCheck(CONFIRMED, cited, found, segment.locator, by_columns)
        return SegmentCheck(CORRECTED if cited else ADDED, cited, found,
                            with_page(segment.locator, page), by_columns)
    outcome = AMBIGUOUS if found else NOT_FOUND
    locator = segment.locator if outcome == NOT_FOUND and cited else strip_page(segment.locator)
    return SegmentCheck(outcome, cited, found, locator, by_columns)


def _pages_text(pages: tuple[int, ...]) -> str:
    return ", ".join(f"p.{p}" for p in pages)


def segment_note(check: SegmentCheck, title: str, multi: bool) -> str:
    """The note fragment for a corrected, added, removed or unverified page."""
    where = f"'{title}' " if multi and title else ""
    found_on = "found on that page of the PDF"
    if check.by_columns:
        found_on += ", reading its columns in order"
    if check.outcome == CORRECTED:
        return f"{where}{_pages_text(check.cited)} corrected to p.{check.found[0]} (quote {found_on})"
    if check.outcome == ADDED:
        return f"{where}p.{check.found[0]} added (quote {found_on})"
    if check.outcome == AMBIGUOUS and check.cited:
        return f"{where}page removed: the quote appears on {_pages_text(check.found)} of the PDF"
    if check.outcome == NOT_FOUND and check.cited:
        return f"{where}{_pages_text(check.cited)} not text-verified (quote not found word for word in the PDF text)"
    return ""


def check_row(
    row: dict[str, str],
    pdf_for_title: dict[str, Path],
    page_cache: dict[Path, list[str]],
    column_cache: dict[Path, list[str | None]] | None = None,
    *,
    structured_commentary: Commentary | None = None,
    pdf_for_source: dict[str, Path] | None = None,
    pdf_for_document: dict[str, Path] | None = None,
    firm_for_document: dict[str, str] | None = None,
    segment_checks: list[SegmentCheck] | None = None,
) -> tuple[dict[str, str], list[dict[str, str]]]:
    """The row with its locators page-checked, any notes on the outcomes, and
    one audit record per segment. Without `column_cache` there is no
    column-ordered fallback."""
    commentary = structured_commentary if structured_commentary is not None else commentary_from_row(row)
    multi = len(commentary.segments) > 1
    fallback = (row.get("Source") or "").split("|")[0].strip()
    segments: list[Segment] = []
    notes: list[str] = []
    audit: list[dict[str, str]] = []
    for segment in commentary.segments:
        title = segment.title or fallback
        if pdf_for_document is not None and segment.document_version_id:
            path = pdf_for_document.get(segment.document_version_id)
        elif pdf_for_source is not None and segment.source_id:
            path = pdf_for_source.get(segment.source_id)
        else:
            path = pdf_for_title.get(title.strip().lower())
        pages = columns = None
        if path is not None:
            if path not in page_cache:
                page_cache[path] = load_pdf_pages(path)
            pages = page_cache[path]
            if column_cache is not None:
                columns = _column_loader(path, column_cache)
        check = check_segment(segment, pages, columns)
        if segment_checks is not None:
            segment_checks.append(check)
        segments.append(replace(segment, locator=check.locator))
        fragment = segment_note(check, title, multi)
        if fragment and (check.outcome != NOT_FOUND or fragment not in commentary.notes):
            notes.append(fragment)
        audit.append(
            {
                "Firm": (firm_for_document.get(segment.document_version_id, row.get("Firm", ""))
                         if firm_for_document is not None else row.get("Firm", "")),
                "Source": title,
                "Sub-Asset Class": row.get("Sub-Asset Class", ""),
                "View": row.get("View", ""),
                "outcome": check.outcome,
                "cited_pages": _pages_text(check.cited),
                "found_pages": _pages_text(check.found),
                "locator_before": segment.locator,
                "locator_after": check.locator,
                "evidence": segment.evidence,
                # Internal only: CSV writer projects AUDIT_COLUMNS. The legacy
                # standalone CSV adapter can still consume older audit rows.
                "_verified": "true" if (check.outcome in VERIFIED_OUTCOMES and
                                         (check.cited if check.outcome == PDF_READ else check.found)) else "false",
            }
        )
    checked = Commentary(tuple(segments), commentary.notes)
    if notes:
        checked = checked.with_note(f"{NOTE_PREFIX} " + "; ".join(notes) + ".")
    out = dict(row)
    out.update(row_columns(checked))
    return out, audit


def pdf_map_from_sources(sources_csv: Path) -> dict[str, Path]:
    """Lower-cased source title -> PDF path, from a source CSV's `pdf_file`
    column (repo-relative paths, like `local_file`)."""
    columns, rows = read_csv(sources_csv)
    if "pdf_file" not in columns:
        raise ValueError(f"{sources_csv} has no pdf_file column")
    title_column = next((c for c in ("Title", "Source", "source") if c in columns), None)
    if title_column is None:
        raise ValueError(f"{sources_csv} has no Title/Source column")
    mapping: dict[str, Path] = {}
    for row in rows:
        raw = (row.get("pdf_file") or "").strip()
        if not raw:
            continue
        path = invocation_root() / raw
        if not path.exists():
            raise FileNotFoundError(f"pdf_file '{raw}' for '{row[title_column]}' does not exist")
        mapping[row[title_column].strip().lower()] = path
    return mapping


def _column_loader(path: Path, cache: dict[Path, list[str | None]]) -> Callable[[], list[str | None]]:
    def load() -> list[str | None]:
        if path not in cache:
            cache[path] = load_pdf_column_pages(path)
        return cache[path]
    return load


def page_check(
    rows: list[dict[str, str]], pdf_for_title: dict[str, Path], *, column_fallback: bool = True
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    cache: dict[Path, list[str]] = {}
    columns: dict[Path, list[str | None]] | None = {} if column_fallback else None
    checked: list[dict[str, str]] = []
    audit: list[dict[str, str]] = []
    for row in rows:
        out, records = check_row(row, pdf_for_title, cache, columns)
        checked.append(out)
        audit.extend(records)
    return checked, audit


def pdf_map_from_infos(sources: dict[str, object]) -> dict[str, Path]:
    """Lower-cased source title -> paired PDF, from run SourceInfo records."""
    return {
        info.source.strip().lower(): Path(info.pdf_path)
        for info in sources.values()
        if getattr(info, "pdf_path", "")
    }


def rows_with_pdf(rows: list[dict[str, str]], pdf_for_title: dict[str, Path]) -> list[int]:
    """Indexes of the rows naming at least one source with a paired PDF."""
    return [
        index
        for index, row in enumerate(rows)
        if any(t.strip().lower() in pdf_for_title for t in (row.get("Source") or "").split("|"))
    ]


def verified_page_count(audit: list[dict[str, str]]) -> int:
    """Count quotes whose page after the check is grounded in the PDF."""
    return sum(
        1 for record in audit
        if (record["_verified"] == "true" if "_verified" in record else
            record["outcome"] in VERIFIED_OUTCOMES and cited_pages(record["locator_after"]))
    )


def render_summary(audit: list[dict[str, str]], rows_in: int) -> str:
    counts = Counter(record["outcome"] for record in audit)
    with_page = verified_page_count(audit)
    lines = [
        "# Page check summary",
        "",
        f"- rows: {rows_in}",
        f"- quotes checked: {len(audit)}",
        f"- quotes with a verified page after the check: {with_page}",
        "",
        "| outcome | quotes |",
        "| --- | ---: |",
    ]
    for outcome in OUTCOMES:
        lines.append(f"| {outcome} | {counts.get(outcome, 0)} |")
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m marketsrecon.pagecheck",
        description="Check a Markdown run's page locators against the paired PDFs (no model calls; writes new files).",
    )
    parser.add_argument("--output", required=True, type=Path, help="a finished run's output.csv")
    parser.add_argument("--sources", required=True, type=Path, help="source CSV with Title and pdf_file columns")
    parser.add_argument("--out-dir", required=True, type=Path, help="directory for the page-checked files")
    parser.add_argument(
        "--failures",
        type=Path,
        help="failures-client.csv to re-export alongside (default: the one next to --output)",
    )
    parser.add_argument("--failures-spreadsheet-escaped", action="store_true", help="decode a failures CSV written using the current spreadsheet-safe encoding")
    return parser


def main(argv: list[str] | None = None) -> int:
    from marketsrecon.assemble import OUTPUT_COLUMNS
    from marketsrecon.export import write_client_files

    args = build_parser().parse_args(argv)
    if args.out_dir.resolve() == args.output.parent.resolve():
        print("pagecheck: --out-dir must differ from the run folder (the run is never edited)", file=sys.stderr)
        return 2
    columns, rows = read_csv(args.output)
    checked, audit = page_check(rows, pdf_map_from_sources(args.sources))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(args.out_dir / "output.csv", tuple(columns) if columns else OUTPUT_COLUMNS, checked, spreadsheet_safe=False)
    write_csv(args.out_dir / "pagecheck-audit.csv", AUDIT_COLUMNS, audit)
    failures_csv = args.failures or args.output.parent / "failures-client.csv"
    failure_rows = read_csv(failures_csv, spreadsheet_escaped=args.failures_spreadsheet_escaped)[1] if failures_csv.exists() else None
    write_client_files(args.out_dir, checked, failure_rows)
    summary = render_summary(audit, len(rows))
    (args.out_dir / "pagecheck-summary.md").write_text(summary, encoding="utf-8")
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
